"""Metadata shared by the Linux preparation and desktop association steps."""
import json
import os
from pathlib import Path, PurePosixPath
import tempfile

from cli_migration import valid_id
import gpt_migrate as gm


RECEIPT_FORMAT = 'gpt-migration-ssh-sidebar/v1'
METADATA_LIMIT = 64 * 1024


def clean_string(value, max_length=512):
    return (isinstance(value, str) and 0 < len(value) <= max_length
            and value == value.strip() and value.isprintable())


def posix_absolute(value):
    if not clean_string(value, 4096) or not value.startswith('/') or value.startswith('//'):
        return False
    path = PurePosixPath(value)
    return str(path) == value and value != '/' and '..' not in path.parts


def remote_host(value):
    return clean_string(value) and value != 'local' and not value.startswith('local:')


def thread_id(value):
    return valid_id(value) and value == value.lower()


def encode(data):
    return json.dumps(data, ensure_ascii=True, separators=(',', ':'), sort_keys=True)


def strict_json(raw):
    def pairs(items):
        obj = {}
        for key, value in items:
            if key in obj:
                raise ValueError('JSON 对象含重复字段。')
            obj[key] = value
        return obj

    def constant(_):
        raise ValueError('JSON 不能包含非有限数值。')

    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    except RecursionError as exc:
        raise ValueError('JSON 嵌套层数过多。') from exc


def metadata_path(path):
    original = path.expanduser().absolute()
    if os.path.lexists(original) and (gm.is_link_or_reparse(original) or not original.is_file()):
        gm.fail(f'元数据路径必须为普通文件：{original}')
    return original.parent.resolve() / original.name


def read_metadata(path):
    if gm.is_link_or_reparse(path) or not path.is_file():
        gm.fail(f'找不到普通元数据文件：{path}')
    with path.open('rb') as stream:
        raw = stream.read(METADATA_LIMIT + 1)
    if len(raw) > METADATA_LIMIT:
        gm.fail('元数据文件过大。请选择工具生成的收据或回滚记录。')
    return strict_json(raw)


def write_metadata(path, data, *, replace=False):
    # Publish a complete file. A failed or repeated operation cannot replace an
    # existing receipt. Updates are only used for a pending record we own.
    fd, temporary_name = tempfile.mkstemp(prefix='.gpt-ssh-', dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, 'w', encoding='ascii', newline='\n') as stream:
            stream.write(encode(data) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
        if os.name != 'nt':
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def receipt_payload(data):
    fields = {
        'format', 'mode', 'host_id', 'remote_path', 'cwd', 'linux_project_id',
        'source_thread_id', 'target_thread_id', 'visible_messages',
    }
    if (not isinstance(data, dict) or set(data) != fields or data['format'] != RECEIPT_FORMAT
            or data['mode'] not in ('copy', 'transfer')
            or not remote_host(data['host_id']) or not posix_absolute(data['remote_path'])
            or not posix_absolute(data['cwd']) or not thread_id(data['linux_project_id'])
            or not thread_id(data['source_thread_id']) or not thread_id(data['target_thread_id'])
            or type(data['visible_messages']) is not int or data['visible_messages'] < 1):
        gm.fail('SSH 收据格式或字段不符。请使用当前版本在 Linux 端生成的收据。')
    if not PurePosixPath(data['cwd']).is_relative_to(PurePosixPath(data['remote_path'])):
        gm.fail('收据中的会话工作目录不属于远端项目。')
    if (data['source_thread_id'] != data['target_thread_id']) != (data['mode'] == 'copy'):
        gm.fail('SSH 收据中的会话 UUID 与复制或转移模式不符。')
    return data
