"""Collect image bytes referenced by an ordinary conversation in a migration ZIP."""

import base64
from contextlib import nullcontext
import binascii
import hashlib
import html
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
import struct
import unicodedata
from collections import defaultdict
from urllib.parse import unquote
import zipfile
import zlib

import gpt_migrate as gm
import history53


MAX_IMAGE = 24 * 1024 * 1024
MAX_TOTAL = 128 * 1024 * 1024
MAX_REFS = 2048
MAX_PATH = 4096
MAX_ENTRIES = 100_000
MAX_PIXELS = 40_000_000
SUFFIXES = {'.png', '.jpg', '.jpeg', '.gif', '.webp'}
MISSING = '未找到引用的图片'
INVALID = '图片格式无效、文件不安全或超过大小限制'
AMBIGUOUS = '存在多个同名图片'
LIMIT = '图片总大小超过限制'
FOREIGN_THREAD = '引用属于其他会话的生成图片'
_DATA = re.compile(r'data:image/(png|jpe?g|gif|webp);base64,', re.I)
_DRIVE = re.compile(r'^[A-Za-z]:[/\\]')
_WINDOWS_SEPARATORS = re.compile(r'(?:sandbox:)?(?:file:(?://(?:localhost)?/|/)?)?[A-Za-z]:\\', re.I)
_SCHEME = re.compile(r'^[A-Za-z][A-Za-z\d+.-]*:')
_ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I)
_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')
_QUOTE = re.compile(r'^(?: {0,3}> ?)+')
_LIST = re.compile(r'^ {0,3}(?:[*+-]|[0-9]{1,9}[.)])[ \t]+')
_TICK = re.compile(r'`+')
_MARKDOWN_ESCAPE = re.compile(r'\\([ ()<>!"\x27\[\]`#])')
_IMAGE_PARTS = ('image', 'localImage', 'local_image', 'input_image', 'output_image', 'image_url')
_MESSAGE_ITEMS = ('userMessage', 'user_message', 'UserMessage', 'agentMessage', 'agent_message',
                  'AgentMessage', 'assistantMessage')
_GENERATED_ITEMS = ('imageGeneration', 'image_generation', 'imageView', 'image_view')
_ARCHIVE_LIMITS = {
    'manifest.json': 4 * 1024 * 1024,
    'migration/state.json': 32 * 1024 * 1024,
    'migration/history.json': 128 * 1024 * 1024,
}


def _decode_path(raw):
    if not isinstance(raw, str) or not 0 < len(raw) <= MAX_PATH:
        return ''
    value = raw[1:-1] if raw.startswith('<') and raw.endswith('>') else raw
    if not _WINDOWS_SEPARATORS.match(value):
        value = _MARKDOWN_ESCAPE.sub(r'\1', value)
    value = html.unescape(value)
    try:
        value = unquote(value, errors='strict')
        value.encode('utf-8')
    except UnicodeError:
        return ''
    if value.lower().startswith('sandbox:'):
        value = value[len('sandbox:'):]
    if value.lower().startswith('file:'):
        value = value[len('file:'):]
        if value.lower().startswith('//localhost/'):
            value = value[len('//localhost'):]
        elif value.startswith('///'):
            value = value[2:]
        if re.match(r'^/[A-Za-z]:[/\\]', value):
            value = value[1:]
    if (not value or value.startswith(('//', '\\\\', '\\?'))
            or (_SCHEME.match(value) and not _DRIVE.match(value))
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        return ''
    value = value.replace('\\', '/')
    path = value[2:] if _DRIVE.match(value) else value
    if '..' in path.split('/') or any(char in '<>:"|?*' for char in path):
        return ''
    return value


def _safe_name(name):
    if not name or len(name.encode('utf-8')) > 240 or name != name.strip(' .'):
        return False
    if any(ord(char) < 32 or ord(char) == 127 or char in '<>:"/\\|?*' for char in name):
        return False
    return (name.split('.')[0].upper() not in gm.RESERVED
            and PurePosixPath(name).suffix.lower() in SUFFIXES)


def basename(raw):
    """Return the portable image basename of a local reference, or an empty string."""
    name = PurePosixPath(_decode_path(raw)).name
    return name if _safe_name(name) else ''


def _escaped(text, index):
    start = index
    while start and text[start - 1] == '\\':
        start -= 1
    return (index - start) % 2


def _markdown_blocks(text):
    """Yield text spans outside fenced and indented code blocks."""
    offset = start = 0
    fence = None
    for line in text.splitlines(keepends=True):
        content = _LIST.sub('', _QUOTE.sub('', line, count=1), count=1)
        match = _FENCE.match(content)
        if fence:
            if match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not match[2].strip():
                fence = None
            start = offset + len(line)
        elif match or content.startswith(('    ', '\t')):
            if start < offset:
                yield start, offset
            if match:
                fence = match[1]
            start = offset + len(line)
        offset += len(line)
    if start < offset:
        yield start, offset


def _code_spans(text, start, end):
    ticks = [match for match in _TICK.finditer(text, start, end) if not _escaped(text, match.start())]
    next_ticks = {}
    for match in reversed(ticks):
        size = match.end() - match.start()
        following = next_ticks.get(size)
        next_ticks[size] = match
        if following:
            next_ticks[match.start(), size] = following
    resume = start
    for match in ticks:
        size = match.end() - match.start()
        following = next_ticks.get((match.start(), size))
        if match.start() >= resume and following:
            yield resume, match.start()
            resume = following.end()
    yield resume, end


def _ending(text, start, end, opening, closing, escapes=True):
    depth = 0
    for index in range(start, end):
        char = text[index]
        if char in '\r\n':
            return None
        if char not in (opening, closing) or (escapes and _escaped(text, index)):
            continue
        if char == opening:
            depth += 1
        elif depth:
            depth -= 1
        else:
            return index
    return None


def _target(text, start, end):
    alt_end = _ending(text, start + 2, min(end, start + 512), '[', ']')
    if alt_end is None or text[alt_end + 1:alt_end + 2] != '(':
        return None
    # Real paths with spaces occur in older desktop histories. A quoted title
    # following an image-like destination is still kept outside the replacement.
    start = alt_end + 2
    while start < end and text[start] in ' \t':
        start += 1
    inline_start = start + (text[start:start + 1] == '<')
    maximum = MAX_IMAGE * 4 // 3 + 256 if _DATA.match(text, inline_start) else MAX_PATH + 512
    end = min(end, start + maximum)
    if text[start:start + 1] == '<':
        finish = text.find('>', start + 1, end)
        if finish < 0 or not re.match(r'''[ \t]*(?:(?:"[^"\r\n]*"|'[^'\r\n]*'|\([^\r\n]*?\))[ \t]*)?\)''',
                                     text[finish + 1:end]):
            return None
        return start + 1, finish
    windows = bool(_WINDOWS_SEPARATORS.match(text, start))
    finish = _ending(text, start, end, '(', ')', escapes=not windows)
    if finish is None:
        return None
    raw = text[start:finish].rstrip(' \t')
    title = re.search(r'''[ \t]+(?:"[^"\r\n]*"|'[^'\r\n]*'|\([^\r\n]*\))$''', raw)
    if title and (basename(raw[:title.start()]) or _DATA.match(raw)):
        raw = raw[:title.start()]
    return start, start + len(raw)


def links(text):
    """Yield start, end and original destination for local Markdown images."""
    if not isinstance(text, str) or '![' not in text:
        return
    for block_start, block_end in _markdown_blocks(text):
        for start, end in _code_spans(text, block_start, block_end):
            offset = start
            while offset < end:
                marker = text.find('![', offset, end)
                if marker < 0:
                    break
                offset = marker + 2
                if _escaped(text, marker):
                    continue
                target = _target(text, marker, end)
                if target is None:
                    continue
                first, last = target
                raw = text[first:last]
                if _DATA.match(raw) or basename(raw):
                    yield first, last, raw
                offset = max(offset, last)


def _size_ok(width, height):
    return 0 < width <= MAX_PIXELS and 0 < height <= MAX_PIXELS // width


def _png(data):
    offset, size, color, depth, passes = 8, None, None, None, None
    compressed = []
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], 'big')
        end = offset + 12 + length
        if end > len(data):
            return False
        tag = data[offset + 4:offset + 8]
        body = data[offset + 8:end - 4]
        if zlib.crc32(tag + body) != int.from_bytes(data[end - 4:end], 'big'):
            return False
        if offset == 8:
            if tag != b'IHDR' or length != 13:
                return False
            width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', body)
            depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
            if (not _size_ok(width, height) or depth not in depths.get(color, ())
                    or compression or filtering or interlace not in (0, 1)):
                return False
            size = width, height
            passes = [(0, 0, 1, 1)] if not interlace else [
                (0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
                (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2),
            ]
        elif tag == b'IDAT':
            compressed.append(body)
        elif tag == b'IEND':
            if length or end != len(data) or not compressed:
                return False
            bits = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color] * depth
            expected = 0
            for x, y, xstep, ystep in passes:
                width = max(0, (size[0] - x + xstep - 1) // xstep)
                height = max(0, (size[1] - y + ystep - 1) // ystep)
                if width:
                    expected += height * (1 + (width * bits + 7) // 8)
            return _inflated_size(compressed, expected)
        offset = end
    return False


def _inflated_size(chunks, expected):
    decompressor = zlib.decompressobj()
    actual = 0
    try:
        for chunk in chunks:
            while chunk:
                actual += len(decompressor.decompress(chunk, 256 * 1024))
                if actual > expected or decompressor.unused_data:
                    return False
                chunk = decompressor.unconsumed_tail
    except zlib.error:
        return False
    return decompressor.eof and actual == expected


def _jpeg(data):
    if not data.endswith(b'\xff\xd9'):
        return False
    offset = 2
    dimensions = False
    while offset + 4 <= len(data):
        if data[offset] != 255:
            return False
        while offset < len(data) and data[offset] == 255:
            offset += 1
        if offset + 3 > len(data):
            return False
        marker = data[offset]
        length = int.from_bytes(data[offset + 1:offset + 3], 'big')
        end = offset + 1 + length
        if length < 2 or end > len(data):
            return False
        if marker in (0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf):
            if length < 8:
                return False
            height, width = struct.unpack_from('>HH', data, offset + 4)
            dimensions = _size_ok(width, height)
        if marker == 0xda:
            return dimensions and length >= 6 and end < len(data) - 2
        offset = end
    return False


def _gif(data):
    if len(data) < 14 or not _size_ok(*struct.unpack_from('<HH', data, 6)):
        return False
    offset = 13
    if data[10] & 0x80:
        offset += 3 << (1 + (data[10] & 7))
    image = False
    while offset < len(data):
        kind = data[offset]
        offset += 1
        if kind == 0x3b:
            return image and offset == len(data)
        if kind == 0x21:
            offset += 1
        elif kind == 0x2c:
            if offset + 9 > len(data) or not _size_ok(*struct.unpack_from('<HH', data, offset + 4)):
                return False
            flags = data[offset + 8]
            offset += 9
            if flags & 0x80:
                offset += 3 << (1 + (flags & 7))
            if offset + 1 >= len(data) or not 2 <= data[offset] <= 8 or not data[offset + 1]:
                return False
            image = True
            offset += 1
        else:
            return False
        while offset < len(data) and data[offset]:
            offset += 1 + data[offset]
        offset += 1
    return False


def _webp(data):
    if len(data) < 20 or int.from_bytes(data[4:8], 'little') != len(data) - 8:
        return False
    offset, image = 12, False
    while offset + 8 <= len(data):
        tag = data[offset:offset + 4]
        length = int.from_bytes(data[offset + 4:offset + 8], 'little')
        end = offset + 8 + length
        if end + (length & 1) > len(data):
            return False
        chunk = data[offset + 8:end]
        if tag == b'VP8 ':
            if length < 11 or chunk[3:6] != b'\x9d\x01\x2a':
                return False
            width, height = struct.unpack_from('<HH', chunk, 6)
            image = _size_ok(width & 0x3fff, height & 0x3fff)
        elif tag == b'VP8L':
            if length < 6 or chunk[0] != 0x2f:
                return False
            packed = int.from_bytes(chunk[1:5], 'little')
            image = _size_ok((packed & 0x3fff) + 1, ((packed >> 14) & 0x3fff) + 1) and packed >> 29 == 0
        elif tag == b'VP8X':
            if length != 10 or not _size_ok(int.from_bytes(chunk[4:7], 'little') + 1,
                                            int.from_bytes(chunk[7:10], 'little') + 1):
                return False
        elif tag == b'ANMF':
            image = length > 24 and chunk[16:20] in (b'VP8 ', b'VP8L', b'ALPH')
        offset = end + (length & 1)
    return offset == len(data) and image


def image_ext(data):
    """Identify supported raster images after validating their container."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_IMAGE:
        return ''
    if data.startswith(b'\x89PNG\r\n\x1a\n') and _png(data):
        return '.png'
    if data.startswith(b'\xff\xd8\xff') and _jpeg(data):
        return '.jpg'
    if data.startswith((b'GIF87a', b'GIF89a')) and _gif(data):
        return '.gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP' and _webp(data):
        return '.webp'
    return ''


def inline_image(raw):
    """Decode a supported inline image URI and discard invalid image data."""
    match = _DATA.match(raw) if isinstance(raw, str) else None
    if not match or len(raw) - match.end() > 4 * ((MAX_IMAGE + 2) // 3):
        return b''
    try:
        data = base64.b64decode(raw[match.end():], validate=True)
    except (ValueError, binascii.Error):
        return b''
    extension = '.' + match[1].lower().replace('jpeg', 'jpg')
    return data if image_ext(data) == extension else b''


def _name_key(name):
    return unicodedata.normalize('NFC', name).casefold()


def _plain(path, kind):
    try:
        info = path.lstat()
        if not kind(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            return None
        return info
    except (OSError, ValueError):
        return None


def _plain_directory(path):
    return all(_plain(part, stat.S_ISDIR) for part in (*reversed(path.parents), path))


def _read_disk(path):
    # Open each path component through its verified parent on POSIX. A link
    # swapped in between the directory scan and read must not be followed.
    if not _plain_directory(path.parent):
        return b''
    before = _plain(path, stat.S_ISREG)
    if not before or not 0 < before.st_size <= MAX_IMAGE:
        return b''
    descriptors = []
    fd = None
    try:
        if os.open in os.supports_dir_fd and hasattr(os, 'O_NOFOLLOW'):
            parent = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            descriptors.append(parent)
            for part in path.parts[1:-1]:
                parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                descriptors.append(parent)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        else:
            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0))
        with os.fdopen(fd, 'rb') as handle:
            fd = None
            opened = os.fstat(handle.fileno())
            after = _plain(path, stat.S_ISREG)
            if (not after or not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened)
                    or not os.path.samestat(after, opened) or not _plain_directory(path.parent)
                    or not 0 < opened.st_size <= MAX_IMAGE):
                return b''
            return handle.read(MAX_IMAGE + 1)
    except (OSError, ValueError):
        return b''
    finally:
        if fd is not None:
            os.close(fd)
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _disk_matches(directory, wanted):
    hits = defaultdict(list)
    if directory is None or not wanted:
        return hits, True
    root = Path(directory).absolute()
    if not _plain_directory(root):
        return hits, False
    pending, count, complete = [(root, 0)], 0, True
    while pending:
        parent, depth = pending.pop()
        if not _plain(parent, stat.S_ISDIR):
            complete = False
            continue
        try:
            with os.scandir(parent) as entries:
                for entry in entries:
                    count += 1
                    if count > MAX_ENTRIES:
                        return hits, False
                    path = Path(entry.path)
                    info = entry.stat(follow_symlinks=False)
                    if getattr(info, 'st_file_attributes', 0) & 0x400 or stat.S_ISLNK(info.st_mode):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if depth >= 32:
                            complete = False
                        else:
                            pending.append((path, depth + 1))
                    elif stat.S_ISREG(info.st_mode) and _name_key(entry.name) in wanted:
                        matches = hits[_name_key(entry.name)]
                        if len(matches) < 2:
                            matches.append(path)
        except OSError:
            complete = False
    return hits, complete


def _read_archive(archive, info):
    mode = stat.S_IFMT(info.external_attr >> 16)
    if (info.is_dir() or mode not in (0, stat.S_IFREG) or info.external_attr & 0x400
            or not 0 < info.file_size <= MAX_IMAGE):
        return b''
    try:
        with archive.open(info) as stream:
            return stream.read(MAX_IMAGE + 1)
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, NotImplementedError):
        return b''


def _fill(ref, data, reason, blobs, used):
    suffix = PurePosixPath(ref['name']).suffix.lower().replace('.jpeg', '.jpg')
    if not data or image_ext(data) != suffix:
        ref['reason'] = INVALID
        return used
    digest = hashlib.sha256(data).hexdigest()
    if digest not in blobs:
        if used + len(data) > MAX_TOTAL:
            ref['reason'] = LIMIT
            return used
        blobs[digest] = data
        used += len(data)
    ref.update(sha256=digest, reason=reason)
    return used


def _fill_from_directory(refs, directory, blobs, used):
    root = Path(directory).absolute()
    eligible = []
    for ref in refs:
        if ref['sha256'] or not ref['name'] or ref['reason'] in (LIMIT, AMBIGUOUS, FOREIGN_THREAD):
            continue
        original = _decode_path(ref['ref'])
        generated_thread = _generated_thread(original)
        if generated_thread and generated_thread != ref['source'].lower():
            ref['reason'] = FOREIGN_THREAD
            continue
        exact = _exact_disk_ref(root, original)
        if exact is not None:
            used = _fill(ref, _read_disk(exact), '项目图片目录', blobs, used)
        else:
            eligible.append(ref)
    wanted = {_name_key(ref['name']) for ref in eligible}
    files, complete = _disk_matches(directory, wanted)
    for ref in eligible:
        matches = files[_name_key(ref['name'])]
        if len(matches) > 1:
            ref['reason'] = AMBIGUOUS
        elif not complete:
            ref['reason'] = '无法完整核对项目图片目录'
        elif matches:
            used = _fill(ref, _read_disk(matches[0]), '项目图片目录', blobs, used)
    return used


def _exact_disk_ref(root, original):
    if not original:
        return None
    parts = PurePosixPath(original).parts
    if original.startswith('/') or _DRIVE.match(original):
        markers = [index for index, part in enumerate(parts[:-1]) if _name_key(part) == _name_key(root.name)]
        if len(markers) != 1:
            return None
        parts = parts[markers[0] + 1:]
    candidate = root.joinpath(*parts)
    if _plain_directory(candidate.parent) and _plain(candidate, stat.S_ISREG):
        return candidate
    return None


def from_refs(refs, extra):
    """Match unresolved portable references inside one verified project directory."""
    result = []
    for ref in refs:
        if len(result) >= MAX_REFS:
            gm.fail('会话图片引用数量超过限制。')
        source, raw, name = ref['source'], ref['ref'], ref['name']
        try:
            safe = isinstance(name, str) and _safe_name(name)
        except UnicodeError:
            safe = False
        if (not isinstance(source, str) or not _ID.fullmatch(source) or not isinstance(raw, str)
                or (raw and (not safe or basename(raw) != name))):
            gm.fail('会话图片引用不安全。')
        if not safe:
            if raw or name:
                gm.fail('会话图片文件名不安全。')
            result.append(dict(ref))
            continue
        result.append(dict(ref))
    blobs = {}
    if extra is not None:
        _fill_from_directory(result, extra, blobs, 0)
    return result, blobs


def _part_targets(part):
    if isinstance(part, str):
        yield part
    elif isinstance(part, dict):
        for key in ('path', 'url', 'imageUrl', 'image_url', 'dataUrl', 'data_url', 'image'):
            value = part.get(key)
            if isinstance(value, dict):
                value = value.get('url') or value.get('path')
            if isinstance(value, str):
                yield value


def _fields(item, names):
    for key in names:
        values = item.get(key)
        if isinstance(values, list):
            for part in values:
                yield from _part_targets(part)


def _item_targets(item, source):
    claimed = item.get('threadId', item.get('thread_id'))
    if claimed is not None and (not isinstance(claimed, str) or claimed.lower() != source):
        return
    kind = item.get('type')
    if kind in _MESSAGE_ITEMS or (kind == 'message' and item.get('role') in ('user', 'assistant')):
        parts = item.get('content')
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and part.get('type') in _IMAGE_PARTS:
                    yield from _part_targets(part)
        yield from _fields(item, ('images', 'local_images', 'localImages'))
    elif kind in _GENERATED_ITEMS:
        for key in ('savedPath', 'saved_path', 'path'):
            if isinstance(item.get(key), str):
                yield item[key]
        yield from _fields(item, ('inputImages', 'input_images'))


def _projected_targets(history, ordinary):
    for table in ('thread_items', 'thread_realtime_items'):
        rows = history.get(table, [])
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('thread_id'), str):
                continue
            source = row['thread_id'].lower()
            if source not in ordinary:
                continue
            try:
                item = json.loads(row.get('item_json'))
            except (TypeError, ValueError):
                continue
            if not isinstance(item, dict) or (item.get('id') is not None
                                              and row.get('item_id') not in (None, item.get('id'))):
                continue
            for target in _item_targets(item, source):
                yield source, target


def _legacy_targets(archive, manifest, sessions):
    names = {tid.lower(): rel for tid, rel in manifest.get('rollouts', {}).items()}
    for source, session in sessions.items():
        if not session.rollout_available or source not in names:
            continue
        selected_turns = {turn.source_id for turn in session.turns}
        with archive.open('rollouts/' + names[source]) as stream:
            try:
                meta = history53.cli.session_meta(stream)
            except gm.MigrationError:
                continue
            if not isinstance(meta.get('id'), str) or meta['id'].lower() != source or not history53.ordinary(meta):
                continue
            turn = None
            for number, raw in enumerate(stream, 1):
                try:
                    event = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                payload = event.get('payload') if isinstance(event, dict) else None
                if not isinstance(payload, dict):
                    continue
                kind = payload.get('type')
                claimed = payload.get('thread_id', payload.get('threadId'))
                if claimed is not None and (not isinstance(claimed, str) or claimed.lower() != source):
                    continue
                if event.get('type') == 'event_msg' and kind in ('task_started', 'turn_started'):
                    turn = payload.get('turn_id', payload.get('turnId')) or f'line-{number}'
                    continue
                if event.get('type') == 'event_msg' and kind in ('task_complete', 'turn_completed', 'turn_aborted',
                                                                 'thread_rolled_back'):
                    turn = None
                    continue
                if isinstance(turn, str) and selected_turns and turn not in selected_turns:
                    continue
                if event.get('type') == 'response_item':
                    targets = _item_targets(payload, source)
                elif event.get('type') == 'event_msg' and kind == 'user_message':
                    targets = _fields(payload, ('images', 'local_images', 'localImages'))
                elif (event.get('type') == 'event_msg' and kind == 'item_completed'
                      and isinstance(payload.get('item'), dict)):
                    targets = _item_targets(payload['item'], source)
                else:
                    continue
                for target in targets:
                    yield source, target


def _project_paths(path, session, roots, platform):
    windows = bool(_DRIVE.match(path))
    absolute = windows or path.startswith('/')
    cwd = gm.source_path(session.source_cwd, platform)
    if not absolute:
        relative = PurePosixPath(path)
        candidates = []
        for root in roots:
            base = gm.source_path(root['source'], platform)
            try:
                prefix = cwd.relative_to(base)
            except ValueError:
                continue
            candidates.append((root['key'], (*prefix.parts, *relative.parts)))
        if candidates:
            return candidates
        return [(root['key'], relative.parts) for root in roots]
    original = PureWindowsPath(path) if windows else PurePosixPath(path)
    exact, portable = [], []
    for root in roots:
        base = gm.source_path(root['source'], platform)
        try:
            relative = original.relative_to(base)
        except (ValueError, TypeError):
            relative = None
        if relative is not None and relative.parts:
            exact.append((root['key'], relative.parts))
            continue
        # The resolved project may have moved from a previous OS. A complete
        # trailing path inside the project can still identify the exact member.
        markers = [index for index, part in enumerate(original.parts[:-1])
                   if _name_key(part) == _name_key(base.name)]
        if len(markers) == 1:
            portable.append((root['key'], original.parts[markers[0] + 1:]))
    return exact or portable


def _generated_thread(path):
    parts = PurePosixPath(path).parts
    if len(parts) >= 3 and parts[-3].lower() == 'generated_images' and _ID.fullmatch(parts[-2]):
        return parts[-2].lower()
    return ''


def _zip_indexes(archive, project, sessions):
    project_dirs = {root['key'] for root in project.roots}
    relative, project_names, generated = {}, defaultdict(list), {}
    for info in archive.infolist():
        parts = PurePosixPath(info.filename).parts
        if len(parts) < 3 or info.is_dir() or not _safe_name(parts[-1]):
            continue
        if parts[0] == 'projects' and parts[1] in project_dirs:
            relative[parts[1], tuple(map(_name_key, parts[2:]))] = info
            project_names[_name_key(parts[-1])].append(info)
        elif parts[0] == 'generated-assets' and len(parts) == 3 and parts[1].lower() in sessions:
            generated[parts[1].lower(), _name_key(parts[-1])] = info
    return relative, project_names, generated


def _from_package(ref, path, session, project, indexes, archive, home, blobs, used):
    relative, project_names, generated = indexes
    source, name = ref['source'], ref['name']
    generated_thread = _generated_thread(path)
    if generated_thread and generated_thread != source:
        ref['reason'] = FOREIGN_THREAD
        return used
    name_key = _name_key(name)
    generated_info = generated.get((source, name_key))
    generated_path = home / 'generated_images' / source / name if home is not None else None

    def old_generated():
        if generated_info is not None:
            return _read_archive(archive, generated_info), '迁移包生成图片'
        if generated_path is not None and _plain_directory(generated_path.parent) and _plain(generated_path, stat.S_ISREG):
            return _read_disk(generated_path), '源会话生成图片目录'
        return None, None

    if generated_thread:
        data, reason = old_generated()
        if reason:
            return _fill(ref, data, reason, blobs, used)
    candidates = _project_paths(path, session, project.roots, project.source_platform)
    exact = {relative[key, tuple(map(_name_key, parts))]
             for key, parts in candidates if (key, tuple(map(_name_key, parts))) in relative}
    if len(exact) == 1:
        return _fill(ref, _read_archive(archive, exact.pop()), '迁移包项目文件', blobs, used)
    names = project_names[name_key]
    if exact or len(names) > 1:
        ref['reason'] = AMBIGUOUS
        return used
    data, reason = old_generated()
    if names and reason:
        ref['reason'] = AMBIGUOUS
    elif names:
        used = _fill(ref, _read_archive(archive, names[0]), '迁移包项目文件', blobs, used)
    elif reason:
        used = _fill(ref, data, reason, blobs, used)
    return used


def _text_targets(sessions):
    for source, session in sessions.items():
        for turn in session.turns:
            for message in turn.messages:
                for _, _, raw in links(message.text):
                    yield source, raw


def collect(bundle, extra=None, home=None):
    """Collect only images explicitly referenced by the ZIP's selected ordinary sessions."""
    refs, blobs, used, seen = [], {}, 0, set()
    with (nullcontext(bundle) if isinstance(bundle, zipfile.ZipFile) else zipfile.ZipFile(bundle)) as archive:
        for name, maximum in _ARCHIVE_LIMITS.items():
            try:
                if archive.getinfo(name).file_size > maximum:
                    gm.fail('迁移包的图片历史数据超过读取限制。')
            except KeyError:
                gm.fail('迁移包缺少图片历史所需的清单或状态文件。')
        project = history53.load_bundle(archive)
        sessions = {session.source_id: session for session in project.sessions if session.status != 'internal'}
        manifest = gm.read_json(archive.read('manifest.json'))
        history = gm.read_json(archive.read('migration/history.json'))
        indexes = _zip_indexes(archive, project, sessions)
        home = Path(home).absolute() if home is not None else None
        sources = (_text_targets(sessions), _projected_targets(history, sessions),
                   _legacy_targets(archive, manifest, sessions))
        for targets in sources:
            for source, raw in targets:
                if _DATA.match(raw):
                    data = inline_image(raw)
                    extension = '.' + _DATA.match(raw)[1].lower().replace('jpeg', 'jpg') if data else ''
                    name = 'image' + extension if extension else ''
                    key = source, '', hashlib.sha256(data).hexdigest() if extension else ''
                    ref = {'source': source, 'ref': '', 'name': name, 'sha256': '', 'reason': INVALID}
                else:
                    name = basename(raw)
                    if not name:
                        continue
                    data, key = None, (source, raw)
                    ref = {'source': source, 'ref': raw, 'name': name, 'sha256': '', 'reason': MISSING}
                if key in seen:
                    continue
                if len(refs) >= MAX_REFS:
                    gm.fail('会话图片引用数量超过限制。')
                seen.add(key)
                if data:
                    used = _fill(ref, data, '历史消息内嵌图片', blobs, used)
                elif data is None:
                    used = _from_package(ref, _decode_path(raw), sessions[source], project,
                                         indexes, archive, home, blobs, used)
                refs.append(ref)
    if extra is not None:
        eligible = [ref for ref in refs if ref['reason'] != LIMIT]
        _fill_from_directory(eligible, extra, blobs, used)
    return refs, blobs
