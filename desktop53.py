"""V5.3 desktop transaction for a batch of verified remote copy receipts."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path, PurePosixPath
from shutil import copyfile
import sqlite3
import tempfile
import uuid

import cli_migration as cli
import gpt_migrate as gm
import ssh_desktop as desktop
from ssh_desktop import ASSIGNMENTS, LEGACY, MEMBERSHIP, PROJECTS
from ssh_receipt import clean_string, encode, metadata_path, posix_absolute, receipt_payload
from ssh_receipt import remote_host, strict_json, thread_id, write_metadata


PREFLIGHT_FORMAT = 'gpt-migration-ssh-desktop-preflight/v2'
UNDO_FORMAT = 'gpt-migration-ssh-desktop-undo/v2'
BACKUPS = 'ssh-desktop-batch-backups'
PROJECT_FIELDS = {'id', 'hostId', 'remotePath', 'label'}
PAIR_FIELDS = {'projectKind', 'projectId'}
SAMPLE_ISSUES = {
    'ambiguous_uuid': 'UUID 大小写冲突',
    'malformed_uuid': 'UUID 格式异常',
    'projectless': '标记为无项目',
    'orphan_membership': '仅有主机记录',
    'missing_membership': '缺少主机记录',
    'unsupported_shape': '归属结构未知',
    'host_or_project_mismatch': '主机或项目不一致',
}
UNDO_LIMIT = 16 * 1024 * 1024


def _home(home):
    home = Path(home).expanduser().resolve()
    for suffix in ('-wal', '-shm', '-journal'):
        gm.check_data_path(home, home / (gm.GLOBAL + suffix))
    return home


def _file_state(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def _read_database(home, path):
    # SQLite's ordinary read-only mode can create WAL/SHM files beside the original.
    sidecars = [Path(str(path) + suffix) for suffix in ('-wal', '-journal', '-shm')]
    files = [path, *sidecars]
    for file in files:
        gm.check_data_path(home, file)
        if file.exists() and (not file.is_file() or file.stat().st_nlink != 1):
            gm.fail(f'本机 SQLite 数据路径不是单链接普通文件：{file}')
    before = [_file_state(file) for file in files]
    if before[0] is None:
        gm.fail(f'找不到本机 SQLite 数据库：{path}')

    def verify_files():
        if [_file_state(file) for file in files] != before:
            gm.fail('本机 SQLite 数据文件在只读预检期间变化。请完全退出应用后重新预检。')

    if any(state is not None and state[2] for state in before[1:3]):
        # The immutable SQLite mode ignores WAL content. Recover active journals
        # on a private copy so the original database and its sidecars stay untouched.
        with tempfile.TemporaryDirectory(prefix='ssh-desktop-preview-') as work:
            snapshot = Path(work) / path.name
            for file, state in zip(files[:3], before[:3]):
                if state is not None:
                    copyfile(file, snapshot.parent / file.name)
            verify_files()
            with closing(gm.connect(snapshot)) as connection:
                yield connection
    else:
        uri = path.as_uri() + '?mode=ro&immutable=1'
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            connection.row_factory = sqlite3.Row
            yield connection
    verify_files()


def _ids(values):
    if isinstance(values, (str, bytes, dict)):
        gm.fail('会话 UUID 应是非空列表。')
    try:
        values = list(values)
    except TypeError:
        gm.fail('会话 UUID 应是非空列表。')
    if not values or not all(map(thread_id, values)) or len(values) != len(set(values)):
        gm.fail('会话 UUID 列表为空、格式不符或有重复。')
    return sorted(values)


def _planned_ids(values, sources):
    targets = _ids(values)
    if len(targets) != len(sources) or set(targets).intersection(sources):
        gm.fail('预定复制 UUID 的数量与来源不符，或与本次来源 UUID 冲突。请重新生成远端预检计划。')
    return targets


def _request(host_id, remote_path, source_ids, label, allow_register, planned_target_ids=None):
    if not remote_host(host_id) or not posix_absolute(remote_path):
        gm.fail('请输入本机记录的精确 SSH hostId 和 Linux 项目绝对路径。')
    if label is not None and not clean_string(label):
        gm.fail('远程项目名称为空或格式不符。')
    if type(allow_register) is not bool:
        gm.fail('请明确是否允许在本机登记新的远程项目。')
    sources = _ids(source_ids)
    targets = _planned_ids(planned_target_ids, sources) if planned_target_ids is not None else None
    return {'host_id': host_id, 'remote_path': remote_path, 'source_ids': sources,
            'label': label, 'allow_register': allow_register, 'planned_target_ids': targets}


def _known_registration(record):
    return (set(record) == PROJECT_FIELDS and thread_id(record['id'])
            and clean_string(record['label']))


def _aliases(keys):
    return {key.lower() for key in keys if key != key.lower()}


def _target_changes(settings, targets, desired, projectless, aliases, *, registered):
    assignments = settings[ASSIGNMENTS]
    membership = settings[MEMBERSHIP]
    changes = []
    for tid in targets:
        if tid in projectless:
            gm.fail('预定复制 UUID 已被本机桌面放在无项目分组。请核对该会话后重新预检。')
        if tid in aliases:
            gm.fail('预定复制 UUID 在本机存在大小写冲突。请核对侧边栏记录后重新预检。')
        if (tid in assignments) != (tid in membership):
            gm.fail('预定复制 UUID 的本机项目归属和主机记录不完整。请核对侧边栏后重新预检。')
        if tid not in assignments:
            changes.append(tid)
        elif not registered or [assignments[tid], membership[tid]] != desired:
            gm.fail('预定复制 UUID 已有不同或无法识别的本机桌面归属。请核对目标项目和会话后重新预检。')
    return changes


def _sample_diagnostics(settings, index, project, sources, targets, projectless, aliases, *, require_project_uuid):
    host = project['hostId']
    assignments = settings[ASSIGNMENTS]
    membership = settings[MEMBERSHIP]
    peers = {pid: record for pid, record in index.items() if record['hostId'] == host}
    peer_ids = {pid.lower() for pid in peers}
    project_aliases = _aliases(index)
    counts = dict.fromkeys(('target_samples', 'peer_samples', 'standard_peer_samples', 'local_samples',
                            *SAMPLE_ISSUES), 0)
    excluded = sources | targets
    ignored = set()
    for tid, assignment in assignments.items():
        if tid.lower() in targets:
            continue
        member = membership.get(tid)
        shape = isinstance(assignment, dict) and set(assignment) == PAIR_FIELDS
        pid = assignment.get('projectId') if isinstance(assignment, dict) else None
        if (member == 'local' and shape and assignment['projectKind'] == 'local'
                and thread_id(pid) and pid not in index and pid not in project_aliases
                and thread_id(tid) and tid not in projectless and tid not in aliases):
            counts['local_samples'] += 1
        if tid.lower() in excluded or not (member == host or isinstance(pid, str) and pid.lower() in peer_ids):
            continue
        if tid.lower() in ignored:
            continue
        if tid.lower() in aliases:
            category = 'ambiguous_uuid'
        elif not thread_id(tid):
            category = 'malformed_uuid'
        elif tid in projectless:
            category = 'projectless'
        elif not shape or assignment['projectKind'] != 'remote':
            category = 'unsupported_shape'
        elif tid not in membership:
            category = 'missing_membership'
        elif (member != host or not isinstance(pid, str) or pid not in peers or pid in project_aliases
              or require_project_uuid and not thread_id(pid)):
            category = 'host_or_project_mismatch'
        else:
            if pid == project['id']:
                counts['target_samples'] += 1
            else:
                counts['peer_samples'] += 1
                if _known_registration(peers[pid]):
                    counts['standard_peer_samples'] += 1
            continue
        counts[category] += 1
        ignored.add(tid.lower())
    for tid, member in membership.items():
        if (member == host and tid.lower() not in excluded and tid.lower() not in ignored
                and tid not in assignments):
            category = 'ambiguous_uuid' if tid.lower() in aliases else 'orphan_membership'
            counts[category] += 1
            ignored.add(tid.lower())
    counts['ignored_samples'] = len(ignored)
    return counts


def assignment_samples(settings, index, project, *, source_ids=(), target_ids=(), require_project_uuid=True):
    """Count compatible and stale samples within a selected SSH host."""
    projectless = desktop.projectless_ids(settings)
    aliases = _aliases(settings[ASSIGNMENTS].keys() | settings[MEMBERSHIP].keys())
    return _sample_diagnostics(settings, index, project, set(source_ids), set(target_ids), projectless, aliases,
                               require_project_uuid=require_project_uuid)


def _association(settings, index, project, sources, targets, *, registered, scoped,
                 require_project_uuid=True):
    desired = [{'projectKind': 'remote', 'projectId': project['id']}, project['hostId']]
    projectless = desktop.projectless_ids(settings)
    aliases = _aliases(settings[ASSIGNMENTS].keys() | settings[MEMBERSHIP].keys())
    if scoped and set(targets).intersection({pid.lower() for pid in index} | {project['id']}):
        gm.fail('预定复制 UUID 与本机远程项目 ID 冲突。请重新生成远端预检计划。')
    changes = _target_changes(settings, targets, desired, projectless, aliases, registered=registered)
    counts = _sample_diagnostics(settings, index, project, set(sources), set(targets), projectless, aliases,
                                 require_project_uuid=require_project_uuid)
    counts['existing_targets'] = len(targets) - len(changes)
    if counts['target_samples']:
        evidence, basis = 'same-host-remote-thread', 'target-sample'
    elif counts['standard_peer_samples'] or (registered and counts['peer_samples']):
        evidence, basis = 'same-host-remote-thread', 'same-host-peer'
    elif (registered and _known_registration(project) and counts['local_samples']
          and (scoped or not counts['ignored_samples'])):
        evidence, basis = 'known-registered-schema', 'registration-and-local-sample'
    elif registered and targets and not changes:
        # Every target already matches. A retry needs no evidence for a new pair.
        evidence = basis = 'existing-target-pairs'
    elif not registered:
        gm.fail('缺少该 SSH 主机上可用于新登记的标准远程会话样本。请在桌面添加目标目录并创建一条短测试会话，完全退出后重新预检。')
    else:
        gm.fail('无法验证所选 SSH 项目的归属格式。请用原 SSH 别名打开目标目录并创建一条短测试会话，完全退出桌面后重新预检。')
    counts.update(evidence=evidence, basis=basis)
    warning = ''
    if counts['ignored_samples']:
        reasons = '、'.join(f'{label} {counts[key]} 条' for key, label in SAMPLE_ISSUES.items() if counts[key])
        warning = (f'已跳过 {counts["ignored_samples"]} 条格式、主机或归属记录不一致的侧边栏样本。'
                   f'原因包括{reasons}。'
                   '本次只会新增已核验复制会话的归属。')
    return {'desired': desired, 'assignment_evidence': evidence, 'assignment_diagnostics': counts,
            'assignment_warning': warning}, changes


def _project_plan(home, raw, settings, request, *, new_id=None):
    index = desktop.projects(settings)
    aliases = _aliases(index)
    host, path = request['host_id'], request['remote_path']
    peers = [candidate for candidate in index.values() if candidate['hostId'] == host]
    project = next((candidate for candidate in peers if candidate['remotePath'] == path), None)
    register = project is None
    if register:
        if not request['allow_register']:
            gm.fail('本机尚未登记精确 hostId 和 Linux 路径对应的 SSH 项目。请用原 SSH 别名在桌面添加该目录，或在本工具预检时明确允许登记。')
        if not any(map(_known_registration, peers)):
            gm.fail('本机缺少该 SSH 主机上可识别的项目登记样本。请用原 SSH 别名打开目标目录、添加项目并创建一条短测试会话，完全退出桌面后重新预检。')
        label = request['label'] or PurePosixPath(path).name
        if not clean_string(label):
            gm.fail('无法从远端目录生成项目名称，请指定可用名称。')
        pid = new_id if new_id is not None else str(uuid.uuid4())
        if (not thread_id(pid) or pid in index or pid in aliases or any(
                isinstance(mapping, dict) and (pid in mapping or pid in _aliases(mapping))
                for mapping in settings[LEGACY].values())):
            gm.fail('新远程项目 UUID 与本机记录冲突，请重新预检。')
        project = {'id': pid, 'hostId': host, 'remotePath': path, 'label': label}
    if not thread_id(project['id']) or project['id'] in aliases:
        gm.fail('所选本机远程项目 ID 格式不符或存在大小写冲突。请用原 SSH 别名在桌面核对该项目。')
    targets = request['planned_target_ids']
    if targets:
        _check_local_collisions(home, set(targets))
    association, changes = _association(settings, index, project, request['source_ids'], targets or (),
                                        registered=not register, scoped=targets is not None)
    plan = {'format': PREFLIGHT_FORMAT, 'home': str(home), 'database_id': desktop.db_identity(home),
            'observed': desktop.fingerprint(raw), 'request': request,
            'desktop_project_id': project['id'], 'project': project,
            'register_project': register, **association}
    return plan, changes


def preflight(home, *, host_id, remote_path, source_ids, label=None, allow_register=False, new_id=None,
              planned_target_ids=None):
    """Read the desktop's relevant state before any remote work starts."""
    home = _home(home)
    request = _request(host_id, remote_path, source_ids, label, allow_register, planned_target_ids)
    gm.local_process_check(strict=True)
    with _read_database(home, home / gm.GLOBAL) as connection:
        raw, settings = desktop.renderer(connection)
        plan, _ = _project_plan(home, raw, settings, request, new_id=new_id)
        return plan


def _preflight_request(preflight_plan):
    if not isinstance(preflight_plan, dict) or preflight_plan.get('format') != PREFLIGHT_FORMAT:
        gm.fail('需要当前版本生成的本机预检记录。')
    request = preflight_plan.get('request')
    if not isinstance(request, dict) or set(request) != {
        'host_id', 'remote_path', 'source_ids', 'label', 'allow_register', 'planned_target_ids',
    }:
        gm.fail('本机预检记录格式不符。')
    return _request(**request)


def _receipts(receipts, request, verified_source_ids, linux_project_id):
    expected = set(request['source_ids'])
    verified = set(_ids(verified_source_ids)) if verified_source_ids is not None else expected
    if not verified <= expected:
        gm.fail('已验证的 SSH 会话不在本次请求的来源 UUID 集内。')
    if not isinstance(receipts, (list, tuple)) or len(receipts) != len(verified):
        gm.fail('SSH 回执数量与本次已验证的来源 UUID 数量不符。')
    parsed = [receipt_payload(receipt) for receipt in receipts]
    sources = {receipt['source_thread_id'] for receipt in parsed}
    targets = {receipt['target_thread_id'] for receipt in parsed}
    if sources != verified or len(targets) != len(parsed) or targets & expected:
        gm.fail('SSH 回执的来源 UUID 集或复制目标 UUID 有误。')
    if request['planned_target_ids'] is not None and not targets <= set(request['planned_target_ids']):
        gm.fail('SSH 回执包含未列入独立预检的复制 UUID。请核对远端计划和回执。')
    if any(receipt['mode'] != 'copy' or receipt['host_id'] != request['host_id']
           or receipt['remote_path'] != request['remote_path'] for receipt in parsed):
        gm.fail('SSH 回执必须为本次精确主机和目录上的复制回执。')
    projects = {receipt['linux_project_id'] for receipt in parsed}
    if len(projects) != 1 or (linux_project_id is not None
                              and (not thread_id(linux_project_id) or projects != {linux_project_id})):
        gm.fail('SSH 回执中的 Linux 项目 UUID 与已验证目标项目不符。')
    return sorted(parsed, key=lambda receipt: receipt['source_thread_id'])


def _check_local_collisions(home, targets):
    for path in cli.iter_rollouts(home):
        if targets.intersection(tid.lower() for tid in cli.ANY_ID.findall(path.name)):
            gm.fail('复制 UUID 与本机已有会话日志冲突。请核对本机会话记录和迁移目标。')
    if any(isinstance(row.get('id'), str) and row['id'].lower() in targets
           for row in cli.index_rows(home)[1]):
        gm.fail('复制 UUID 与本机已有会话索引冲突。请核对本机会话记录和迁移目标。')
    for db in home.glob('state_*.sqlite'):
        with _read_database(home, db) as local:
            if not gm.has_table(local, 'threads'):
                continue
            if 'id' not in {row['name'] for row in local.execute('PRAGMA table_info(threads)')}:
                gm.fail('本机状态库会话结构未知，无法排查 UUID 冲突。')
            if any(isinstance(row[0], str) and row[0].lower() in targets
                   for row in local.execute('SELECT id FROM threads')):
                gm.fail('复制 UUID 与本机已有会话数据库记录冲突。请核对本机会话记录和迁移目标。')


def _binding_plan(connection, home, receipts, preflight_plan, verified_source_ids, linux_project_id):
    request = _preflight_request(preflight_plan)
    parsed = _receipts(receipts, request, verified_source_ids, linux_project_id)
    raw, settings = desktop.renderer(connection)
    actual, changes = _project_plan(home, raw, settings, request, new_id=preflight_plan.get('desktop_project_id'))
    if actual != preflight_plan:
        gm.fail('本机桌面侧边栏数据自预检后变化。请重新预检后继续使用已验证的远端回执。')
    targets = [receipt['target_thread_id'] for receipt in parsed]
    project = actual['project']
    desktop.check_legacy_mapping(settings, parsed[0], project['id'])
    if request['planned_target_ids'] is None:
        _check_local_collisions(home, set(targets))
        _, changes = _association(settings, desktop.projects(settings), project, request['source_ids'], targets,
                                  registered=not actual['register_project'], scoped=False)
    new_targets = set(changes)
    plan = {**actual, 'receipts': parsed, 'target_thread_ids': targets,
            'new_targets': [tid for tid in targets if tid in new_targets]}
    return plan, raw, settings


def preview_bind(home, receipts, *, preflight_plan, verified_source_ids=None, linux_project_id=None):
    """Check a trusted transport's verified receipts against independent expectations."""
    home = _home(home)
    gm.local_process_check(strict=True)
    with _read_database(home, home / gm.GLOBAL) as connection:
        plan, _, _ = _binding_plan(connection, home, receipts, preflight_plan,
                                   verified_source_ids, linux_project_id)
    return plan


def _replace_settings(connection, original, settings, keys):
    expected = dict(original)
    for key in keys:
        value = json.dumps(settings[key], ensure_ascii=False, separators=(',', ':'))
        before = connection.total_changes
        cursor = connection.execute(
            'UPDATE settings SET value=? WHERE scope COLLATE BINARY=? AND key COLLATE BINARY=? AND value COLLATE BINARY=?',
            (value, 'global', key, original[key]),
        )
        if cursor.rowcount != 1 or connection.total_changes != before + 1:
            gm.fail('本机桌面侧边栏在写入前变化，请重新预检。')
        expected[key] = value
    _check_written(connection, expected)
    return expected


def _check_written(connection, expected):
    if desktop.renderer(connection)[0] != expected:
        gm.fail('本机桌面侧边栏读回与预检不符，请核对备份。')


def _create_undo(home, plan):
    parent = home / BACKUPS
    gm.check_data_path(home, parent)
    parent.mkdir(mode=0o700, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='association-', dir=parent))
    snapshot = directory / gm.GLOBAL
    desktop.backup_renderer(home, snapshot)
    with closing(gm.connect(snapshot, ro=True)) as connection:
        raw, _ = desktop.renderer(connection)
        if desktop.fingerprint(raw) != plan['observed']:
            gm.fail('本机 SQLite 快照与预检不符，请重新预检。')
    record = {key: plan[key] for key in ('home', 'database_id', 'project', 'register_project',
                                        'desired', 'target_thread_ids', 'new_targets')}
    record.update(format=UNDO_FORMAT, source_ids=plan['request']['source_ids'],
                  linux_project_id=plan['receipts'][0]['linux_project_id'],
                  backup_sha256=gm.file_digest(snapshot))
    if plan['request']['planned_target_ids'] is not None:
        record['planned_target_ids'] = plan['request']['planned_target_ids']
    if len(encode(record)) + 1 > UNDO_LIMIT:
        gm.fail('批量回滚记录超过读取上限。请分批执行桌面绑定。')
    path = directory / 'undo.json'
    write_metadata(path, record)
    return path


def bind(home, receipts, *, preflight_plan, binding_plan=None,
         verified_source_ids=None, linux_project_id=None):
    """Atomically add only the copied UUIDs, optionally registering the project."""
    home = _home(home)
    if binding_plan is None:
        binding_plan = preview_bind(home, receipts, preflight_plan=preflight_plan,
                                    verified_source_ids=verified_source_ids, linux_project_id=linux_project_id)
    gm.local_process_check(strict=True)
    record = None
    expected = None
    with closing(desktop.database(home, write=True)) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        plan, raw, settings = _binding_plan(connection, home, receipts, preflight_plan,
                                            verified_source_ids, linux_project_id)
        if plan != binding_plan:
            gm.fail('远端复制回执或本机侧边栏自绑定预检后变化。请重新预检。')
        if plan['new_targets']:
            gm.local_process_check(strict=True)
            record = _create_undo(home, plan)
            keys = [ASSIGNMENTS, MEMBERSHIP]
            if plan['register_project']:
                settings[PROJECTS].append(plan['project'])
                keys.append(PROJECTS)
            for tid in plan['new_targets']:
                settings[ASSIGNMENTS][tid], settings[MEMBERSHIP][tid] = plan['desired']
            expected = _replace_settings(connection, raw, settings, keys)
    if expected is not None:
        try:
            with _read_database(home, home / gm.GLOBAL) as connection:
                _check_written(connection, expected)
        except (gm.MigrationError, OSError, sqlite3.Error, ValueError) as exc:
            raise gm.MigrationError(f'本机提交后的读回核对停止。精准回滚记录 {record}。{exc}') from exc
    return {'undo_record': str(record) if record else None, 'bound_count': len(plan['new_targets']),
            'target_thread_ids': plan['target_thread_ids'], 'desktop_project_id': plan['desktop_project_id'],
            'registered_project': bool(record and plan['register_project'])}


def _record_path(home, record):
    path = Path(record).expanduser().absolute()
    parent = home / BACKUPS
    relative = gm.path_under(path, parent)
    if relative is None or len(relative.parts) != 2 or path.name != 'undo.json':
        gm.fail('请选择本工具在当前本机数据目录生成的批量回滚记录。')
    gm.check_data_path(home, path)
    return metadata_path(path)


def _read_undo(home, path):
    if not path.is_file() or path.stat().st_nlink != 1:
        gm.fail('找不到本工具生成的批量回滚记录。')
    with path.open('rb') as stream:
        raw_record = stream.read(UNDO_LIMIT + 1)
    if len(raw_record) > UNDO_LIMIT:
        gm.fail('批量回滚记录超过读取上限。')
    record = strict_json(raw_record)
    fields = {'format', 'home', 'database_id', 'project', 'register_project', 'desired',
              'target_thread_ids', 'new_targets', 'source_ids', 'linux_project_id', 'backup_sha256'}
    if (not isinstance(record, dict) or set(record) not in (fields, fields | {'planned_target_ids'})
            or record['format'] != UNDO_FORMAT
            or record['home'] != str(home) or record['database_id'] != desktop.db_identity(home)
            or type(record['register_project']) is not bool or not thread_id(record['linux_project_id'])):
        gm.fail('批量回滚记录与当前本机数据库不匹配。')
    project = record['project']
    if (not isinstance(project, dict) or not thread_id(project.get('id'))
            or not remote_host(project.get('hostId')) or not posix_absolute(project.get('remotePath'))
            or (record['register_project'] and not _known_registration(project))):
        gm.fail('批量回滚记录中的远端项目信息不符。')
    sources = set(_ids(record['source_ids']))
    targets = set(_ids(record['target_thread_ids']))
    if sources & targets or not set(_ids(record['new_targets'])) <= targets:
        gm.fail('批量回滚记录中的 UUID 列表有误。')
    scoped = 'planned_target_ids' in record
    planned = _planned_ids(record['planned_target_ids'], sources) if scoped else targets
    if not targets <= set(planned):
        gm.fail('批量回滚记录中的复制 UUID 超出预检范围。')
    snapshot = path.parent / gm.GLOBAL
    gm.check_data_path(home, snapshot)
    for suffix in ('-wal', '-shm', '-journal'):
        if os.path.lexists(Path(str(snapshot) + suffix)):
            gm.fail('批量回滚的独立 SQLite 快照旁有未验证的辅助文件。')
    if (not snapshot.is_file() or snapshot.stat().st_nlink != 1
            or gm.file_digest(snapshot) != record['backup_sha256']):
        gm.fail('批量回滚所需的桌面 SQLite 快照缺失或已变化。')
    with closing(gm.connect(snapshot, ro=True)) as backup:
        _, original = desktop.renderer(backup)
        index = desktop.projects(original)
        registered = next((entry for entry in index.values() if entry['hostId'] == project['hostId']
                           and entry['remotePath'] == project['remotePath']), None)
        if ((record['register_project'] and (registered is not None or project['id'] in index))
                or (not record['register_project'] and registered != project)
                or project['id'] in _aliases(index)):
            gm.fail('SQLite 快照与批量回滚记录里的项目不符。')
        # Older batches accepted exact non-UUID peers for an existing project.
        association, changes = _association(original, index, project, sources, planned,
                                            registered=not record['register_project'], scoped=scoped,
                                            require_project_uuid=scoped)
        desktop.check_legacy_mapping(original, {'host_id': project['hostId'],
                                                'linux_project_id': record['linux_project_id']}, project['id'])
        if (association['desired'] != record['desired']
                or targets.intersection(changes) != set(record['new_targets'])):
            gm.fail('批量回滚记录中的归属与 SQLite 快照不符。')
    return record


def _project_referenced(connection, settings, pid, removed):
    for tid, assignment in settings[ASSIGNMENTS].items():
        if tid not in removed and pid in json.dumps(assignment, ensure_ascii=False).lower():
            return True
    # Some app versions persist additional references to a selected project.
    return connection.execute(
        'SELECT 1 FROM settings WHERE (scope COLLATE BINARY != ? OR key COLLATE BINARY NOT IN (?,?)) '
        'AND instr(lower(CAST(value AS TEXT)), ?) > 0 LIMIT 1',
        ('global', PROJECTS, ASSIGNMENTS, pid),
    ).fetchone() is not None


def _undo_plan(connection, home, path):
    record = _read_undo(home, path)
    raw, settings = desktop.renderer(connection)
    projectless = desktop.projectless_ids(settings)
    removed = []
    for tid in record['new_targets']:
        current = desktop.pair(settings, tid)
        if current == record['desired'] and tid not in projectless:
            removed.append(tid)
        elif current != [None, None]:
            gm.fail('本次新增会话的桌面归属后来已更新。批量回滚已停止。')
    project = record['project']
    remove_project = False
    retained = False
    if record['register_project']:
        current = desktop.projects(settings).get(project['id'])
        if current is not None:
            remove_project = current == project and not _project_referenced(connection, settings, project['id'], set(removed))
            retained = not remove_project
    return {'undo_record': str(path), 'observed': desktop.fingerprint(raw), 'project': project,
            'removed_targets': removed, 'remove_project': remove_project, 'retained_project': retained,
            'already_undone': not (removed or remove_project)}, raw, settings


def undo(home, record, *, dry_run=False, expected_plan=None):
    """Remove only associations added by this batch and its unreferenced project."""
    home = _home(home)
    path = _record_path(home, record)
    gm.local_process_check(strict=True)
    with _read_database(home, home / gm.GLOBAL) as connection:
        plan, _, _ = _undo_plan(connection, home, path)
    if expected_plan is not None and expected_plan != plan:
        gm.fail('批量回滚记录或本机侧边栏自预检后变化，请重新预检。')
    if dry_run or plan['already_undone']:
        return plan
    with closing(desktop.database(home, write=True)) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        gm.local_process_check(strict=True)
        actual, raw, settings = _undo_plan(connection, home, path)
        if actual != plan:
            gm.fail('批量回滚记录或本机侧边栏自预检后变化，请重新预检。')
        keys = []
        if plan['removed_targets']:
            keys.extend((ASSIGNMENTS, MEMBERSHIP))
            for tid in plan['removed_targets']:
                settings[ASSIGNMENTS].pop(tid)
                settings[MEMBERSHIP].pop(tid)
        if plan['remove_project']:
            keys.append(PROJECTS)
            settings[PROJECTS].remove(plan['project'])
        expected = _replace_settings(connection, raw, settings, keys)
    with _read_database(home, home / gm.GLOBAL) as connection:
        _check_written(connection, expected)
    return plan
