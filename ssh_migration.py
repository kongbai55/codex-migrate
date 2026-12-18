"""Run SSH-target migration from the Linux login environment."""
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
import datetime
import hashlib
import io
import os
from pathlib import Path
import shutil
import socket
import stat
import tempfile

import cli_migration as cli
import gpt_migrate as gm
from ssh_app_server import AppServer, RpcError, VerificationError, list_threads, same_thread


DISCONNECT = '请先在本机桌面应用的「设置 → 连接 → SSH」断开该主机并暂停自动重连，同时关闭其他 Codex CLI 或远程编辑器扩展，再运行本工具。'
INDEX_WARNING = '正式操作会由 Codex app-server 更新目标会话索引。索引更新后，CLI 文件级回滚可能停止。请核对账号和工作区。'


@dataclass(frozen=True)
class Session:
    id: str
    cwd: str
    path: Path


def file_identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def target_context(args, *, require_cli=True):
    if not gm.sys.platform.startswith('linux'):
        gm.fail('请先在终端 SSH 登录 Linux 目标，或在该 Linux 主机的图形桌面运行 SSH 迁移页。')
    home = args.codex_home
    executable = shutil.which('codex')
    if executable:
        executable = str(Path(executable).resolve())
    identity = {
        'hostname': socket.gethostname(), 'uid': os.getuid(),
        'home': str(Path.home().resolve()), 'codex_home': str(home),
        'codex': executable,
        'codex_executable': file_identity(Path(executable)) if executable else None,
        'codex_home_exists': home.is_dir(),
    }
    print(f'目标主机 {identity["hostname"]}，UID {identity["uid"]}')
    print(f'HOME {identity["home"]}\nCODEX_HOME {home}\nCodex CLI {executable or "当前 PATH 中未找到"}')
    if not home.is_dir():
        print('目标 CODEX_HOME 尚不存在。请核对 SSH 登录 shell 的数据目录。')
    if require_cli and (not executable or not home.is_dir()):
        gm.fail('请通过目标 SSH 登录 shell 安装并初始化 Codex CLI，再核对 CODEX_HOME。')
    if home.is_dir() and require_cli:
        if home.stat().st_uid != os.getuid():
            gm.fail('目标 CODEX_HOME 归其他账号所有。请使用桌面 SSH 实际连接的用户。')
        for path in home.glob('state_*.sqlite*'):
            gm.check_data_path(home, path)
            if not path.is_file():
                gm.fail('Codex 状态库路径不是普通文件。')
    return identity


def check_processes(*, stop=True, exclude=()):
    processes = sorted(gm.linux_app_processes(details=True, exclude=exclude), key=lambda p: p['pid'])
    for process in processes:
        parent = process['ppid'] if process['ppid'] is not None else '未知'
        print(f'  PID {process["pid"]}，PPID {parent}，{process["type"]}')
    if processes:
        print(DISCONNECT)
        if stop:
            gm.fail('目标用户仍有 Codex 进程。若新 PID 反复出现，请先断开正在重连的客户端。')
    return processes


def diagnose(args):
    identity = target_context(args, require_cli=False)
    print('在 JupyterHub 终端和桌面 SSH 别名的登录 shell 分别运行本诊断，核对主机、UID、HOME、CODEX_HOME 与项目实际绝对路径。')
    directories = []
    for directory in args.directory or []:
        path = directory.expanduser().resolve()
        exists = path.is_dir()
        directories.append({'path': str(path), 'exists': exists})
        print(f'项目目录 {path}（{"存在" if exists else "未找到"}）')
    print('同 UID Codex 进程：')
    processes = check_processes(stop=False)
    if not processes:
        print('  当前未发现。')
    if hasattr(args, 'gui_result'):
        args.gui_result['ssh_diagnosis'] = {**identity, 'processes': processes, 'directories': directories}


@contextmanager
def lock_home(home):
    import fcntl

    path = home / '.gpt-migration-ssh.lock'
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        gm.fail(f'无法打开目标的 SSH 迁移锁：{exc.strerror}')
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            gm.fail('目标的 SSH 迁移锁不是当前用户独占的普通文件。')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            gm.fail('另一个 SSH 迁移操作正在使用此 CODEX_HOME；请等其结束。')
        except OSError as exc:
            gm.fail(f'目标存储无法取得 SSH 迁移锁：{exc.strerror}')
        yield
    finally:
        os.close(fd)


def resolve_roots(paths, home):
    roots = []
    for directory in paths:
        path = directory.expanduser()
        if not path.is_absolute():
            gm.fail('请使用 Linux 目标项目的绝对路径。')
        root = path.resolve()
        if not root.is_dir() or root in (Path.home().resolve(), Path(root.anchor)):
            gm.fail(f'请选择实际的普通项目目录：{path}')
        if gm.path_under(root, home) is not None or gm.path_under(home, root) is not None:
            gm.fail('项目目录不得与 CODEX_HOME 重合或相互包含。')
        roots.append(root)
    gm.ensure_no_overlap(roots)
    return roots


def selected_sessions(home, roots, requested):
    requested = [tid.lower() for tid in requested]
    if len(requested) != len(set(requested)):
        gm.fail('重复指定了同一个会话 UUID。')
    requested = set(requested)
    candidates = {}
    known = defaultdict(list)
    for path in cli.iter_rollouts(home):
        ids = {tid.lower() for tid in cli.ANY_ID.findall(path.name)}
        for tid in ids:
            known[tid].append(path)
        if requested and not ids.intersection(requested):
            continue
        if path.name.endswith('.zst') or path.relative_to(home).parts[0] != 'sessions':
            continue
        with path.open('rb') as source:
            line = source.readline(1024 * 1024 + 1)
        if len(line) > 1024 * 1024:
            gm.fail('会话元数据首行过长，无法安全检查。')
        meta = cli.session_meta(io.BytesIO(line))
        cwd = meta.get('cwd')
        valid_cwd = isinstance(cwd, str) and '\0' not in cwd and Path(cwd).is_absolute() and '..' not in Path(cwd).parts
        if not valid_cwd or not any(gm.path_under(Path(cwd), root) is not None for root in roots):
            continue
        resolved = Path(cwd).resolve()
        if not any(gm.path_under(resolved, root) is not None and gm.path_under(Path(cwd), root) is not None for root in roots):
            gm.fail('会话工作目录中的符号链接指向项目外部，无法继续。')
        if not resolved.is_dir():
            gm.fail(f'会话的项目工作目录已不存在：{cwd}')
        tid = meta.get('id')
        if not cli.ordinary(meta):
            continue
        rel = cli.check_rollout(path.relative_to(home).as_posix(), meta, tid)
        date = cli.NAME.fullmatch(rel.name).group(1)
        datetime.date.fromisoformat(date)
        if rel.parts != ('sessions', *date.split('-'), rel.name):
            gm.fail(f'会话 {tid} 未位于标准日期目录。')
        if requested and tid.lower() not in requested:
            continue
        if tid.lower() in candidates:
            gm.fail(f'同一会话 UUID 对应多个日志：{tid}')
        candidates[tid.lower()] = Session(tid, cwd, path)
    for tid in sorted(requested | candidates.keys()):
        if len(known[tid]) > 1:
            gm.fail(f'同一会话 UUID 对应多个日志，包括归档或压缩副本：{tid}')
        if tid not in candidates:
            gm.fail(f'未在指定项目中找到可修复的普通活动会话 {tid}。请核对目录、归档、压缩和会话类型。')
    if not candidates:
        gm.fail('指定项目未找到普通活动会话。请核对原导入工作目录与 CODEX_HOME。')
    return [candidates[tid] for tid in sorted(candidates)]


def print_roots(roots):
    print('正式导入或修复完成后，在本机应用「设置 → 连接 → SSH」重新启用同一主机别名，选中以下 Linux 目录并核对项目和聊天。')
    for root, _ in roots:
        print(f'  {root}')


def session_plan(roots, sessions):
    return {
        'roots': [{'path': str(root), 'identity': file_identity(root)} for root, _ in roots],
        'sessions': [
            {'id': session.id, 'cwd': session.cwd, 'path': str(session.path),
             'identity': file_identity(session.path), 'cwd_identity': file_identity(Path(session.cwd))}
            for session in sessions
        ],
    }


def group_sessions(sessions):
    groups = defaultdict(dict)
    for session in sessions:
        groups[session.cwd][session.id] = session
    return groups


def verify_sessions(server, sessions, statuses):
    verified = {}
    for cwd, expected in sorted(group_sessions(sessions).items()):
        list_threads(server, cwd, False, expected)
        indexed = list_threads(server, cwd, True, expected)
        for tid, session in expected.items():
            listed = same_thread(indexed.get(tid), session)
            statuses[tid]['listed'] = listed
            if not listed:
                continue
            try:
                thread = server.request('thread/read', {'threadId': tid, 'includeTurns': False}).get('thread')
            except RpcError as exc:
                statuses[tid]['error'] = str(exc)
                continue
            if same_thread(thread, session):
                statuses[tid]['readable'] = True
                verified[tid] = thread
    return verified


def read_project(project):
    if not isinstance(project, dict) or not isinstance(project.get('id'), str) or not isinstance(project.get('roots'), list):
        raise VerificationError('Codex app-server 返回了无效的项目元数据。')
    paths = []
    for root in project['roots']:
        if not isinstance(root, dict) or not isinstance(root.get('path'), str) or not Path(root['path']).is_absolute():
            raise VerificationError('Codex app-server 返回了无效的项目根目录。')
        paths.append(Path(root['path']))
    return project['id'], paths


def projects_by_id(server):
    params = {}
    projects = {}
    cursors = set()
    for _ in range(1000):
        result = server.request('project/list', params)
        if not isinstance(result.get('data'), list):
            raise VerificationError('Codex app-server 返回了无效的 project/list 分页。')
        for project in result['data']:
            pid, paths = read_project(project)
            if pid in projects:
                raise VerificationError('Codex app-server 重复返回同一项目。')
            projects[pid] = paths
        cursor = result.get('nextCursor')
        if cursor is None:
            return projects
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise VerificationError('Codex app-server 项目分页游标无效或重复。')
        cursors.add(cursor)
        params['cursor'] = cursor
    raise VerificationError('Codex app-server 项目分页超过上限。')


def project_threads(server, pid, sessions):
    for cwd, expected in sorted(group_sessions(sessions).items()):
        indexed = list_threads(server, cwd, True, expected, projectId=pid)
        for tid, session in expected.items():
            if not same_thread(indexed.get(tid), session) or indexed[tid].get('projectId') != pid:
                return False
            thread = server.request('thread/read', {'threadId': tid, 'includeTurns': False}).get('thread')
            if not same_thread(thread, session) or thread.get('projectId') != pid:
                return False
    return True


def register_roots(server, roots, sessions, verified, statuses):
    for root, name in roots:
        status = statuses[str(root)]
        selected = [session for session in sessions if gm.path_under(Path(session.cwd), root) is not None]
        if not selected or any(session.id not in verified for session in selected):
            status['error'] = '该目录没有待注册的可读会话，或有会话尚未通过验证。'
            continue
        if root.resolve() != root or not root.is_dir() or any(
                not Path(session.cwd).is_dir() or gm.path_under(Path(session.cwd).resolve(), root) is None
                for session in selected):
            status['error'] = '项目根目录或会话工作目录在验证期间变化，请重新预检。'
            continue
        check_processes(exclude=(server.process.pid,))
        projects = projects_by_id(server)
        matches = {pid: paths for pid, paths in projects.items() if any(path.resolve() == root for path in paths)}
        if matches and (len(matches) != 1 or next(iter(matches.values())) != [root]):
            status['error'] = '现有项目的根目录有多根或重复匹配。请在桌面核对项目。'
            continue
        pid = next(iter(matches), None)
        # Re-read each verified row immediately before changing its membership.
        threads = {session.id: server.request('thread/read', {'threadId': session.id, 'includeTurns': False}).get('thread') for session in selected}
        if any(not same_thread(threads[session.id], session) or 'projectId' not in threads[session.id]
               or threads[session.id]['projectId'] not in (None, pid) for session in selected):
            status['error'] = '有会话已属于其他项目或当前版本无法核对归属。请在桌面核对项目。'
            continue
        if pid is None:
            key = 'gpt-migration-ssh-v1:' + hashlib.sha256(os.fsencode(root)).hexdigest()
            result = server.request('project/import', {
                'name': name, 'roots': [{'path': str(root)}],
                'threads': [session.id for session in selected], 'idempotencyKey': key,
            })
            pid, paths = read_project(result.get('project'))
            if paths != [root]:
                raise VerificationError('Codex app-server 返回的项目根目录与迁移选择不一致。')
        else:
            for tid, thread in threads.items():
                if thread['projectId'] is None:
                    updated = server.request('thread/metadata/update', {'threadId': tid, 'projectId': pid}).get('thread')
                    if not isinstance(updated, dict) or updated.get('projectId') != pid:
                        raise VerificationError(f'未能确认会话 {tid} 的项目归属更新。')
        actual = read_project(server.request('project/read', {'projectId': pid}).get('project'))
        if actual != (pid, [root]) or not project_threads(server, pid, selected):
            status['error'] = '远端 API 尚未确认项目根目录和全部会话归属。'
            continue
        status.update(registered=True, project_id=pid)


def finish(args, identity, roots, sessions):
    report = {
        'folders': [{'path': str(root), 'exists': root.is_dir(), 'registered': False} for root, _ in roots],
        'sessions': [{'id': s.id, 'cwd': s.cwd, 'log_exists': s.path.is_file(),
                      'listed': False, 'readable': False} for s in sessions],
        'desktop_verified': False,
    }
    if hasattr(args, 'gui_result'):
        args.gui_result['ssh_report'] = report
    folders = {root['path']: root for root in report['folders']}
    statuses = {session['id']: session for session in report['sessions']}
    error = None
    try:
        if sessions:
            check_processes()
            if file_identity(Path(identity['codex'])) != identity['codex_executable']:
                raise VerificationError('Codex 可执行文件已变化，请重新预检。')
            with tempfile.TemporaryDirectory(prefix='gpt-ssh-verify-') as cwd:
                with AppServer(identity['codex'], args.codex_home, cwd) as server:
                    verified = verify_sessions(server, sessions, statuses)
                    if args.register_projects:
                        register_roots(server, roots, sessions, verified, folders)
    except (VerificationError, gm.MigrationError, OSError) as exc:
        error = str(exc)
    for folder in report['folders']:
        state = '远端项目及会话归属已验证' if folder['registered'] else '远端项目注册待核对'
        print(f'{folder["path"]}：项目目录{"存在" if folder["exists"] else "缺失"}，{state}。')
        if folder.get('error'):
            print('  ' + folder['error'])
    for status in report['sessions']:
        print(f'{status["id"]}：日志{"存在" if status["log_exists"] else "缺失"}，'
              f'{"可列出" if status["listed"] else "尚未列出"}，{"可读" if status["readable"] else "尚未确认可读"}。')
        if status.get('error'):
            print('  ' + status['error'])
    print_roots(roots)
    print('桌面侧边栏、账号及实际续聊结果待在本机应用核对。')
    if error or any(not status['readable'] for status in report['sessions']) or (
            args.register_projects and any(not folder['registered'] for folder in report['folders'])):
        if error:
            print(error)
        if args.command == 'ssh-import':
            print('已导入的项目和文件已保留。请用 ssh-repair 核对或继续修复，无需重新导入。')
        if args.register_projects:
            print('部分项目登记或会话归属可能已生效。请用同一目录重新预检 ssh-repair。')
        gm.fail('SSH 验证或项目注册尚未完成。请按上面的状态核对目标，并确认 SSH 使用相同的 Codex 用户和账号。')


def import_ssh(args):
    identity = target_context(args)
    if args.files_only and args.register_projects:
        gm.fail('仅恢复文件的模式请在桌面手动添加项目目录。')
    args.ssh_identity = {**identity, 'register_projects': args.register_projects}
    args.import_confirmation = (
        '请确认目标为当前 SSH 用户、目标目录为空，且所有 Codex 客户端已退出。'
        + ('' if args.files_only else INDEX_WARNING)
        + (' 将向远端注册项目并关联已验证的会话。' if args.register_projects else '')
        + ' 继续？'
    )
    check_processes(stop=not args.dry_run)
    if args.dry_run:
        imported = cli.import_cli(args)
        print_roots(imported['roots'])
        if imported['sessions']:
            print(INDEX_WARNING)
        return
    with lock_home(args.codex_home):
        imported = cli.import_cli(args)
        roots = imported['roots']
        sessions = [Session(*values) for values in imported['sessions']]
        if sessions:
            actual = selected_sessions(args.codex_home, [root for root, _ in roots], [s.id for s in sessions])
            if set(sessions) != set(actual):
                gm.fail('文件已导入，但实际会话元数据已变化；请运行 ssh-repair 重新预检。')
        finish(args, identity, roots, sessions)


def repair(args):
    identity = target_context(args)
    directories = args.directory
    if not directories:
        directory = gm.input_path('Linux 目标项目实际绝对路径：')
        if directory is None:
            gm.fail('未指定目标项目目录。')
        directories = [directory]
    roots = [(root, root.name) for root in resolve_roots(directories, args.codex_home)]
    sessions = selected_sessions(args.codex_home, [root for root, _ in roots], args.thread or [])
    plan = session_plan(roots, sessions)
    gm.gui_repair_plan(args, {**plan, 'target': identity, 'register_projects': args.register_projects})
    for session in sessions:
        print(f'  {session.id}  {session.cwd}')
    print_roots(roots)
    print(INDEX_WARNING)
    check_processes(stop=not args.dry_run)
    if args.dry_run:
        print('SSH 修复预检通过。请核对目标目录和会话 UUID，再执行修复。')
        return
    gm.confirm('确认修复上面列出的会话索引'
               + (' 并注册远端项目' if args.register_projects else '')
               + '？', args.yes)
    with lock_home(args.codex_home):
        actual = selected_sessions(args.codex_home, [root for root, _ in roots], args.thread or [])
        if session_plan(roots, actual) != plan:
            gm.fail('预检后项目目录或会话日志发生变化，请重新预检。')
        finish(args, identity, roots, actual)


def parse_uuid(value):
    if not cli.valid_id(value):
        from argparse import ArgumentTypeError
        raise ArgumentTypeError('会话 ID 必须为 UUID。')
    return value


def add_ssh_commands(sub):
    diagnostic = sub.add_parser('ssh-diagnose', help='在 Linux SSH 目标只读核对身份和 Codex 进程')
    diagnostic.add_argument('--directory', action='append', type=Path, help='核对项目实际绝对目录，可重复')
    diagnostic.set_defaults(func=diagnose)
    importer = sub.add_parser('ssh-import', help='在 Linux SSH 目标导入迁移包并验证会话索引')
    importer.add_argument('bundle', nargs='?', type=Path)
    importer.add_argument('--destination', type=Path)
    importer.add_argument('--root', action='append', help='root-001=实际远端绝对目录，可重复')
    importer.add_argument('--no-prompt', action='store_true')
    importer.add_argument('--files-only', action='store_true')
    importer.set_defaults(func=import_ssh)
    recovery = sub.add_parser('ssh-repair', help='验证和修复已恢复项目的远端会话索引')
    recovery.add_argument('--directory', action='append', type=Path, help='实际远端项目根目录，可重复')
    recovery.add_argument('--thread', action='append', type=parse_uuid, help='只处理指定会话 UUID，可重复')
    recovery.set_defaults(func=repair)
    for command in (importer, recovery):
        command.add_argument('--dry-run', action='store_true', help='预检，不启动 app-server')
        command.add_argument('--yes', action='store_true', help='明确确认启动 app-server 并更新目标索引')
        command.add_argument('--register-projects', action='store_true', help='通过支持项目协议的远端 app-server 注册项目并关联会话')
