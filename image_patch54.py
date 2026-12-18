"""Verify and repair only the V5.3-generated prefix of a Linux rollout."""
from contextlib import contextmanager
import ctypes
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Callable, Optional, Tuple

import gpt_migrate as gm
import remote53
from ssh_receipt import METADATA_LIMIT, encode, strict_json, thread_id


BACKUPS = '.gpt-migration-image-patch-v54'
FORMAT = 'gpt-migration-image-patch/v54'
HASH = re.compile(r'[0-9a-f]{64}\Z')
TRANSACTION = re.compile(r'\d{8}T\d{12}Z-[0-9a-f]{16}\Z')
CHUNK = 1024 * 1024


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _directory_identity(fd):
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino]


def _checked(info, private=False):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or (private and info.st_mode & 0o077)):
        gm.fail('会话日志或补图备份必须是当前用户独占的普通文件。')
    return info


@contextmanager
def _private_dir(parent, name, *, create=False):
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        else:
            os.fsync(parent)
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            gm.fail('补图备份目录必须属于当前用户，并只允许该用户访问。')
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _read(parent, name, *, private=False):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, 'rb') as stream:
        info = _checked(os.fstat(fd), private=private)
        yield stream, info
        if _identity(_checked(os.fstat(fd), private=private)) != _identity(info):
            gm.fail('读取期间会话日志或补图备份已变化。')


def _path_key(home, path, tid):
    if (not thread_id(tid) or not home.is_absolute() or home.anchor != '/'
            or '..' in home.parts or '..' in path.parts or not path.is_relative_to(home)
            or path == home):
        gm.fail('补图会话 UUID 或日志路径无效。')
    return str(path.relative_to(home))


def _hash_text(value):
    return isinstance(value, str) and HASH.fullmatch(value) is not None


def _format_error():
    gm.fail('已核对的 V5.3 历史前缀结构不受支持，或其镜像消息不一致。')


def _parse(raw):
    try:
        row = strict_json(raw.decode('utf-8'))
    except ValueError:
        _format_error()
    if (not isinstance(row, dict) or set(row) != {'timestamp', 'type', 'payload'}
            or not isinstance(row['timestamp'], str) or not isinstance(row['payload'], dict)):
        _format_error()
    return row


def _render(row):
    return (json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')


def _rewrite_prefix(prefix, tid, rewrite):
    # Split on the JSONL LF byte only. Unicode line separators can occur in a message.
    lines = prefix.split(b'\n')
    if not lines or lines.pop() != b'':
        _format_error()
    rows = [_parse(line) for line in lines]
    if not rows:
        _format_error()
    meta = rows[0]['payload']
    if (rows[0]['type'] != 'session_meta' or meta.get('id') != tid
            or meta.get('history_mode') != 'legacy' or len(rows) < 5
            or any(row['timestamp'] != rows[0]['timestamp'] for row in rows)):
        _format_error()

    # Assemble the render_rollout message pairs before invoking the callback.
    messages = []
    turns = []
    i = 1
    has_user = False
    while i < len(rows):
        start = rows[i]
        started = start['payload']
        turn = started.get('turn_id')
        if (start['type'] != 'event_msg' or started.get('type') != 'task_started'
                or not thread_id(turn)):
            _format_error()
        i += 1
        left = len(messages)
        last_agent = None
        while i < len(rows) and rows[i]['type'] == 'response_item':
            response = rows[i]['payload']
            role = response.get('role')
            content = response.get('content')
            if (response.get('type') != 'message' or role not in ('user', 'assistant')
                    or not isinstance(content, list) or len(content) != 1
                    or not isinstance(content[0], dict) or i + 1 >= len(rows)):
                _format_error()
            part = content[0]
            mirror = rows[i + 1]['payload']
            user = role == 'user'
            if (part.get('type') != ('input_text' if user else 'output_text')
                    or not isinstance(part.get('text'), str) or rows[i + 1]['type'] != 'event_msg'
                    or mirror.get('type') != ('user_message' if user else 'agent_message')
                    or mirror.get('message') != part['text']):
                _format_error()
            has_user |= user
            if not user:
                last_agent = i
            messages.append(i)
            i += 2
        if i >= len(rows) or left == len(messages):
            _format_error()
        complete = rows[i]['payload']
        expected = rows[last_agent]['payload']['content'][0]['text'] if last_agent is not None else None
        if (rows[i]['type'] != 'event_msg' or complete.get('type') != 'task_complete'
                or complete.get('turn_id') != turn or 'last_agent_message' not in complete
                or complete['last_agent_message'] != expected):
            _format_error()
        if last_agent is not None:
            turns.append((i, last_agent))
        i += 1
    if not has_user:
        _format_error()

    changed = 0
    for i in messages:
        part = rows[i]['payload']['content'][0]
        new = rewrite(part['text'])
        if not isinstance(new, str):
            gm.fail('补图消息转换结果无效。')
        if new != part['text']:
            part['text'] = new
            rows[i + 1]['payload']['message'] = new
            lines[i] = _render(rows[i])[:-1]
            lines[i + 1] = _render(rows[i + 1])[:-1]
            changed += 1
    for i, last_agent in turns:
        complete = rows[i]['payload']
        text = rows[last_agent]['payload']['content'][0]['text']
        if complete['last_agent_message'] != text:
            complete['last_agent_message'] = text
            lines[i] = _render(rows[i])[:-1]
    return (b'\n'.join(lines) + b'\n' if changed else prefix), changed


def _hash_file(stream, prefix_bytes, output=None):
    """Return the prefix, whole-file and suffix digests from one snapshot."""
    whole = hashlib.sha256()
    prefix = hashlib.sha256()
    suffix = hashlib.sha256()
    left = prefix_bytes
    for data in iter(lambda: stream.read(CHUNK), b''):
        whole.update(data)
        limit = min(left, len(data))
        prefix.update(data[:limit])
        suffix.update(data[limit:])
        left -= limit
        if output is not None:
            output.write(data)
    return prefix.hexdigest(), whole.hexdigest(), suffix.hexdigest()


def _valid_plan(plan, tid, key):
    return (isinstance(plan, dict) and plan.get('format') == FORMAT
            and plan.get('id') == tid and plan.get('path') == key
            and all(_hash_text(plan.get(k)) for k in (
                'before', 'after', 'prefix_before', 'prefix_after', 'original', 'suffix_hash'))
            and all(type(plan.get(k)) is int and plan[k] >= 0 for k in (
                'prefix_bytes', 'new_prefix_bytes', 'suffix_bytes', 'changed'))
            and plan['prefix_bytes'] > 0 and plan['new_prefix_bytes'] > 0
            and all(isinstance(plan.get(k), list) and len(plan[k]) == length
                    and all(type(n) is int for n in plan[k])
                    for k, length in (('identity', 5), ('parent', 2)))
            and plan['identity'][2] == plan['prefix_bytes'] + plan['suffix_bytes'])


def _verified_backup(transaction, record):
    # EXCHANGE changes ctime. The original inode and all bytes must still agree.
    expected = (record['prefix_before'], record['before'], record['suffix_hash'])
    with _read(transaction, 'retained.jsonl') as (retained, info):
        if _identity(info)[:4] != record['identity'][:4]:
            return False
        if _hash_file(retained, record['prefix_bytes']) != expected:
            return False
    with _read(transaction, 'original.jsonl', private=True) as (original, info):
        return (info.st_size == record['identity'][2]
                and _hash_file(original, record['prefix_bytes']) == expected)


def _repair_hashes(home_fd, tid, key, original_hash):
    """Accept only transitions whose private backups prove an actual exchange."""
    trusted = {original_hash}
    try:
        with _private_dir(home_fd, BACKUPS) as root, _private_dir(root, tid) as directory:
            records = []
            for name in sorted(os.listdir(directory)):
                if not TRANSACTION.fullmatch(name):
                    continue
                with _private_dir(directory, name) as transaction:
                    try:
                        with _read(transaction, 'repair.json', private=True) as (stream, _):
                            raw = stream.read(METADATA_LIMIT + 1)
                    except FileNotFoundError:
                        continue  # An interrupted staging operation published no transition.
                    try:
                        record = strict_json(raw) if len(raw) <= METADATA_LIMIT else None
                    except ValueError:
                        gm.fail('补图备份中的校验记录无效。')
                    if not _valid_plan(record, tid, key) or record['original'] != original_hash:
                        gm.fail('补图备份中的校验记录不属于此迁移会话。')
                    records.append((name, record))
            pending = records
            while pending:
                next_pending = []
                for name, record in pending:
                    if record['prefix_after'] in trusted:
                        continue
                    if record['prefix_before'] not in trusted:
                        next_pending.append((name, record))
                        continue
                    try:
                        with _private_dir(directory, name) as transaction:
                            valid = _verified_backup(transaction, record)
                    except FileNotFoundError:
                        continue
                    if valid:
                        trusted.add(record['prefix_after'])
                if len(next_pending) == len(pending):
                    break
                pending = next_pending
    except FileNotFoundError:
        # An absent backup chain leaves only the untouched V5.3 hash trusted.
        return {original_hash}
    return trusted


def _prefix_end(stream, hashes):
    digest = hashlib.sha256()
    position = 0
    for line in stream:
        if not line.endswith(b'\n'):
            break
        digest.update(line)
        position += len(line)
        value = digest.hexdigest()
        if value in hashes:
            return position, value
    gm.fail('会话日志中找不到完整且已核对的 V5.3 迁移前缀。')


def _check_live(parent_fd, path, expected):
    with remote53.directory_fd(path.parent) as current_parent:
        if _directory_identity(current_parent) != _directory_identity(parent_fd):
            gm.fail('会话日志目录已变化。')
    info = _checked(os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False))
    if _identity(info) != expected:
        gm.fail('会话日志已变化，请重新预检。')


def prepare(home: Path, path: Path, tid: str, original_hash: str,
            rewrite: Callable[[str], str]) -> Tuple[dict, Optional[bytes]]:
    """Read the rollout and construct a repair. Keep appended bytes opaque."""
    key = _path_key(home, path, tid)
    if not _hash_text(original_hash):
        gm.fail('V5.3 原始会话前缀摘要无效。')
    with remote53.directory_fd(home) as home_fd, remote53.directory_fd(path.parent) as parent_fd:
        with _read(parent_fd, path.name) as (stream, info):
            hashes = _repair_hashes(home_fd, tid, key, original_hash)
            prefix_bytes, prefix_before = _prefix_end(stream, hashes)
            stream.seek(0)
            prefix = stream.read(prefix_bytes)
            if _digest(prefix) != prefix_before:
                gm.fail('读取期间会话历史前缀已变化。')
            new_prefix, changed = _rewrite_prefix(prefix, tid, rewrite)
            before = hashlib.sha256(prefix)
            after = hashlib.sha256(new_prefix)
            suffix_hash = hashlib.sha256()
            output = BytesIO() if changed else None
            if output is not None:
                output.write(new_prefix)
            suffix_bytes = 0
            for data in iter(lambda: stream.read(CHUNK), b''):
                before.update(data)
                after.update(data)
                suffix_hash.update(data)
                suffix_bytes += len(data)
                if output is not None:
                    output.write(data)
            identity = _identity(info)
            _check_live(parent_fd, path, identity)
        plan = dict(format=FORMAT, id=tid, path=key, original=original_hash,
                    before=before.hexdigest(), after=after.hexdigest(), changed=changed,
                    prefix_before=prefix_before, prefix_after=_digest(new_prefix),
                    prefix_bytes=prefix_bytes, new_prefix_bytes=len(new_prefix),
                    suffix_bytes=suffix_bytes, suffix_hash=suffix_hash.hexdigest(),
                    identity=identity, parent=_directory_identity(parent_fd))
        return plan, output.getvalue() if output is not None else None


@contextmanager
def _write(parent, name, *, mode=0o600, group=None):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(name, flags, 0o600, dir_fd=parent)
    with os.fdopen(fd, 'wb') as output:
        if group is not None and os.fstat(fd).st_gid != group:
            os.fchown(fd, -1, group)
        os.fchmod(fd, mode)
        yield output
        output.flush()
        os.fsync(fd)


@lru_cache(maxsize=1)
def _rename_exchange():
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError:
        gm.fail('目标 Linux 不提供安全交换所需的 renameat2，无法执行补图。')
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    return rename


def _exchange(first_fd, first, second_fd, second):
    if _rename_exchange()(first_fd, os.fsencode(first), second_fd, os.fsencode(second), 2):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _discard_staging(directory, name):
    with _private_dir(directory, name) as transaction:
        for filename in ('repair.json', 'repair.pending', 'original.jsonl', 'retained.jsonl'):
            try:
                os.unlink(filename, dir_fd=transaction)
            except FileNotFoundError:
                pass
    os.rmdir(name, dir_fd=directory)
    os.fsync(directory)


def install(home: Path, path: Path, tid: str, plan: dict, updated: bytes,
            guard: Callable[[], None]) -> str:
    """Publish a checked repair via Linux RENAME_EXCHANGE, retaining both prior copies."""
    key = _path_key(home, path, tid)
    if not _valid_plan(plan, tid, key) or not plan['changed'] or not isinstance(updated, bytes):
        gm.fail('补图执行所需的预检数据无效。')
    new_end = plan['new_prefix_bytes']
    if (len(updated) != new_end + plan['suffix_bytes'] or _digest(updated) != plan['after']
            or _digest(memoryview(updated)[:new_end]) != plan['prefix_after']
            or _digest(memoryview(updated)[new_end:]) != plan['suffix_hash']):
        gm.fail('待写入的会话数据与补图预检不一致。')

    with remote53.directory_fd(home) as home_fd, remote53.directory_fd(path.parent) as parent_fd:
        if _directory_identity(parent_fd) != plan['parent']:
            gm.fail('会话日志目录已变化，请重新预检。')
        _check_live(parent_fd, path, plan['identity'])
        if plan['prefix_before'] not in _repair_hashes(home_fd, tid, key, plan['original']):
            gm.fail('补图预检所用的历史校验记录已变化。')
        with _private_dir(home_fd, BACKUPS, create=True) as root, _private_dir(root, tid, create=True) as directory:
            name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ-') + secrets.token_hex(8)
            os.mkdir(name, 0o700, dir_fd=directory)
            backup_dir = home / BACKUPS / tid / name
            attempted = False
            try:
                os.fsync(directory)
                with _private_dir(directory, name) as transaction:
                    with _read(parent_fd, path.name) as (old, info):
                        if _identity(info) != plan['identity']:
                            gm.fail('会话日志已变化，请重新预检。')
                        expected_before = (plan['prefix_before'], plan['before'], plan['suffix_hash'])
                        with _write(transaction, 'original.jsonl') as backup:
                            if _hash_file(old, plan['prefix_bytes'], output=backup) != expected_before:
                                gm.fail('会话日志内容与补图预检不一致。')
                    with _write(transaction, 'retained.jsonl', mode=info.st_mode & 0o777, group=info.st_gid) as output:
                        output.write(updated)
                    with _read(transaction, 'original.jsonl', private=True) as (original, info):
                        if _hash_file(original, plan['prefix_bytes']) != expected_before:
                            gm.fail('写入的补图备份未通过校验。')
                        backup_identity = _identity(info)
                    expected_after = (plan['prefix_after'], plan['after'], plan['suffix_hash'])
                    with _read(transaction, 'retained.jsonl') as (replacement, info):
                        if _hash_file(replacement, new_end) != expected_after:
                            gm.fail('暂存的补图日志未通过校验。')
                        staged = _identity(info)
                    with _write(transaction, 'repair.pending') as record:
                        record.write((encode(plan) + '\n').encode('ascii'))
                    os.rename('repair.pending', 'repair.json', src_dir_fd=transaction, dst_dir_fd=transaction)
                    os.fsync(transaction)
                    _rename_exchange()
                    guard()
                    _check_live(transaction, backup_dir / 'original.jsonl', backup_identity)
                    _check_live(transaction, backup_dir / 'retained.jsonl', staged)
                    _check_live(parent_fd, path, plan['identity'])
                    attempted = True
                    _exchange(parent_fd, path.name, transaction, 'retained.jsonl')
                    os.fsync(parent_fd)
                    os.fsync(transaction)
                    if not _verified_backup(transaction, plan):
                        gm.fail('交换时原会话日志有变化。')
                    with _read(parent_fd, path.name) as (current, info):
                        if (_identity(info)[:2] != staged[:2] or info.st_size != len(updated)
                                or _hash_file(current, new_end) != expected_after):
                            gm.fail('写入后的日志或后续聊天内容与补图预检不一致。')
                        _check_live(parent_fd, path, _identity(info))
            except (gm.MigrationError, OSError) as exc:
                if attempted:
                    gm.fail(f'{exc} 请保留现场核对；原始快照和交换保留文件位于 {backup_dir}')
                raise
            finally:
                if not attempted:
                    _discard_staging(directory, name)
            return str(backup_dir / 'original.jsonl')
