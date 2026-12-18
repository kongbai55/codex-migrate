"""Associate a verified Linux SSH thread with an already registered desktop project."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time

import cli_migration as cli
import gpt_migrate as gm
from ssh_receipt import (
    clean_string, encode, metadata_path, posix_absolute, read_metadata, receipt_payload,
    remote_host, strict_json, thread_id, write_metadata,
)


ASSIGNMENTS = 'thread-project-assignments'
MEMBERSHIP = 'thread-project-membership-host-ids'
PROJECTS = 'remote-projects'
PROJECTLESS = 'projectless-thread-ids'
LEGACY = 'app-server-project-id-by-legacy-project-id-by-host'
RECORD_FORMAT = 'gpt-migration-ssh-desktop-undo/v1'
KEYS = (ASSIGNMENTS, MEMBERSHIP, PROJECTS, PROJECTLESS, LEGACY)


def database(home, *, write=False):
    db = home / gm.GLOBAL
    gm.check_data_path(home, db)
    if not db.is_file() or db.stat().st_nlink != 1:
        gm.fail(f'找不到单链接的桌面状态数据库：{db}。请核对本机应用数据目录。')
    mode = 'rw' if write else 'ro'
    connection = sqlite3.connect(db.as_uri() + '?mode=' + mode, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


def db_identity(home):
    info = (home / gm.GLOBAL).stat()
    return [info.st_dev, info.st_ino]


def renderer_schema(connection):
    gm.verify_renderer_schema(connection, None)
    columns = {row['name']: row for row in connection.execute('PRAGMA table_xinfo(settings)')}
    if any(columns[name]['type'].upper() != 'TEXT' or columns[name]['hidden']
           for name in ('scope', 'key', 'value')):
        gm.fail('桌面 settings 的 scope、key 或 value 列类型不兼容。')
    if connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='settings' COLLATE NOCASE"
    ).fetchone() is not None:
        gm.fail('桌面 settings 存在写入触发器，无法限定修改范围。')


def renderer(connection):
    renderer_schema(connection)
    return _renderer_settings(connection)


def _renderer_settings(connection):
    rows = connection.execute(
        'SELECT key,value FROM settings WHERE scope COLLATE BINARY = ? AND key COLLATE BINARY IN (?,?,?,?,?)',
        ('global', *KEYS),
    )
    raw = {row['key']: row['value'] for row in rows}
    if not {ASSIGNMENTS, MEMBERSHIP, PROJECTS} <= raw.keys() or any(not isinstance(value, str) for value in raw.values()):
        gm.fail('侧边栏远程项目或归属尚未初始化。请在本机桌面登记该 SSH 目录并建立一个短测试会话。')
    settings = {key: strict_json(raw[key]) for key in raw}
    defaults = {PROJECTLESS: [], LEGACY: {}}
    for key, value in defaults.items():
        settings.setdefault(key, value)
    expected = {ASSIGNMENTS: dict, MEMBERSHIP: dict, PROJECTS: list, PROJECTLESS: list, LEGACY: dict}
    if any(type(settings[key]) is not kind for key, kind in expected.items()):
        gm.fail('侧边栏索引的数据结构不兼容。')
    return raw, settings


def projects(settings):
    index = {}
    exact_paths = set()
    for record in settings[PROJECTS]:
        if (not isinstance(record, dict) or not clean_string(record.get('id'))
                or not remote_host(record.get('hostId')) or not posix_absolute(record.get('remotePath'))):
            gm.fail('发现无法识别的已注册远程项目记录。请在本机桌面检查 SSH 项目。')
        pid = record['id']
        location = record['hostId'], record['remotePath']
        if pid in index or location in exact_paths:
            gm.fail('远程项目索引内出现重复 ID 或主机与目录组合。')
        index[pid] = record
        exact_paths.add(location)
    return index


def assignment_for(settings, index, project, excluded):
    from desktop53 import assignment_samples

    counts = assignment_samples(settings, index, project, source_ids=excluded, require_project_uuid=False)
    if not (counts['target_samples'] or counts['peer_samples']):
        gm.fail('缺少该 SSH 主机上一致的远程会话归属样本。请在目标项目新建一个普通测试会话，完全退出桌面后再预检。')
    return {'projectKind': 'remote', 'projectId': project['id']}, project['hostId']


def check_legacy_mapping(settings, receipt, desktop_id):
    legacy = settings[LEGACY]
    linux_id = receipt['linux_project_id']
    host = receipt['host_id']
    if any(not isinstance(value, dict) for value in legacy.values()):
        gm.fail('旧版主机项目映射结构不兼容。')
    for namespace, values in legacy.items():
        if any(not clean_string(pid) for pid in values.values()):
            gm.fail('旧版主机项目映射存在未知项。')
        for legacy_id, server_id in values.items():
            if legacy_id == desktop_id and (namespace != host or server_id != linux_id):
                gm.fail('旧版主机映射与所选桌面项目或 Linux 项目 ID 冲突。')
            if namespace == host and server_id == linux_id and legacy_id != desktop_id:
                gm.fail('旧版主机映射已将该 Linux 项目指向另一桌面项目。')


def pair(settings, tid):
    for key in (ASSIGNMENTS, MEMBERSHIP):
        if any(value != tid and value.lower() == tid for value in settings[key]):
            gm.fail('侧边栏存在同一 UUID 的不同大小写形式。')
    if (tid in settings[ASSIGNMENTS]) != (tid in settings[MEMBERSHIP]):
        gm.fail('侧边栏会话的项目归属和主机对不上。')
    if tid not in settings[ASSIGNMENTS]:
        return [None, None]
    assignment = settings[ASSIGNMENTS][tid]
    host = settings[MEMBERSHIP][tid]
    if (not isinstance(assignment, dict) or set(assignment) != {'projectKind', 'projectId'}
            or not clean_string(assignment['projectKind']) or not clean_string(assignment['projectId'])
            or not clean_string(host)):
        gm.fail('侧边栏会话的现有归属形态未知。')
    return [assignment, host]


def projectless_ids(settings):
    if any(not isinstance(tid, str) for tid in settings[PROJECTLESS]):
        gm.fail('桌面 projectless-thread-ids 包含无法识别的条目。')
    return {tid.lower() for tid in settings[PROJECTLESS]}


def ensure_no_local_copy_collision(home, target):
    for path in cli.iter_rollouts(home):
        if target in {tid.lower() for tid in cli.ANY_ID.findall(path.name)}:
            gm.fail('复制 UUID 与本机已有会话日志冲突。')
    if any(isinstance(row.get('id'), str) and row['id'].lower() == target for row in cli.index_rows(home)[1]):
        gm.fail('复制 UUID 与本机已有会话索引冲突。')
    for db in home.glob('state_*.sqlite'):
        gm.check_data_path(home, db)
        for suffix in ('-wal', '-shm', '-journal'):
            gm.check_data_path(home, Path(str(db) + suffix))
        if not db.is_file() or db.stat().st_nlink != 1:
            gm.fail('本机状态库路径异常，无法排查 UUID 冲突。')
        with closing(gm.connect(db, ro=True)) as local:
            if not gm.has_table(local, 'threads'):
                continue
            if 'id' not in {row['name'] for row in local.execute('PRAGMA table_info(threads)')}:
                gm.fail('本机状态库会话结构未知，无法排查 UUID 冲突。')
            if local.execute('SELECT 1 FROM threads WHERE id = ? COLLATE NOCASE LIMIT 1', (target,)).fetchone():
                gm.fail('复制 UUID 与本机已有会话数据库记录冲突。')


def associate_plan(connection, home, receipt_path):
    receipt = receipt_payload(read_metadata(receipt_path))
    raw, settings = renderer(connection)
    index = projects(settings)
    matches = [p for p in index.values()
               if (p['hostId'], p['remotePath']) == (receipt['host_id'], receipt['remote_path'])]
    if len(matches) != 1:
        gm.fail('本机未按收据中的精确 hostId 与远端路径登记项目。请用原 SSH 别名打开该目录并添加项目。')
    project, = matches
    desktop_id = project['id']
    check_legacy_mapping(settings, receipt, desktop_id)
    source = receipt['source_thread_id']
    target = receipt['target_thread_id']
    before = pair(settings, target)
    kept_source = pair(settings, source)
    if target in projectless_ids(settings):
        gm.fail('目标 UUID 已被桌面明确放在无项目分组。请在应用中核对该会话。')
    after = list(assignment_for(settings, index, project, {source, target}))
    if receipt['mode'] == 'copy':
        ensure_no_local_copy_collision(home, target)
        if before[0] is not None and before != after:
            gm.fail('复制 UUID 已有不同的桌面归属。')
    elif before != after and (before[1] != 'local' or before[0]['projectKind'] != 'local'):
        gm.fail('转移要求该 UUID 目前明确属于本机项目。')
    return {
        **receipt, 'desktop_project_id': desktop_id,
        'label': project['label'] if clean_string(project.get('label')) else project['remotePath'],
        'database_id': db_identity(home), 'receipt': str(receipt_path), 'before': before, 'after': after,
        'kept_source': kept_source, 'observed': fingerprint(raw), 'already_applied': before == after,
    }, raw, settings


def fingerprint(raw):
    return hashlib.sha256(encode(raw).encode('ascii')).hexdigest()


def edit_pair(connection, raw, settings, tid, desired):
    for key, value in zip((ASSIGNMENTS, MEMBERSHIP), desired):
        if value is None:
            settings[key].pop(tid, None)
        else:
            settings[key][tid] = value
        encoded = json.dumps(settings[key], ensure_ascii=False, separators=(',', ':'))
        initial_changes = connection.total_changes
        response = connection.execute(
            'UPDATE settings SET value=? WHERE scope COLLATE BINARY=? AND key COLLATE BINARY=? AND value COLLATE BINARY=?',
            (encoded, 'global', key, raw[key]),
        )
        if response.rowcount != 1 or connection.total_changes != initial_changes + 1:
            gm.fail('桌面侧边栏数据自预检后变化。请重新预检。')


def backup_renderer(home, target):
    deadline = time.monotonic() + 12

    def progress(_status, _remaining, _total):
        if time.monotonic() > deadline:
            gm.fail('创建桌面 SQLite 快照超时。请退出应用并重试。')

    with closing(database(home)) as source, closing(sqlite3.connect(target)) as backup:
        source.backup(backup, pages=256, progress=progress, sleep=0.1)
        if backup.execute('PRAGMA journal_mode=DELETE').fetchone()[0].lower() != 'delete':
            gm.fail('无法创建独立的桌面 SQLite 快照。')
        gm.check_db(backup)


def create_undo_record(home, plan):
    parent = home / 'ssh-desktop-backups'
    gm.check_data_path(home, parent)
    parent.mkdir(mode=0o700, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='ssh-association-', dir=parent))
    backup = directory / gm.GLOBAL
    backup_renderer(home, backup)
    record_path = directory / 'undo.json'
    record = {key: plan[key] for key in (
        'mode', 'database_id', 'desktop_project_id', 'source_thread_id', 'target_thread_id', 'before', 'after',
    )}
    record.update(format=RECORD_FORMAT, home=str(home), backup_sha256=gm.file_digest(backup))
    write_metadata(record_path, record)
    return record_path


def check_after(connection, tid, desired, original_raw, source=None):
    raw, settings = renderer(connection)
    if (pair(settings, tid) != desired or any(raw.get(key) != original_raw.get(key) for key in (PROJECTS, PROJECTLESS, LEGACY))
            or (source is not None and pair(settings, source[0]) != source[1])):
        gm.fail('桌面读回验证发现会话或其他受保护索引已变化。请核对操作日志中的备份。')


def associate(args):
    home = args.codex_home
    path = metadata_path(args.receipt)
    gm.local_process_check(strict=True)
    with closing(database(home)) as connection:
        plan, _, _ = associate_plan(connection, home, path)
    gm.gui_repair_plan(args, plan)
    print(f'桌面 SSH 主机 {plan["host_id"]} · {plan["remote_path"]}')
    print(f'桌面项目 {plan["desktop_project_id"]} · Linux 项目 {plan["linux_project_id"]}')
    print(f'{plan["mode"]} · 源 {plan["source_thread_id"]} · 目标 {plan["target_thread_id"]}')
    if plan['already_applied']:
        print('桌面归属已经匹配。')
        return
    if args.dry_run:
        print('预检通过。')
        return
    gm.confirm('确认将该 UUID 的侧边栏归属从本机改为远端？' if plan['mode'] == 'transfer'
               else '确认登记新的远端复制 UUID？', args.yes)
    target = plan['target_thread_id']
    desired = plan['after']
    source = (plan['source_thread_id'], plan['kept_source']) if plan['mode'] == 'copy' else None
    with closing(database(home, write=True)) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        gm.local_process_check(strict=True)
        actual, raw, settings = associate_plan(connection, home, path)
        if actual != plan:
            gm.fail('桌面应用数据或收据自预检后变化，请重新预检。')
        record = create_undo_record(home, plan)
        print(f'桌面快照与回滚记录 {record}')
        edit_pair(connection, raw, settings, target, desired)
        check_after(connection, target, desired, raw, source)
    with closing(database(home)) as connection:
        check_after(connection, target, desired, raw, source)
    if hasattr(args, 'gui_result'):
        args.gui_result['ssh_desktop_record'] = str(record)
    print('桌面归属已提交并读回。请重开桌面、连接同一 SSH 主机，在目标项目打开该会话。')


def undo_plan(connection, home, path):
    gm.check_data_path(home, path)
    gm.check_data_path(home / 'ssh-desktop-backups', path)
    record = read_metadata(path)
    required = {'format', 'home', 'backup_sha256', 'mode', 'database_id', 'desktop_project_id',
                'source_thread_id', 'target_thread_id', 'before', 'after'}
    if (not isinstance(record, dict) or set(record) != required or record['format'] != RECORD_FORMAT
            or record['home'] != str(home) or record['database_id'] != db_identity(home)
            or not thread_id(record['target_thread_id']) or not thread_id(record['source_thread_id'])
            or not clean_string(record['desktop_project_id'])
            or record['mode'] not in ('copy', 'transfer')):
        gm.fail('回滚记录与当前桌面数据库不匹配。')
    backup = path.parent / gm.GLOBAL
    gm.check_data_path(home, backup)
    if not backup.is_file() or gm.file_digest(backup) != record['backup_sha256']:
        gm.fail('回滚所需的独立桌面快照缺失或内容已变化。')
    target = record['target_thread_id']
    with closing(gm.connect(backup, ro=True)) as snapshot:
        _, original = renderer(snapshot)
        before = pair(original, target)
        index = projects(original)
        project = index.get(record['desktop_project_id'])
        if project is None:
            gm.fail('备份中的远程项目与回滚记录不符。')
        after = list(assignment_for(original, index, project, {target, record['source_thread_id']}))
        if before != record['before'] or after != record['after']:
            gm.fail('回滚记录中的会话归属与备份不符。')
    raw, settings = renderer(connection)
    current = pair(settings, target)
    if current not in (before, after):
        gm.fail('目标会话归属已被更新。精准回滚已停止。')
    if current != before and before[0] is not None and target in projectless_ids(settings):
        gm.fail('目标会话已被设为无项目，无法精准恢复此前的本机项目归属。')
    return {**record, 'record': str(path), 'observed': fingerprint(raw),
            'already_undone': current == before}, raw, settings


def undo_batch(args, batch):
    home, path = args.codex_home, args.record
    plan = batch.undo(home, path, dry_run=True)
    project = plan['project']
    gm.gui_repair_plan(args, {**plan, 'record': plan['undo_record'], 'mode': 'copy',
                              'host_id': project['hostId'], 'remote_path': project['remotePath'],
                              'desktop_project_id': project['id']})
    count = len(plan['removed_targets'])
    print(f'桌面批量精准回滚 · {project["hostId"]} · {project["remotePath"]} · {count} 条会话')
    if plan['remove_project']:
        print('将移除本次新登记、目前未被引用的桌面远程项目。')
    if plan['retained_project']:
        print('保留桌面应用后来更改或引用的远程项目。')
    if plan['already_undone']:
        print('本机已无该记录可撤销的关联。')
    elif args.dry_run:
        print('批量回滚预检通过。')
    else:
        gm.confirm(f'确认撤销本次新增的 {count} 条桌面会话归属及预检列出的项目登记？', args.yes)
        batch.undo(home, path, expected_plan=plan)
        print('桌面批量精准回滚已提交并读回。')


def undo(args):
    import desktop53 as batch

    home = args.codex_home
    if args.record.expanduser().absolute().is_relative_to(home / batch.BACKUPS):
        return undo_batch(args, batch)
    path = metadata_path(args.record)
    gm.local_process_check(strict=True)
    with closing(database(home)) as connection:
        plan, _, _ = undo_plan(connection, home, path)
    gm.gui_repair_plan(args, plan)
    target = plan['target_thread_id']
    print(f'精准回滚会话 {target} · 桌面项目 {plan["desktop_project_id"]}')
    if plan['already_undone']:
        print('桌面归属已恢复到原值。')
        return
    if args.dry_run:
        print('回滚预检通过。')
        return
    gm.confirm('确认恢复该 UUID 此前的桌面归属？', args.yes)
    with closing(database(home, write=True)) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        gm.local_process_check(strict=True)
        actual, raw, settings = undo_plan(connection, home, path)
        if actual != plan:
            gm.fail('回滚记录或桌面数据自预检后变化，请重新预检。')
        edit_pair(connection, raw, settings, target, plan['before'])
        check_after(connection, target, plan['before'], raw)
    with closing(database(home)) as connection:
        check_after(connection, target, plan['before'], raw)
    print('桌面精准回滚已提交并读回。')


def _print_assignment_samples(counts):
    categories = (
        ('ambiguous_uuid', '大小写冲突'), ('malformed_uuid', '会话 UUID 格式异常'),
        ('projectless', '无项目'), ('orphan_membership', '仅主机记录'),
        ('missing_membership', '缺少主机记录'), ('unsupported_shape', '归属格式不支持'),
        ('host_or_project_mismatch', '主机或项目不符'),
    )
    reasons = '、'.join(f'{label} {counts[key]}' for key, label in categories if counts[key])
    details = f'（{reasons}）' if reasons else ''
    print(f'  归属样本：本项目 {counts["target_samples"]} · 同主机其他项目 {counts["peer_samples"]}'
          f'（标准 {counts["standard_peer_samples"]}） · 本机 {counts["local_samples"]}'
          f' · 已忽略 {counts["ignored_samples"]}{details}')


def list_desktop_projects(args):
    from desktop53 import assignment_samples

    gm.local_process_check(strict=True)
    diagnostics = {}
    with closing(database(args.codex_home)) as connection:
        connection.execute('BEGIN')
        renderer_schema(connection)
        row = connection.execute(
            'SELECT value FROM settings WHERE scope COLLATE BINARY=? AND key COLLATE BINARY=?',
            ('global', PROJECTS),
        ).fetchone()
        data = strict_json(row['value']) if row is not None else []
        if not isinstance(data, list):
            gm.fail('本机已登记的远程项目索引结构未知。')
        index = projects({PROJECTS: data})
        if index:
            try:
                _, settings = _renderer_settings(connection)
                diagnostics = {
                    pid: assignment_samples(settings, index, project, require_project_uuid=False)
                    for pid, project in index.items()
                }
            except (gm.MigrationError, ValueError):
                # Project records remain useful before the renderer initializes its thread indexes.
                pass
    for pid, project in index.items():
        print(f'{project["hostId"]}  {project["remotePath"]}  {project["id"]}')
        if pid in diagnostics:
            _print_assignment_samples(diagnostics[pid])
    if not index:
        print('本机桌面尚未登记 SSH 项目。')
    if hasattr(args, 'gui_result'):
        args.gui_result['ssh_desktop_projects'] = list(index.values())


def add_desktop_commands(subparsers):
    project_cmd = subparsers.add_parser('ssh-desktop-projects', help='查看本机桌面已登记的 SSH 项目和主机 ID')
    project_cmd.set_defaults(func=list_desktop_projects)
    associate_cmd = subparsers.add_parser('ssh-desktop-associate', help='用 Linux 收据登记本机桌面的 SSH 会话归属')
    associate_cmd.add_argument('--receipt', type=Path, required=True)
    associate_cmd.set_defaults(func=associate)
    undo_cmd = subparsers.add_parser('ssh-desktop-undo', help='精准恢复此前更新的 SSH 桌面会话归属')
    undo_cmd.add_argument('--record', type=Path, required=True)
    undo_cmd.set_defaults(func=undo)
    for command in (associate_cmd, undo_cmd):
        command.add_argument('--dry-run', action='store_true')
        command.add_argument('--yes', action='store_true')
