"""Offline repair of image links in an independently identified 5.3+ copy.

Never imports a thread or writes a database. Only the content-addressed image
folder and the authenticated, original migrated portion of eligible logs are
repair targets. Never put message text into a transport reply.
"""
from collections import defaultdict
import hashlib
from io import BytesIO
import os
from pathlib import Path
import re
import sqlite3
import stat
import zipfile

import cli_migration as cli
from desktop53 import _read_database
import gpt_migrate as gm
import images54 as media
import image_patch54 as patcher
import remote53 as worker
from ssh_migration import check_processes, lock_home
from ssh_receipt import encode, read_metadata, receipt_payload, thread_id, clean_string

FOLDER = 'GPT-Recovered-Images'
MAX_TOTAL = 512 * 1024 * 1024
MAX_SINGLE = 64 * 1024 * 1024
MAX_REFS = 4096
EXTS = {'.png', '.webp', '.jpeg', '.jpg', '.gif'}
HASH = worker.HASH


def digest(data):
    return hashlib.sha256(data).hexdigest()


def link(path):
    # Preserve Unicode and slashes. Escape only Markdown and URL delimiters.
    return re.sub(r'[\s%?#()<>\[\]\\]', lambda m: ''.join('%%%02X' % c for c in m[0].encode()), str(path))


def safe_label(name):
    return ''.join(c if c.isalnum() or c in ' ._-' else '_' for c in name)[:158] or 'image'


def inspect_target(request):
    home, identity = worker.checked_identity({})
    if any(request['identity'].get(k) != identity[k] for k in ('hostname', 'uid', 'home', 'codex_home')):
        gm.fail('SSH 登录用户、主机或 Codex 数据目录与原迁移不同。请重新选择原主机的迁移记录。')
    root = worker.root_allowed(worker.canonical_path(request['root']), home)
    with worker.directory_fd(root) as fd:
        info = os.fstat(fd)
    token = [info.st_dev, info.st_ino]
    if request.get('root_id') and request['root_id'] != token:
        gm.fail('项目目录自上次迁移后已被替换，已停止。')
    return home, root, token


def targets(request, home, root):
    if not isinstance(request.get('targets'), list) or not request['targets']:
        gm.fail('迁移记录中找不到已验证的远程副本。')
    found = {}
    with _read_database(home, home / gm.STATE) as db:
        for item in request['targets']:
            rec = receipt_payload(item['receipt'])
            src, tid = rec['source_thread_id'], rec['target_thread_id']
            if (src in found or rec['mode'] != 'copy' or rec['host_id'] != request['host_id']
                    or rec['remote_path'] != str(root) or not Path(rec['cwd']).is_relative_to(root)
                    or worker.target_id(src, item['signature'], root, item['planned_cwd'], home) != tid):
                gm.fail('会话收据、SSH 目录或复制 ID 不符合原迁移记录。')
            paths = db.execute('SELECT path FROM project_roots WHERE project_id=?',
                               (rec['linux_project_id'],)).fetchall()
            rows = db.execute('SELECT id,rollout_path,cwd,project_id,archived FROM threads '
                              'WHERE id=? COLLATE NOCASE', (tid,)).fetchall()
            if ([r[0] for r in paths] != [str(root)] or len(rows) != 1 or rows[0]['id'] != tid
                    or rows[0]['archived'] != 0 or rows[0]['project_id'] != rec['linux_project_id']
                    or rows[0]['cwd'] != rec['cwd']):
                gm.fail('远端会话归属、工作目录或归档状态已变化。保留现状，不重新导入。')
            journal = home / worker.INTENTS / (tid + '.json')
            gm.check_data_path(home, journal)
            stored = read_metadata(journal)
            expected = dict(source=src, target=tid, signature=item['signature'], root=str(root),
                            planned_cwd=item['planned_cwd'])
            if (stored.get('format') != 'gpt-migration-ssh-intent/v53'
                    or stored.get('key') != expected or stored.get('cwd') != rec['cwd']
                    or not HASH.fullmatch(stored.get('sha256', ''))):
                gm.fail('远端初次迁入凭据不符。不会根据相似的项目名称猜测会话。')
            rel = gm.safe_member(stored['path'])
            match = cli.NAME.fullmatch(rel.name)
            path = home.joinpath(*rel.parts)
            if (not match or match.group(2) != tid
                    or rel.parts != ('sessions', *match.group(1).split('-'), rel.name)
                    or str(path) != rows[0]['rollout_path']):
                gm.fail('会话日志路径已变化。已停止，保留现有聊天。')
            gm.check_data_path(home, path)
            found[src] = (path, tid, stored['sha256'])
    return found


def projected(home, tid):
    # Do not rewrite byte offsets in a separate history store.
    for db_path in home.glob('thread_history_*.sqlite'):
        with _read_database(home, db_path) as db:
            tables = set(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'"))
            if not set(gm.HISTORY_TABLES).intersection(tables):
                return True
            for table in gm.HISTORY_TABLES:
                if table in tables and db.execute(
                        'SELECT 1 FROM ' + gm.q(table) + ' WHERE thread_id=? COLLATE NOCASE LIMIT 1',
                        (tid,)).fetchone():
                    return True
    return False


def check_catalog(request, sessions):
    files, refs = request['files'], request['refs']
    if not isinstance(files, dict) or not isinstance(refs, list) or len(refs) > MAX_REFS:
        gm.fail('图片清单格式错误或数量过多。')
    total = 0
    for sha, spec in files.items():
        if (not HASH.fullmatch(sha) or spec.get('ext') not in EXTS or type(spec.get('size')) is not int
                or not 0 < spec['size'] <= MAX_SINGLE):
            gm.fail('图片扩展名、大小或摘要不合法。')
        total += spec['size']
    if total > MAX_TOTAL:
        gm.fail('本次图片超过 512 MiB。')
    for entry in refs:
        if (entry.get('source') not in sessions or not clean_string(entry.get('name'), 512)
                or not isinstance(entry.get('ref'), str) or len(entry['ref']) > 8192
                or entry.get('sha256') not in ('', *files)):
            gm.fail('发现范围外的图片记录。')
    if set(files) != {x['sha256'] for x in refs if x['sha256']}:
        gm.fail('图片包包含未引用的资源。')


def upload(bundle, specs):
    out = {}
    with zipfile.ZipFile(bundle) as z:
        entries = z.infolist()
        if len(entries) != len(specs) or {e.filename for e in entries} != set(specs):
            gm.fail('实传图片与预检清单不一致。')
        for e in entries:
            sha = e.filename
            spec = specs[sha]
            if e.file_size != spec['size'] or e.compress_type != zipfile.ZIP_STORED:
                gm.fail('图片大小或打包方式不符。')
            data = z.read(e)
            if digest(data) != sha or media.image_ext(data) != spec['ext']:
                gm.fail('实传文件的图片格式或摘要不符。')
            out[sha] = data
    return out


def stored_ok(folder, filename, sha):
    if not os.path.lexists(folder):
        return False
    with worker.directory_fd(folder) as fd:
        try:
            f = os.open(filename, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
        except FileNotFoundError:
            return False
        with os.fdopen(f, 'rb') as stream:
            st = os.fstat(f)
            if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_SINGLE
                    or worker.digest_stream(stream) != sha):
                gm.fail('补图目录中有不同内容的同名文件或非常规文件，已保留。')
    return True


def put(folder, name, sha, data):
    if stored_ok(folder, name, sha):
        return
    if digest(data) != sha:
        gm.fail('图片在写入前发生变化。')
    with worker.directory_fd(folder, create=True) as fd:
        worker.publish(fd, name, BytesIO(data), 0o600)
    if not stored_ok(folder, name, sha):
        gm.fail('补图文件未通过写入后的读取校验。')


def discover(home, folder, sessions, refs):
    keys = {(a['source'], a['ref']) for a in refs}
    for source, (path, tid, sha) in sessions.items():
        def collect(text):
            for _, _, raw in media.links(text):
                if (not raw.lower().startswith('data:') and len(raw) <= 8192 and
                        not raw.startswith(link(folder) + '/') and (source, raw) not in keys):
                    name = media.basename(raw)
                    if clean_string(name, 512):
                        refs.append(dict(source=source, ref=raw, name=name, sha256='', reason='旧聊天中的图片链接'))
                        keys.add((source, raw))
            return text
        try:
            patcher.prepare(home, path, tid, sha, collect)
        except gm.MigrationError:
            continue
    if len(refs) > MAX_REFS:
        gm.fail('会话内的图片引用过多。')


def replacements(entries, folder, specs, touched=None):
    by_ref = defaultdict(set)
    for record in entries:
        if record['ref']:
            by_ref[record['ref']].add(record['sha256'])
    exact = {ref: next(iter(vals)) for ref, vals in by_ref.items() if len(vals) == 1 and '' not in vals}

    def change(text):
        parts = []
        i = 0
        for start, end, raw in media.links(text):
            sha = exact.get(raw)
            if raw.lower().startswith('data:'):
                # Data URLs already embed the original bytes. Never put them in a preview.
                continue
            if sha:
                if touched is not None:
                    touched.add(raw)
                parts.extend((text[i:start], link(folder / (sha + specs[sha]['ext']))))
                i = end
        return ''.join(parts) + text[i:]
    return change


def gallery(entries, specs):
    lines = ['# 聊天图片', '', '原会话中的图片副本。文件名使用内容摘要，重复图片只保存一份。', '']
    seen = set()
    for ref in entries:
        sha = ref['sha256']
        if not sha or sha in seen:
            continue
        seen.add(sha)
        label = safe_label(ref['name'])
        lines.extend(('## ' + label, '', '![' + label + '](' + sha + specs[sha]['ext'] + ')', ''))
    return '\n'.join(lines).encode('utf8')


def build(request):
    home, root, root_id = inspect_target(request)
    processes = check_processes(stop=False)
    sessions = targets(request, home, root)
    check_catalog(request, sessions)
    folder = root / FOLDER
    refs = [dict(x) for x in request['refs']]
    discover(home, folder, sessions, refs)
    missing = [x for x in refs if not x['sha256'] and x['ref']]
    specs = dict(request['files'])
    local = {}
    if missing:
        resolved, local = media.from_refs(missing, root)
        lookup = {(x['source'], x['ref']): x['sha256'] for x in resolved if x['sha256']}
        for x, resolved_ref in zip(missing, resolved):
            if not resolved_ref['sha256']:
                x['reason'] = resolved_ref['reason']
            sha = lookup.get((x['source'], x['ref']))
            if sha:
                x.update(sha256=sha, reason='远端项目文件')
                data = local[sha]
                specs[sha] = dict(size=len(data), ext=media.image_ext(data))
    if sum(x['size'] for x in specs.values()) > MAX_TOTAL:
        gm.fail('补图文件总大小超过限制。')
    files = {sha: {**spec, 'exists': stored_ok(folder, sha + spec['ext'], sha)}
             for sha, spec in specs.items()}
    index = gallery(refs, specs) if specs else b''
    index_hash = digest(index)
    index_name = 'index-' + index_hash[:20] + '.md'
    index_path = str(folder / index_name) if specs else ''
    write_index = bool(specs) and not stored_ok(folder, index_name, index_hash)
    summaries = []
    changed_refs = set()
    jobs = []
    for source, (path, tid, sha) in sessions.items():
        entries = [x for x in refs if x['source'] == source]
        if not entries:
            continue
        row = dict(source=source, tid=tid, changed=0, note='')
        if any(x['sha256'] for x in entries):
            try:
                touched = set()
                result, update = patcher.prepare(home, path, tid, sha, replacements(entries, folder, specs, touched))
                row['patch'] = result
                if result['changed']:
                    if projected(home, tid):
                        row['note'] = '检测到独立的分页索引，保留会话，仅生成图片目录。'
                    else:
                        row['changed'] = result['changed']
                        changed_refs.update((source, raw) for raw in touched)
                        jobs.append((source, result, update))
            except (gm.MigrationError, sqlite3.Error) as exc:
                row['note'] = '仅保存图片，保留会话。' + str(exc)[:240]
        summaries.append(row)
    shown = [dict(name=safe_label(a['name']), source=a['source'], sha256=a['sha256'],
                  linked=(a['source'], a['ref']) in changed_refs,
                  reason=a.get('reason','')[:96], key=digest(a['ref'].encode())) for a in refs]
    plan = dict(version=1, root_id=root_id, root=str(root), request=digest(encode(
                {k: v for k, v in request.items() if k not in ('approved_plan', 'dry_run')}).encode()),
                files=files, refs=shown, index=index_path, index_sha256=index_hash, write_index=write_index,
                sessions=summaries, active=bool(processes))
    return plan, (jobs, index, local, sessions, home, folder)


def run(request, bundle):
    if request['dry_run']:
        if bundle is not None:
            gm.fail('预检不能上传图片包。')
        if request.get('scan_links'):
            home, root, _ = inspect_target(request)
            items = targets(request, home, root)
            found = []
            discover(home, root / FOLDER, items, found)
            return {'links': found}
        plan, _ = build(request)
        return {'plan': plan}
    if bundle is None or not isinstance(request.get('approved_plan'), dict):
        gm.fail('请先确认图片清单。')
    home, root, root_id = inspect_target(request)
    with lock_home(home):
        check_processes()
        plan, (jobs, index, local, sessions, _, folder) = build(request)
        if plan != request['approved_plan'] or plan['active']:
            gm.fail('预检后会话、图片或目标状态变化。已停止，请重新预检。')
        blobs = upload(bundle, request['files'])
        blobs.update(local)
        def guard():
            check_processes()
            if inspect_target(request) != (home, root, root_id) or targets(request, home, root) != sessions:
                gm.fail('项目或会话状态变化，已停止。')
        guard()
        for sha, spec in plan['files'].items():
            put(folder, sha + spec['ext'], sha, blobs[sha])
        if index:
            put(folder, Path(plan['index']).name, plan['index_sha256'], index)
        completed = []
        for src, patch, updated in jobs:
            path, tid, original = sessions[src]
            def check():
                guard()
                if projected(home, tid):
                    gm.fail('出现新的会话分页索引，已停止。')
            check()
            backup = patcher.install(home, path, tid, patch, updated, check)
            completed.append(dict(tid=tid, backup=str(backup), after=patch['after']))
        return {'plan': plan, 'completed': completed}


def initial_images(z, plan):
    """Restore packaged images before creating a new log. Never edits an old log."""
    from dataclasses import replace

    refs, blobs = media.collect(z)
    refs = [x for x in refs if x['source'] in plan['copies']]
    if not refs:
        return {}, None
    folder = Path(plan['root']) / FOLDER
    needed = {x['sha256'] for x in refs if x['sha256']}
    specs = {k: dict(ext=media.image_ext(blobs[k])) for k in needed}
    for key, spec in specs.items():
        if spec['ext'] not in EXTS:
            gm.fail('图片内容与预期格式不符。')
        put(folder, key + spec['ext'], key, blobs[key])
    index_path = ''
    if needed:
        index = gallery(refs, specs)
        key = digest(index)
        name = 'index-' + key[:20] + '.md'
        put(folder, name, key, index)
        index_path = str(folder / name)

    def transform(session):
        rewrite = replacements([r for r in refs if r['source'] == session.source_id], folder, specs)
        turns = tuple(replace(turn, messages=tuple(replace(msg, text=rewrite(msg.text))
                                                   for msg in turn.messages)) for turn in session.turns)
        return replace(session, turns=turns)

    return dict(count=len(specs), missing=sum(not ref['sha256'] for ref in refs), index=index_path), transform
