"""Preflight and orchestrate a one-project desktop-to-SSH migration."""
from argparse import Namespace
from contextlib import closing, contextmanager
from copy import copy
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import sqlite3
import sys
import tempfile
import zipfile

import gpt_migrate as gm
import ssh_desktop
from ssh_receipt import posix_absolute, receipt_payload, strict_json, thread_id, write_metadata


RUN_FORMAT = 'gpt-migration-ssh-run/v1'
RUN_DIRECTORY = 'ssh-migration-runs'
RECORD_NAME = 'run.json'
BUNDLE_NAME = 'source.zip'
DISCOVERED_PREFIX = 'remote-ssh-discovered:'
SESSION_STATES = ('ready', 'partial', 'missing', 'internal')


def discover_targets(home, ssh_config=None):
    """Read literal OpenSSH aliases and desktop registrations without executing SSH."""
    from transport53 import valid_host_alias

    config = ssh_config if ssh_config is not None else Path.home() / '.ssh' / 'config'
    aliases = set()
    if config.is_file():
        for line in config.read_text(encoding='utf-8-sig', errors='replace').splitlines():
            match = re.match(r'^\s*Host(?:\s*=\s*|\s+)(.*)$', line, re.IGNORECASE)
            if not match:
                continue
            try:
                names = shlex.split(match[1], comments=True, posix=True)
            except ValueError:
                continue
            aliases.update(name for name in names if valid_host_alias(name))

    registrations = []
    if (home / gm.GLOBAL).is_file():
        with closing(ssh_desktop.database(home)) as connection:
            ssh_desktop.renderer_schema(connection)
            row = connection.execute(
                'SELECT value FROM settings WHERE scope COLLATE BINARY=? AND key COLLATE BINARY=?',
                ('global', ssh_desktop.PROJECTS),
            ).fetchone()
        saved = strict_json(row['value']) if row else []
        if not isinstance(saved, list):
            gm.fail('本机桌面保存的 SSH 项目列表格式不兼容。')
        for project in ssh_desktop.projects({ssh_desktop.PROJECTS: saved}).values():
            host_id = project['hostId']
            alias = host_id.removeprefix(DISCOVERED_PREFIX)
            if alias == host_id or not valid_host_alias(alias):
                continue
            aliases.add(alias)
            registrations.append({'alias': alias, 'host_id': host_id,
                                  'remote_root': project['remotePath'], 'project_id': project['id']})
    return {'hosts': sorted(aliases), 'projects': sorted(
        registrations, key=lambda project: (project['alias'], project['remote_root']))}


def interactive(args):
    return not hasattr(args, 'gui_result') and (getattr(args, 'interactive', False) or sys.stdin.isatty())


def select_source(args):
    if args.bundle is not None or args.project is not None:
        return
    if not interactive(args):
        gm.fail('请使用 --bundle 选择旧迁移 ZIP，或使用 --project 选择一个本机桌面项目。')
    source = input('选择源：Enter 从本机桌面项目，输入 zip 使用旧迁移 ZIP，输入 retry 续跑：').strip()
    if source == 'retry':
        args.resume = gm.input_path('工具生成的 run.json 路径：')
        if args.resume is None:
            gm.fail('未选择恢复记录。')
        return
    if source == 'zip':
        args.bundle = gm.input_path('旧迁移 ZIP 路径：')
        if args.bundle is None:
            gm.fail('未选择 ZIP。')
        return
    if source:
        gm.fail('无法识别所选迁移源。')
    listing = Namespace(codex_home=args.codex_home, gui_result={})
    gm.scan(listing)
    projects = listing.gui_result['projects']
    selected = gm.choose(projects, [input('选择一个本机项目编号、唯一名称或 ID：').strip()])
    if len(selected) != 1:
        gm.fail('一次只能迁移一个项目。')
    args.project = selected[0]['id']


def source_package(args, work):
    """Stage a local snapshot so the files presented at confirmation are immutable."""
    from history53 import load_bundle
    from remote53 import package_digest, source_metadata

    package = work / BUNDLE_NAME
    if args.bundle is not None:
        original = args.bundle.expanduser().absolute()
        if gm.is_link_or_reparse(original) or not original.is_file():
            gm.fail('请指定普通 ZIP 文件。')
        before = gm.file_stamp(original)
        shutil.copyfile(original, package)
        if gm.file_stamp(original) != before:
            gm.fail('源 ZIP 在读取期间发生变化，请重新预检。')
        origin = {'kind': 'bundle', 'path': str(original)}
    else:
        gm.export_bundle(Namespace(codex_home=args.codex_home, project=[args.project],
                                  output=package, yes=True, include_config=False, gui_result={},
                                  ssh_staging=True))
        origin = {'kind': 'desktop', 'project_id': args.project}
    if remove_review_configuration(package):
        origin['configuration_excluded'] = True
    from image_flow54 import stage_images
    try:
        image_note = stage_images(package, args.codex_home if args.bundle is None else None)
    except (gm.MigrationError, ValueError) as exc:
        image_note = '未能完成图片预检。' + str(exc)[:180]
    if image_note:
        origin['image_note'] = image_note
    with zipfile.ZipFile(package) as archive:
        project = load_bundle(archive)
        origin['titles'] = {session.source_id: session.title for session in project.sessions}
        origin['history_notes'] = {
            session.source_id: '可使用桌面分页历史'
            for session in project.sessions
            if not session.rollout_available and session.history_source == 'projection'
        }
        package_hash = gm.file_digest(package) if args.bundle is not None else None
        source = source_metadata(project, zip_sha256=package_hash, package_digest=package_digest(archive))
    return package, origin, source


def remove_review_configuration(package):
    """Strip the legacy review-only files from the private working copy."""
    sanitized = package.with_name('sanitized.zip')
    with zipfile.ZipFile(package) as original:
        gm.validate_zip(original, windows_target=False)
        retained = [info for info in original.infolist()
                    if PurePosixPath(info.filename).parts[0].casefold() != 'review-only']
        if len(retained) == len(original.infolist()):
            return False
        with zipfile.ZipFile(sanitized, 'x') as output:
            for info in retained:
                with original.open(info) as source, output.open(copy(info), 'w', force_zip64=(
                        info.file_size >= zipfile.ZIP64_LIMIT)) as target:
                    shutil.copyfileobj(source, target)
    sanitized.replace(package)
    return True


def select_target(args, source, choices=None):
    from transport53 import valid_host_alias

    if choices is None:
        choices = discover_targets(args.codex_home)
    alias = args.ssh_host
    root = args.remote_root
    projects = choices['projects']
    if alias is not None:
        projects = [entry for entry in projects if entry['alias'] == alias]
    if root is not None:
        projects = [entry for entry in projects if entry['remote_root'] == root]
        if len(projects) == 1:
            return projects[0]
    else:
        root_name = gm.source_path(source['source_root'], source['source_platform']).name
        matched = [entry for entry in projects if PurePosixPath(entry['remote_root']).name == root_name]
        if not matched:
            matched = [entry for entry in projects
                       if PurePosixPath(entry['remote_root']).name == source['project_name']]
        if len(matched) == 1:
            return matched[0]
        if projects and interactive(args):
            for number, entry in enumerate(projects, 1):
                print(f'  {number}. {entry["alias"]}  {entry["remote_root"]}')
            selected = input('选择已登记 SSH 项目编号，或按 Enter 指定新目录：').strip()
            if selected:
                if not selected.isascii() or not selected.isdecimal() or not 1 <= int(selected) <= len(projects):
                    gm.fail('无效的 SSH 项目编号。')
                return projects[int(selected) - 1]
        if len(matched) > 1:
            gm.fail('发现多个同名的桌面 SSH 项目。请指定实际的主机别名和项目绝对路径。')
    if alias is None:
        available_aliases = {entry['alias'] for entry in projects} or set(choices['hosts'])
        if len(available_aliases) == 1:
            alias = next(iter(available_aliases))
        elif interactive(args):
            if available_aliases:
                print('SSH 主机  ' + ', '.join(sorted(available_aliases)))
            alias = input('SSH Host 别名：').strip()
        if not valid_host_alias(alias):
            gm.fail('无法唯一确定 SSH 主机。请明确选择 --ssh-host。')
    matches = [entry for entry in projects if entry['alias'] == alias and entry['remote_root'] == root]
    if matches:
        return matches[0]
    return {'alias': alias, 'host_id': DISCOVERED_PREFIX + alias, 'remote_root': root, 'project_id': None}


def early_target_alias(choices, root):
    projects = choices['projects']
    if root is not None:
        projects = [project for project in projects if project['remote_root'] == root]
    aliases = {project['alias'] for project in projects} or set(choices['hosts'])
    return next(iter(aliases)) if len(aliases) == 1 else None


def connection_test(args, alias):
    from transport53 import TransportError, check_connection, valid_host_alias

    if not valid_host_alias(alias):
        gm.fail('SSH 主机必须是普通 OpenSSH Host 别名。')
    print(f'正在测试 SSH 连接  {alias}', flush=True)
    try:
        connection = check_connection(alias)
    except TransportError as exc:
        publish(args, 'ssh_connection_error', {'ssh_host': alias, 'message': str(exc)})
        gm.fail(str(exc))
    print(f'SSH 连接通过  {alias} → {connection["hostname"]}', flush=True)
    print(f'SSH 客户端  {connection["client"]}  {connection["version"]}', flush=True)
    print(f'远端 Python  {connection["python"]}', flush=True)
    return connection


def ssh_test(args):
    connection = connection_test(args, args.ssh_host)
    publish(args, 'ssh_connection', {'ssh_host': args.ssh_host, **connection})


def check_target_hostname(connection, hostname):
    if connection['hostname'] != hostname:
        gm.fail(f'SSH 连接测试主机 {connection["hostname"]} 与迁移目标主机 {hostname or "（未知）"} 不一致。'
                '请核对 SSH 别名和服务器后重新预检。')


def session_counts(source):
    counts = {status: 0 for status in SESSION_STATES}
    for session in source['sessions']:
        counts[session['status']] += 1
    return {'source': len(source['sessions']) - counts['internal'], **counts, 'verified': 0, 'bound': 0}


def request_remote(target, source, approved_plan=None):
    request = {'host_id': target['host_id'], 'source': source, 'dry_run': approved_plan is None}
    if target['remote_root'] is not None:
        request['directory'] = target['remote_root']
    if approved_plan is not None:
        request['approved_plan'] = approved_plan
    return request


def desktop_plan(args, target, source, remote, previous=None, *, recheck=False):
    import desktop53

    source_ids = [session['source_thread_id'] for session in source['sessions']
                  if session['status'] in ('ready', 'partial')]
    planned_target_ids = sorted(copy['id'] for copy in remote['copies'].values())
    new_id = previous['desktop_project_id'] if previous and previous.get('register_project') else None
    try:
        current = desktop53.preflight(
            args.codex_home, host_id=target['host_id'], remote_path=remote['root'], source_ids=source_ids,
            planned_target_ids=planned_target_ids, label=source['project_name'],
            allow_register=target['project_id'] is None, new_id=new_id)
        if recheck and current != previous:
            gm.fail('本机桌面登记自预检后已变化。')
    except (gm.MigrationError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        message = (f'本机桌面归属预检未通过，本次未上传 ZIP。原因：{exc}\n'
                   '请使用原 SSH 别名核对桌面登记的目标项目路径，完全退出本机 ChatGPT/Codex 后重新预检。')
        publish(args, 'ssh_desktop_preflight_error', {'message': message})
        raise gm.MigrationError(message) from exc
    return current


def probe(args, origin, source, target, connection):
    import desktop53
    from transport53 import call

    counts = session_counts(source)
    if not counts['ready'] + counts['partial']:
        gm.fail('源项目没有可恢复的普通会话；请选择包含会话历史的迁移包。')
    gm.local_process_check(strict=True)
    response = call(target['alias'], request_remote(target, source))
    remote = response.get('plan')
    if (not isinstance(remote, dict) or remote.get('host_id') != target['host_id']
            or remote.get('source') != source or not isinstance(remote.get('target'), dict)
            or not posix_absolute(remote.get('root'))
            or target['remote_root'] is not None and remote['root'] != target['remote_root']):
        gm.fail('SSH 工作端返回了不匹配的预检计划。')
    check_target_hostname(connection, remote['target'].get('hostname'))
    actual_root = remote['root']
    copies = remote.get('copies')
    expected_ids = {session['source_thread_id'] for session in source['sessions']
                    if session['status'] in ('ready', 'partial')}
    if (not isinstance(copies, dict) or set(copies) != expected_ids or any(
            not isinstance(copy, dict) or set(copy) != {'id', 'cwd'} or not thread_id(copy['id'])
            or not posix_absolute(copy['cwd'])
            or not PurePosixPath(copy['cwd']).is_relative_to(PurePosixPath(actual_root))
            for copy in copies.values())):
        gm.fail('SSH 工作端返回的复制 UUID 或预定工作目录不匹配。')
    ids = {copy['id'] for copy in copies.values()}
    if len(ids) != len(copies) or any(session['source_thread_id'] in ids for session in source['sessions']):
        gm.fail('SSH 工作端返回了重复的会话复制 UUID。')
    previous = getattr(args, 'gui_ssh_migrate_plan', None) or {}
    try:
        desktop = desktop_plan(args, target, source, remote, previous.get('desktop'))
    except gm.MigrationError:
        print_source_sessions(source, counts, origin.get('titles', {}), origin.get('history_notes', {}))
        raise
    warnings = ['预检只发送项目和会话元数据。确认后上传项目文件、会话记录和包含的图片。',
                '迁移不导出应用的登录凭据和全局配置。项目文件与会话可能含私密信息。']
    if origin.get('image_note'):
        warnings.append(origin['image_note'])
    if origin.get('configuration_excluded'):
        warnings.append('已从临时传输包剥离旧 ZIP 的仅供审核配置，原 ZIP 保留。')
    if counts['partial'] or counts['missing']:
        warnings.append('源记录中的缺项会在结果中逐条列出。')
    if desktop.get('assignment_evidence') == 'known-registered-schema':
        warnings.append('本机将按已登记项目的已知索引格式关联已核验的会话。关联可单独撤销。')
    if desktop.get('assignment_warning'):
        warnings.append(desktop['assignment_warning'])
    if desktop.get('register_project'):
        warnings.append('本机将登记此 SSH 路径，再关联已核验的会话。')
    processes = response.get('processes') or []
    if not isinstance(processes, list) or any(not isinstance(proc, dict) for proc in processes):
        gm.fail('SSH 工作端的进程诊断格式不匹配。')
    blockers = [f'PID {proc.get("pid", "?")}  {proc.get("type", "Codex")}' for proc in processes]
    if blockers:
        warnings.append('远端检测到活动 Codex 进程。请断开其他 Codex 客户端并退出远端 CLI，再开始迁移。')
        warnings.extend(blockers)
    return {'source': source, 'origin': origin, 'ssh_host': target['alias'],
            'source_titles': origin.get('titles', {}), 'host_id': target['host_id'], 'remote_root': actual_root,
            'remote': remote, 'desktop': desktop, 'counts': counts, 'warnings': warnings, 'blockers': blockers,
            'backup': str(args.codex_home / RUN_DIRECTORY),
            'desktop_backup': str(args.codex_home / desktop53.BACKUPS)}


def print_source_sessions(source, counts, titles, history_notes):
    print(f'普通会话 {counts["source"]} 条，完整 {counts["ready"]} 条，部分 {counts["partial"]} 条，缺失 {counts["missing"]} 条。')
    labels = {'ready': '可恢复', 'partial': '部分可恢复', 'missing': '缺失'}
    for session in source['sessions']:
        if session['status'] == 'internal':
            continue
        source_id = session['source_thread_id']
        title = titles.get(source_id) or source_id
        reasons = '，'.join(filter(None, (*session['reasons'], history_notes.get(source_id))))
        print(f'  {title}  {source_id}  {labels[session["status"]]}  {reasons}'.rstrip())


def print_plan(plan):
    source = plan['source']
    print(f'预检  {source["project_name"]}  →  {plan["ssh_host"]}  {plan["remote_root"]}')
    print(f'源目录  {source["source_root"]}')
    target = plan['remote']['target']
    print(f'远端  {target.get("hostname", "")}  {target.get("codex_home", "")}')
    print('远端项目目录已存在，将保留其中已有的文件。' if plan['remote'].get('root_exists')
          else '执行时将创建预检所示的远端项目目录。')
    print_source_sessions(source, plan['counts'], plan['source_titles'], plan['origin'].get('history_notes', {}))
    for warning in plan['warnings']:
        print(warning)
    print(f'恢复记录目录  {plan["backup"]}')
    print(f'本机归属备份目录  {plan["desktop_backup"]}')


def write_record(path, record, *, replace=False):
    write_metadata(path, record, replace=replace)


def create_run(home, package, origin, source, target, plan):
    root = home / RUN_DIRECTORY
    gm.check_data_path(home, root)
    root.mkdir(mode=0o700, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix=gm.stamp() + '-', dir=root))
    record_path = run / RECORD_NAME
    staged_bundle = run / BUNDLE_NAME
    try:
        fd = os.open(staged_bundle, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as out, package.open('rb') as stream:
            shutil.copyfileobj(stream, out)
            out.flush()
            os.fsync(out.fileno())
        record = {'format': RUN_FORMAT, 'source': source, 'origin': origin, 'target': target,
                  'zip_sha256': gm.file_digest(staged_bundle), 'plan': plan, 'status': 'pending'}
        write_record(record_path, record)
    except BaseException:
        shutil.rmtree(run)
        raise
    return record_path, record


def read_run(home, requested_path):
    path = requested_path.expanduser().absolute()
    if path.name != RECORD_NAME or path.parent.parent != home / RUN_DIRECTORY:
        gm.fail(f'请选择 {home / RUN_DIRECTORY} 内的 {RECORD_NAME}。')
    gm.check_data_path(home, path)
    if not path.is_file() or path.stat().st_nlink != 1:
        gm.fail('找不到普通迁移恢复记录。')
    limit = 32 * 1024 * 1024
    if path.stat().st_size > limit:
        gm.fail('迁移恢复记录过大。')
    with path.open('rb') as stream:
        record = strict_json(stream.read(limit + 1))
    if not isinstance(record, dict) or record.get('format') != RUN_FORMAT:
        gm.fail('迁移恢复记录格式不兼容。')
    if record.get('status') == 'complete':
        return path, record, None
    package = path.parent / BUNDLE_NAME
    gm.check_data_path(home, package)
    if not package.is_file() or package.stat().st_nlink != 1 or gm.file_digest(package) != record['zip_sha256']:
        gm.fail('恢复用的源 ZIP 缺失或已变化。')
    return path, record, package


@contextmanager
def lock_run(home, record_path):
    lock = record_path.parent / 'run.lock'
    gm.check_data_path(home, lock)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise gm.MigrationError('相同迁移记录正在执行，请等待另一个进程完成。') from exc
    try:
        yield
    finally:
        os.close(fd)


def publish(args, key, value):
    if hasattr(args, 'gui_result'):
        args.gui_result[key] = value


def result_report(record_path, plan, remote=None, desktop=None, *, error=None):
    counts = dict(plan['counts'])
    remote = remote or {}
    desktop = desktop or {}
    bound_ids = set(desktop.get('target_thread_ids', []))
    results = {session['source_thread_id']: session for session in remote.get('sessions', [])}
    counts['verified'] = sum(session.get('status') == 'verified' for session in results.values())
    counts['bound'] = len(bound_ids)
    counts['ready'] = 0
    missing = []
    for info in plan['source']['sessions']:
        source_id = info['source_thread_id']
        if info['status'] == 'internal':
            continue
        actual = results.get(source_id, {})
        status = actual.get('status')
        reason = actual.get('reason') or '；'.join(info.get('reasons', []))
        if status == 'verified':
            if actual.get('target_thread_id') not in bound_ids:
                status = 'desktop-unbound'
                reason = '；'.join(filter(None, (error or '尚未完成本机关联。', reason)))
            else:
                status = 'partial' if actual.get('cwd_fallback') else info['status']
                if status == 'ready':
                    counts['ready'] += 1
                    continue
        elif status is None:
            status = 'unverified' if info['status'] == 'ready' else info['status']
        missing.append({'source_thread_id': source_id, 'target_thread_id': actual.get('target_thread_id'),
                        'title': plan['source_titles'].get(source_id), 'status': status,
                        'reason': reason or error or '尚未完成验证或桌面关联。'})
    counts['partial'] = sum(item['status'] == 'partial' for item in missing)
    counts['missing'] = len(missing) - counts['partial']
    files = remote.get('files') or {}
    images = remote.get('images') or {}
    status = ('failed' if error or not counts['verified'] else
              'partial' if missing or images.get('missing') or files.get('failed') or files.get('preserved') or remote.get('errors')
              else 'complete')
    summary = f'{counts["source"]} 条普通会话，远端验证 {counts["verified"]} 条，桌面关联 {counts["bound"]} 条。'
    warnings = list(plan['warnings']) + list(remote.get('errors', []))
    warnings.extend(f'{source_id}  {actual["reason"]}' for source_id, actual in results.items()
                    if actual.get('source_status') == 'ready' and actual.get('status') == 'verified'
                    and actual.get('reason') and not actual.get('cwd_fallback'))
    if images:
        warnings.append(f"远端已保存 {images['count']} 张图片，未匹配 {images['missing']} 处。"
                        + ('图片目录页  ' + images['index'] if images['index'] else '')
                        + ('  可用「修复已迁移的图片」补充原图。' if images['missing'] else ''))
    if error:
        warnings.append(error)
    return {'status': status, 'run_path': str(record_path), 'summary': summary, 'missing': missing,
            'warnings': warnings, 'counts': counts, 'remote_root': plan['remote_root'],
            'files': files, 'undo_record': desktop.get('undo_record')}


def bind_remote_results(home, plan, remote):
    import desktop53

    verified = [session['source_thread_id'] for session in remote['sessions'] if session['status'] == 'verified']
    if not verified:
        return None
    receipts = remote['receipts']
    options = {'preflight_plan': plan['desktop'], 'verified_source_ids': sorted(verified),
               'linux_project_id': remote.get('project_id')}
    binding = desktop53.preview_bind(home, receipts, **options)
    result = desktop53.bind(home, receipts, binding_plan=binding, **options)
    if set(result.get('target_thread_ids', [])) != {receipt['target_thread_id'] for receipt in receipts}:
        gm.fail('本机绑定读回结果与远端回执不一致。')
    return result


def checked_result(response, plan):
    if response.get('plan') != plan['remote']:
        gm.fail('SSH 工作端返回的目标计划与已确认计划不符。')
    sessions = response.get('sessions')
    receipts = response.get('receipts')
    files = response.get('files')
    errors = response.get('errors')
    if (not isinstance(sessions, list) or not isinstance(receipts, list) or not isinstance(files, dict)
            or not isinstance(files.get('issues', []), list)
            or any(not isinstance(issue, dict) for issue in files.get('issues', []))
            or not isinstance(errors, list) or any(not isinstance(error, str) for error in errors)):
        gm.fail('SSH 工作端返回了无效的迁移结果。')
    expected = {session['source_thread_id']: session for session in plan['source']['sessions']}
    copies = plan['remote']['copies']
    verified = {}
    for session in sessions:
        if not isinstance(session, dict) or not isinstance(session.get('source_thread_id'), str):
            gm.fail('SSH 工作端返回了无效的会话结果。')
        tid = session['source_thread_id']
        source = expected.pop(tid, None)
        if (source is None or session.get('source_status') != source['status']
                or not isinstance(session.get('reason'), str)
                or session.get('status') not in ('verified', 'failed', 'missing', 'internal')):
            gm.fail('SSH 工作端的会话结果与预检 UUID 或状态不符。')
        if session['status'] == 'verified':
            copy = copies.get(tid)
            if (copy is None or session.get('target_thread_id') != copy['id']
                    or session.get('cwd') not in (copy['cwd'], plan['remote_root'])):
                gm.fail('SSH 工作端提供的会话复制 UUID 或工作目录与预检不符。')
            verified[tid] = (session, source)
    if expected:
        gm.fail('SSH 工作端的结果缺少预检会话的状态。')
    for value in receipts:
        receipt = receipt_payload(value)
        entry = verified.pop(receipt['source_thread_id'], None)
        if entry is None:
            gm.fail('SSH 工作端提供了重复或未经验证的会话回执。')
        session, source = entry
        if (receipt['mode'] != 'copy' or receipt['target_thread_id'] != session['target_thread_id']
                or receipt['cwd'] != session['cwd'] or receipt['host_id'] != plan['host_id']
                or receipt['remote_path'] != plan['remote_root']
                or receipt['visible_messages'] != source['signature'][0]
                or receipt['linux_project_id'] != response.get('project_id')):
            gm.fail('SSH 会话回执的项目、UUID、工作目录或消息数量与预检不符。')
    if verified:
        gm.fail('SSH 工作端缺少已验证会话的回执。')
    return response


def apply(args, record_path, record, package, plan):
    from transport53 import TransportError, call

    remote = None
    desktop = None
    error = None
    try:
        target = record['target']
        source = record['source']
        desktop_plan(args, target, source, plan['remote'], plan['desktop'], recheck=True)
        response = call(target['alias'], request_remote(target, source, plan['remote']), package)
        remote = checked_result(response, plan)
        record['remote_result'] = remote
        write_record(record_path, record, replace=True)
        desktop = bind_remote_results(args.codex_home, plan, remote)
    except (gm.MigrationError, TransportError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        error = str(exc)
    report = result_report(record_path, plan, remote, desktop, error=error)
    previous = record.get('result', {})
    undo_records = list(previous.get('undo_records') or [])
    latest_undo = report['undo_record'] or previous.get('undo_record')
    if latest_undo and latest_undo not in undo_records:
        undo_records.append(latest_undo)
    report['undo_record'] = latest_undo
    report['undo_records'] = undo_records
    record['status'] = report['status']
    record['result'] = report
    write_record(record_path, record, replace=True)
    if report['status'] == 'complete':
        package.unlink(missing_ok=True)
    publish(args, 'ssh_migrate_result', report)
    print(report['summary'])
    if remote and remote.get('images'):
        for notice in report['warnings']:
            if notice.startswith('远端已保存'):
                print(notice)
    for session in report['missing']:
        print(f'  {session["source_thread_id"]}  {session["status"]}  {session["reason"]}')
    if report['files']:
        files = report['files']
        print(f'项目文件  新增 {files.get("added", 0)}，相同 {files.get("unchanged", 0)}，'
              f'保留远端版本 {files.get("preserved", 0)}，失败 {files.get("failed", 0)}。')
        for issue in files.get('issues', []):
            print(f'  {issue.get("path", "")}  {issue.get("reason", "")}')
    for undo_record in undo_records:
        print(f'本机归属撤销记录  {undo_record}')
    print(f'操作记录  {record_path}')
    if report['status'] == 'failed':
        gm.fail(error or '没有会话完成远端验证。请查看恢复记录。')


def confirm_plan(args, plan):
    if plan['blockers']:
        gm.fail('远端仍有活动 Codex 进程。请断开其他客户端并退出远端 CLI，然后重新预检。')
    previous = getattr(args, 'gui_ssh_migrate_plan', None)
    if previous is not None and previous != plan:
        gm.fail('源文件、会话、主机或目标状态已变化，请重新预检。')
    if hasattr(args, 'gui_result') and previous is None:
        gm.fail('请先完成预检，再确认执行。')
    gm.confirm('请核对 SSH 主机、目标目录与传输内容，完全退出本机桌面应用和其他远端 Codex 客户端。继续？', args.yes)


def migrate(args):
    from transport53 import TransportError

    try:
        if args.resume is None:
            select_source(args)
        if args.resume is not None:
            if any(value is not None for value in (args.project, args.bundle, args.ssh_host, args.remote_root)):
                gm.fail('--resume 使用原迁移的源和 SSH 目标，请单独使用。')
            record_path, record, package = read_run(args.codex_home, args.resume)
            if package is None:
                publish(args, 'ssh_migrate_result', record['result'])
                print(record['result']['summary'])
                print(f'操作记录  {record_path}')
                return
            target = record['target']
            connection = connection_test(args, target['alias'])
            check_target_hostname(connection, record['plan']['remote']['target'].get('hostname'))
            plan = probe(args, record['origin'], record['source'], target, connection)
            if plan['remote']['target'] != record['plan']['remote']['target']:
                gm.fail('SSH 服务器或 Codex 数据目录已变化，无法续跑原迁移。')
            publish(args, 'ssh_migrate_plan', plan)
            print_plan(plan)
            if not args.dry_run:
                confirm_plan(args, plan)
                with lock_run(args.codex_home, record_path):
                    _, current, current_package = read_run(args.codex_home, record_path)
                    if current != record or current_package != package:
                        gm.fail('其他进程已更新恢复进度，请重新预检。')
                    record['plan'] = plan
                    apply(args, record_path, record, package, plan)
            return
        if args.remote_root is not None and not posix_absolute(args.remote_root):
            gm.fail('SSH 目标目录必须是规范的 Linux 绝对路径。')
        choices = None
        alias = args.ssh_host
        if alias is None:
            choices = discover_targets(args.codex_home)
            alias = early_target_alias(choices, args.remote_root)
        connection = connection_test(args, alias) if alias is not None else None
        previous = getattr(args, 'gui_ssh_migrate_plan', None)
        if previous is not None and connection is not None:
            if previous.get('ssh_host') != alias:
                gm.fail('SSH 主机别名已变化，请重新预检。')
            check_target_hostname(connection, previous['remote']['target'].get('hostname'))
        with tempfile.TemporaryDirectory(prefix='gpt-ssh-source-') as temporary:
            package, origin, source = source_package(args, Path(temporary))
            target = select_target(args, source, choices)
            if connection is None:
                connection = connection_test(args, target['alias'])
            elif target['alias'] != alias:
                gm.fail('SSH 目标主机别名与连接测试不一致，请明确选择 --ssh-host。')
            plan = probe(args, origin, source, target, connection)
            publish(args, 'ssh_migrate_plan', plan)
            print_plan(plan)
            if args.dry_run:
                return
            confirm_plan(args, plan)
            target = dict(target, remote_root=plan['remote_root'])
            record_path, record = create_run(args.codex_home, package, origin, source, target, plan)
            print(f'正在迁移，恢复记录  {record_path}', flush=True)
            with lock_run(args.codex_home, record_path):
                apply(args, record_path, record, record_path.parent / BUNDLE_NAME, plan)
    except TransportError as exc:
        gm.fail(str(exc))


def add_commands(subparsers):
    test = subparsers.add_parser('ssh-test', help='测试 SSH 连接、远端 Python 与标准输入')
    test.add_argument('--ssh-host', required=True, help='OpenSSH Host 别名')
    test.set_defaults(func=ssh_test)
    command = subparsers.add_parser('ssh-migrate', help='将一个本机桌面项目或旧 ZIP 一次迁移到 SSH 桌面项目')
    source = command.add_mutually_exclusive_group()
    source.add_argument('--bundle', type=Path, help='使用已有迁移 ZIP')
    source.add_argument('--project', help='从本机桌面自动临时导出的项目 ID')
    source.add_argument('--resume', type=Path, help='续跑工具生成的 run.json')
    command.add_argument('--ssh-host', help='OpenSSH Host 别名')
    command.add_argument('--remote-root', help='Linux 目标项目绝对路径')
    command.add_argument('--dry-run', action='store_true', help='只预检，不将 ZIP 发送到 SSH 主机')
    command.add_argument('--yes', action='store_true', help='预检通过后执行迁移')
    command.set_defaults(func=migrate)
