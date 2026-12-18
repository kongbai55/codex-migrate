"""Verify a migrated Linux thread and prepare metadata for a desktop SSH client."""
import contextlib
import hashlib
from io import BytesIO
from pathlib import Path
import tempfile

import cli_migration as cli
import gpt_migrate as gm
from ssh_app_server import AppServer, RpcError, VerificationError, same_thread
from ssh_migration import (
    Session, check_processes, file_identity, lock_home, parse_uuid, project_threads,
    read_project, resolve_roots, target_context,
)
from ssh_receipt import (
    RECEIPT_FORMAT, encode, metadata_path, posix_absolute, read_metadata,
    receipt_payload, remote_host, thread_id, write_metadata,
)


PENDING_FORMAT = 'gpt-migration-ssh-pending/v1'


def indexed_session(home, root, tid):
    db = home / gm.STATE
    with contextlib.closing(gm.connect(db, ro=True)) as connection:
        columns = {row['name'] for row in connection.execute('PRAGMA table_info(threads)')}
        if not {'id', 'cwd', 'rollout_path', 'project_id', 'archived'} <= columns:
            gm.fail('远端状态库缺少验证会话项目归属或归档状态所需的字段。')
        rows = connection.execute('SELECT * FROM threads WHERE id = ? COLLATE NOCASE', (tid,)).fetchmany(2)
    if len(rows) != 1:
        gm.fail(f'远端状态库中未找到唯一的会话 {tid}。请先用 SSH 修复验证原会话。')
    row = dict(rows[0])
    if row['id'] != tid or row['archived'] != 0 or row.get('archived_at') is not None or not gm.visible_user_thread(row):
        gm.fail(f'远端会话 {tid} 的 ID、活动状态或会话类型不适用。')
    cwd = row['cwd']
    if (not posix_absolute(cwd) or not Path(cwd).is_dir() or Path(cwd).resolve() != Path(cwd)
            or not Path(cwd).is_relative_to(root)):
        gm.fail(f'远端会话 {tid} 的工作目录不在指定的实际项目目录内。')
    rollout = row['rollout_path']
    if not isinstance(rollout, str) or not Path(rollout).is_absolute():
        gm.fail(f'远端会话 {tid} 的 rollout 路径无效。')
    path = Path(rollout)
    gm.check_data_path(home, path)
    paths = [p for p in cli.iter_rollouts(home) if tid in {x.lower() for x in cli.ANY_ID.findall(p.name)}]
    name = cli.NAME.fullmatch(path.name)
    if (not name or paths != [path] or not path.is_file() or path.stat().st_nlink != 1
            or path.parent != home.joinpath('sessions', *name.group(1).split('-'))):
        gm.fail(f'远端会话 {tid} 未找到唯一的、位于标准活动会话目录的普通日志。')
    with path.open('rb') as stream:
        first_line = stream.readline(1024 * 1024 + 1)
    if len(first_line) > 1024 * 1024:
        gm.fail('会话日志元数据首行过长。')
    meta = cli.session_meta(BytesIO(first_line))
    if meta.get('id') != tid or meta.get('cwd') != cwd or not cli.ordinary(meta):
        gm.fail(f'远端会话 {tid} 的日志与状态库不一致。')
    return Session(tid, cwd, path), row['project_id'], meta.get('forked_from_id')


def identity_of(session):
    return {'id': session.id, 'cwd': session.cwd, 'path': str(session.path),
            'stat': file_identity(session.path), 'sha256': gm.file_digest(session.path)}


def read_thread(server, session, project):
    thread = server.request('thread/read', {'threadId': session.id, 'includeTurns': False}).get('thread')
    if not same_thread(thread, session) or thread.get('projectId') != project or thread.get('ephemeral', False):
        raise VerificationError(f'远端 API 返回的会话 {session.id} 与状态库或项目不一致。')
    return thread


def verify_registered(server, session, root, project, *, source_id=None):
    if read_project(server.request('project/read', {'projectId': project}).get('project')) != (project, [root]):
        raise VerificationError('实际项目的 ID 或根目录与远端项目记录不一致。')
    if not project_threads(server, project, [session]):
        raise VerificationError(f'远端 API 无法按项目列出并读取会话 {session.id}。')
    thread = read_thread(server, session, project)
    if source_id and thread.get('forkedFromId') not in (None, source_id):
        raise VerificationError('复制会话的来源 ID 与预检不一致。')


def turn_pages(server, session, project):
    params = {'threadId': session.id, 'limit': 32, 'sortDirection': 'asc', 'itemsView': 'full'}
    cursors = set()
    for page in range(10000):
        try:
            result = server.request('thread/turns/list', params)
        except RpcError as exc:
            if page or exc.code not in (-32601, -32602):
                raise
            thread = server.request('thread/read', {'threadId': session.id, 'includeTurns': True}).get('thread')
            if not same_thread(thread, session) or thread.get('projectId') != project:
                raise VerificationError('读取完整历史时，远端会话或项目发生变化。')
            if not isinstance(thread.get('turns'), list):
                raise VerificationError('旧版远端 API 没有返回可验证的会话历史。')
            yield from thread['turns']
            return
        if not isinstance(result.get('data'), list) or 'nextCursor' not in result:
            raise VerificationError('远端 API 未返回可验证的会话历史分页。')
        yield from result['data']
        cursor = result['nextCursor']
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise VerificationError('远端 API 返回了无效或重复的历史分页游标。')
        cursors.add(cursor)
        params['cursor'] = cursor
    raise VerificationError('远端会话历史的分页超过检查上限。')


def history_signature(server, session, project):
    digest = hashlib.sha256()
    turn_ids = set()
    user_messages = 0
    message_count = 0
    for turn in turn_pages(server, session, project):
        if (not isinstance(turn, dict) or not isinstance(turn.get('id'), str)
                or turn['id'] in turn_ids or not isinstance(turn.get('items'), list)
                or turn.get('status') not in ('completed', 'failed', 'interrupted')
                or turn.get('itemsView', 'full') != 'full'):
            raise VerificationError('会话包含活动轮次、重复轮次或无法验证的历史视图。')
        turn_ids.add(turn['id'])
        for item in turn['items']:
            if not isinstance(item, dict) or not isinstance(item.get('type'), str):
                raise VerificationError('会话历史条目格式未知。')
            kind = item['type']
            if kind == 'userMessage' and isinstance(item.get('content'), list):
                content = item['content']
                user_messages += 1
            elif kind == 'agentMessage' and isinstance(item.get('text'), str):
                content = item['text']
            elif kind in ('userMessage', 'agentMessage'):
                raise VerificationError('会话中用户消息或助手消息的内容格式未知。')
            else:
                continue
            digest.update((encode([kind, content]) + '\n').encode('ascii'))
            message_count += 1
    if not user_messages:
        raise VerificationError('远端会话没有可核对的用户消息。')
    return [message_count, digest.hexdigest()]


def preview(args, receipt_path, pending_path):
    identity = target_context(args)
    check_processes()
    if not remote_host(args.host_id):
        gm.fail('请输入本机应用数据库中记录的远端 hostId。')
    root, = resolve_roots([args.directory], args.codex_home)
    if str(args.directory) != str(root) or not posix_absolute(str(root)):
        gm.fail(f'请输入远端项目的实际绝对路径：{root}')
    if not receipt_path.parent.is_dir() or receipt_path.is_relative_to(args.codex_home):
        gm.fail('请将收据存放在已存在的普通目录，且位于 CODEX_HOME 以外。')
    thread, project, _ = indexed_session(args.codex_home, root, args.thread.lower())
    if not thread_id(project):
        gm.fail('会话尚未关联 Linux 项目。请先运行 SSH 修复并注册项目。')
    context = {'mode': args.mode, 'host_id': args.host_id, 'remote_path': str(root),
               'cwd': thread.cwd, 'linux_project_id': project, 'source_thread_id': thread.id}
    receipt = receipt_payload(read_metadata(receipt_path)) if receipt_path.exists() else None
    if receipt is not None and any(receipt[key] != value for key, value in context.items()):
        gm.fail('已有收据属于不同的会话、目标主机或模式。请提供正确的收据路径。')
    source = identity_of(thread)
    pending = None
    if pending_path.exists():
        if args.mode != 'copy':
            gm.fail('此收据路径旁存在复制待核对记录。请选择其他转移收据路径。')
        pending = read_metadata(pending_path)
        validate_pending(pending, context, source)
        if receipt is not None and pending['target'] != receipt['target_thread_id']:
            gm.fail('待核对记录与完成收据的目标 UUID 不一致。')
    plan = {'target': identity, 'context': context, 'source': source, 'receipt': str(receipt_path),
            'existing_target': receipt['target_thread_id'] if receipt else None,
            'pending_target': pending['target'] if pending else None}
    return plan, thread, root, receipt, pending


def validate_pending(pending, context, source):
    if (not isinstance(pending, dict) or set(pending) != {'format', 'context', 'source', 'history', 'target'}
            or pending['format'] != PENDING_FORMAT or pending['context'] != context or pending['source'] != source
            or not isinstance(pending['history'], list) or len(pending['history']) != 2):
        gm.fail('未完成的复制记录与当前来源不符。请保留记录，核对之前的复制会话。')
    if not thread_id(pending['target']) or pending['target'] == source['id']:
        gm.fail('前一次复制未能确认新 UUID。请保留待核对记录，检查远端已创建的会话，避免再次复制。')


def perform(args, plan, thread, root, receipt, pending, pending_path):
    context = plan['context']
    project = context['linux_project_id']
    target_id = receipt['target_thread_id'] if receipt else pending['target'] if pending else thread.id
    with tempfile.TemporaryDirectory(prefix='gpt-ssh-sidebar-') as work:
        with AppServer(plan['target']['codex'], args.codex_home, work) as server:
            verify_registered(server, thread, root, project)
            signature = history_signature(server, thread, project)
            if pending and pending['history'] != signature:
                raise VerificationError('原会话历史自复制开始后发生变化。')
            if plan['source'] != identity_of(thread):
                raise VerificationError('原会话日志在预检期间发生变化。')
            if args.mode == 'copy' and not receipt:
                check_processes(exclude=(server.process.pid,))
                if pending is None:
                    pending = {'format': PENDING_FORMAT, 'context': context, 'source': plan['source'],
                               'history': signature, 'target': None}
                    write_metadata(pending_path, pending)
                    result = server.request('thread/fork', {
                        'threadId': thread.id, 'cwd': thread.cwd, 'excludeTurns': True,
                        'deferGoalContinuation': True,
                    })
                    fork = result.get('thread')
                    if not isinstance(fork, dict) or not thread_id(fork.get('id')) or fork['id'] == thread.id:
                        raise VerificationError('远端没有确认复制会话的新 UUID。')
                    target_id = fork['id']
                    pending['target'] = target_id
                    print(f'远端复制候选 UUID {target_id}')
                    write_metadata(pending_path, pending, replace=True)
                    if (fork.get('forkedFromId') not in (None, thread.id)
                            or fork.get('cwd') != thread.cwd or fork.get('ephemeral', False)):
                        raise VerificationError('远端 fork 返回的来源、工作目录或持久状态不符。')

        if args.mode == 'copy':
            # The first process is closed before reading again, so an in-memory
            # fork cannot pass the persistence check.
            target, assignment, rollout_source = indexed_session(args.codex_home, root, target_id)
            if target.cwd != thread.cwd or target.path == thread.path or assignment not in (None, project):
                raise VerificationError(f'复制会话 {target_id} 的独立日志、目录或当前项目不符。')
            with AppServer(plan['target']['codex'], args.codex_home, work) as server:
                copied = read_thread(server, target, assignment)
                sources = [copied.get('forkedFromId'), rollout_source]
                if thread.id not in sources or any(value not in (None, thread.id) for value in sources):
                    raise VerificationError('远端 API 或日志未确证复制会话来自原 UUID。')
                if history_signature(server, target, assignment) != signature:
                    raise VerificationError(f'复制会话 {target_id} 的用户及助手消息与源历史不一致。')
                if assignment is None and pending is not None and receipt is None:
                    check_processes(exclude=(server.process.pid,))
                    update = server.request('thread/metadata/update', {'threadId': target_id, 'projectId': project})
                    if not same_thread(update.get('thread'), target) or update['thread'].get('projectId') != project:
                        raise VerificationError('远端未确认复制会话的项目登记。')
                verify_registered(server, target, root, project, source_id=thread.id)
                verify_registered(server, thread, root, project)

        for tid in {thread.id, target_id}:
            _, stored_project, _ = indexed_session(args.codex_home, root, tid)
            if stored_project != project:
                raise VerificationError(f'远端状态库项目归属未持久化：{tid}')
        if plan['source'] != identity_of(thread):
            raise VerificationError('源会话日志自预检后发生变化。收据未生成。')
    result = receipt_payload({
        **context, 'format': RECEIPT_FORMAT, 'target_thread_id': target_id,
        'visible_messages': signature[0],
    })
    return result, pending


def prepare(args):
    path = metadata_path(args.receipt)
    pending_path = metadata_path(path.with_name(path.name + '.pending'))
    plan, source, root, receipt, pending = preview(args, path, pending_path)
    gm.gui_repair_plan(args, plan)
    print(f'远端项目 {root} · {plan["context"]["linux_project_id"]}')
    print(f'来源会话 {source.id} · {source.cwd}')
    print(f'本机 SSH hostId {args.host_id} · 模式 {args.mode}\n收据 {path}')
    if args.dry_run:
        print('Linux 文件与状态库预检通过。正式操作时通过远端 API 核对项目、会话和历史。')
        return
    gm.confirm('确认准备远端复制会话？' if args.mode == 'copy' else '确认核验现有远端会话用于转移？', args.yes)
    with lock_home(args.codex_home):
        fresh, source, root, receipt, pending = preview(args, path, pending_path)
        if fresh != plan:
            gm.fail('远端来源、收据或未完成的操作自预检后发生变化。请重新预检。')
        try:
            result, completed_pending = perform(args, plan, source, root, receipt, pending, pending_path)
            if receipt is None:
                write_metadata(path, result)
            elif receipt != result:
                gm.fail('现有收据与当前远端验证结果不一致。')
            if completed_pending is not None and read_metadata(pending_path) == completed_pending:
                pending_path.unlink()
        except (VerificationError, gm.MigrationError, OSError, ValueError) as exc:
            if pending_path.exists():
                print(f'请保留复制待核对记录 {pending_path}。再次使用同一收据路径可在已知目标 UUID 时继续核验。')
            gm.fail(str(exc))
    print(f'远端已验证 {result["target_thread_id"]}，用户和助手消息合计 {result["visible_messages"]} 条。')
    print(f'请将收据 {path} 传到本机桌面，在 SSH 侧边栏登记中预检。')
    if hasattr(args, 'gui_result'):
        args.gui_result['ssh_receipt'] = result


def add_server_prepare(subparsers):
    command = subparsers.add_parser('ssh-server-prepare', help='在 Linux 验证项目会话并生成桌面 SSH 收据')
    command.add_argument('--directory', type=Path, required=True, help='实际远端项目根目录')
    command.add_argument('--thread', type=parse_uuid, required=True, help='已迁移的远端会话 UUID')
    command.add_argument('--host-id', required=True, help='桌面已注册项目中的精确 SSH hostId')
    command.add_argument('--receipt', type=Path, required=True, help='输出 JSON 收据路径')
    command.add_argument('--mode', choices=('copy', 'transfer'), default='copy')
    command.add_argument('--dry-run', action='store_true')
    command.add_argument('--yes', action='store_true')
    command.set_defaults(func=prepare)
