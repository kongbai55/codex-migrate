"""Separate, resumable SSH image repair. No chat import and no sidebar writes."""
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import zipfile

import flow53
import gpt_migrate as gm
import images54 as media
import transport53
from ssh_receipt import strict_json, receipt_payload, thread_id, posix_absolute, encode, write_metadata


def read_record(home, path):
    path = Path(path).expanduser().absolute()
    if (path.parent.parent != home / flow53.RUN_DIRECTORY or path.name != flow53.RECORD_NAME
            or '..' in path.parts):
        gm.fail('请选择本机 ssh-migration-runs 批次目录里的 run.json。')
    gm.check_data_path(home, path)
    if not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > 32 * 1024 * 1024:
        gm.fail('找不到有效的本机迁移记录。')
    raw = path.read_bytes()
    d = strict_json(raw)
    if not isinstance(d, dict) or d.get('format') != flow53.RUN_FORMAT or not d.get('remote_result'):
        gm.fail('该记录没有已验证的远端会话，请选择当时已完成关联的批次。')
    return d, hashlib.sha256(raw).hexdigest()


def latest_run(home):
    home = Path(home).expanduser().resolve()
    parent = home / flow53.RUN_DIRECTORY
    if not parent.is_dir() or gm.is_link_or_reparse(parent):
        return None
    for directory in sorted(parent.iterdir(), reverse=True):
        path = directory / flow53.RECORD_NAME
        try:
            d, _ = read_record(home, path)
            if d['remote_result']['receipts']:
                return path
        except (gm.MigrationError, KeyError, ValueError, OSError, TypeError):
            continue
    return None


def job(record):
    plan = record['plan']
    remote = flow53.checked_result(record['remote_result'], plan)
    alias = record['target']['alias']
    host_id = record['target']['host_id']
    root = plan['remote_root']
    if (not transport53.valid_host_alias(alias) or host_id != flow53.DISCOVERED_PREFIX + alias
            or plan['ssh_host'] != alias or plan['host_id'] != host_id
            or remote['plan']['host_id'] != host_id or root != remote['plan']['root']
            or not posix_absolute(root) or record['target']['remote_root'] != root
            or plan['source'] != record['source'] or plan['source'] != remote['plan']['source']):
        gm.fail('原迁移记录中的 SSH 主机或目录不一致。')
    targets = []
    signatures = {s['source_thread_id']: s['signature'] for s in plan['source']['sessions']}
    for raw in remote['receipts']:
        rec = receipt_payload(raw)
        sid = rec['source_thread_id']
        targets.append(dict(receipt=rec, planned_cwd=plan['remote']['copies'][sid]['cwd'],
                            signature=signatures[sid]))
    if not targets:
        gm.fail('该批次没有已验证的远端副本。')
    original = remote['plan']['target']
    identity = {k: original[k] for k in ('hostname', 'uid', 'home', 'codex_home')}
    return alias, dict(operation='ssh-images/v54', dry_run=True, host_id=host_id, root=root,
                       identity=identity, root_id=remote['plan'].get('root_identity'),
                       targets=targets, files={}, refs=[])


def source_images(home, record, path, args, request, alias):
    selected = {s['receipt']['source_thread_id'] for s in request['targets']}
    extra = args.extra_dir.expanduser().absolute() if args.extra_dir is not None else None
    if extra and (not extra.is_dir() or gm.is_link_or_reparse(extra)
                  or extra.resolve() in (home, Path(extra.anchor), Path.home().resolve())):
        gm.fail('请指定只包含相关原图的普通文件夹，不能选择整个磁盘、用户目录或 Codex 主目录。')
    original = path.parent / flow53.BUNDLE_NAME
    sources = []
    if os.path.lexists(original):
        gm.check_data_path(home, original)
        if (not original.is_file() or original.stat().st_nlink != 1
                or gm.file_digest(original) != record['zip_sha256']):
            gm.fail('原批次的 source.zip 已变化，无法确认图片来源。请保留材料。')
        sources.append(original)
    if args.bundle is not None:
        other = args.bundle.expanduser().absolute()
        if gm.is_link_or_reparse(other) or not other.is_file():
            gm.fail('请选择同一项目的原始迁移 ZIP 文件。')
        if other not in sources:
            sources.append(other)
    refs, blobs, seen = [], {}, {}
    for package in sources:
        local_export = package == original and record.get('origin', {}).get('kind') == 'desktop'
        items, payload = media.collect(package, extra=None, home=home if local_export else None)
        if package != original and not any(x['source'] in selected for x in items):
            gm.fail('补充包中没有相同原会话 ID 的图片，请改选原始图片文件夹。')
        for x in items:
            if x['source'] not in selected:
                continue
            if not x['name']:
                x['name'] = '无法解析的内嵌图片'
            if x['ref'].lower().startswith('data:'):
                gm.fail('图片清单不应包含内嵌数据。')
            key = (x['source'], x['ref'], x['sha256'] if not x['ref'] else '')
            if key in seen:
                previous = seen[key]
                if previous['sha256'] or not x['sha256']:
                    continue
                previous.update(x)
            else:
                refs.append(x)
                seen[key] = x
            if x['sha256']:
                blobs[x['sha256']] = payload[x['sha256']]
        if package == original and gm.file_digest(package) != record['zip_sha256']:
            gm.fail('原始迁移包在读取过程中发生变化。')
    if not sources or extra:
        # A completed 5.3 migration may have deleted its temporary source ZIP.
        # Ask only for literal image destinations from the authenticated old prefix.
        found = transport53.call(alias, dict(request, scan_links=True))['links']
        for x in found:
            key = (x['source'], x['ref'], '')
            if x['source'] in selected and key not in seen and media.basename(x['ref']) == x['name']:
                refs.append(x)
                seen[key] = x
    if extra:
        pending = [x for x in refs if x['ref'] and not x['sha256']]
        resolved, additional = media.from_refs(pending, extra)
        for old, new in zip(pending, resolved):
            old.update(new)
        blobs.update(additional)
    if len(refs) > media.MAX_REFS or sum(map(len, blobs.values())) > media.MAX_TOTAL:
        gm.fail('图片数量或总大小超限。请缩小补图范围。')
    request.update(refs=refs, files={key: dict(ext=media.image_ext(data), size=len(data))
                                     for key, data in blobs.items()})
    return blobs


def describe(alias, path, plan, *, result=None):
    saved = result is not None
    files = plan['files']
    missing = [x for x in plan['refs'] if not x['sha256']]
    count = sum(x['changed'] for x in plan['sessions'])
    lines = [f"{alias}  →  {plan['root']}", f'本机批次  {path.parent.name}',
             f'图片文件 {len(files)} 张，未找到或无法确认的引用 {len(missing)} 处。',
             ('已替换' if saved else '预计替换') + f'旧消息中的图片链接，涉及 {count} 条消息。']
    if plan['active']:
        lines.append('检测到远端 Codex 正在运行。请等回复结束，断开 SSH 自动重连并关闭相关客户端，然后重新预检。')
    for row in plan['sessions']:
        if row['note']:
            lines.append(f"{row['tid']}  {row['note']}")
        elif row['changed']:
            lines.append(f"{row['tid']}  {row['changed']} 条旧消息，保留迁入后追加的 {row['patch']['suffix_bytes']} 字节。")
    if plan['index']:
        lines.append('图片目录页  ' + plan['index'])
    if saved:
        for record in result['completed']:
            lines.append('远端完整会话备份  ' + record['backup'])
        lines.append('已读回核对图片文件。请重新连接原项目查看。只有图片目录页的条目不会插入聊天。')
    else:
        lines.extend(['仅补齐匹配的图片。改链接前备份当前完整日志，不重导聊天、不改后续提问。',
                      '无可验证链接的图片只放入项目图片目录。确认前请核对下方文件名及来源。'])
    if missing or not plan['refs']:
        lines.append('若缺图，可选含原图的文件夹或原始迁移 ZIP 再预检。只有文件名无法还原图像。')
    for item in plan['refs']:
        label = (item['sha256'][:10] if item['sha256'] else '缺图')
        action = ('已改链接' if saved else '将改链接') if item.get('linked') else '不改链接'
        lines.append(f"  {item['name']}  ·  {item['reason']}  ·  {label}  ·  {action}")
    return '\n'.join(lines)


def repair(args):
    try:
        return _repair(args)
    except transport53.TransportError as exc:
        gm.fail(str(exc))
    except (TypeError, AttributeError, KeyError, IndexError) as exc:
        gm.fail('旧批次或工作端响应缺少必要的图片校验信息。请检查 run.json。' + str(exc)[:85])


def _repair(args):
    home = args.codex_home
    path = args.run.expanduser().absolute() if args.run is not None else latest_run(home)
    if path is None:
        gm.fail('没有找到已验证的批次。请在原先发起 SSH 迁移的电脑上选择 run.json。')
    record, fingerprint = read_record(home, path)
    alias, request = job(record)
    connection = flow53.connection_test(args, alias)
    flow53.check_target_hostname(connection, request['identity']['hostname'])
    print('正在查找本次迁移已验证会话引用的图片……', flush=True)
    blobs = source_images(home, record, path, args, request, alias)
    plan = transport53.call(alias, request)['plan']
    if (plan['root'] != request['root'] or plan['request'] != hashlib.sha256(
            encode({k: v for k, v in request.items() if k != 'dry_run'}).encode()).hexdigest()):
        gm.fail('图片预检响应与本次请求不匹配。')
    changed = any(x['changed'] for x in plan['sessions'])
    action = changed or plan['write_index'] or any(not x['exists'] for x in plan['files'].values())
    details = describe(alias, path, plan)
    if not action and not plan['active']:
        details += '\n无可安全执行的新改动。'
    preview = dict(run=str(path), fingerprint=fingerprint, remote=plan,
                   details=details, can_apply=bool(action and not plan['active']))
    flow53.publish(args, 'image_plan', preview)
    print(details)
    if args.dry_run:
        return
    if hasattr(args, 'gui_result') and getattr(args, 'gui_image_plan', None) != preview:
        gm.fail('预检后会话、图片或批次发生变化。请重新预检。')
    if plan['active']:
        gm.fail('远端会话仍在使用中。请断开后重新预检。')
    if not action:
        flow53.publish(args, 'image_result', dict(status='unchanged', details=details))
        return
    gm.confirm('是否按预检明细上传匹配的图片并修复上述旧链接？', args.yes)
    with flow53.lock_run(home, path), TemporaryDirectory(prefix='ssh-images54-') as temp:
        if read_record(home, path)[1] != fingerprint:
            gm.fail('原迁移批次发生变化，请重新预检。')
        packet = Path(temp) / 'images.zip'
        with zipfile.ZipFile(packet, 'x', zipfile.ZIP_STORED) as z:
            for key, data in blobs.items():
                z.writestr(key, data)
        response = transport53.call(alias, dict(request, dry_run=False, approved_plan=plan), packet)
        if (response.get('plan') != plan or
                [(r['tid'], r['after']) for r in response['completed']] !=
                [(r['tid'], r['patch']['after']) for r in plan['sessions'] if r['changed']]):
            gm.fail('未能核验返回的补图记录。请先重新预检，勿重新迁移。')
        summary = describe(alias, path, plan, result=response)
        partial = (any(not x['sha256'] for x in plan['refs']) or
                   any(x['note'] for x in plan['sessions']) or not changed)
        receipt = path.parent / ('image-repair-' + gm.stamp() + '.json')
        outcome = dict(details=summary, status='partial' if partial else 'complete', receipt=str(receipt))
        flow53.publish(args, 'image_result', outcome)
        print(summary)
        write_metadata(receipt, {'format': 'ssh-images/v54', 'record': fingerprint, 'result': response})
        print('本机补图记录  ' + str(receipt))


def stage_images(package, home):
    """Include referenced generated images even if no original JSONL exists."""
    refs, blobs = media.collect(package, home=home)
    # Only add assets for an export from this machine. A supplied ZIP must
    # never cause additional local files to be collected.
    if home is not None:
        with zipfile.ZipFile(package, 'a', compression=zipfile.ZIP_STORED) as archive:
            existing = {name.casefold() for name in archive.namelist()}
            for x in refs:
                if x['reason'] != '源会话生成图片目录' or not x['sha256']:
                    continue
                if not thread_id(x['source']) or media.basename(x['ref']) != x['name']:
                    gm.fail('补充图片引用的会话或文件名无效。')
                name = 'generated-assets/' + x['source'] + '/' + x['name']
                if name.casefold() not in existing:
                    archive.writestr(name, blobs[x['sha256']])
                    existing.add(name.casefold())
    if refs:
        missing = sum(not x['sha256'] for x in refs)
        return (f'图片预检找到 {len(blobs)} 张，未匹配 {missing} 处。新副本将改写已匹配的图片链接，'
                '并在项目 GPT-Recovered-Images 目录保存图片和索引。旧副本请使用单独补图。')
    return ''
