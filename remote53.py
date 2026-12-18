"""Linux-side recovery of a single-root V5.3 migration package."""
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
import hashlib
from io import BytesIO
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
from types import SimpleNamespace
import uuid
import zipfile

import cli_migration as cli
import gpt_migrate as gm
import history53
from ssh_app_server import AppServer, VerificationError, list_threads, same_thread
from ssh_migration import (
    Session, check_processes, file_identity, lock_home, projects_by_id, read_project, target_context,
)
from ssh_receipt import (
    RECEIPT_FORMAT, clean_string, encode, posix_absolute, read_metadata, receipt_payload,
    remote_host, strict_json, thread_id, write_metadata,
)
from ssh_server_prepare import history_signature, indexed_session, read_thread

NAMESPACE = uuid.UUID('962ab29a-3e39-5aa0-80b3-5ed94b0df047')
INTENTS = '.gpt-migration-ssh-v53'
RECOVERABLE = {'ready', 'partial'}
ERRORS = (VerificationError, gm.MigrationError, OSError, ValueError, sqlite3.Error)
HASH = re.compile(r'[0-9a-f]{64}\Z')


def digest_stream(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


def package_digest(z):
    """Bind package data across exports whose ZIP metadata/creation time differ."""
    gm.validate_zip(z, windows_target=False)
    digest = hashlib.sha256()
    for member in sorted(z.infolist(), key=lambda item: item.filename):
        with z.open(member) as stream:
            if member.filename == 'manifest.json':
                raw = stream.read(16 * 1024 * 1024 + 1)
                if len(raw) > 16 * 1024 * 1024:
                    gm.fail('迁移包清单过大。')
                manifest = strict_json(raw)
                if not isinstance(manifest, dict):
                    gm.fail('迁移包清单格式无效。')
                manifest.pop('created_at', None)
                sha = hashlib.sha256(encode(manifest).encode('ascii')).hexdigest()
            else:
                sha = digest_stream(stream)
        details = [member.filename, member.create_system, member.external_attr, sha]
        digest.update((encode(details) + '\n').encode('ascii'))
    return digest.hexdigest()


def source_metadata(project, zip_sha256=None, package_digest=None):
    if len(project.roots) != 1:
        gm.fail('一站式 SSH 迁移需要单根项目 ZIP。')
    return {
        'project_id': project.project_id, 'project_name': project.name,
        'root_key': project.root_key, 'source_root': project.source_root,
        'root_name': project.roots[0]['name'], 'source_platform': project.source_platform,
        'sessions': [
            {'source_thread_id': session.source_id,
             'source_cwd': session.source_cwd if clean_string(session.source_cwd, 4096) else None,
             'status': session.status, 'reasons': list(session.reasons), 'signature': session.signature}
            for session in project.sessions
        ],
        'zip_sha256': zip_sha256, 'package_digest': package_digest,
    }


def validate_source(source):
    fields = {'project_id', 'project_name', 'root_key', 'source_root', 'root_name',
              'source_platform', 'sessions', 'zip_sha256', 'package_digest'}
    if not isinstance(source, dict) or set(source) != fields:
        gm.fail('迁移预检的源项目信息缺失或格式无效。')
    platform = source['source_platform']
    if (not all(clean_string(source[key], 4096) for key in
                ('project_id', 'project_name', 'source_root', 'root_name'))
            or not isinstance(source['root_key'], str) or not re.fullmatch(r'root-\d{3,}', source['root_key'])
            or not isinstance(platform, str) or gm.platform_label(platform) not in ('Windows', 'Mac', 'Linux')):
        gm.fail('源项目编号、名称或平台无效。')
    root = gm.source_path(source['source_root'], source['source_platform'])
    if not root.is_absolute() or '..' in root.parts:
        gm.fail('源项目根目录必须是有效的绝对路径。')
    for key in ('zip_sha256', 'package_digest'):
        if source[key] is not None and (not isinstance(source[key], str) or not HASH.fullmatch(source[key])):
            gm.fail('源迁移包的摘要格式无效。')
    if not isinstance(source['sessions'], list):
        gm.fail('源会话清单格式无效。')
    ids = set()
    for row in source['sessions']:
        if (not isinstance(row, dict) or set(row) != {'source_thread_id', 'source_cwd', 'status',
                                                     'reasons', 'signature'}
                or not thread_id(row['source_thread_id']) or row['source_thread_id'] in ids
                or not isinstance(row['status'], str) or row['status'] not in RECOVERABLE | {'missing', 'internal'}
                or (row['source_cwd'] is not None and not clean_string(row['source_cwd'], 4096))
                or not isinstance(row['reasons'], list)
                or any(not isinstance(reason, str) for reason in row['reasons'])):
            gm.fail('源会话清单有重复或无效的记录。')
        signature = row['signature']
        if row['status'] in RECOVERABLE and (
            not isinstance(signature, list) or len(signature) != 2
            or type(signature[0]) is not int or signature[0] < 1
            or not isinstance(signature[1], str) or not HASH.fullmatch(signature[1])
        ):
            gm.fail('可恢复会话缺少可验证的消息摘要。')
        ids.add(row['source_thread_id'])
    return source


@contextmanager
def directory_fd(path, *, create=False):
    """Walk from / using directory descriptors, so symlinks are never followed."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open('/', flags)
    try:
        for name in path.parts[1:]:
            if create:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    os.fsync(fd)
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def canonical_path(value):
    if not posix_absolute(value):
        gm.fail('请使用 Linux 目标项目的实际绝对路径。')
    path = Path(value)
    if path.resolve() != path:
        gm.fail(f'路径包含符号链接，请使用实际目录：{path}')
    return path


def root_allowed(path, home):
    if (path in (Path.home().resolve(), Path('/')) or path.is_relative_to(home)
            or home.is_relative_to(path)):
        gm.fail('目标项目不得选择整个用户目录、系统根或 CODEX_HOME 的包含目录。')
    nearest = path
    while not os.path.lexists(nearest):
        nearest = nearest.parent
    with directory_fd(nearest):
        pass
    return path


def source_subpath(row, source):
    value = row['source_cwd']
    if value is None:
        return None
    root = gm.source_path(source['source_root'], source['source_platform'])
    cwd = gm.source_path(value, source['source_platform'])
    if not cwd.is_absolute() or '..' in cwd.parts or not cwd.is_relative_to(root):
        return None
    return cwd.relative_to(root).parts


def known_roots(home, source):
    ids = {row['source_thread_id']: source_subpath(row, source) for row in source['sessions']
           if row['status'] != 'internal'}
    found = set()

    def add(value):
        if isinstance(value, str) and posix_absolute(value):
            path = Path(value)
            if path.is_dir() and path.resolve() == path:
                try:
                    found.add(root_allowed(path, home))
                except (gm.MigrationError, OSError):
                    pass

    # V5.1/V5.2 imports normally leave a restore journal and their original
    # UUIDs. Use a row's source-relative working directory, not a name search.
    for db in sorted(home.glob('state_*.sqlite')):
        gm.check_data_path(home, db)
        with closing(gm.connect(db, ro=True)) as connection:
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(threads)')}
            if not {'id', 'cwd'} <= columns:
                continue
            for tid, subpath in ids.items():
                if subpath is None:
                    continue
                rows = connection.execute('SELECT cwd FROM threads WHERE id = ? COLLATE NOCASE', (tid,))
                for row in rows:
                    if not posix_absolute(row['cwd']):
                        continue
                    cwd = Path(row['cwd'])
                    if subpath and (len(cwd.parts) <= len(subpath) or cwd.parts[-len(subpath):] != subpath):
                        continue
                    add(str(cwd.parents[len(subpath) - 1] if subpath else cwd))

    backups = home / 'migration-backups'
    if not backups.is_dir():
        return found
    for entry in gm.rollback_choices(home):
        journal = entry / 'restore-log.json'
        gm.check_data_path(home, journal)
        if journal.stat().st_size > 16 * 1024 * 1024:
            continue
        with journal.open('rb') as stream:
            try:
                data = strict_json(stream.read(16 * 1024 * 1024 + 1))
            except ValueError:
                continue
        if not isinstance(data, dict):
            continue
        files, roots = data.get('installed_files'), data.get('installed_roots')
        if not isinstance(files, list) or not isinstance(roots, list) or len(roots) != 1:
            continue
        if any(isinstance(path, str) and
               Path(path).is_absolute() and Path(path).is_relative_to(home / 'sessions') and
               any(tid.lower() in ids for tid in cli.ANY_ID.findall(Path(path).name))
               for path in files):
            add(roots[0])
    return found


def registered_roots(home, source):
    db = home / gm.STATE
    if not db.is_file():
        return set()
    with closing(gm.connect(db, ro=True)) as connection:
        projects = {row['name'] for row in connection.execute('PRAGMA table_info(projects)')}
        roots = {row['name'] for row in connection.execute('PRAGMA table_info(project_roots)')}
        if not {'id', 'name'} <= projects or not {'project_id', 'path'} <= roots:
            return set()
        rows = connection.execute('''
            SELECT projects.id, projects.name, project_roots.path
            FROM projects JOIN project_roots ON project_roots.project_id = projects.id
        ''')
        by_project = defaultdict(list)
        for row in rows:
            by_project[row['id']].append((row['name'], row['path']))
    matches = set()
    names = {source['project_name'].casefold(), source['root_name'].casefold()}
    for items in by_project.values():
        if len(items) != 1:
            continue
        name, raw = items[0]
        if not posix_absolute(raw) or not isinstance(name, str):
            continue
        path = Path(raw)
        if (path.is_dir() and path.resolve() == path
                and (name.casefold() in names or path.name.casefold() in names)):
            try:
                matches.add(root_allowed(path, home))
            except (gm.MigrationError, OSError):
                pass
    return matches


def select_root(request, home, source):
    if request.get('directory') is not None:
        return root_allowed(canonical_path(request['directory']), home)
    base = canonical_path(request.get('destination') or str(Path.home().resolve() / 'GPTProjects'))
    default = base / gm.safe_name(source['root_name'])
    root_allowed(canonical_path(str(default)), home)
    if request.get('destination') is not None:
        return default
    known = known_roots(home, source)
    if not known:
        known = registered_roots(home, source)
    if len(known) > 1:
        gm.fail('发现多个使用过来源会话 UUID 的远端目录。请指定实际项目绝对路径。')
    if known:
        return next(iter(known))
    return default


def target_id(source_id, signature, root, cwd, home):
    key = encode([source_id, signature, str(root), str(cwd), str(home)])
    value = str(uuid.uuid5(NAMESPACE, key))
    if value == source_id:
        value = str(uuid.uuid5(NAMESPACE, key + ':copy'))
    if value == source_id:
        gm.fail('未能生成独立会话 UUID。')
    return value


def build_plan(request, home, identity, source):
    root = select_root(request, home, source)
    planned = {}
    source_ids = {row['source_thread_id'] for row in source['sessions']}
    for row in source['sessions']:
        if row['status'] not in RECOVERABLE:
            continue
        parts = source_subpath(row, source)
        cwd = root.joinpath(*parts) if parts is not None else root
        tid = target_id(row['source_thread_id'], row['signature'], root, cwd, home)
        if tid in source_ids or any(item['id'] == tid for item in planned.values()):
            gm.fail('生成的复制 UUID 与本包的会话 UUID 冲突。')
        planned[row['source_thread_id']] = {'id': tid, 'cwd': str(cwd)}
    root_stat = root.stat() if root.is_dir() else None
    return {
        'format': 'gpt-migration-ssh-plan/v53', 'target': identity,
        'host_id': request['host_id'], 'root': str(root),
        'root_exists': root_stat is not None,
        'root_identity': [root_stat.st_dev, root_stat.st_ino] if root_stat else None,
        'project_name': source['project_name'], 'source': source, 'copies': planned,
    }


def publish(fd, name, stream, mode):
    """Publish a complete file in its destination directory without replacement."""
    temporary = '.gpt53-' + secrets.token_hex(16)
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=fd)
    try:
        with os.fdopen(handle, 'wb') as output:
            shutil.copyfileobj(stream, output)
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        os.fsync(fd)
    finally:
        os.unlink(temporary, dir_fd=fd)


def merge_files(z, root, key):
    prefix = f'projects/{key}/'
    members = [member for member in z.infolist() if member.filename.startswith(prefix)]
    if not members:
        gm.fail('ZIP 缺少所选根目录的项目文件区。')
    counts = Counter()
    issues = []
    with directory_fd(root, create=True):
        pass
    for member in members:
        tail = member.filename[len(prefix):]
        if not tail:
            continue
        parts = gm.safe_member(tail).parts
        destination = root.joinpath(*parts)
        try:
            file_kind = (member.external_attr >> 16) & 0o170000
            if member.create_system == 3 and file_kind not in (
                0, stat.S_IFDIR if member.is_dir() else stat.S_IFREG
            ):
                gm.fail('项目文件不是普通文件或目录。')
            if member.is_dir():
                with directory_fd(destination, create=True):
                    pass
                continue
            mode = 0o700 if member.create_system == 3 and member.external_attr & (0o100 << 16) else 0o600
            with directory_fd(destination.parent, create=True) as fd:
                try:
                    info = os.stat(destination.name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    with z.open(member) as source:
                        publish(fd, destination.name, source, mode)
                    counts['added'] += 1
                else:
                    if not stat.S_ISREG(info.st_mode):
                        gm.fail('已有同名路径是链接或非普通文件，已保留。')
                    handle = os.open(destination.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                    with os.fdopen(handle, 'rb') as existing, z.open(member) as source:
                        if not stat.S_ISREG(os.fstat(existing.fileno()).st_mode):
                            gm.fail('已有同名路径不是普通文件。')
                        matches = digest_stream(existing) == digest_stream(source)
                    counts['unchanged' if matches else 'preserved'] += 1
                    if not matches:
                        issues.append({'path': tail, 'status': 'preserved', 'reason': '已有内容与源不同，保留远端版本。'})
        except (gm.MigrationError, OSError, zipfile.BadZipFile) as exc:
            counts['failed'] += 1
            issues.append({'path': tail, 'status': 'failed', 'reason': str(exc)})
    return {key: counts[key] for key in ('added', 'unchanged', 'preserved', 'failed')} | {'issues': issues}


@dataclass(frozen=True)
class Candidate:
    session: Session
    source_id: str
    title: str
    signature: list
    digest: str
    reused: bool


def bind_candidate(session, copy, plan, home, collisions, transform=None):
    tid = copy['id']
    mapped_cwd = Path(copy['cwd'])
    cwd = mapped_cwd
    cwd_note = None
    if not cwd.is_dir() or cwd.resolve() != cwd:
        cwd = Path(plan['root'])
        cwd_note = '来源工作子目录在目标不可用，使用项目根目录。'
    elif source_subpath({'source_cwd': session.source_cwd if clean_string(session.source_cwd, 4096) else None},
                        plan['source']) is None:
        cwd_note = '来源工作目录无法映射，使用项目根目录。'
    with directory_fd(cwd):
        pass

    # The effective cwd can change if a project subdirectory was missing.
    # Maintain the already-approved UUID for this same project and source.
    key = {'source': session.source_id, 'target': tid, 'signature': session.signature,
           'root': plan['root'], 'planned_cwd': copy['cwd']}
    directory = home / INTENTS
    with directory_fd(directory, create=True) as fd:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            gm.fail('V5.3 状态目录必须是当前用户的私有目录。')
    journal = directory / (tid + '.json')
    gm.check_data_path(home, journal)
    record = read_metadata(journal) if os.path.lexists(journal) else None
    # UUID and intent key are based on the original message signature. Only a
    # new copy or a journal created with that translation may use new links.
    if transform is not None and (record is None or isinstance(record, dict) and 'image_signature' in record):
        session = transform(session)
    if record is not None and isinstance(record, dict) and record.get('image_signature', session.signature) != session.signature:
        gm.fail('图片签名与上次创建的副本不符，已保留其内容。请改用补图入口。')
    if record is None:
        if tid in collisions:
            gm.fail('生成的复制 UUID 已存在，无法确认其属于本次迁移。')
        relative, contents = history53.render_rollout(session, tid, str(cwd))
        record = {'format': 'gpt-migration-ssh-intent/v53', 'key': key, 'cwd': str(cwd),
                  'path': relative, 'sha256': hashlib.sha256(contents).hexdigest()}
        if session.signature != key['signature']:
            record['image_signature'] = session.signature
        write_metadata(journal, record)
    if (not isinstance(record, dict) or record.get('format') != 'gpt-migration-ssh-intent/v53'
            or record.get('key') != key or record.get('cwd') not in (str(mapped_cwd), plan['root'])
            or not isinstance(record.get('sha256'), str) or not HASH.fullmatch(record['sha256'])):
        gm.fail('V5.3 UUID 归属记录与当前来源或目标不符。')
    cwd = Path(record['cwd'])
    relative = gm.safe_member(record.get('path'))
    match = cli.NAME.fullmatch(relative.name)
    if not match or match.group(2) != tid or relative.parts != ('sessions', *match.group(1).split('-'), relative.name):
        gm.fail('V5.3 UUID 记录指向非标准会话日志。')
    path = home.joinpath(*relative.parts)
    gm.check_data_path(home, path)
    with directory_fd(cwd):
        pass
    paths = collisions.get(tid, ())
    if any(other != path for other in paths if other is not None):
        gm.fail('发现复制 UUID 同时存在于其他远端日志。')
    reused = os.path.lexists(path)
    if reused:
        if not path.is_file() or path.stat().st_nlink != 1 or gm.file_digest(path) != record['sha256']:
            gm.fail('之前恢复的会话文件已有修改，已保留其内容。')
    else:
        if tid in collisions:
            gm.fail('复制 UUID 已被远端索引使用，但本次恢复日志缺失。')
        expected_relative, contents = history53.render_rollout(session, tid, str(cwd))
        if expected_relative != record['path'] or hashlib.sha256(contents).hexdigest() != record['sha256']:
            gm.fail('未完成的恢复记录与当前生成的历史不一致。')
        with directory_fd(path.parent, create=True) as fd:
            publish(fd, path.name, BytesIO(contents), 0o600)
    if cwd != mapped_cwd:
        cwd_note = '来源工作子目录在恢复时不可用，使用项目根目录。'
    return Candidate(Session(tid, str(cwd), path), session.source_id, session.title,
                     session.signature, record['sha256'], reused), cwd_note


def collision_index(home, work):
    paths = defaultdict(set)
    for tid in cli.existing_ids(home, work):
        paths[tid].add(None)
    for path in cli.iter_rollouts(home):
        for tid in cli.ANY_ID.findall(path.name):
            paths[tid.lower()].add(path)
    return paths


def check_physical(candidate, home, root, project):
    session = candidate.session
    persisted, pid, _ = indexed_session(home, root, session.id)
    if persisted != session or pid != project or gm.file_digest(session.path) != candidate.digest:
        raise VerificationError('重启后，会话日志、项目归属或文件内容未通过核对。')


def project_for_root(server, root):
    projects = projects_by_id(server)
    matching = {pid: paths for pid, paths in projects.items() if any(path.resolve() == root for path in paths)}
    if matching and (len(matching) != 1 or list(matching.values())[0] != [root]):
        raise VerificationError('实际目录匹配多个远端项目或多根项目，请核对目标。')
    return next(iter(matching), None)


def attach(server, candidate, root, name, project):
    session = candidate.session
    thread = server.request('thread/read', {'threadId': session.id, 'includeTurns': False}).get('thread')
    if not same_thread(thread, session) or 'projectId' not in thread or thread.get('ephemeral', False):
        raise VerificationError('远端会话元数据不符合恢复记录。')
    if thread['projectId'] not in (None, project):
        raise VerificationError('复制会话已属于其他远端项目。')
    if history_signature(server, session, thread['projectId']) != candidate.signature:
        raise VerificationError('远端消息的顺序、数量或摘要与来源不一致。')
    if project is None:
        check_processes(exclude=(server.process.pid,))
        key = 'gpt-migration-ssh-v1:' + hashlib.sha256(os.fsencode(root)).hexdigest()
        result = server.request('project/import', {
            'name': name, 'roots': [{'path': str(root)}],
            'threads': [session.id], 'idempotencyKey': key,
        })
        project, paths = read_project(result.get('project'))
        if not thread_id(project) or paths != [root]:
            raise VerificationError('远端项目根目录或 UUID 与请求不符。')
    elif thread['projectId'] is None:
        check_processes(exclude=(server.process.pid,))
        result = server.request('thread/metadata/update', {'threadId': session.id, 'projectId': project})
        updated = result.get('thread')
        if not same_thread(updated, session) or updated.get('projectId') != project:
            raise VerificationError('远端没有确认会话的项目归属。')
    return project


def update_status(status, error):
    status['status'] = 'failed'
    status['reason'] = ' '.join(filter(None, (status['reason'], str(error))))


def restore_title(server, candidate, project, status):
    if candidate.reused or candidate.title == candidate.source_id or not clean_string(candidate.title, 512):
        return
    try:
        thread = read_thread(server, candidate.session, project)
        if thread.get('name'):
            return
        check_processes(exclude=(server.process.pid,))
        server.request('thread/name/set', {'threadId': candidate.session.id, 'name': candidate.title})
        status['title_restored'] = False
    except VerificationError as exc:
        status['reason'] = ' '.join(filter(None, (status['reason'], '标题恢复未确认。', str(exc))))


def app_server(identity, home, work):
    check_processes()
    if file_identity(Path(identity['codex'])) != identity['codex_executable']:
        raise VerificationError('Codex 可执行文件在预检后发生变化。')
    return AppServer(identity['codex'], home, work)


def grouped(candidates):
    groups = defaultdict(dict)
    for candidate in candidates:
        groups[candidate.session.cwd][candidate.session.id] = candidate
    return groups


def register(candidates, statuses, identity, home, root, name, work):
    project = None
    attached = []
    try:
        with app_server(identity, home, work) as server:
            project = project_for_root(server, root)
            for cwd, expected in grouped(candidates).items():
                try:
                    indexed = list_threads(server, cwd, True, expected)
                    if any(not same_thread(indexed.get(tid), candidate.session)
                           for tid, candidate in expected.items()):
                        list_threads(server, cwd, False, expected)
                        indexed = list_threads(server, cwd, True, expected)
                except ERRORS as exc:
                    for candidate in expected.values():
                        update_status(statuses[candidate.source_id], exc)
                    continue
                for tid, candidate in expected.items():
                    try:
                        if not same_thread(indexed.get(tid), candidate.session):
                            raise VerificationError('远端持久化列表未返回独立导入的会话。')
                        project = attach(server, candidate, root, name, project)
                        attached.append(candidate)
                        restore_title(server, candidate, project, statuses[candidate.source_id])
                    except ERRORS as exc:
                        update_status(statuses[candidate.source_id], exc)
                        if project is None:
                            # A project request can succeed before its reply is lost.
                            with suppress(*ERRORS):
                                project = project_for_root(server, root)
    except ERRORS as exc:
        for candidate in candidates:
            if candidate not in attached:
                update_status(statuses[candidate.source_id], exc)
    return project, attached


def verify_after_restart(candidates, statuses, identity, home, root, project, host, work):
    receipts = []
    try:
        with app_server(identity, home, work) as server:
            actual = read_project(server.request('project/read', {'projectId': project}).get('project'))
            if actual != (project, [root]) or project_for_root(server, root) != project:
                raise VerificationError('重启后未找到具有准确根目录的唯一远端项目。')
            for cwd, expected in grouped(candidates).items():
                try:
                    listed = list_threads(server, cwd, True, expected, projectId=project)
                except ERRORS as exc:
                    for candidate in expected.values():
                        update_status(statuses[candidate.source_id], exc)
                    continue
                for tid, candidate in expected.items():
                    status = statuses[candidate.source_id]
                    session = candidate.session
                    try:
                        if not same_thread(listed.get(tid), session) or listed[tid].get('projectId') != project:
                            raise VerificationError('重启后项目会话列表中缺少本次复制。')
                        thread = read_thread(server, session, project)
                        if 'title_restored' in status:
                            status['title_restored'] = thread.get('name') == candidate.title
                            if not status['title_restored']:
                                status['reason'] = ' '.join(filter(None, (status['reason'], '重启后未确认原会话标题。')))
                        if history_signature(server, session, project) != candidate.signature:
                            raise VerificationError('重启后消息数量或摘要不符。')
                        check_physical(candidate, home, root, project)
                        receipts.append(receipt_payload({
                            'format': RECEIPT_FORMAT, 'mode': 'copy', 'host_id': host,
                            'remote_path': str(root), 'cwd': session.cwd, 'linux_project_id': project,
                            'source_thread_id': candidate.source_id, 'target_thread_id': tid,
                            'visible_messages': candidate.signature[0],
                        }))
                        status['status'] = 'verified'
                    except ERRORS as exc:
                        update_status(status, exc)
    except ERRORS as exc:
        for candidate in candidates:
            status = statuses[candidate.source_id]
            if status['status'] == 'pending':
                update_status(status, exc)
    return receipts


def recover(z, project, plan, home, processes):
    root = Path(plan['root'])
    result = {'plan': plan, 'sessions': [], 'receipts': [], 'files': {},
              'project_id': None, 'errors': [], 'processes': processes}
    statuses = {}
    for source in project.sessions:
        status = {'source_thread_id': source.source_id, 'source_status': source.status,
                  'status': source.status, 'reason': ' '.join(source.reasons),
                  'target_thread_id': None}
        statuses[source.source_id] = status
        result['sessions'].append(status)
    check_processes()
    result['files'] = merge_files(z, root, project.root_key)
    if not plan['copies']:
        return result
    from image_remote54 import initial_images
    transform = None
    try:
        image_info, transform = initial_images(z, plan)
        if image_info:
            result['images'] = image_info
    except (gm.MigrationError, OSError, ValueError, zipfile.BadZipFile) as exc:
        result['errors'].append('图片收集未完成，可在迁移后单独补图。' + str(exc)[:150])
    with tempfile.TemporaryDirectory(prefix='gpt-ssh-recover53-', dir='/tmp') as work:
        collisions = collision_index(home, Path(work))
        candidates = []
        for source in project.sessions:
            copy = plan['copies'].get(source.source_id)
            if copy is None:
                continue
            status = statuses[source.source_id]
            status.update(status='pending', target_thread_id=copy['id'])
            try:
                check_processes()
                candidate, note = bind_candidate(source, copy, plan, home, collisions, transform)
                candidates.append(candidate)
                status.update(cwd=candidate.session.cwd, cwd_fallback=note is not None,
                              reused=candidate.reused)
                status['reason'] = ' '.join(filter(None, (status['reason'], note)))
            except ERRORS as exc:
                update_status(status, exc)
        if candidates:
            name = clean_string(plan['project_name'], 512) and plan['project_name'] or root.name
            registered, attached = register(candidates, statuses, plan['target'], home, root, name, work)
            result['project_id'] = registered
            if attached:
                result['receipts'] = verify_after_restart(
                    attached, statuses, plan['target'], home, root, registered, plan['host_id'], work
                )
    return result


def trusted_codex(home):
    user_home = Path.home().resolve()
    command_locations = (user_home / '.local/bin/codex', user_home / '.codex/bin/codex', home / 'bin/codex')

    def trusted(candidate):
        try:
            binary = candidate.resolve(strict=True)
            if (not binary.is_relative_to(user_home) and not binary.is_relative_to(home)) or not binary.is_file():
                return None
            if not os.access(binary, os.X_OK):
                return None
            for checked in (binary, *binary.parents):
                info = checked.stat()
                if info.st_uid not in (0, os.getuid()) or stat.S_IMODE(info.st_mode) & 0o022:
                    return None
                if checked in (user_home, home):
                    break
            return binary
        except OSError:
            return None

    for candidate in command_locations:
        if found := trusted(candidate):
            return found
    release_dirs = {path / 'packages/standalone/releases' for path in (home, user_home / '.codex')}
    standalone = {binary for path in release_dirs for entry in path.glob('*/bin/codex')
                  if (binary := trusted(entry)) is not None}
    if len(standalone) == 1:
        return next(iter(standalone))
    if standalone:
        gm.fail('远端 PATH 无 Codex 且发现多个独立安装。请在 SSH shell 的 PATH 中指定要用的 Codex。')
    gm.fail('远端 PATH 和标准安装目录中没有可信 Codex。请初始化目标 SSH 用户的 Codex CLI。')


def checked_identity(request):
    if not gm.sys.platform.startswith('linux'):
        gm.fail('批量恢复需运行在目标 Linux SSH 登录环境。')
    value = request.get('codex_home')
    if value is None:
        value = os.environ.get('CODEX_HOME') or str(Path.home().resolve() / '.codex')
    home = canonical_path(str(Path(value).expanduser()))
    with directory_fd(home):
        pass
    if os.path.lexists(home / 'config.toml'):
        gm.check_data_path(home, home / 'config.toml')
        if not (home / 'config.toml').is_file():
            gm.fail('Codex 配置路径不是普通文件。')
    gm.check_storage_layout(home)
    args = SimpleNamespace(codex_home=home)
    if shutil.which('codex'):
        return home, target_context(args)
    identity = target_context(args, require_cli=False)
    if home.stat().st_uid != os.getuid():
        gm.fail('目标 CODEX_HOME 不属于当前 SSH 用户。')
    for path in home.glob('state_*.sqlite*'):
        gm.check_data_path(home, path)
        if not path.is_file():
            gm.fail('Codex 状态库路径不是普通文件。')
    executable = trusted_codex(home)
    identity.update(codex=str(executable), codex_executable=file_identity(executable))
    print(f'使用发现的远端 Codex：{executable}')
    return home, identity


def run(request, bundle=None):
    """Probe metadata only, or apply an approved plan to an uploaded ZIP."""
    if (not isinstance(request, dict) or not remote_host(request.get('host_id'))
            or type(request.get('dry_run')) is not bool):
        gm.fail('SSH 迁移请求缺少有效的 hostId 或预检选项。')
    if request.get('operation') == 'ssh-images/v54':
        from image_remote54 import run as repair_images
        return repair_images(request, bundle)
    source = validate_source(request.get('source'))
    home, identity = checked_identity(request)
    plan = build_plan(request, home, identity, source)
    if request['dry_run']:
        if bundle is not None:
            gm.fail('预检只接收源项目摘要。')
        return {'plan': plan, 'sessions': [], 'receipts': [], 'files': {}, 'project_id': None,
                'errors': [], 'processes': check_processes(stop=False)}
    if bundle is None or request.get('approved_plan') != plan:
        gm.fail('正式操作需要与当前远端和源信息一致的已确认预检。')
    if source['zip_sha256'] is None and source['package_digest'] is None:
        gm.fail('已确认的预检必须包含源迁移包摘要。')
    with lock_home(home):
        checked_home, current = checked_identity(request)
        if checked_home != home or build_plan(request, home, current, source) != plan:
            gm.fail('确认后项目、Codex 环境或目标目录发生变化，请重新预检。')
        check_processes()
        package = Path(bundle)
        if gm.is_link_or_reparse(package) or not package.is_file():
            gm.fail('远端收到的迁移包不是普通文件。')
        with package.open('rb') as stream:
            before = os.fstat(stream.fileno())
            exact = digest_stream(stream) if source['zip_sha256'] is not None else None
            with zipfile.ZipFile(stream) as z:
                gm.validate_zip(z, windows_target=False)
                if any(item.filename.casefold().startswith('review-only/') for item in z.infolist()):
                    gm.fail('迁移包含仅供审阅的配置，请从源端重新导出项目包。')
                digest = package_digest(z) if source['package_digest'] is not None else None
                if exact != source['zip_sha256'] or digest != source['package_digest']:
                    gm.fail('远端收到的 ZIP 与确认预检所用的源迁移包不一致。')
                project = history53.load_bundle(z, project_id=source['project_id'])
                if source_metadata(project, exact, digest) != source:
                    gm.fail('远端 ZIP 的项目或会话信息与确认过的预检不一致。')
                after = os.fstat(stream.fileno())
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                        after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    gm.fail('ZIP 在检查期间发生变化，请重新传输。')
                return recover(z, project, plan, home, [])
