#!/usr/bin/env python3
"""Selective offline Codex CLI migration, independent of desktop project DB schema."""
import contextlib, datetime, json, os, re, shlex, shutil, sqlite3, tempfile, uuid, zipfile
from pathlib import Path, PurePosixPath
import gpt_migrate as gm
from path_repair import PathTranslator, rewrite_log, asset_refs, add_assets, stage_assets

# Standard standalone rollout filenames only. Compressed or dependent/forked
# rollouts receive an explicit diagnostic; do not guess their format.
UUID_PATTERN=r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
NAME=re.compile(r'rollout-(\d{4}-\d{2}-\d{2})T\d{2}-\d{2}-\d{2}-('+UUID_PATTERN+r')\.jsonl$')
ANY_ID=re.compile(UUID_PATTERN)
def session_meta(f):
    try:
        obj=json.loads(f.readline())
        if obj.get('type')!='session_meta' or not isinstance(obj.get('payload'),dict): raise ValueError()
        return obj['payload']
    except (ValueError,TypeError,AttributeError): gm.fail('会话日志缺少有效的 session_meta 首行。')
def valid_id(s):
    return isinstance(s,str) and bool(re.fullmatch(UUID_PATTERN,s))
def ordinary(p):
    src=p.get('source')
    return not isinstance(src,dict) and not any(str(x).lower().find('subagent')>=0 or 'guardian' in str(x).lower() for x in (src,p.get('session_source'),p.get('thread_source'),p.get('originator'))) and not p.get('attached_thread')
def check_rollout(rel,meta,tid):
    rel=gm.safe_member(rel)
    match=NAME.fullmatch(rel.name)
    if not match or not valid_id(tid) or match.group(2).lower()!=tid.lower() or not isinstance(meta.get('id'),str) or meta['id'].lower()!=tid.lower():
        gm.fail(f'会话 {tid} 的文件名、UUID 或首行不符合独立 CLI rollout 格式。')
    if rel.parts[0] not in ('sessions','archived_sessions'): gm.fail('不合法的会话存储位置。')
    if meta.get('history_base') or meta.get('forked_from_id') or meta.get('parent_thread_id'):
        gm.fail(f'会话 {tid} 依赖其他历史日志，本版 CLI 暂不支持该格式。')
    return rel
def iter_rollouts(home):
    for store in ('sessions','archived_sessions'):
        top=home/store
        gm.check_data_path(home,top)
        if not top.is_dir(): continue
        def walk_error(e): gm.fail(f'无法读取 CLI 会话目录：{e}')
        for dp,dirs,files in os.walk(top,followlinks=False,onerror=walk_error):
            for d in list(dirs):
                if gm.is_link_or_reparse(Path(dp)/d): gm.fail('CLI 会话目录内有符号链接；请先使用真实的本地会话目录。')
            for name in files:
                if not name.startswith('rollout-') or not (name.endswith('.jsonl') or name.endswith('.jsonl.zst')): continue
                p=Path(dp)/name
                if gm.is_link_or_reparse(p) or not p.is_file(): gm.fail('CLI 会话文件是链接或特殊文件，拒绝处理。')
                yield p
def index_rows(home):
    p=home/gm.INDEX; gm.check_data_path(home,p)
    raw=p.read_bytes() if p.is_file() else b''
    out=[]
    for line in raw.splitlines():
        if not line.strip(): continue
        try:
            item=json.loads(line)
            if not isinstance(item,dict): raise ValueError()
            out.append(item)
        except (ValueError,UnicodeError): gm.fail('目标 session_index 含无法解析的记录；未修改原数据。')
    return raw,out
def state_stamps(home):
    paths=[]
    for p in home.glob('state_*.sqlite'):
        if p.is_file():
            for suffix in ('','-wal','-shm','-journal'):
                q=Path(str(p)+suffix);gm.check_data_path(home,q);paths.append(q)
    return {str(p):gm.file_stamp(p) for p in paths}
def verify_cli_rollback(home,log):
    if gm.dumps(state_stamps(home))!=gm.dumps(log.get('cli_state_stamps')):
        gm.fail('CLI 数据库在迁移后已变化，无法安全执行文件级回滚。请保留备份，不要手工删除日志。')
    for path,expected in log.get('cli_file_hashes',{}).items():
        p=Path(path);gm.check_data_path(home,p)
        if not p.is_file() or gm.file_digest(p)!=expected:
            gm.fail('迁移后 CLI 日志或索引已变化，已停止回滚，避免破坏新会话。')

def existing_ids(home,work):
    ids=set()
    for p in iter_rollouts(home):
        ids.update(x.lower() for x in ANY_ID.findall(p.name))
    for row in index_rows(home)[1]:
        if valid_id(row.get('id')): ids.add(row['id'].lower())
    # Read snapshots only; do not insert into any CLI state DB.
    for p in home.glob('state_*.sqlite'):
        if not p.is_file(): continue
        gm.check_data_path(home,p)
        snap=work/('collision-'+p.name);gm.backup(p,snap)
        with contextlib.closing(gm.connect(snap,True)) as c:
            if gm.has_table(c,'threads'):
                cols={r['name'] for r in c.execute('PRAGMA table_info(threads)')}
                if 'id' not in cols: gm.fail('目标 CLI threads 表格式未知，无法安全检查重复 ID。')
                ids.update(r[0].lower() for r in c.execute('SELECT id FROM threads') if valid_id(r[0]))
    return ids
def scan_cli(args):
    groups={};compressed=0;other=0
    for p in iter_rollouts(args.codex_home):
        if p.name.endswith('.zst'):compressed+=1;continue
        with p.open('rb') as f: meta=session_meta(f)
        cwd=meta.get('cwd')
        if not isinstance(cwd,str) or not ordinary(meta):other+=1;continue
        groups[cwd]=groups.get(cwd,0)+1
    print('CLI 会话工作目录（仅普通、未压缩日志；导出时输入项目根目录）：')
    for cwd,count in sorted(groups.items()):print(f'  {cwd}  ({count} 条)')
    print(f'工作目录：{len(groups)}；不透明压缩日志：{compressed}；内部或无工作目录日志：{other}')
    if hasattr(args,'gui_result'):
        args.gui_result['directories']=[{'path':cwd,'sessions':count,'exists':Path(cwd).is_dir()} for cwd,count in sorted(groups.items())]
def export_cli(args):
    home=args.codex_home
    root=(args.directory or gm.input_path('输入要导出的 CLI 项目文件夹（工作目录）：'))
    if root is None: gm.fail('未指定项目目录。')
    root=root.expanduser().resolve()
    if not root.is_dir() or root in (Path.home().resolve(),Path(root.anchor),home) or gm.path_under(root,home) is not None or gm.path_under(home,root) is not None:
        gm.fail('请选择一个实际的普通项目文件夹，不可选择整个用户目录、系统根或 .codex。')
    gm.local_process_check()
    idx={} if args.files_only else {v.get('id'):v for v in index_rows(home)[1] if valid_id(v.get('id'))}
    found=[]; unsupported=[]; seen=set()
    for p in (() if args.files_only else iter_rollouts(home)):
        if p.name.endswith('.zst'):
            unsupported.append(p.name);continue
        with p.open('rb') as f: meta=session_meta(f)
        cwd=meta.get('cwd')
        if not isinstance(cwd,str) or not Path(cwd).is_absolute() or '..' in Path(cwd).parts or gm.path_under(Path(cwd).resolve(),root) is None or not ordinary(meta):continue
        tid=meta.get('id');rel=p.relative_to(home).as_posix()
        check_rollout(rel,meta,tid)
        if tid.lower() in seen:gm.fail('源 CLI 存在重复会话 UUID：'+tid)
        seen.add(tid.lower());found.append((tid,p,meta))
    if unsupported: print(f'注意：发现 {len(unsupported)} 个压缩日志（.jsonl.zst），本版无法检查其工作目录或导出；请勿视为完整备份。')
    print(f'目录：{root}；找到 {len(found)} 条普通会话。')
    if not found and not args.files_only: gm.fail('没有匹配的普通会话；请检查目录，或明确使用 --files-only 仅导出文件。')
    output=args.output or gm.input_path('迁移包保存位置：',gm.desktop_dir()/('GPT-CLI-migration-'+gm.stamp()+'.zip'))
    if output is None:gm.fail('未指定输出文件。')
    output=output.expanduser().resolve()
    partial=output.with_suffix(output.suffix+'.partial')
    if output.suffix.lower()!='.zip' or output.exists() or partial.exists():gm.fail('请选择尚不存在的 ZIP 文件。')
    gm.confirm('已完全退出 Codex/ChatGPT？导出内容包含所选目录及 CLI 会话，可能有敏感信息；不导出全局登录凭据。继续？',args.yes)
    manifest={'format':1,'mode':'cli','tool_version':gm.VERSION,'source_platform':gm.sys.platform,'source_codex_home':str(home),'roots':[{'key':'root-001','name':root.name,'source':str(root),'project_id':'cli-project','position':0,'managed':None}],
              'rollouts':{},'assignment':{},'skipped':[],'session_index':[]}
    hd={'thread_items':[]};sd={'projects':[{'id':'cli-project','name':root.name}],'threads':[]}
    output.parent.mkdir(parents=True,exist_ok=True)
    stamps={p:gm.file_stamp(p) for _,p,_ in found}
    try:
        with zipfile.ZipFile(partial,'x',zipfile.ZIP_DEFLATED,compresslevel=3) as z:
            z.writestr('projects/root-001/','')
            for p,rel in gm.iter_project_files(root,output,manifest['skipped']):
                if p is not None:z.write(p,'projects/root-001/'+rel.as_posix())
                elif rel.parts:z.writestr('projects/root-001/'+rel.as_posix()+'/','')
            for tid,p,meta in found:
                rel=p.relative_to(home).as_posix()
                z.write(p,'rollouts/'+rel);manifest['rollouts'][tid]=rel;manifest['assignment'][tid]='cli-project'
                row=idx.get(tid) or {'id':tid,'thread_name':tid,'updated_at':datetime.datetime.now(datetime.timezone.utc).isoformat()}
                manifest['session_index'].append(row)
                sd['threads'].append({'id':tid,'cwd':meta['cwd'],'title':row.get('thread_name',tid),'project_id':'cli-project'})
                # Read only structured items for generated-image references.
                with p.open('rb') as f:
                    for line in f:
                        obj=json.loads(line);payload=obj.get('payload',{})
                        if obj.get('type')=='event_msg' and isinstance(payload,dict) and isinstance(payload.get('item'),dict):
                            hd['thread_items'].append({'thread_id':tid,'item_json':json.dumps(payload['item'],ensure_ascii=False)})
            manifest['generated_assets']=add_assets(z,manifest,hd,home)
            z.writestr('manifest.json',gm.dumps(manifest))
            z.writestr('migration/state.json',gm.dumps(sd));z.writestr('migration/history.json',gm.dumps(hd))
            z.writestr('请先阅读.txt','CLI 专用包。请用菜单 11 / cli-import；不直接写入桌面项目数据库。')
        gm.local_process_check()
        if any(gm.file_stamp(p)!=v for p,v in stamps.items()):gm.fail('导出过程中会话发生变化，请关闭 CLI 重试。')
        with zipfile.ZipFile(partial) as z:
            gm.validate_zip(z,windows_target=False)
            if z.testzip():gm.fail('ZIP 校验失败。')
        partial.rename(output)
    except BaseException:
        partial.unlink(missing_ok=True);raise
    print('CLI 导出完成：',output)

def load_cli_bundle(z):
    gm.validate_zip(z)
    if z.testzip():gm.fail('迁移包 ZIP 校验失败。')
    m=gm.read_json(z.read('manifest.json'));sd=gm.read_json(z.read('migration/state.json'));hd=gm.read_json(z.read('migration/history.json'))
    if m.get('format')!=1:gm.fail('迁移包版本不兼容。')
    if gm.platform_label(m.get('source_platform')) not in ('Mac','Windows','Linux'):gm.fail('无法识别迁移包源平台。')
    return m,sd,hd

def import_cli(args):
    home=args.codex_home
    ssh_target=getattr(args,'command',None)=='ssh-import'
    if not home.is_dir():gm.fail('请在目标电脑安装 Codex CLI，执行 codex login 并初始化一次，再完全退出。')
    bundle=args.bundle or gm.input_path('输入源电脑迁移 ZIP：')
    if bundle is None:gm.fail('未输入 ZIP。')
    bundle=bundle.expanduser().resolve()
    base=(args.destination or Path.home()/'GPTProjects').expanduser().resolve()
    with zipfile.ZipFile(bundle) as z:
        identity=gm.gui_zip_identity(args,z)
        m,sd,hd=load_cli_bundle(z)
        custom={}
        for spec in args.root or []:
            if '=' not in spec:gm.fail('--root 格式为 root-001=目标目录')
            k,v=spec.split('=',1);custom[k]=v
        # CLI has no desktop-managed project directory semantics. Restore as
        # normal independent project folders, even for desktop-managed sources.
        m['roots']=[dict(r,managed=None) for r in m['roots']]
        dests=gm.map_roots(m,home,base,custom,not args.no_prompt)
        gm.gui_import_plan(args,bundle,identity,m,sd,dests)
        mapping=[(r['source'],dests[r['key']]) for r in m['roots']]
        print(f'CLI 导入：{gm.platform_label(m["source_platform"])} → {gm.platform_label()}')
        for k,v in dests.items():print(k,'->',v)
        if not args.dry_run:gm.local_process_check()
        if not args.dry_run:
            prompt=getattr(args,'import_confirmation','确认目标已退出 Codex/ChatGPT，使用同一账号与工作区，且本地项目目标为空目录；CLI 导入不直接写项目/会话 SQLite 表。继续？')
            gm.confirm(prompt,args.yes)
        with tempfile.TemporaryDirectory(prefix='.gpt-cli-stage-',dir=home) as tmp:
            work=Path(tmp).resolve();original=state_stamps(home);index_stamp=gm.file_stamp(home/gm.INDEX)
            raw_index,idx=(b'',[]) if args.files_only else index_rows(home)
            ids=set() if args.files_only else existing_ids(home,work)
            rows={t['id']:t for t in sd['threads']}
            if len(rows)!=len(sd['threads']):gm.fail('源包有重复会话标识。')
            if set(m['rollouts'])-set(rows):gm.fail('源包会话索引不一致。')
            files=[];roots=[];resume=[];skip=0;selected=set();session_paths={}
            for tid,rel in (() if args.files_only else m['rollouts'].items()):
                t=rows[tid]
                if m.get('mode')!='cli' and not gm.visible_user_thread(t):skip+=1;continue
                with z.open('rollouts/'+gm.safe_member(rel).as_posix()) as f:meta=session_meta(f)
                if not ordinary(meta):skip+=1;continue
                rp=check_rollout(rel,meta,tid)
                if tid.lower() in ids or tid.lower() in selected:gm.fail('目标已存在相同会话 UUID，请勿重复导入：'+tid)
                cwd=meta.get('cwd'); newcwd,matched=gm.mapped_path(cwd,mapping,m['source_platform'])
                if not matched:gm.fail(f'会话 {tid} 的工作目录不属于所选项目，无法安全生成续聊目录。')
                # Active canonical directory; an archived conversation becomes
                # an explicitly imported active session, never overwrites old names.
                date=NAME.fullmatch(rp.name).group(1)
                datetime.date.fromisoformat(date)
                dst=home/'sessions'/Path(*date.split('-'))/rp.name
                gm.check_data_path(home,dst)
                if dst.exists():gm.fail('目标日志已存在：'+str(dst))
                src=work/'raw'/rp.name;src.parent.mkdir(exist_ok=True)
                with z.open('rollouts/'+rp.as_posix()) as a,src.open('xb') as b:shutil.copyfileobj(a,b)
                out=work/'ready'/rp.name
                tr=PathTranslator(m,mapping,home,quarantine_unmapped=True)
                rewrite_log(src,out,tr)
                with out.open('rb') as f:finalmeta=session_meta(f)
                if finalmeta.get('cwd')!=newcwd:gm.fail('会话工作目录转换失败。')
                files.append((out,dst));selected.add(tid.lower());resume.append((tid,newcwd,t.get('title',tid)))
                session_paths[tid]=dst
            if args.files_only: print('仅恢复项目文件；不导入本地会话、会话索引或生成图片。')
            print(f'可迁移普通会话：{len(resume)}；跳过内部/子代理会话：{skip}；无原始日志的会话：{len(rows)-len(m["rollouts"])}。')
            if not resume and not args.files_only:gm.fail('未找到可独立恢复的 CLI 会话；若只需项目文件，请明确使用 --files-only。')
            # Preserve session index without importing desktop-only settings.
            provided={r['id']:r for r in m.get('session_index',[]) if isinstance(r,dict) and valid_id(r.get('id'))}
            if resume:
                out=bytearray(raw_index)
                if out and not out.endswith(b'\n'):out.extend(b'\n')
                for tid,_,title in resume:
                    r=provided.get(tid,{})
                    rec={'id':tid,'thread_name':r.get('thread_name') or title or tid,'updated_at':r.get('updated_at') or datetime.datetime.now(datetime.timezone.utc).isoformat()}
                    out.extend((json.dumps(rec,ensure_ascii=False)+'\n').encode('utf-8'))
                (work/gm.INDEX).write_bytes(out);files.append((work/gm.INDEX,home/gm.INDEX))
            # Only restore assets referenced by selected ordinary sessions.
            filtered={k:[r for r in v if r.get('thread_id','').lower() in selected] for k,v in hd.items() if isinstance(v,list)}
            refs=asset_refs(m,filtered);assets=m.get('generated_assets',{})
            assets={k:v for k,v in assets.items() if k in refs}
            if refs: print(f'本包提供生成图片：{len(assets)}/{len(refs)}，缺失图片无法自动恢复。')
            files+=stage_assets(z,assets,refs,home,work)
            for r in m['roots']:
                p=work/'projects'/r['key'];gm.extract_project(z,'projects/'+r['key']+'/',p);roots.append((p,dests[r['key']]))
            for tid,cwd,title in resume:
                # Ensure that the mapped session working directory is present in
                # the restored payload, not a skipped symlink or deleted folder.
                mapped_dir=Path(cwd)
                found_dir=False
                for staged,dest in roots:
                    rel=gm.path_under(mapped_dir,dest)
                    if rel is not None and (staged/rel).is_dir():found_dir=True;break
                if not found_dir:gm.fail(f'会话 {tid} 的工作目录未包含在项目文件备份中，无法安全恢复。')
                if os.name!='nt':
                    command='CODEX_HOME='+shlex.quote(str(home))+' codex -C '+shlex.quote(cwd)+' resume '+tid
                else:
                    quote=lambda v:"'"+v.replace("'","''")+"'"
                    command='$env:CODEX_HOME='+quote(str(home))+'; codex -C '+quote(cwd)+' resume '+tid
                print(f'  {json.dumps(tid if ssh_target else title,ensure_ascii=False)}: {command}')
            if hasattr(args,'gui_result'):
                if gm.gui_zip_identity(args,z)!=identity:gm.fail('迁移 ZIP 在检查期间发生变化，请重新预检。')
                args.gui_result['restorable_sessions']=len(resume)
                args.gui_result['skipped_sessions']=skip
            imported={'roots':[(dests[r['key']],r['name']) for r in m['roots']],
                      'sessions':[(tid,cwd,session_paths[tid]) for tid,cwd,_ in resume]}
            if args.dry_run:
                print('CLI 预检通过：未修改正式项目文件或会话数据库。')
                return imported
            def check_before_commit():
                gm.local_process_check()
                if state_stamps(home)!=original or gm.file_stamp(home/gm.INDEX)!=index_stamp:
                    gm.fail('目标 CLI 索引在预处理期间发生变化；请关闭应用并重试。')
            check_before_commit()
            # Record the guard atomically with the standard rollback journal.
            extra={'cli_only':True,'cli_state_stamps':original,
                   'cli_file_hashes':{str(dst):gm.file_digest(src) for src,dst in files}}
            bdir=gm.commit_import(home,files,roots,extra_log=extra,pre_commit_check=check_before_commit)
        print('CLI 文件导入完成。备份：',bdir)
        if not ssh_target:
            print('使用上面给出的 codex resume UUID 命令验证续聊。CLI 不保证自动显示桌面项目或在选择器立即列出会话。')
        return imported

def add_commands(sub):
    scan=sub.add_parser('cli-scan',help='只读列出 CLI 普通会话及工作目录');scan.set_defaults(func=scan_cli)
    exp=sub.add_parser('cli-export',help='按工作目录导出 CLI 项目与普通会话')
    exp.add_argument('--directory',type=Path);exp.add_argument('--output',type=Path);exp.add_argument('--yes',action='store_true');exp.add_argument('--files-only',action='store_true');exp.set_defaults(func=export_cli)
    imp=sub.add_parser('cli-import',help='将 CLI 或桌面迁移包导入为本地 CLI 会话')
    imp.add_argument('bundle',nargs='?',type=Path);imp.add_argument('--destination',type=Path);imp.add_argument('--root',action='append');imp.add_argument('--dry-run',action='store_true');imp.add_argument('--no-prompt',action='store_true');imp.add_argument('--yes',action='store_true');imp.add_argument('--files-only',action='store_true');imp.set_defaults(func=import_cli)
