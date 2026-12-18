#!/usr/bin/env python3
"""Repair structured, serialized session paths without editing message/command text."""
import collections, contextlib, hashlib, json, os, re, shutil, sqlite3, sys, tempfile, zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath
import gpt_migrate as gm

IMAGE_SUFFIXES={'.png','.jpg','.jpeg','.webp','.gif'}
OFFSET_FIELDS={'thread_turns':('rollout_byte_offset','rollout_end_byte_offset'),
               'thread_history_projection_state':('next_rollout_byte_offset','items_revision_byte_offset')}

def digest_bytes(v): return hashlib.sha256(v).hexdigest()
def native_path(v,platform): return PureWindowsPath(v) if platform.startswith('win') else PurePosixPath(v)

class PathTranslator:
    def __init__(self,manifest,roots,home,target_platform=None,quarantine_unmapped=False):
        self.source_platform=manifest.get('source_platform','darwin')
        self.target_platform=target_platform or sys.platform
        self.home=home
        self.quarantine_unmapped=quarantine_unmapped
        self.source_generated=str(native_path(manifest['source_codex_home'],self.source_platform)/'generated_images')
        self.mapping=list(roots)+[(self.source_generated,home/'generated_images')]
        gm.validate_root_mappings(self.mapping,self.source_platform)
        self.count=collections.Counter()
        self.external=set()
    def translate(self,v,field,force=False):
        if not isinstance(v,str) or not v: return v
        value,matched=gm.mapped_path(v,self.mapping,self.source_platform)
        if matched:
            if value!=v:self.count[field]+=1
            return value
        # Foreign absolute paths and relative fields required to be absolute
        # get an inert reference path. Never map the old entire user home or
        # entire .codex directory to the new user's real home.
        src=native_path(v,self.source_platform)
        dst=native_path(v,self.target_platform)
        # macOS and Linux both accept POSIX absolute paths, but an old
        # /Users/... or /home/... path is not necessarily meaningful on the
        # other computer. Keep paths already translated to known roots stable.
        target_roots=[new for _,new in self.mapping]+[self.home/'migration-history-references']
        already_target=False
        if dst.is_absolute() and '..' not in dst.parts:
            for root in target_roots:
                try:
                    dst.relative_to(native_path(str(root),self.target_platform))
                    already_target=True
                    break
                except ValueError: pass
        cross_os=gm.platform_label(self.source_platform)!=gm.platform_label(self.target_platform)
        foreign=src.is_absolute() and (not dst.is_absolute() or (self.quarantine_unmapped and cross_os and not already_target))
        if foreign or (force and not dst.is_absolute()):
            key=digest_bytes(v.encode('utf-8'))[:20]
            name=gm.safe_name(src.name or 'path')
            new=str(self.home/'migration-history-references'/key/name)
            self.count[field]+=1; self.external.add(v)
            return new
        return v
    def field(self,obj,k,field,force=False):
        if isinstance(obj,dict) and k in obj and isinstance(obj[k],str):
            obj[k]=self.translate(obj[k],field,force)
    def list_field(self,obj,k,field,force=False):
        if isinstance(obj,dict) and isinstance(obj.get(k),list):
            obj[k]=[self.translate(v,field,force) if isinstance(v,str) else v for v in obj[k]]
    def policy(self,obj):
        if not isinstance(obj,dict):return
        self.list_field(obj,'writable_roots','policy.writable_roots')
        for key in ('file_system','file_system_sandbox_policy','sandbox_policy','permission_profile'):
            if isinstance(obj.get(key),dict):self.policy(obj[key])
        for entry in obj.get('entries',[]) if isinstance(obj.get('entries'),list) else []:
            if isinstance(entry,dict):
                p=entry.get('path')
                if isinstance(p,dict): self.field(p,'path','policy.entry.path')
                elif isinstance(p,str): self.field(entry,'path','policy.entry.path')
    def item(self,obj):
        if not isinstance(obj,dict):return
        kind=obj.get('type')
        if kind in ('commandExecution','command_execution'):
            self.field(obj,'cwd','commandExecution.cwd',True)
            for key in ('commandActions','parsed_cmd'):
                for a in obj.get(key,[]) if isinstance(obj.get(key),list) else []:
                    self.field(a,'path','commandExecution.action.path')
        elif kind in ('fileChange','file_change'):
            changes=obj.get('changes',[])
            if isinstance(changes,list):
                for a in changes:self.field(a,'path','fileChange.path')
            # Some versions use a map keyed by path.
            elif isinstance(changes,dict):
                new={}
                for k,v in changes.items():
                    nk=self.translate(k,'fileChange.map.path')
                    if nk in new:gm.fail('文件变更路径映射冲突。')
                    new[nk]=v
                obj['changes']=new
        elif kind in ('imageView','image_view'):
            self.field(obj,'path','imageView.path',True)
        elif kind in ('imageGeneration','image_generation'):
            for key in ('savedPath','saved_path'):
                self.field(obj,key,'imageGeneration.savedPath',True)
            for key in ('inputImages','input_images'):
                for img in obj.get(key,[]) if isinstance(obj.get(key),list) else []:
                    self.field(img,'path','imageGeneration.inputImages.path',True)
    def settings(self,o):
        if not isinstance(o,dict):return
        self.field(o,'cwd','settings.cwd',True)
        for k in ('workspace_roots','runtime_workspace_roots'):
            self.list_field(o,k,'settings.'+k,True)
        for key in ('permission_profile','file_system_sandbox_policy','sandbox_policy'):
            self.policy(o.get(key))
    def event(self,obj):
        if not isinstance(obj,dict):return
        t=obj.get('type'); p=obj.get('payload')
        if not isinstance(p,dict):return
        if t in ('session_meta','turn_context'):
            self.settings(p)
        elif t=='event_msg':
            self.item(p.get('item'))
            self.settings(p.get('thread_settings'))
        elif t=='world_state':
            state=p.get('state')
            if not isinstance(state,dict):return
            env=state.get('environments')
            if isinstance(env,dict) and isinstance(env.get('environments'),dict):
                # Do not modify remote environments.
                self.field(env['environments'].get('local'),'cwd','world_state.local.cwd',True)
            skills=state.get('host_skills')
            if isinstance(skills,dict) and isinstance(skills.get('roots'),dict):
                skills['roots']={k:self.translate(v,'world_state.skill.root') if isinstance(v,str) else v for k,v in skills['roots'].items()}
            self.field(state.get('agents_md'),'directory','world_state.agents_md.directory')

def rewrite_log(src,dst,tr):
    """Preserve every unchanged line exactly; provide byte-boundary mapping."""
    dst.parent.mkdir(parents=True,exist_ok=True)
    bounds={0:0}; changed=0; oldpos=newpos=0
    with src.open('rb') as a,dst.open('wb') as b:
        for line in a:
            try: obj=json.loads(line)
            except (ValueError,UnicodeError):
                gm.fail(f'会话日志含无效 JSON，无法安全改写：{src.name}')
            before=sum(tr.count.values())
            tr.event(obj)
            if sum(tr.count.values())!=before:
                ending=b'\r\n' if line.endswith(b'\r\n') else b'\n' if line.endswith(b'\n') else b''
                new=(json.dumps(obj,ensure_ascii=False,separators=(',',':')).encode('utf-8')+ending)
                changed+=1
            else:new=line
            b.write(new);oldpos+=len(line);newpos+=len(new);bounds[oldpos]=newpos
    return bounds,changed

def update_json_rows(c,table,tids,tr):
    if not gm.has_table(c,table):return 0
    cols={r['name'] for r in c.execute('PRAGMA table_info('+gm.q(table)+')')}
    if not {'thread_id','item_json'}<=cols:return 0
    pk=gm.key_cols(c,table)
    if not pk:gm.fail(f'{table} 没有主键，无法安全修复。')
    changed=0
    for r in gm.rows(c,table):
        if r.get('thread_id') not in tids:continue
        try:v=json.loads(r['item_json'])
        except (ValueError,TypeError):gm.fail(f'{table} 中存在无法反序列化的原始记录。')
        before=sum(tr.count.values()); tr.item(v)
        if sum(tr.count.values())==before:continue
        result=c.execute('UPDATE '+gm.q(table)+' SET item_json=? WHERE '+' AND '.join(gm.q(k)+'=?' for k in pk),
                         [json.dumps(v,ensure_ascii=False,separators=(',',':'))]+[r[k] for k in pk])
        if result.rowcount!=1:gm.fail('无法唯一定位历史记录。')
        changed+=1
    return changed

def update_offsets(c,tids,boundaries):
    changed=0
    for table,fields in OFFSET_FIELDS.items():
        if not gm.has_table(c,table):continue
        pk=gm.key_cols(c,table)
        cols={r['name'] for r in c.execute('PRAGMA table_info('+gm.q(table)+')')}
        for r in gm.rows(c,table):
            tid=r.get('thread_id')
            if tid not in tids or tid not in boundaries:continue
            patch={}
            for k in fields:
                v=r.get(k)
                if k not in cols or v is None:continue
                b=boundaries[tid]
                if v not in b:gm.fail(f'会话 {tid} 的 {table}.{k} 非 JSONL 行边界；已停止，避免破坏历史索引。')
                if b[v]!=v:patch[k]=b[v]
            if patch:
                res=c.execute('UPDATE '+gm.q(table)+' SET '+','.join(gm.q(k)+'=?' for k in patch)+' WHERE '+' AND '.join(gm.q(k)+'=?' for k in pk),
                              list(patch.values())+[r[k] for k in pk])
                if res.rowcount!=1:gm.fail('无法唯一定位历史偏移。')
                changed+=1
    return changed

def build_mapping(manifest,state_path):
    with contextlib.closing(gm.connect(state_path,True)) as c:
        roots=gm.rows(c,'project_roots')
        mapping=[];ids=set()
        for x in manifest['roots']:
            matches=[r for r in roots if r['project_id']==x['project_id'] and r['position']==x['position']]
            if len(matches)!=1:gm.fail(f"目标数据中找不到所导入的项目根目录：{x['key']}。请先完成项目迁移。")
            mapping.append((x['source'],Path(matches[0]['path'])))
            ids.add(x['project_id'])
        threads=[r for r in gm.rows(c,'threads') if r['id'] in manifest['rollouts']]
        if len(threads)!=len(manifest['rollouts']):gm.fail('目标会话数量与原迁移包不一致；请勿强制修改。')
        for r in threads:
            expected=manifest['assignment'].get(r['id'])
            if expected not in ids or (r.get('project_id') and r['project_id']!=expected):
                gm.fail('目标会话已关联其他项目；请先核对项目。')
        return mapping,threads

def repair_staged(manifest,state_path,history_path,logs,temp,home,quarantine_unmapped=False):
    """Repair staged copies. logs maps thread ID to an on-disk JSONL."""
    mapping,threads=build_mapping(manifest,state_path)
    tr=PathTranslator(manifest,mapping,home,quarantine_unmapped=quarantine_unmapped)
    tids={t['id'] for t in threads}
    boundaries={}; logdest={}; log_changes=0
    for tid in tids:
        src=logs.get(tid)
        if src is None or not src.is_file():gm.fail('找不到已迁移的会话日志：'+tid)
        dst=temp/'normalized'/('rollout-'+tid+'.jsonl')
        # IDs are used only as names after source membership validation.
        if dst.parent!=temp/'normalized':gm.fail('不合法的会话标识。')
        b,n=rewrite_log(src,dst,tr)
        boundaries[tid]=b
        if n:logdest[tid]=dst;log_changes+=n
    with contextlib.closing(gm.connect(state_path)) as c:
        with c:
            for r in threads:
                patch={}
                v=r.get('sandbox_policy')
                if isinstance(v,str):
                    try:o=json.loads(v)
                    except ValueError:o=None
                    if isinstance(o,dict):
                        before=sum(tr.count.values());tr.policy(o)
                        if sum(tr.count.values())!=before:patch['sandbox_policy']=json.dumps(o,ensure_ascii=False,separators=(',',':'))
                if r.get('cwd'):
                    new=tr.translate(r['cwd'],'state.cwd',True)
                    if new!=r['cwd']:patch['cwd']=new
                if patch:
                    c.execute('UPDATE threads SET '+','.join(gm.q(k)+'=?' for k in patch)+' WHERE id=?',list(patch.values())+[r['id']])
        gm.check_db(c)
    with contextlib.closing(gm.connect(history_path)) as c:
        with c:
            items=sum(update_json_rows(c,t,tids,tr) for t in ('thread_items','thread_realtime_items'))
            offsets=update_offsets(c,tids,boundaries)
        gm.check_db(c)
        if c.execute('PRAGMA foreign_key_check').fetchall():gm.fail('修复后历史数据库外键检查失败。')
    print(f'修复 {len(threads)} 条会话：{items} 条历史工具记录、{log_changes} 行会话日志、{offsets} 条字节偏移记录。')
    if tr.external:print(f'注意：{len(tr.external)} 个无法对应目标文件的旧系统路径使用安全历史引用路径；原路径仍在备份及聊天/命令文本中保留。')
    return logdest,tr.count

def asset_refs(manifest,history):
    platform=manifest.get('source_platform','darwin')
    source=native_path(manifest['source_codex_home'],platform)/'generated_images'
    refs=set()
    for table in ('thread_items','thread_realtime_items'):
        for r in history.get(table,[]):
            if r.get('thread_id') not in manifest['rollouts']:continue
            try:o=json.loads(r['item_json'])
            except (ValueError,TypeError):continue
            if o.get('type') not in ('imageGeneration','image_generation'):continue
            vals=[o.get('savedPath'),o.get('saved_path')]
            for key in ('inputImages','input_images'):
                vals.extend(x.get('path') for x in (o.get(key) or []) if isinstance(x,dict))
            for val in vals:
                if not isinstance(val,str):continue
                try: rel=native_path(val,platform).relative_to(source)
                except ValueError:continue
                if len(rel.parts)==2 and rel.parts[0] in manifest['rollouts'] and rel.suffix.lower() in IMAGE_SUFFIXES and '..' not in rel.parts:
                    refs.add(rel.as_posix())
    return refs

def add_assets(z,manifest,history,home):
    refs=asset_refs(manifest,history); records={}
    base=(home/'generated_images').resolve()
    for rel in sorted(refs):
        path=base.joinpath(*gm.safe_member(rel).parts)
        if not path.is_file() or gm.is_link_or_reparse(path) or gm.path_under(path.resolve(),base) is None:continue
        records[rel]=gm.file_digest(path)
        z.write(path,'generated-assets/'+rel)
    print(f'生成的历史图片：已打包 {len(records)}/{len(refs)} 个。')
    return records

def stage_assets(z,records,refs,home,temp):
    files=[]
    base=home/'generated_images'
    if base.exists() and gm.is_link_or_reparse(base):gm.fail('生成图片目录为符号链接/重解析点；为避免越界已停止。')
    for rel,checksum in records.items():
        if rel not in refs:gm.fail('图片补充包包含不属于选定会话的文件。')
        p=gm.safe_member(rel)
        if len(p.parts)!=2 or p.suffix.lower() not in IMAGE_SUFFIXES:gm.fail('无效图片路径。')
        if os.name=='nt':gm.windows_name_check(p)
        dst=home/'generated_images'/Path(*p.parts)
        if gm.path_under(dst.resolve(),base.resolve()) is None or (dst.parent.exists() and gm.is_link_or_reparse(dst.parent)):gm.fail('图片目标路径逃逸或父目录为符号链接。')
        if dst.exists():
            if gm.is_link_or_reparse(dst) or not dst.is_file() or gm.file_digest(dst)!=checksum:gm.fail('目标已存在内容不同或非普通文件的历史图片，未覆盖。')
            continue
        src=temp/'asset-staged'/Path(*p.parts);src.parent.mkdir(parents=True,exist_ok=True)
        if src.exists():
            if gm.file_digest(src)!=checksum:gm.fail('两个图片包中的同路径图片不同。')
            continue
        with z.open('generated-assets/'+rel) as a,src.open('xb') as b:shutil.copyfileobj(a,b)
        if gm.file_digest(src)!=checksum:gm.fail('图片 SHA256 校验失败。')
        files.append((src,dst))
    return files

def load_bundle(path,args=None):
    if path is None or not path.is_file():gm.fail('找不到原始迁移 ZIP。')
    with zipfile.ZipFile(path) as z:
        gm.validate_zip(z)
        raw=z.read('manifest.json')
        data=json.loads(raw),json.loads(z.read('migration/history.json')),digest_bytes(raw)
        if args is not None: return data+(gm.gui_zip_identity(args,z),)
        return data

def export_assets(args):
    bundle=args.bundle or gm.input_path('输入原始迁移 ZIP 路径：')
    m,h,md=load_bundle(bundle)
    if gm.canonical_local_path(m['source_codex_home'])!=gm.canonical_local_path(args.codex_home):
        gm.fail('该 ZIP 不是从当前 .codex 目录导出；请在原电脑运行。')
    target=args.output or gm.input_path('图片补充包保存位置（回车保存桌面）：',gm.desktop_dir()/('GPT-images-'+gm.stamp()+'.zip'))
    target=target.expanduser().resolve()
    if target.exists() or target.suffix.lower()!='.zip':gm.fail('请选择尚不存在的 ZIP 文件名。')
    gm.confirm('这只会打包原迁移包引用的本地生成图片，不复制其他文件或登录信息。继续？',args.yes)
    with zipfile.ZipFile(target,'x',zipfile.ZIP_DEFLATED) as z:
        records=add_assets(z,m,h,args.codex_home)
        z.writestr('asset-manifest.json',json.dumps({'format':1,'source_manifest_sha256':md,'assets':records},ensure_ascii=False))
    with zipfile.ZipFile(target) as z:
        if z.testzip():gm.fail('图片补充 ZIP 校验失败。')
    print('图片补充包已保存：',target)

def repair_paths(args):
    home=args.codex_home
    bundle=args.bundle or gm.input_path('输入上次用于迁移的原始 ZIP 路径：')
    m,h,md,bundle_identity=load_bundle(bundle,args)
    if args.assets: ap=args.assets.expanduser().resolve()
    elif not args.no_prompt: ap=gm.input_path('有图片补充包请输入路径，没有直接回车跳过：')
    else: ap=None
    refs=asset_refs(m,h)
    if not args.dry_run:gm.local_process_check()
    with tempfile.TemporaryDirectory(prefix='.gpt-path-repair-',dir=home) as tmp:
        work=Path(tmp).resolve()
        sig={n:gm.backup(home/n,work/n) for n in (gm.STATE,gm.HISTORY)}
        _,threads=build_mapping(m,work/gm.STATE)
        logs={}; stamps={}
        for t in threads:
            rel=gm.safe_member(m['rollouts'][t['id']]);p=home.joinpath(*rel.parts)
            if rel.parts[0] not in ('sessions','archived_sessions') or rel.suffix!='.jsonl' or not p.is_file():gm.fail('找不到原迁移日志。')
            if Path(t['rollout_path']).resolve()!=p.resolve():gm.fail('数据库日志路径与原迁移包不一致。')
            logs[t['id']]=p;stamps[p]=gm.file_stamp(p)
        changed,count=repair_staged(m,work/gm.STATE,work/gm.HISTORY,logs,work,home)
        files=[(src,logs[tid]) for tid,src in changed.items()]
        if count:
            files += [(work/gm.STATE,home/gm.STATE),(work/gm.HISTORY,home/gm.HISTORY)]
        supplemental_identity=None
        with zipfile.ZipFile(bundle) as z:
            if gm.gui_zip_identity(args,z)!=bundle_identity:gm.fail('原迁移 ZIP 在检查期间已变化。请重新预检。')
            files+=stage_assets(z,m.get('generated_assets',{}),refs,home,work)
        if ap:
            with zipfile.ZipFile(ap) as z:
                supplemental_identity=gm.gui_zip_identity(args,z)
                names=z.namelist()
                if len(names)!=len(set(names)):gm.fail('图片包含重复文件名。')
                for name in names:gm.safe_member(name)
                info=json.loads(z.read('asset-manifest.json'))
                if info.get('source_manifest_sha256')!=md:gm.fail('图片补充包与原迁移包不匹配。')
                files+=stage_assets(z,info['assets'],refs,home,work)
        available=sum(1 for rel in refs if (home/'generated_images'/Path(*PurePosixPath(rel).parts)).is_file() or any(str(dst)==str(home/'generated_images'/Path(*PurePosixPath(rel).parts)) for _,dst in files))
        print(f'历史生成图片可用 {available}/{len(refs)} 个；缺失的图片可在原电脑导出补充包。')
        gm.gui_repair_plan(args,{'bundle_sha256':bundle_identity,'assets_sha256':supplemental_identity,
                                 'affected_files':sorted(str(dst) for _,dst in files)})
        if args.dry_run:
            print('预检通过，未修改目标正式数据。');return
        if not files:print('没有需要修复的记录。');return
        gm.confirm('已退出目标应用？修复会备份原历史数据库和被改写的会话日志，不更改聊天正文。继续？',args.yes)
        gm.local_process_check()
        if any(gm.db_stamps(home/n)!=v for n,v in sig.items()) or any(gm.file_stamp(x)!=v for x,v in stamps.items()):
            gm.fail('会话数据库或日志在修复期间发生变化，请关闭应用后重试。')
        bdir=gm.commit_import(home,files,[],replace_existing={logs[tid] for tid in changed})
    print('会话路径修复完成；原数据库和日志备份：',bdir)
    print('启动 ChatGPT/Codex 后重新打开已迁移的会话。')
