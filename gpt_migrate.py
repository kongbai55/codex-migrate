#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline, selective local ChatGPT/Codex project migration. Standard library only."""
import argparse, base64, collections, contextlib, csv, datetime, hashlib, io, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, zipfile, time, stat, unicodedata, shlex, uuid
from pathlib import Path, PurePosixPath, PureWindowsPath
if __name__=='__main__': sys.modules.setdefault('gpt_migrate',sys.modules[__name__])

VERSION = '5.4.0'
STATE = 'state_5.sqlite'
HISTORY = 'thread_history_1.sqlite'
INDEX = 'session_index.jsonl'
GLOBAL = '.codex-global-state.sqlite'
APP_DATABASES = (STATE,HISTORY,GLOBAL)
STATE_TABLES = ('projects','project_roots','thread_sections','threads','thread_dynamic_tools','thread_spawn_edges','thread_attachments','thread_read_receipts','session_model_ids','guardian_review_feedback')
HISTORY_TABLES = ('thread_turns','thread_items','thread_history_projection_state','thread_realtime_items')
# A target must understand the identity/path/content fields. Only known
# non-core metadata may be omitted, with separate explicit consent if used.
CORE_COLUMNS = {
    'projects': {'id','name','position'},
    'project_roots': {'project_id','position','path'},
    'threads': {'id','rollout_path','cwd','title','project_id'},
    'thread_turns': {'thread_id','turn_id','rollout_byte_offset'},
    'thread_items': {'thread_id','item_id','item_json'},
    'thread_history_projection_state': {'thread_id','next_rollout_byte_offset'},
}
OPTIONAL_MISSING_TABLES = {'thread_read_receipts','session_model_ids','guardian_review_feedback'}
OPTIONAL_COLUMNS = {
    'threads': {'agent_nickname','agent_role','git_sha','git_branch','git_origin_url',
                'memory_mode','model','reasoning_effort','agent_path','created_at_ms',
                'updated_at_ms','thread_source','preview','recency_at','recency_at_ms',
                'name','is_pinned','thread_section_id','section_position','section_entered_at_ms',
                'originator','daybreak_enabled','creator_user_id','creator_account_id',
                'attached_thread_parent_id','first_user_message','tokens_used','has_user_event',
                'cli_version','archived_at'},
    'thread_sections': {'appearance'},
    'thread_dynamic_tools': {'defer_loading','namespace'},
    'thread_turns': {'error_json','started_at','completed_at','duration_ms',
                     'first_user_item_id','final_agent_item_id','rollout_end_ordinal',
                     'rollout_end_byte_offset','root_turn_id','client_turn_id'},
    'thread_items': {'item_type','updated_at_ordinal','started_at_ms','completed_at_ms'},
    'thread_history_projection_state': {'items_revision','items_revision_byte_offset'},
}
RESERVED = {'CON','PRN','AUX','NUL', *(f'COM{i}' for i in range(1,10)), *(f'LPT{i}' for i in range(1,10)), 'CONIN$', 'CONOUT$'}

class MigrationError(Exception): pass

def fail(s): raise MigrationError(s)
def stamp(): return datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
def default_home():
    return Path(os.environ.get('CODEX_HOME') or str(Path.home()/'.codex')).expanduser().resolve()

def desktop_dir():
    # Linux desktop folders can be localized; never execute the XDG config.
    if sys.platform.startswith('linux'):
        try:
            r=subprocess.run(['xdg-user-dir','DESKTOP'],capture_output=True,text=True,timeout=3,check=True)
            p=Path(r.stdout.strip())
            if p.is_absolute() and p.is_dir(): return p
        except (OSError,subprocess.SubprocessError): pass
    p=Path.home()/'Desktop'
    return p if p.is_dir() else Path.home()

def check_data_path(home,path):
    rel=path_under(path,home)
    if rel is None or '..' in rel.parts: fail('应用数据路径不在指定目录内。')
    p=home
    for part in rel.parts:
        p=p/part
        if os.path.lexists(p) and is_link_or_reparse(p):
            fail(f'应用数据路径存在符号链接或重解析点，拒绝自动读写：{p}')

def check_storage_layout(home):
    # This tool stages both SQLite files and logs under one application root.
    # Do not silently use stale default DBs when Codex uses a separate SQLite root.
    for name in (*APP_DATABASES,INDEX,'sessions','archived_sessions','generated_images','migration-backups','.chatgpt-projects'):
        check_data_path(home,home/name)
        if name in APP_DATABASES:
            for suffix in ('-wal','-shm','-journal'): check_data_path(home,home/(name+suffix))
    sqlite_home=os.environ.get('CODEX_SQLITE_HOME')
    config=home/'config.toml'
    if config.is_file():
        try:
            content=config.read_text(encoding='utf-8')
            try: import tomllib
            except ImportError:
                # Python 3.9/3.10: refuse ambiguous explicit sqlite_home rather
                # than guess a TOML path (including a quoted key).
                if re.search(r'(?m)^\s*["\']?sqlite_home["\']?\s*=',content):
                    fail('检测到 sqlite_home 配置。请使用 Python 3.11+ 诊断；分离的 SQLite 目录不支持自动迁移。')
            else:
                try: value=tomllib.loads(content).get('sqlite_home')
                except ValueError: fail('无法解析 config.toml；请确认 Codex 数据库目录后重试。')
                if value is not None:
                    if not isinstance(value,str): fail('sqlite_home 配置不是路径。')
                    sqlite_home=value
        except OSError as exc: fail(f'无法确认 SQLite 存储目录：{exc}')
    if sqlite_home and Path(sqlite_home).expanduser().resolve()!=home:
        fail('检测到独立的 SQLite 目录（CODEX_SQLITE_HOME / sqlite_home）。本工具暂不支持数据库与会话目录分离的安装；已停止，避免读写错误的数据库。')

def json_default(x):
    if isinstance(x,bytes): return {'__migration_binary__':base64.b64encode(x).decode('ascii')}
    raise TypeError(type(x).__name__)
def json_hook(x):
    if set(x)=={'__migration_binary__'}: return base64.b64decode(x['__migration_binary__'],validate=True)
    return x

def dumps(x): return json.dumps(x,ensure_ascii=False,default=json_default,indent=2)
def read_json(s): return json.loads(s,object_hook=json_hook)
def q(name): return '"'+name.replace('"','""')+'"'
def platform_label(platform=None):
    v=platform or sys.platform
    return 'Windows' if v.startswith('win') else 'Mac' if v=='darwin' else 'Linux' if v.startswith('linux') else v

def input_path(prompt,default=None):
    value=input(prompt).strip()
    if not value: return default
    if value.startswith('"') and value.endswith('"'): value=value[1:-1]
    elif os.name!='nt' and ('\\ ' in value or value.startswith("'")):
        try:
            pieces=shlex.split(value)
            if len(pieces)==1: value=pieces[0]
        except ValueError: pass
    return Path(value).expanduser().resolve()

def connect(p,ro=False):
    if not p.is_file():
        candidates=', '.join(x.name for x in p.parent.glob('*.sqlite') if x.name.startswith(('state_','thread_history_')))
        fail(f'数据库不存在：{p}。请先安装并启动同一版本 ChatGPT/Codex 一次。'+(f'发现其他数据库：{candidates}' if candidates else ''))
    try:
        c=sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True,timeout=10) if ro else sqlite3.connect(p,timeout=10)
        c.row_factory=sqlite3.Row
        return c
    except sqlite3.Error as exc:
        fail(f'打开数据库失败：{p}；{exc}')

def file_digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''): h.update(chunk)
    return h.hexdigest()

def db_parts(path): return [path,Path(str(path)+'-wal'),Path(str(path)+'-journal')]

def file_stamp(path):
    try:
        x=path.stat(); return (x.st_size,x.st_mtime_ns,x.st_ino)
    except FileNotFoundError: return None

def db_stamps(src): return {p.name:file_stamp(p) for p in db_parts(src)}

def backup(src,dst):
    # Recover a verified copy in a writable temporary directory instead
    # of opening the original WAL-mode SQLite file without its WAL/SHM.
    if not src.is_file():
        candidates=', '.join(x.name for x in src.parent.glob('*.sqlite') if x.name.startswith(('state_','thread_history_')))
        fail(f'找不到数据库：{src}。请先启动并登录相同版本的应用。'+(f'发现：{candidates}' if candidates else ''))
    dst.parent.mkdir(parents=True,exist_ok=True)
    if dst.exists(): fail(f'暂存数据库已存在：{dst}')
    try:
        with tempfile.TemporaryDirectory(prefix='db-recovery-',dir=dst.parent) as tmp:
            stage=Path(tmp).resolve()/src.name
            good=False; last_error=None
            for attempt in range(3):
                before=db_stamps(src)
                try:
                    for original in db_parts(src):
                        target=stage.parent/original.name
                        target.unlink(missing_ok=True)
                        if before[original.name] is not None: shutil.copyfile(original,target)
                    after=db_stamps(src)
                    good=before==after and all(
                        before[o.name] is None or file_digest(o)==file_digest(stage.parent/o.name)
                        for o in db_parts(src)
                    ) and after==db_stamps(src)
                    if good: break
                except OSError as exc:
                    last_error=exc; good=False
                time.sleep(.2)
            if not good: fail(f'数据库在复制时发生变化或文件无法读取：{src}。请完全退出 ChatGPT/Codex、VS Code 扩展和 CLI 后重试。'+(f' ({last_error})' if last_error else ''))
            with contextlib.closing(sqlite3.connect(stage,timeout=10)) as a, contextlib.closing(sqlite3.connect(dst,timeout=10)) as b:
                a.execute('SELECT count(*) FROM sqlite_master').fetchone()
                a.backup(b)
                if b.execute('PRAGMA journal_mode=DELETE').fetchone()[0].lower()!='delete':
                    fail(f'无法将暂存数据库转换成独立文件：{dst}')
                if b.execute('PRAGMA quick_check').fetchone()[0]!='ok':
                    fail(f'暂存数据库完整性检查失败：{src}')
            return after
    except (OSError,sqlite3.Error) as exc:
        fail(f'复制/恢复 SQLite 快照失败：{src} → {dst}；{exc}。请退出应用并检查目录权限及可用空间。')

def rows(c,table):
    if not has_table(c,table): return []
    return [dict(r) for r in c.execute('SELECT * FROM '+q(table))]
def has_table(c,t): return c.execute('SELECT 1 FROM sqlite_master WHERE type=\'table\' AND name=?',(t,)).fetchone() is not None

def schema(c,table):
    return [[r['name'],r['type'],r['notnull'],r['dflt_value'],r['pk']] for r in c.execute('PRAGMA table_info('+q(table)+')')]
def db_signature(c,tables):
    mig=[]
    if has_table(c,'_sqlx_migrations'):
        mig=[list(r) for r in c.execute('SELECT version,checksum FROM _sqlx_migrations ORDER BY version')]
    return {'tables':{t:schema(c,t) for t in tables if has_table(c,t)}, 'migrations':mig}

def check_db(c):
    result=c.execute('PRAGMA integrity_check').fetchone()[0]
    if result!='ok': fail('SQLite 完整性检查失败：'+str(result))

def path_under(path,root):
    try: return Path(path).relative_to(Path(root))
    except (ValueError,TypeError): return None

def legacy_assignments(home,projects,threads):
    # Read the old renderer index only for local associations. Never migrate
    # its device IDs, remote controls, OAuth settings or account preferences.
    p=home/'.codex-global-state.sqlite'
    if not p.is_file(): return {}
    try:
        with tempfile.TemporaryDirectory(prefix='gpt-legacy-') as tmp, contextlib.ExitStack() as stack:
            copy=Path(tmp).resolve()/p.name; backup(p,copy)
            c=stack.enter_context(contextlib.closing(connect(copy,True)))
            def get(k):
                a=c.execute('SELECT value FROM settings WHERE scope=? AND key=?',('global',k)).fetchone()
                return json.loads(a[0]) if a else {}
            maps=get('app-server-project-id-by-legacy-project-id-by-host')
            assignments=get('thread-project-assignments')
        pids={p['id'] for p in projects}; tids={t['id'] for t in threads}; converted={}
        for tid,a in assignments.items():
            if tid not in tids or not isinstance(a,dict) or a.get('projectKind')!='local': continue
            legacy=a.get('projectId'); poss={mp.get(legacy) for mp in maps.values() if isinstance(mp,dict)} & pids
            if legacy in pids: poss.add(legacy)
            if len(poss)==1: converted[tid]=next(iter(poss))
        return converted
    except (MigrationError,sqlite3.Error,ValueError,TypeError,KeyError,AttributeError) as exc:
        print(f'提示：旧版项目关联索引暂不可读，将使用项目 ID/工作目录匹配（{exc}）。')
        return {}

def inventory(c,home=None):
    projects=rows(c,'projects'); roots=rows(c,'project_roots'); threads=rows(c,'threads')
    if not has_table(c,'projects') or not has_table(c,'project_roots') or not has_table(c,'threads'):
        fail('当前数据库结构与本工具不兼容。不要直接复制数据库。')
    by=collections.defaultdict(list)
    for r in roots: by[r['project_id']].append(r)
    pids={p['id'] for p in projects}
    assignment={}
    legacy=legacy_assignments(home,projects,threads) if home else {}
    for t in threads:
        if t.get('project_id') in pids: assignment[t['id']]=t['project_id']; continue
        if t['id'] in legacy: assignment[t['id']]=legacy[t['id']]; continue
        # Older local threads are associated by the deepest matching root.
        candidates=[]
        for r in roots:
            if t.get('cwd') and path_under(t['cwd'],r['path']) is not None: candidates.append((len(Path(r['path']).parts),r['project_id']))
        if candidates:
            candidates.sort(reverse=True)
            best={pid for depth,pid in candidates if depth==candidates[0][0]}
            if len(best)==1: assignment[t['id']]=next(iter(best))
    return sorted(projects,key=lambda p:(p.get('position',0),p['name'])),by,threads,assignment

def display(projects,by,threads,assignment):
    print('\n本地项目列表（按项目索引、旧版关联或工作目录匹配会话）：')
    for i,p in enumerate(projects,1):
        selected=[t for t in threads if assignment.get(t['id'])==p['id']]
        count=len(selected); user_count=sum(1 for t in selected if visible_user_thread(t))
        print(f'  {i}. {p["name"]}  ({user_count} 条普通会话，{count-user_count} 条内部记录)  ID: {p["id"]}')
        for r in sorted(by[p['id']],key=lambda r:r['position']):
            print('     '+r['path']+(' [目录不存在]' if not Path(r['path']).is_dir() else ''))
    print(f'未关联任何项目的本地会话：{len(threads)-len(assignment)}（不会自动导出）')

def choose(projects,selectors,exact_ids=False):
    if selectors:
        selected=[]
        for s in selectors:
            if not exact_ids and s.lower()=='all': return projects
            hits=[p for p in projects if p['id']==s or (not exact_ids and p['name']==s)]
            if not exact_ids and not hits and s.isdecimal() and 1<=int(s)<=len(projects): hits=[projects[int(s)-1]]
            if len(hits)!=1: fail(f'项目选择不唯一或不存在：{s}。请使用列表编号或项目 ID。')
            if hits[0] not in selected: selected.append(hits[0])
        return selected
    ans=input('输入项目编号（多个用逗号），或 all 导出全部：').strip()
    if not ans: fail('未选择项目。')
    return choose(projects,[v.strip() for v in ans.split(',')])

def select_state(c,projects,by,threads,assignment):
    ids={p['id'] for p in projects}
    candidates=[dict(t) for t in threads if assignment.get(t['id']) in ids]
    tids={t['id'] for t in candidates}
    roots=[r for p in projects for r in sorted(by[p['id']],key=lambda r:r['position'])]
    section_ids={t.get('thread_section_id') for t in candidates if t.get('thread_section_id')}
    data={'projects':projects,'project_roots':roots,'thread_sections':[r for r in rows(c,'thread_sections') if r['id'] in section_ids],'threads':candidates}
    for t in STATE_TABLES[4:]:
        if t=='thread_spawn_edges': data[t]=[r for r in rows(c,t) if r['parent_thread_id'] in tids and r['child_thread_id'] in tids]
        elif t=='session_model_ids': data[t]=[r for r in rows(c,t) if r['session_id'] in tids]
        else: data[t]=[r for r in rows(c,t) if r.get('thread_id') in tids]
    return data

def safe_name(name):
    name=re.sub(r'[<>:"/\\|?*\x00-\x1f]','_',name).strip(' .') or 'project'
    if name.split('.')[0].upper() in RESERVED: name='_'+name
    return name[:70]

def safe_member(name):
    if not isinstance(name,str) or '\\' in name or '\x00' in name: fail('压缩包路径不安全。')
    p=PurePosixPath(name)
    if p.is_absolute() or not p.parts or any(x in ('','..','.') for x in p.parts): fail('压缩包路径不安全：'+name)
    if str(p)!=name.rstrip('/'): fail('压缩包含不规范路径：'+name)
    return p

def windows_name_check(p):
    for part in p.parts:
        if any(ord(c)<32 or c in '<>:"/\\|?*' for c in part) or part.endswith((' ','.')) or part.split('.')[0].upper() in RESERVED:
            fail(f'Windows 不支持的文件名：{part}。请在源电脑改名后重新导出。')

def is_link_or_reparse(path):
    try:
        st=path.lstat()
        return stat.S_ISLNK(st.st_mode) or bool(getattr(st,'st_file_attributes',0)&getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',0))
    except OSError: return True

def iter_project_files(root,output,skipped):
    if not root.is_dir(): fail(f'项目根目录不存在：{root}')
    if is_link_or_reparse(root): fail(f'根目录为符号链接或重解析点，请先选择真实目录：{root}')
    def walk_error(exc): fail(f"无法完整读取项目目录：{exc}")
    for dp,dirs,files in os.walk(root,followlinks=False,onerror=walk_error):
        base=Path(dp)
        for d in list(dirs):
            p=base/d
            if is_link_or_reparse(p): dirs.remove(d); skipped.append(f'符号链接/重解析点目录：{p}')
        for f in files:
            p=base/f
            if p==output or p==output.with_suffix(output.suffix+'.partial'): continue
            if is_link_or_reparse(p) or not p.is_file(): skipped.append(f'符号链接、重解析点或特殊文件：{p}'); continue
            yield p,p.relative_to(root)
        if not dirs and not files: yield None,base.relative_to(root)

def transcript(history,thread):
    out=['# '+(thread.get('title') or thread.get('name') or thread['id']),'',f'会话 ID：{thread["id"]}',f'原始工作目录：{thread.get("cwd","")}','', '仅提取对话文本；完整事件保存在迁移包中。','']
    for r in sorted(history,key=lambda r:r.get('rollout_ordinal',0)):
        if r.get('item_type') not in ('userMessage','agentMessage'): continue
        try: item=json.loads(r['item_json'])
        except (ValueError,TypeError): continue
        if r['item_type']=='userMessage':
            body='\n'.join(x.get('text','') for x in item.get('content',[]) if isinstance(x,dict) and x.get('type')=='text')
            label='用户'
        else: body=item.get('text',''); label='ChatGPT'
        if body: out.extend(['## '+label,'',body,''])
    return '\n'.join(out)

def linux_desktop_involved(source_platform=None):
    return sys.platform.startswith('linux') or (isinstance(source_platform,str) and source_platform.startswith('linux'))

def verify_core_schema(c,filename):
    required=STATE_TABLES if filename==STATE else HISTORY_TABLES if filename==HISTORY else ()
    for name in required:
        cols=CORE_COLUMNS.get(name)
        if not cols:continue
        actual={r['name'] for r in c.execute('PRAGMA table_info('+q(name)+')')}
        if not cols<=actual:
            fail(f'{filename} 的 {name} 缺少桌面项目所需字段：'+', '.join(sorted(cols-actual)))
    check_db(c)

def verify_renderer_schema(c,home,initialized=False):
    if not has_table(c,'settings'):fail('桌面侧边栏数据库缺少 settings 表。')
    cols={r['name'] for r in c.execute('PRAGMA table_info(settings)')}
    if not {'scope','key','value'}<=cols or key_cols(c,'settings')!=['scope','key']:
        fail('桌面侧边栏 settings 表主键/字段不兼容。')
    if initialized:
        # Avoid treating an empty or unrelated CLI SQLite store as a desktop
        # renderer. First create a local project in the actual target app.
        present={r['key'] for r in c.execute("SELECT key FROM settings WHERE scope='global'")}
        if not {'local-projects','app-server-project-id-by-legacy-project-id-by-host'}<=present:
            fail('桌面端侧边栏尚未初始化或属于未知版本；请先登录桌面端并创建一个普通本地测试项目，然后完全退出。')
        local=read_renderer_setting(c,'local-projects',{})
        mapping=read_renderer_setting(c,'app-server-project-id-by-legacy-project-id-by-host',{})
        exact=[k for k in mapping if isinstance(k,str) and k.startswith('local:') and canonical_local_path(k[len('local:'):])==canonical_local_path(home)]
        if len(exact)!=1 or not isinstance(mapping[exact[0]],dict):
            fail('桌面端当前本地主机与所选 CODEX_HOME 的侧边栏映射不匹配；请核对目录并创建普通本地测试项目。')
        hostmap=mapping[exact[0]]
        def ordinary_record(lid,pid):
            rec=local.get(lid)
            if not isinstance(rec,dict) or rec.get('chatGptBacking') or not isinstance(pid,str) or not pid:return False
            roots=rec.get('rootPaths')
            return isinstance(roots,list) and bool(roots) and all(isinstance(x,str) and Path(x).is_absolute() for x in roots)
        if not any(ordinary_record(lid,pid) for lid,pid in hostmap.items()):
            fail('未发现已初始化的普通本地项目与主机映射。请先在桌面端创建一个普通本地测试项目。')
    check_db(c)

def verify_linux_desktop_source(home,tmp):
    snap=tmp/GLOBAL
    if not (home/GLOBAL).is_file():
        fail(f'未找到 Linux 桌面侧边栏数据库：{home/GLOBAL}。请启动并登录桌面应用，创建普通本地项目；若只安装 CLI，请使用菜单 10–13。')
    stamp=backup(home/GLOBAL,snap)
    with contextlib.closing(connect(snap,True)) as c:verify_renderer_schema(c,home,initialized=True)
    return stamp

def verify_rollout_identity(path,tid):
    with path.open('rb') as f:
        try:meta=json.loads(f.readline())
        except (ValueError,UnicodeError):fail(f'会话 {tid} 缺少有效 JSONL 首行。')
    if not isinstance(meta,dict) or meta.get('type')!='session_meta' or not isinstance(meta.get('payload'),dict):
        fail(f'会话 {tid} 日志未以 session_meta 开始。')
    recorded=meta['payload'].get('id')
    if recorded is not None and (not isinstance(recorded,str) or recorded.lower()!=str(tid).lower()):
        fail(f'会话 {tid} 的日志首行 ID 与会话数据库不一致，拒绝迁移。')

def scan(args):
    with tempfile.TemporaryDirectory(prefix='gpt-scan-') as tmp:
        work=Path(tmp).resolve(); cp=work/STATE; backup(args.codex_home/STATE,cp)
        if sys.platform.startswith('linux'): verify_linux_desktop_source(args.codex_home,work)
        with contextlib.closing(connect(cp,True)) as c:
            if sys.platform.startswith('linux'): verify_core_schema(c,STATE)
            inv=inventory(c,args.codex_home)
            display(*inv)
            if hasattr(args,'gui_result'):
                projects,by,threads,assignment=inv
                counts=collections.Counter(assignment[t['id']] for t in threads if t['id'] in assignment and visible_user_thread(t))
                args.gui_result['projects']=[
                    {'id':p['id'],'name':p['name'],'sessions':counts[p['id']],
                     'roots':[{'path':r['path'],'exists':Path(r['path']).is_dir()} for r in sorted(by[p['id']],key=lambda r:r['position'])]}
                    for p in projects
                ]

def diagnose(args):
    home=args.codex_home
    print(f'平台：{platform_label()}；Python：{sys.version.split()[0]}；SQLite：{sqlite3.sqlite_version}')
    print(f'应用数据目录：{home}')
    with tempfile.TemporaryDirectory(prefix='gpt-diagnose-') as tmp:
        for name in (STATE,HISTORY,GLOBAL):
            p=home/name
            print(f'检查 {p.name}：文件存在={p.is_file()}，WAL={Path(str(p)+"-wal").exists()}，SHM={Path(str(p)+"-shm").exists()}',flush=True)
            if name==GLOBAL and not p.is_file() and not sys.platform.startswith('linux'):
                print('  注意：桌面侧边栏数据库不存在；请先初始化桌面端。');continue
            if name==GLOBAL and not p.is_file():
                fail('Linux 桌面侧边栏数据库未找到；请先初始化桌面端。纯 CLI 用户使用菜单 13。')
            cp=Path(tmp).resolve()/name
            backup(p,cp)
            with contextlib.closing(connect(cp,True)) as c:
                if name==GLOBAL:verify_renderer_schema(c,home,initialized=sys.platform.startswith('linux'))
                else:verify_core_schema(c,name)
            print('  独立快照、核心结构和完整性检查通过。',flush=True)
    print('桌面项目存储诊断结束。原数据库未被修改。')

def confirm(prompt,yes=False):
    if yes: return
    if input(prompt+' [输入 YES 确认]：').strip()!='YES': fail('已取消，未执行迁移。')

def export_bundle(args):
    home=args.codex_home
    print(f'正在读取 {platform_label()} 的数据库：{home}',flush=True)
    linux_source=sys.platform.startswith('linux')
    if linux_source:local_process_check()
    with tempfile.TemporaryDirectory(prefix='gpt-export-') as tmp:
        tmp=Path(tmp).resolve();source_stamps={}
        if linux_source:source_stamps[GLOBAL]=verify_linux_desktop_source(home,tmp)
        for name in (STATE,HISTORY):
            print(f'  正在创建 {name} 的一致性快照……',flush=True)
            source_stamps[name]=backup(home/name,tmp/name)
        with contextlib.closing(connect(tmp/STATE,True)) as c, contextlib.closing(connect(tmp/HISTORY,True)) as hist:
            if linux_source:
                verify_core_schema(c,STATE);verify_core_schema(hist,HISTORY)
            inv=inventory(c,home); display(*inv); projects=choose(inv[0],args.project,exact_ids=hasattr(args,'gui_result'))
            if args.output: output=args.output.expanduser().resolve()
            else:
                base=desktop_dir()
                default=base/f'GPT-migration-{stamp()}.zip'
                output=input_path(f'迁移包保存位置（默认 {default}）：',default)
            if output.suffix.lower()!='.zip': fail('导出文件必须使用 .zip 后缀。')
            if output.exists() or output.with_suffix(output.suffix+'.partial').exists(): fail('导出文件已存在，请换一个文件名。')
            data=select_state(c,projects,*inv[1:]); tids={t['id'] for t in data['threads']}
            hd={t:[r for r in rows(hist,t) if r.get('thread_id') in tids] for t in HISTORY_TABLES}
            signatures={STATE:db_signature(c,STATE_TABLES),HISTORY:db_signature(hist,HISTORY_TABLES)}
            selected_roots=data['project_roots']
            if not selected_roots: fail('所选项目没有本地根目录。')
            for r in selected_roots:
                stored_root=Path(r['path']);root=stored_root.resolve()
                # Avoid accidental broad backup of the entire home/system, or .codex contents.
                if root in (Path.home().resolve(), Path(root.anchor), home.resolve()) or path_under(home.resolve(),root) is not None: fail(f'根目录过宽或包含应用凭据，不支持自动导出：{root}')
                if path_under(root,home) is not None:
                    managed_rel=path_under(root,home/'.chatgpt-projects')
                    if managed_rel is None or len(managed_rel.parts)!=1 or managed_rel.name.startswith('.'):
                        fail('禁止将 .codex 内部应用数据子目录作为普通项目导出。')
                    check_data_path(home,stored_root)
                if path_under(stored_root,home) is not None:check_data_path(home,stored_root)
            manifest={'format':1,'mode':'desktop','tool_version':VERSION,'created_at':datetime.datetime.now().isoformat(),'source_platform':sys.platform,'source_codex_home':str(home),'schema':signatures,'assignment':{tid:inv[3][tid] for tid in tids},'roots':[],'rollouts':{},'missing_rollouts':[],'skipped':[],'session_index':[]}
            confirm('请先退出 ChatGPT/Codex 以避免会话继续写入。迁移包包含所选项目文件和本地会话（可能含敏感内容），仅在可信设备之间传输；不复制应用登录凭据。继续导出？',args.yes)
            output.parent.mkdir(parents=True,exist_ok=True); partial=output.with_suffix(output.suffix+'.partial')
            source_log_stamps={};source_index_stamp=file_stamp(home/INDEX)
            try:
                with zipfile.ZipFile(partial,'w',zipfile.ZIP_DEFLATED,compresslevel=3,allowZip64=True) as z:
                    for i,r in enumerate(selected_roots):
                        root=Path(r['path']); key=f'root-{i+1:03d}'; managed=path_under(root,home/'.chatgpt-projects')
                        info={'key':key,'project_id':r['project_id'],'position':r['position'],'source':str(root),'name':root.name,'managed':managed.as_posix() if managed is not None else None}
                        manifest['roots'].append(info)
                        print(f'打包项目文件：{root}',flush=True); count=0
                        z.writestr(f'projects/{key}/','')
                        for f,rel in iter_project_files(root,output,manifest['skipped']):
                            if f is None:
                                if rel.parts: z.writestr(f'projects/{key}/{rel.as_posix()}/','')
                            else:
                                z.write(f,f'projects/{key}/{rel.as_posix()}'); count+=1
                        print(f'  已打包 {count} 个文件',flush=True)
                        if managed is not None and len(managed.parts)==1:
                            meta=home/'.chatgpt-projects'/'.metadata'/(managed.name+'.json')
                            if meta.is_file() and not meta.is_symlink():
                                z.write(meta,f'managed-metadata/{key}.json'); info['managed_metadata']=True
                    history_by=collections.defaultdict(list)
                    for item in hd.get('thread_items',[]): history_by[item['thread_id']].append(item)
                    for t in data['threads']:
                        tid=t['id']; rollout=Path(t['rollout_path']); rel=path_under(rollout,home)
                        # Only copy actual rollout files located in known session stores.
                        if rel is not None and rel.parts and rel.parts[0] in ('sessions','archived_sessions') and rollout.is_file() and not is_link_or_reparse(rollout):
                            check_data_path(home,rollout)
                            source_log_stamps[rollout]=file_stamp(rollout)
                            if linux_source:verify_rollout_identity(rollout,tid)
                            arc='rollouts/'+rel.as_posix(); z.write(rollout,arc); manifest['rollouts'][tid]=rel.as_posix()
                        else: manifest['missing_rollouts'].append(tid)
                        z.writestr('conversations/'+safe_name(t.get('title') or tid)+'-'+safe_name(tid)+'.md',transcript(history_by[tid],t))
                    idx=home/INDEX
                    if idx.is_file():
                        for line in idx.read_text(encoding='utf-8').splitlines():
                            try: item=json.loads(line)
                            except ValueError: continue
                            if item.get('id') in tids: manifest['session_index'].append(item)
                    if args.include_config and (home/'config.toml').is_file():
                        z.write(home/'config.toml','review-only/config.toml')
                    from path_repair import add_assets
                    manifest['generated_assets']=add_assets(z,manifest,hd,home)
                    z.writestr('migration/state.json',dumps(data)); z.writestr('migration/history.json',dumps(hd)); z.writestr('manifest.json',dumps(manifest))
                    z.writestr('请先阅读.txt','本包包含项目文件、已选会话历史及项目元数据。请勿上传公开网盘。conversations 下为可阅读的 Markdown 备份。使用原工具的 import 命令恢复；不要手动覆盖 .codex 数据。')
                with zipfile.ZipFile(partial) as z:
                    validate_zip(z,windows_target=False)
                    bad=z.testzip()
                    if bad: fail('ZIP 校验失败：'+bad)
                if linux_source:
                    local_process_check()
                    if any(db_stamps(home/name)!=sig for name,sig in source_stamps.items()) or file_stamp(home/INDEX)!=source_index_stamp or any(file_stamp(p)!=sig for p,sig in source_log_stamps.items()):
                        fail('Linux 源数据库、会话索引或日志在导出期间发生变化，已停止。请关闭桌面端及后台 CLI 后重试。')
                partial.rename(output)
            except Exception:
                partial.unlink(missing_ok=True); raise
    ssh_staging = getattr(args, 'ssh_staging', False)
    headline = '本机临时打包完成，尚未上传' if ssh_staging else '导出完成'
    print(f'\n{headline}：{output}\n项目：{len(projects)}；会话：{len(tids)}；大小：{output.stat().st_size/1024/1024:.1f} MB')
    if manifest['missing_rollouts']:
        guidance = ('接下来将核对桌面分页历史是否可用于恢复。' if ssh_staging else
                    '只保留现有聊天数据与 Markdown 备份。')
        print(f'注意：{len(manifest["missing_rollouts"])} 条会话的原始日志缺失，{guidance}')
    if manifest['skipped']: print(f'注意：跳过 {len(manifest["skipped"])} 个符号链接/特殊文件，详情见 manifest.json。')


def linux_app_processes(proc=Path('/proc'), *, details=False, exclude=()):
    """Read executable identity (not arbitrary arguments or project paths)."""
    def app_name(name):
        n=Path(name.removesuffix(' (deleted)')).name.lower()
        return n in {'chatgpt','chatgpt-desktop','codex','codex-app-server','codex-daemon','openai-codex','codex.js','chatgpt-helper','codex-helper','chatgpt-renderer','chatgpt-gpu-process'} or bool(re.fullmatch(r'codex-(?:x86_64|aarch64|i686|arm64|x64)(?:-[a-z0-9_]+)+',n))
    def parent_pid(pid):
        try:
            fields=(proc/str(pid)/'stat').read_text(errors='replace').rpartition(') ')[2].split()
            return int(fields[1])
        except (OSError, ValueError, IndexError): return None
    def managed_child(pid):
        seen=set()
        while pid and pid not in seen:
            if pid in exclude: return True
            seen.add(pid)
            pid=parent_pid(pid)
        return False
    if not proc.is_dir(): fail('Linux /proc 不可用，无法安全确认应用已退出。')
    blocked=[]
    for entry in proc.iterdir():
        if not entry.name.isdecimal() or int(entry.name) in (os.getpid(), *exclude): continue
        try:
            if entry.stat().st_uid!=os.getuid(): continue
            comm=(entry/'comm').read_text(errors='replace').strip()
        except (FileNotFoundError,ProcessLookupError): continue
        except PermissionError: fail('无法检查当前用户的 Linux 进程；请在普通桌面账号下运行。')
        try: exe=os.readlink(entry/'exe')
        except OSError: exe=''
        try:
            argv=(entry/'cmdline').read_bytes().decode('utf-8',errors='replace').rstrip('\0').split('\0')
        except (FileNotFoundError,ProcessLookupError): continue
        except PermissionError: argv=[]
        name=Path(exe).name.lower()
        # Node-based Codex wrapper: match its actual script, not user text.
        node_wrapper=bool(len(argv)>1 and (name.startswith('node') or Path(argv[0]).name in ('node','nodejs')) and app_name(argv[1]))
        if app_name(comm) or app_name(exe) or (argv and app_name(argv[0])) or node_wrapper:
            if exclude and managed_child(int(entry.name)): continue
            if details:
                parent=parent_pid(int(entry.name))
                if 'app-server' in argv[1:] or 'app-server' in (comm, name) or name=='codex-app-server':
                    kind='app-server'
                elif 'daemon' in argv[1:] or name=='codex-daemon': kind='daemon'
                elif 'chatgpt' in name or 'chatgpt' in comm.lower(): kind='桌面端'
                else: kind='Codex CLI / 扩展'
                blocked.append({'pid':int(entry.name),'ppid':parent,'type':kind})
            else:
                blocked.append(f'{comm} (PID {entry.name})')
    return blocked

def local_process_check(*, strict=False):
    # All three OSes can hold the WAL/database open. Never stop user processes.
    try:
        if os.name=='nt':
            p=subprocess.run(['tasklist','/FO','CSV','/NH'],capture_output=True,text=True,errors='replace',check=True,timeout=10)
            names={r[0].lower() for r in csv.reader(io.StringIO(p.stdout)) if r}
            blocked=[n for n in names if n in {'chatgpt.exe','codex.exe','codex-app-server.exe','openai-codex.exe'} or n.startswith(('chatgpthelper','codexhelper'))]
        elif sys.platform=='darwin':
            p=subprocess.run(['ps','-axo','comm='],capture_output=True,text=True,errors='replace',check=True,timeout=10)
            names=[x.strip().lower() for x in p.stdout.splitlines()]
            blocked=[n for n in names if '/chatgpt.app/' in n or '/codex.app/' in n or Path(n).name in ('codex','codex-app-server','chatgpt')]
        elif sys.platform.startswith('linux'):
            blocked=linux_app_processes()
        else: return
    except (OSError,subprocess.SubprocessError):
        if strict: fail('无法读取本机进程列表。请在可核对进程的环境退出应用后重试。')
        if sys.platform.startswith('linux'): fail('无法读取 Linux 进程列表；已停止，避免应用仍在运行时修改数据库。')
        print('警告：系统未允许读取进程列表，请自行确认已完全退出 ChatGPT/Codex 及扩展/CLI。')
        return
    if blocked: fail('检测到 ChatGPT/Codex 仍在运行：'+', '.join(blocked)+'。请完全退出桌面应用并关闭后台 Codex CLI/扩展后重试。')

def validate_zip(z,windows_target=None):
    if windows_target is None: windows_target=os.name=='nt'
    names=set(); folded={}; seen_files=set()
    for item in z.infolist():
        p=safe_member(item.filename); name=str(p)
        if name in names: fail('ZIP 含重复路径：'+name)
        names.add(name)
        for i in range(1,len(p.parts)+1):
            original='/'.join(p.parts[:i]); normalized=unicodedata.normalize('NFC',original).casefold()
            if normalized in folded and folded[normalized]!=original:
                fail('ZIP 含大小写或 Unicode 规范化后冲突的名称：'+original)
            folded[normalized]=original
        if not item.is_dir(): seen_files.add(name)
        if (item.external_attr>>16)&0o170000==0o120000: fail('ZIP 含符号链接，拒绝解包。')
        if windows_target: windows_name_check(p)
    for n in names:
        if any(str(parent) in seen_files for parent in PurePosixPath(n).parents if str(parent)!='.'): fail('ZIP 文件和目录路径冲突。')
    for n in ('manifest.json','migration/state.json','migration/history.json'):
        if n not in names: fail(f'非本工具迁移包，缺少 {n}。')

def source_path(value,platform=None):
    windows=(platform or '').startswith('win') or bool(re.match(r'^[A-Za-z]:[\\/]',value)) or value.startswith('\\\\')
    if windows:
        v=value.replace('/','\\')
        if v.lower().startswith('\\\\?\\unc\\'): v='\\\\'+v[8:]
        elif v.startswith('\\\\?\\'): v=v[4:]
        return PureWindowsPath(v)
    return PurePosixPath(value)

def mapped_path(value,mapping,platform=None):
    if not isinstance(value,str): return value,False
    src=source_path(value,platform)
    if not src.is_absolute() or '..' in src.parts: return value,False
    for old,new in sorted(mapping,key=lambda x:len(source_path(x[0],platform).parts),reverse=True):
        root=source_path(old,platform)
        if not root.is_absolute() or '..' in root.parts or type(root)!=type(src): continue
        try: rel=src.relative_to(root)
        except ValueError: continue
        if not rel.parts: return str(new),True
        if isinstance(new,PureWindowsPath): windows_name_check(PurePosixPath(*rel.parts))
        return str(new.joinpath(*rel.parts)),True
    return value,False

def validate_root_mappings(mapping,platform=None):
    # Same path syntax can overlap across devices; overlapping but different
    # roots make repeated structured normalization ambiguous.
    known={}
    for source,new in mapping:
        old=source_path(source,platform)
        if old in known and known[old]!=new: fail('同一源目录映射到不同目标目录。')
        known[old]=new
        for _,other in mapping:
            if isinstance(other,PureWindowsPath)!=isinstance(old,PureWindowsPath): continue
            if old==other and old==new: continue
            if old==other or old in other.parents or other in old.parents:
                fail('旧项目路径与目标路径存在非恒等的父子重叠，无法安全转换。请选择不重叠的目标目录。')

def rewrite_path(value,mapping,platform=None):
    return mapped_path(value,mapping,platform)[0]

def rewrite_meta_and_copy(src,dst,mapping,platform=None):
    # Only edit the structured initial session header. Historical tool inputs/outputs remain unchanged.
    dst.parent.mkdir(parents=True,exist_ok=True)
    with src.open('rb') as a,dst.open('wb') as b:
        line=a.readline(); boundary=len(line); new_line=line
        try:
            j=json.loads(line)
            if j.get('type')=='session_meta' and isinstance(j.get('payload'),dict):
                p=j['payload']; changed=False
                for key in ('cwd','workspace_roots','runtime_workspace_roots'):
                    v=p.get(key)
                    new=rewrite_path(v,mapping,platform) if isinstance(v,str) else [rewrite_path(x,mapping,platform) for x in v] if isinstance(v,list) else v
                    if new!=v: p[key]=new; changed=True
                if changed: new_line=(json.dumps(j,ensure_ascii=False,separators=(',',':'))+'\n').encode('utf-8')
        except (ValueError,UnicodeError): pass
        b.write(new_line); shutil.copyfileobj(a,b)
    return boundary,len(new_line)-boundary

def adjust_offset(v,boundary,delta):
    if v is None or delta==0 or v==0: return v
    if isinstance(v,int) and v>=boundary: return v+delta
    fail('发现指向会话首行内部的偏移量，无法安全转换。')

def key_cols(c,t):
    return [r['name'] for r in sorted((r for r in c.execute('PRAGMA table_info('+q(t)+')') if r['pk']),key=lambda r:r['pk'])]

def insert_rows(c,table,records,allow_equal=False):
    if not records: return
    if not has_table(c,table): fail(f'目标数据库缺少 {table} 表。')
    cols={r['name'] for r in c.execute('PRAGMA table_info('+q(table)+')')}
    pk=key_cols(c,table)
    for rec in records:
        if not set(rec)<=cols: fail(f'数据库列不兼容：{table}。')
        keys=list(rec); vals=[rec[x] for x in keys]
        if pk and all(rec.get(x) is not None for x in pk):
            existing=c.execute('SELECT * FROM '+q(table)+' WHERE '+' AND '.join(q(x)+'=?' for x in pk),[rec[x] for x in pk]).fetchone()
            if existing is not None:
                if allow_equal and all(existing[x]==rec[x] for x in keys): continue
                fail(f'目标中存在同一 ID 的记录（{table}），为保护已有数据已停止。')
        c.execute('INSERT INTO '+q(table)+' ('+','.join(q(x) for x in keys)+') VALUES ('+','.join('?' for _ in keys)+')',vals)

def sqlite_affinity(typ):
    typ=(typ or '').upper()
    if 'INT' in typ: return 'INTEGER'
    if any(s in typ for s in ('CHAR','CLOB','TEXT')): return 'TEXT'
    if not typ or 'BLOB' in typ: return 'BLOB'
    if any(s in typ for s in ('REAL','FLOA','DOUB')): return 'REAL'
    return 'NUMERIC'

def literal_default(value,default):
    # Only recognize literal defaults, not SQL expressions/functions.
    if value is None: return True
    if default is None: return False
    d=str(default).strip()
    while d.startswith('(') and d.endswith(')'): d=d[1:-1].strip()
    if len(d)>=2 and d.startswith("'") and d.endswith("'"):
        return value==d[1:-1].replace("''","'")
    if re.fullmatch(r'[+-]?\d+(?:\.\d+)?',d):
        try: return isinstance(value,(int,float)) and value==float(d)
        except ValueError: return False
    return False

def migration_latest(sig):
    return max((r[0] for r in sig.get('migrations',[]) if isinstance(r[0],int)),default=None)

def check_signature(c,manifest,filename,tables,data,report,strict=False):
    """Project source rows into the target's *existing* schema.

    Never run source migrations, ALTER the target, fabricate required
    values, rewrite target migration checksums, drop target records or
    bypass foreign keys. All actual SQL writes take place in scratch.
    """
    expected=manifest['schema'][filename]; current=db_signature(c,tables)
    diff=expected!=current
    info={'exact':not diff,'source_latest_migration':migration_latest(expected),
          'target_latest_migration':migration_latest(current),
          'source_schema':expected,'target_schema':current,'tables':{}}
    report['databases'][filename]=info
    if diff:
        report['different']=True
        print(f'{filename}：源迁移版本 {info["source_latest_migration"]}，目标 {info["target_latest_migration"]}；执行字段级兼容检查。',flush=True)
        if strict: report['issues'].append(f'{filename}：严格模式不允许结构差异。')
    else:
        print(f'{filename}：数据库结构完全一致。',flush=True)
    source_tables=expected.get('tables',{}); target_tables=current.get('tables',{})
    adapted={}
    for t in tables:
        source_cols={r[0]:r for r in source_tables.get(t,[])}
        target_cols={r[0]:r for r in target_tables.get(t,[])}
        records=data.get(t,[])
        detail={'records':len(records),'source_only':sorted(set(source_cols)-set(target_cols)),
                'target_only':sorted(set(target_cols)-set(source_cols)),
                'target_exists':t in target_tables, 'omitted_nondefault':{},'defaulted':{}}
        info['tables'][t]=detail
        label=f'{filename}.{t}'
        if t not in target_tables:
            adapted[t]=[]
            if records:
                if t in OPTIONAL_MISSING_TABLES:
                    report['losses'].append(f'{label}：目标没有该附属元数据表，{len(records)} 条记录仅保留在原 ZIP 中。')
                else: report['issues'].append(f'{label}：目标缺少包含 {len(records)} 条待迁移记录的关键表。')
            elif t in CORE_COLUMNS and t in source_tables:
                report['issues'].append(f'{label}：目标缺少核心表，无法保证会话可用。')
            continue
        if t in CORE_COLUMNS:
            missing=CORE_COLUMNS[t]-set(target_cols)
            if missing:
                report['issues'].append(f'{label}：目标缺少关键字段 {", ".join(sorted(missing))}。')
        if not records: adapted[t]=[]; continue
        spk=sorted(((r[4],k) for k,r in source_cols.items() if r[4]))
        tpk=sorted(((r[4],k) for k,r in target_cols.items() if r[4]))
        if spk!=tpk or not tpk:
            report['issues'].append(f'{label}：主键定义不一致或无主键；无法安全去重。')
            continue
        # Newer optional fields can be absent from a previous app version.
        # Non-default metadata requires explicit informed consent.
        omitted=collections.Counter()
        unknown_or_core=set()
        defaulted=collections.Counter()
        missing_required=set()
        changed_types=set()
        prepared=[]
        for row in records:
            rec={}
            for k,v in row.items():
                if k not in target_cols:
                    if k in CORE_COLUMNS.get(t,set()) or (k in source_cols and source_cols[k][4]):
                        unknown_or_core.add(k)
                    elif not literal_default(v,source_cols.get(k,[None,None,None,None])[3]):
                        omitted[k]+=1
                        if k not in OPTIONAL_COLUMNS.get(t,set()): unknown_or_core.add(k)
                    continue
                if k in source_cols and v is not None:
                    a,b=sqlite_affinity(source_cols[k][1]),sqlite_affinity(target_cols[k][1])
                    if a!=b and not ({a,b}<={'INTEGER','NUMERIC'} and isinstance(v,(int,bool))):
                        changed_types.add(k)
                target_column=target_cols[k]
                if v is None and target_column[2] and target_column[3] is not None and k in OPTIONAL_COLUMNS.get(t,set()):
                    continue
                rec[k]=v
            for k,col in target_cols.items():
                required=bool(col[2] or col[4])
                if k not in rec:
                    if required and (col[3] is None or col[4]): missing_required.add(k)
                    elif col[3] is not None: defaulted[k]+=1
                elif rec[k] is None and required: missing_required.add(k)
            prepared.append(rec)
        detail['omitted_nondefault']=dict(omitted); detail['defaulted']=dict(defaulted)
        if unknown_or_core:
            report['issues'].append(f'{label}：无法安全遗漏关键或未知字段 {", ".join(sorted(unknown_or_core))}。')
        optional_used=set(omitted)-unknown_or_core
        for k in sorted(optional_used):
            report['losses'].append(f'{label}.{k}：目标版本不支持，{omitted[k]} 条非默认元数据保留在原 ZIP 中。')
        if changed_types:
            report['issues'].append(f'{label}：字段数据类型不兼容 {", ".join(sorted(changed_types))}。')
        if missing_required:
            report['issues'].append(f'{label}：目标新增必填字段且缺少可安全使用的值 {", ".join(sorted(missing_required))}。')
        if diff and (detail['source_only'] or detail['target_only']):
            print(f'  {t}：源端专有 {len(detail["source_only"])} 个字段；目标专有 {len(detail["target_only"])} 个字段；待迁移 {len(records)} 条。')
        adapted[t]=prepared
    return adapted

def print_compatibility_report(report):
    if report['issues']:
        print('无法安全兼容的差异：',flush=True)
        for issue in report['issues']: print('  - '+issue)
    if report['losses']:
        print('目标旧版本不能表示的附属元数据（原始数据仍保留在迁移 ZIP，不会丢失原始备份）：',flush=True)
        for loss in report['losses']: print('  - '+loss)
    elif report['different'] and not report['issues']:
        print('版本差异可安全适配：无需遗漏非默认数据。',flush=True)

def write_compatibility_report(report,bundle):
    # No data rows, account IDs, conversation text, source paths or project
    # names are written to this file. Only schema, counts and diagnostics.
    dest=bundle.parent/f'GPT-数据库兼容性报告-{stamp()}.json'
    try:
        with dest.open('x',encoding='utf-8') as f: f.write(dumps(report))
        print(f'数据库结构诊断报告（无聊天内容）：{dest}',flush=True)
        return dest
    except OSError:
        print('提示：无法在迁移包旁保存兼容性报告，请截图上方具体差异。',flush=True)
        return None

def ensure_no_overlap(paths):
    for i,p in enumerate(paths):
        for other in paths[:i]:
            if p==other or path_under(p,other) is not None or path_under(other,p) is not None:
                fail(f'目标目录重叠：{p} 和 {other}')

def map_roots(manifest,home,base,custom,ask):
    dests={}; allocated=set(); labels=collections.Counter(safe_name(r['name']).casefold() for r in manifest['roots'])
    for r in manifest['roots']:
        key=r['key']; managed=r.get('managed')
        if not re.fullmatch(r'root-\d{3,}',key): fail('根目录编号不合法。')
        if managed:
            pp=safe_member(managed.replace('\\','/'))
            if os.name=='nt': windows_name_check(pp)
            default=home/'.chatgpt-projects'/Path(*pp.parts)
            check_data_path(home,default)
            if len(pp.parts)!=1: fail('不支持嵌套托管项目目录。')
        else:
            name=safe_name(r['name']); default=base/(name if labels[name.casefold()]==1 else name+'-'+key)
        if key in custom: dest=Path(custom[key]).expanduser().resolve()
        elif ask:
            dest=input_path(f'项目 {r["name"]} 目标目录（回车使用 {default}）：',default.resolve())
        else: dest=default.resolve()
        if managed and dest!=default.resolve(): fail('ChatGPT 托管项目根目录必须位于自动指定的目标位置。')
        if dest in (home.resolve(),Path.home().resolve(),Path(dest.anchor)): fail('禁止使用用户目录、磁盘根目录或整个 .codex 作为项目目标。')
        if path_under(dest,home) is not None and not (managed and dest==default.resolve()): fail('普通项目不得恢复进 .codex 应用数据目录。')
        if not managed and path_under(home,dest) is not None: fail('目标项目目录不得包含 .codex 数据目录。')
        if dest.exists() and (not dest.is_dir() or any(dest.iterdir())): fail(f'目标项目目录非空：{dest}。请选择新的空目录，不会覆盖已有文件。')
        dests[key]=dest
    if set(custom)-set(dests): fail('未知 --root 编号。')
    ensure_no_overlap(list(dests.values()))
    validate_root_mappings([(r['source'],dests[r['key']]) for r in manifest['roots']],manifest.get('source_platform'))
    return dests


def extract_project(z,prefix,target):
    target.mkdir(parents=True,exist_ok=True)
    for item in z.infolist():
        if not item.filename.startswith(prefix): continue
        tail=item.filename[len(prefix):]
        if not tail: continue
        rel=safe_member(tail); dest=target.joinpath(*rel.parts)
        if item.is_dir(): dest.mkdir(parents=True,exist_ok=True)
        else:
            dest.parent.mkdir(parents=True,exist_ok=True)
            with z.open(item) as a,dest.open('xb') as b: shutil.copyfileobj(a,b)
            if os.name!='nt' and item.create_system==3:
                mode=(item.external_attr>>16)&0o777
                # Preserve owner executable and restrictive read permissions,
                # never grant setuid/setgid or more group/other rights.
                current=stat.S_IMODE(dest.stat().st_mode)
                dest.chmod((current & mode & 0o666) | 0o600 | (mode & 0o100))


def target_account_check(c,threads):
    existing=rows(c,'threads')
    for field in ('creator_account_id','creator_user_id'):
        a={r.get(field) for r in existing if r.get(field)}; b={r.get(field) for r in threads if r.get(field)}
        if a and b and not b.issubset(a): fail('检测到源与目标会话的账号身份不匹配。请使用同一 ChatGPT 账号。')

def visible_user_thread(t):
    """Do not put internal guardian/subagent or attached-child rows in the sidebar."""
    kind=str(t.get('thread_source') or '').lower()
    if kind in ('guardian_review','subagent','guardian','system') or 'guardian' in kind: return False
    if t.get('attached_thread_parent_id'): return False
    source=t.get('source')
    if isinstance(source,str) and source.startswith('{'):
        try:
            if 'subagent' in json.loads(source): return False
        except (ValueError,TypeError): pass
    return True

def canonical_local_path(p):
    return os.path.normcase(str(Path(p).expanduser().resolve()))

def read_renderer_setting(c,key,default,scope='global'):
    row=c.execute('SELECT value FROM settings WHERE scope=? AND key=?',(scope,key)).fetchone()
    if row is None: return default
    try: value=json.loads(row[0])
    except (ValueError,TypeError): fail(f'侧边栏索引 {key} 不是可识别的 JSON；停止。')
    if not isinstance(value,type(default)): fail(f'侧边栏索引 {key} 的结构不同；停止。')
    return value

def write_renderer_setting(c,key,value,scope='global'):
    encoded=json.dumps(value,ensure_ascii=False,separators=(',',':'))
    c.execute('INSERT INTO settings(scope,key,value) VALUES(?,?,?) ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value',(scope,key,encoded))

def normal_project(p,rootpaths,home):
    # A synced chatgpt: project must not be synthesized or rebound locally.
    try: meta=json.loads(p.get('metadata') or '{}')
    except (ValueError,TypeError): return False
    return isinstance(meta,dict) and not meta.get('codex.chatGptBacking') and bool(rootpaths) and all(
        path_under(Path(r).resolve(),home/'.chatgpt-projects') is None for r in rootpaths
    )

def register_sidebar(c,home,projects,roots,threads,require_existing=True):
    """Populate the renderer's existing local project index, not cloud state.
    Operates on a scratch snapshot. Preserve all unrelated settings.
    """
    verify_renderer_schema(c,home,initialized=sys.platform.startswith('linux'))
    local=read_renderer_setting(c,'local-projects',{})
    order=read_renderer_setting(c,'project-order',[])
    assignments=read_renderer_setting(c,'thread-project-assignments',{})
    membership=read_renderer_setting(c,'thread-project-membership-host-ids',{})
    projectless=read_renderer_setting(c,'projectless-thread-ids',[])
    mapping=read_renderer_setting(c,'app-server-project-id-by-legacy-project-id-by-host',{})
    local_hosts=[k for k in mapping if isinstance(k,str) and k.startswith('local:')]
    exact=[k for k in local_hosts if canonical_local_path(k[len('local:'):])==canonical_local_path(home)]
    if len(exact)>1: fail('侧边栏存在多个当前本地主机映射，不能安全选择。')
    if not exact and local_hosts:
        fail('侧边栏现有本地主机映射未指向当前 .codex，不能安全猜测。请先在本机创建一个普通本地测试项目。')
    host=exact[0] if exact else 'local:'+str(home)
    hostmap=mapping.get(host,{})
    if not isinstance(hostmap,dict) or any(not isinstance(v,dict) for v in mapping.values()):
        fail('旧版主机映射的内部结构不兼容。')
    if any(not isinstance(v,dict) for v in local.values()):
        fail('现有本地项目索引包含不兼容记录。')
    account_scopes={}
    for row in c.execute('SELECT scope,value FROM settings WHERE key=?',('settings-workspace-owner-v1',)):
        try:
            owners=json.loads(row['value'])
            if not isinstance(owners,dict): continue
            for key in owners:
                team=json.loads(key)
                if isinstance(team,list) and len(team)==3 and team[2]=='local':
                    account_scopes.setdefault((team[0],team[1]),set()).add(row['scope'])
        except (ValueError,TypeError): continue
    changes=[]; scoped_order_add=collections.defaultdict(list)
    for p in projects:
        pid=p['id']
        rootpaths=[str(r['path']) for r in sorted((r for r in roots if r['project_id']==pid),key=lambda x:x['position'])]
        if not normal_project(p,rootpaths,home):
            print(f'跳过云端托管/无根目录项目：{p["name"]}（不修改其索引）。')
            continue
        if require_existing and any(not Path(r).is_dir() for r in rootpaths):
            fail(f'项目 {p["name"]} 的目标根目录不存在；先核对已迁移的文件。')
        target_roots={canonical_local_path(r) for r in rootpaths}
        by_mapping={lid for lid,server in hostmap.items() if server==pid}
        by_path=set()
        for lid,record in local.items():
            rp=record.get('rootPaths')
            if not isinstance(rp,list) or any(not isinstance(x,str) for x in rp): continue
            if {canonical_local_path(x) for x in rp}==target_roots:
                if record.get('chatGptBacking'): fail('同目录已关联云端项目，不能自动改为本地项目。')
                by_path.add(lid)
        candidates=by_mapping|by_path
        if len(candidates)>1: fail(f'项目 {p["name"]} 的侧边栏标识有冲突。未修改现有索引。')
        lid=next(iter(candidates)) if candidates else str(uuid.uuid4())
        if lid in hostmap and hostmap[lid]!=pid:
            fail(f'项目 {p["name"]} 的文件夹已被另一个项目标识使用；不要重复添加文件夹。')
        if lid in local:
            record=local[lid]
            rp=record.get('rootPaths',[])
            if not isinstance(rp,list) or {canonical_local_path(x) for x in rp}!=target_roots:
                fail('现有侧边栏项目根目录与数据库中的根目录不一致。')
            if record.get('chatGptBacking'): fail('现有侧边栏项目有云端关联，不能自动修改。')
        else:
            now=int(time.time()*1000)
            local[lid]={'id':lid,'name':p['name'],'rootPaths':rootpaths,
                        'createdAt':p.get('created_at_ms') or now,
                        'updatedAt':p.get('updated_at_ms') or now}
        hostmap[lid]=pid
        if lid not in order: order.insert(0,lid)
        assigned=[]; hidden=0; pairs=set()
        for t in threads:
            if t.get('project_id')!=pid: continue
            if not visible_user_thread(t): hidden+=1; continue
            tid=t['id']
            prior=assignments.get(tid)
            new={'projectKind':'local','projectId':lid}
            if prior and (not isinstance(prior,dict) or prior.get('projectKind')!='local' or prior.get('projectId')!=lid):
                fail('一个待迁移用户会话已关联到不同的侧边栏项目；未覆盖旧关联。')
            if membership.get(tid) not in (None,'local'):
                fail('一个待迁移用户会话已关联远程主机；未覆盖旧关联。')
            if not prior: assignments[tid]=new
            membership[tid]='local'
            assigned.append(tid)
            if t.get('creator_account_id') and t.get('creator_user_id'):
                pairs.add((t['creator_account_id'],t['creator_user_id']))
        if len(pairs)>1: fail('所选项目含有不同账号身份的用户会话；不能自动修复账号侧边栏。')
        assigned_set=set(assigned)
        projectless=[x for x in projectless if not isinstance(x,str) or x not in assigned_set]
        if len(pairs)==1:
            scopes=account_scopes.get(next(iter(pairs)),set())
            if len(scopes)==1: scoped_order_add[next(iter(scopes))].append('codex:project:'+lid)
        changes.append({'name':p['name'],'user_threads':len(assigned),'internal_threads':hidden})
    if not changes: return []
    mapping[host]=hostmap
    with c:
        for key,value in [('local-projects',local),('project-order',order),
                          ('thread-project-assignments',assignments),
                          ('thread-project-membership-host-ids',membership),
                          ('projectless-thread-ids',projectless),
                          ('app-server-project-id-by-legacy-project-id-by-host',mapping)]:
            write_renderer_setting(c,key,value)
        # Touch an existing order only when its account/workspace owner
        # matches a selected imported user thread; never guess account scope.
        for scope,entries in scoped_order_add.items():
            row=c.execute('SELECT 1 FROM settings WHERE scope=? AND key=?',(scope,'unified-sidebar-project-order-v1')).fetchone()
            if not row: continue
            value=read_renderer_setting(c,'unified-sidebar-project-order-v1',[],scope)
            for entry in entries:
                if entry not in value: value.insert(0,entry)
            write_renderer_setting(c,'unified-sidebar-project-order-v1',value,scope)
    check_db(c)
    return changes

def print_sidebar_changes(changes):
    for p in changes:
        print(f'侧边栏项目：{p["name"]}；关联 {p["user_threads"]} 条普通会话；{p["internal_threads"]} 条内部记录不显示。')

def repair_sidebar(args):
    home=args.codex_home
    if not (home/GLOBAL).is_file():
        fail(f'找不到桌面端侧边栏数据库 {home/GLOBAL}；请先启动并登录目标桌面应用。')
    if not args.dry_run: local_process_check()
    with tempfile.TemporaryDirectory(prefix='.gpt-sidebar-stage-',dir=home) as tmp:
        work=Path(tmp).resolve()
        state_stamp=backup(home/STATE,work/STATE)
        with contextlib.closing(connect(work/STATE,True)) as c:
            inv=inventory(c,home); display(*inv); selected=choose(inv[0],args.project,exact_ids=hasattr(args,'gui_result'))
            ids={p['id'] for p in selected}
            rs=[r for p in selected for r in inv[1][p['id']]]
            ts=[]
            for t in inv[2]:
                pid=inv[3].get(t['id'])
                if pid in ids:
                    row=dict(t); row['project_id']=pid; ts.append(row)
        global_stamp=backup(home/GLOBAL,work/GLOBAL)
        with contextlib.closing(connect(work/GLOBAL)) as c:
            changes=register_sidebar(c,home,selected,rs,ts,require_existing=True)
        if not changes: fail('没有可以修复的普通本地项目。')
        print_sidebar_changes(changes)
        gui_repair_plan(args,{
            'projects':[{'id':p['id'],'name':p['name'],'roots':sorted(r['path'] for r in rs if r['project_id']==p['id'])} for p in selected],
            'threads':sorted(t['id'] for t in ts),
        })
        if args.dry_run:
            print('侧边栏预检通过：未修改正式数据库。'); return
        confirm('只修复上述本地项目的侧边栏索引，保留正式会话数据库和文件，且备份原侧边栏数据库。确认已退出应用并继续？',args.yes)
        local_process_check()
        if db_stamps(home/STATE)!=state_stamp or db_stamps(home/GLOBAL)!=global_stamp:
            fail('项目或侧边栏数据库在预处理期间发生变化，请退出应用后重试。')
        bdir=commit_import(home,[(work/GLOBAL,home/GLOBAL)],[])
    print('侧边栏索引修复完成；原侧边栏数据库备份：',bdir)
    print('请启动 ChatGPT/Codex，检查该本地项目和普通用户会话。')

def stage_import(args,z,m,sd,hd,work,dests,report):
    home=args.codex_home
    source_platform=m.get('source_platform')
    strict_desktop=linux_desktop_involved(source_platform)
    project_mapping=[(r['source'],dests[r['key']]) for r in m['roots']]
    mapping=project_mapping+[(m['source_codex_home'],home)]
    valid=set(m['rollouts']); skipped=len(sd['threads'])-len(valid)
    if valid-{t['id'] for t in sd['threads']}: fail('迁移包内会话索引不一致。')
    if strict_desktop:
        # Detect orphaned CLI logs and archived sessions as well as indexed
        # state DB entries; the exact target rollout filename may differ.
        from cli_migration import existing_ids
        collisions={str(tid).lower() for tid in valid}&existing_ids(home,work)
        if collisions:fail('目标已有相同会话 UUID（含 CLI/归档日志），不能重复导入：'+', '.join(sorted(collisions)))
    sd['threads']=[t for t in sd['threads'] if t['id'] in valid]
    for n in STATE_TABLES[4:]:
        if n=='thread_spawn_edges': sd[n]=[r for r in sd.get(n,[]) if r['parent_thread_id'] in valid and r['child_thread_id'] in valid]
        elif n=='session_model_ids': sd[n]=[r for r in sd.get(n,[]) if r['session_id'] in valid]
        else: sd[n]=[r for r in sd.get(n,[]) if r.get('thread_id') in valid]
    for n in HISTORY_TABLES: hd[n]=[r for r in hd.get(n,[]) if r.get('thread_id') in valid]
    for r in sd['project_roots']:
        matches=[x for x in m['roots'] if x['project_id']==r['project_id'] and x['position']==r['position']]
        if len(matches)!=1: fail('项目根目录映射不一致。')
        r['path']=str(dests[matches[0]['key']])
    # Preserve per-session bytes except for the structured first-line workspace paths.
    offsets={}; files=[]; original_stamps={}
    for t in sd['threads']:
        tid=t['id']; rel=safe_member(m['rollouts'][tid])
        if os.name=='nt': windows_name_check(rel)
        if rel.parts[0] not in ('sessions','archived_sessions') or rel.suffix!='.jsonl': fail('非法会话日志位置。')
        dst=home.joinpath(*rel.parts)
        check_data_path(home,dst)
        if dst.exists(): fail(f'目标已存在会话日志：{dst}，请勿重复导入。')
        raw=work/'raw'/Path(*rel.parts); raw.parent.mkdir(parents=True,exist_ok=True)
        with z.open('rollouts/'+rel.as_posix()) as a,raw.open('xb') as b: shutil.copyfileobj(a,b)
        if strict_desktop:verify_rollout_identity(raw,tid)
        if not t.get('project_id'): t['project_id']=m['assignment'].get(tid)
        session_mapping=list(mapping)
        if t.get('cwd') and not mapped_path(t['cwd'],project_mapping,source_platform)[1]:
            candidates=sorted((r for r in m['roots'] if r['project_id']==t['project_id']),key=lambda r:r['position'])
            if candidates:
                session_mapping.insert(0,(t['cwd'],dests[candidates[0]['key']]))
                print(f'注意：会话 {tid} 的原始工作目录不在项目根目录内，将使用新项目根目录。')
        new=work/'restored'/Path(*rel.parts); offsets[tid]=rewrite_meta_and_copy(raw,new,session_mapping,source_platform)
        files.append((new,dst)); t['rollout_path']=str(dst); t['cwd']=rewrite_path(t['cwd'],session_mapping,source_platform)
        if t.get('attached_thread_parent_id') not in valid: t['attached_thread_parent_id']=None
    for n,fields in {'thread_turns':('rollout_byte_offset','rollout_end_byte_offset'),'thread_history_projection_state':('next_rollout_byte_offset','items_revision_byte_offset')}.items():
        for r in hd.get(n,[]):
            b,d=offsets[r['thread_id']]
            for f in fields:
                if f in r: r[f]=adjust_offset(r[f],b,d)
    plans={}
    # Compare both schemas before inserting even in temporary copies.
    for filename,tables,data in ((STATE,STATE_TABLES,sd),(HISTORY,HISTORY_TABLES,hd)):
        target=home/filename; staged=work/filename; original_stamps[filename]=backup(target,staged)
        with contextlib.closing(connect(staged)) as c:
            plans[filename]=check_signature(c,m,filename,tables,data,report,args.strict_schema)
            check_db(c)
            if filename==STATE: target_account_check(c,sd['threads'])
    print_compatibility_report(report)
    if report['issues']:
        fail('存在不能自动转换的关键数据库差异；已停止，目标原数据库及项目文件未修改。')
    for filename,tables in ((STATE,STATE_TABLES),(HISTORY,HISTORY_TABLES)):
        target=home/filename; staged=work/filename; data=plans[filename]
        with contextlib.closing(connect(staged)) as c:
            original_signature=db_signature(c,tables)
            c.execute('PRAGMA foreign_keys=ON')
            if filename==STATE:
                # A valid project may already have been initialized; exact equality is safe only.
                max_pos=c.execute('SELECT coalesce(max(position),-1) FROM projects').fetchone()[0]
                for i,p in enumerate(data['projects'],1):
                    existing=c.execute('SELECT * FROM projects WHERE id=?',(p['id'],)).fetchone()
                    if existing is not None:
                        e=dict(existing)
                        if e['name']!=p['name'] or e.get('metadata','{}')!=p.get('metadata','{}'): fail('已存在同 ID 但不同内容的项目；为避免覆盖已停止。')
                        p.update(dict(existing))
                    else: p['position']=max_pos+i
            with c:
                for t in tables: insert_rows(c,t,data.get(t,[]),allow_equal=(t in ('projects','project_roots','thread_sections')))
            check_db(c)
            violations=c.execute('PRAGMA foreign_key_check').fetchall()
            if violations: fail('暂存数据库存在外键冲突。')
            if original_signature!=db_signature(c,tables): fail('暂存数据库结构发生变化，无法安全提交。')
            c.execute('PRAGMA journal_mode=DELETE')
        files.append((staged,target))
    # Normalize structured paths in both the stored history and complete
    # rollout files, in addition to the session header. Recompute offsets.
    from path_repair import repair_staged,asset_refs,stage_assets
    staged_logs={tid:work/'restored'/Path(*safe_member(m['rollouts'][tid]).parts) for tid in valid}
    normalized,_=repair_staged(m,work/STATE,work/HISTORY,staged_logs,work/'path-repair',home,quarantine_unmapped=linux_desktop_involved(source_platform))
    replacement={staged_logs[tid]:p for tid,p in normalized.items()}
    files=[(replacement.get(src,src),dest) for src,dest in files]
    files+=stage_assets(z,m.get('generated_assets',{}),asset_refs(m,hd),home,work)
    # Retain current session index; append only selected IDs, no duplicate records.
    idx=home/INDEX; idx_stamp=file_stamp(idx); old=idx.read_bytes() if idx.is_file() else b''; indexed=set()
    for line in old.splitlines():
        try: indexed.add(json.loads(line).get('id'))
        except (ValueError,UnicodeError): pass
    out=bytearray(old)
    if out and not out.endswith(b'\n'): out.extend(b'\n')
    provided={r['id']:r for r in m.get('session_index',[]) if r.get('id') in valid}
    for t in sd['threads']:
        if t['id'] in indexed: continue
        rec=provided.get(t['id']) or {'id':t['id'],'thread_name':t.get('title',''),'updated_at':datetime.datetime.fromtimestamp(t.get('updated_at',0),datetime.timezone.utc).isoformat()}
        out.extend((json.dumps(rec,ensure_ascii=False)+'\n').encode('utf-8'))
    (work/INDEX).write_bytes(out); files.append((work/INDEX,idx))
    # New imports should register ordinary local projects in the desktop
    # renderer index as well, when the existing setting schema is known.
    if (home/GLOBAL).is_file():
        try:
            sidebar_stamp=backup(home/GLOBAL,work/GLOBAL)
            with contextlib.closing(connect(work/GLOBAL)) as sidebar:
                if strict_desktop:verify_renderer_schema(sidebar,home,initialized=True)
                changes=register_sidebar(sidebar,home,sd['projects'],sd['project_roots'],sd['threads'],require_existing=False)
            if changes:
                print_sidebar_changes(changes)
                original_stamps[GLOBAL]=sidebar_stamp
                files.append((work/GLOBAL,home/GLOBAL))
        except (MigrationError,sqlite3.Error,OSError) as exc:
            if strict_desktop:
                fail(f'涉及 Linux 的桌面迁移必须通过侧边栏预检；未修改目标数据：{exc}')
            print(f'注意：侧边栏索引尚未登记：{exc}。项目和会话数据可以恢复，随后可使用菜单 7 单独修复索引。')
    else:
        if strict_desktop:fail('涉及 Linux 的桌面迁移需要已初始化的目标侧边栏数据库。请先打开目标桌面端、创建普通本地测试项目并彻底退出。CLI 请使用菜单 12/11。')
        print('注意：目标尚未建立桌面端侧边栏数据库。可在启动一次桌面应用后使用菜单 7 修复索引。')
    # Archive files only go into empty destinations.
    roots=[]
    for r in m['roots']:
        p=work/'projects'/r['key']; extract_project(z,'projects/'+r['key']+'/',p); roots.append((p,dests[r['key']]))
        if r.get('managed_metadata'):
            if not r.get('managed'): fail('托管项目元数据错误。')
            meta_dst=home/'.chatgpt-projects'/'.metadata'/(PurePosixPath(r['managed'].replace('\\','/')).name+'.json')
            check_data_path(home,meta_dst)
            meta_src=work/'metadata'/(r['key']+'.json'); meta_src.parent.mkdir(parents=True,exist_ok=True)
            meta_src.write_bytes(z.read('managed-metadata/'+r['key']+'.json'))
            if meta_dst.exists() and meta_dst.read_bytes()!=meta_src.read_bytes(): fail(f'托管项目元数据已存在且不同：{meta_dst}')
            if not meta_dst.exists(): files.append((meta_src,meta_dst))
    if strict_desktop:
        with contextlib.closing(connect(work/STATE,True)) as staged:
            migrated_threads=[r for r in rows(staged,'threads') if r['id'] in valid and visible_user_thread(r)]
        for t in migrated_threads:
            cwd=Path(t['cwd'])
            if not cwd.is_absolute() or '..' in cwd.parts:
                fail(f'会话 {t["id"]} 的目标工作目录不是安全绝对路径。')
            if not any((rel:=path_under(cwd,dest)) is not None and (staged_root/rel).is_dir() for staged_root,dest in roots):
                fail(f'会话 {t["id"]} 的工作目录未包含在项目备份内（可能源目录已删除或为符号链接）。请先在源端恢复目录再导出。')
    return files,roots,skipped,original_stamps,idx_stamp


def commit_import(home,files,roots,replace_existing=None,extra_log=None,pre_commit_check=None):
    # Run only with app closed. Restore originals on Python-level failure.
    backup_dir=home/'migration-backups'/stamp(); backup_dir.mkdir(parents=True,exist_ok=False)
    moved=[]; installed=[]; installed_roots=[]; removed_empty=[]
    replace_existing=set(replace_existing or ())
    try:
        for p,dest in roots:
            dest.parent.mkdir(parents=True,exist_ok=True)
            if dest.exists():
                if not dest.is_dir() or any(dest.iterdir()): fail(f'目标目录在迁移过程中发生变化：{dest}')
                dest.rmdir(); removed_empty.append(dest)
            # Copy to a sibling then rename; supports a different drive.
            tmp=dest.parent/(dest.name+'.gpt-import-'+stamp())
            try:
                shutil.copytree(p,tmp); tmp.rename(dest); installed_roots.append(dest)
            finally:
                if tmp.exists(): shutil.rmtree(tmp)
        if pre_commit_check: pre_commit_check()
        for src,dst in files:
            check_data_path(home,dst)
            dst.parent.mkdir(parents=True,exist_ok=True)
            is_db=dst.parent==home and dst.name in APP_DATABASES
            explicit_replace=dst in replace_existing
            if explicit_replace:
                rel=path_under(dst,home)
                if rel is None or rel.parts[0] not in ('sessions','archived_sessions') or rel.suffix!='.jsonl':
                    fail('不允许替换非已验证会话日志。')
            replace=(dst.parent==home and dst.name in (*APP_DATABASES,INDEX)) or explicit_replace
            if not replace and dst.exists(): fail(f'目标文件已存在：{dst}')
            current=[dst]
            if is_db: current += [Path(str(dst)+suffix) for suffix in ('-wal','-shm','-journal')]
            for old in current:
                if old.exists():
                    backup_path=backup_dir/old.name if old.parent==home else backup_dir/'replaced-files'/old.relative_to(home)
                    backup_path.parent.mkdir(parents=True,exist_ok=True)
                    old.rename(backup_path); moved.append((backup_path,old))
            src.replace(dst); installed.append(dst)
        (backup_dir/'restore-log.json').write_text(dumps({'original_files':[{'backup':str(a),'original':str(b)} for a,b in moved],'installed_files':[str(x) for x in installed],'installed_roots':[str(x) for x in installed_roots],'originally_empty_roots':[str(x) for x in removed_empty],**(extra_log or {})}),encoding='utf-8')
    except BaseException:
        for p in reversed(installed): p.unlink(missing_ok=True)
        for a,b in reversed(moved):
            if a.exists(): a.rename(b)
        for p in reversed(installed_roots): shutil.rmtree(p)
        for p in removed_empty: p.mkdir(parents=True,exist_ok=True)
        raise
    return backup_dir


def gui_zip_identity(args,z):
    if not hasattr(args,'gui_result'): return None
    f=z.fp
    position=f.tell()
    f.seek(0)
    digest=hashlib.sha256()
    for chunk in iter(lambda:f.read(1024*1024),b''): digest.update(chunk)
    f.seek(position)
    return digest.hexdigest()


def gui_repair_plan(args,details):
    if not hasattr(args,'gui_result'): return
    plan={'command':args.command,'home':str(args.codex_home),**details}
    args.gui_result['repair_plan']=plan
    expected=getattr(args,'gui_expected_plan',None)
    if expected is not None and expected!=plan:
        fail('维修来源或受影响的数据自预检后已变化。请重新预检。')


def gui_import_plan(args,bundle,identity,manifest,state,dests):
    if not hasattr(args,'gui_result'): return
    plan={
        'bundle':str(bundle),'sha256':identity,'home':str(args.codex_home),
        'target_mode':args.command,'files_only':getattr(args,'files_only',False),
        'destination':str(args.destination.expanduser().resolve()) if args.destination else None,
        'source_mode':manifest.get('mode','desktop'),'source_platform':platform_label(manifest.get('source_platform')),
        'source_home':manifest.get('source_codex_home',''),'project_count':len(state['projects']),
        'session_count':len(state['threads']),'skipped_entries':len(manifest.get('skipped',[])),
        'roots':[{'name':r['name'],'source':r['source'],'target':str(dests[r['key']])} for r in manifest['roots']],
        'missing_logs':len(state['threads'])-len(manifest['rollouts']),
    }
    if hasattr(args,'ssh_identity'): plan['ssh_target']=args.ssh_identity
    args.gui_result['import_plan']=plan
    expected=getattr(args,'gui_expected_plan',None)
    if expected is not None and expected!=plan:
        fail('迁移 ZIP 或实际目标目录自预检后已变化。请重新预检。')


def import_bundle(args):
    home=args.codex_home
    bundle=args.bundle or input_path('输入源电脑导出的迁移 ZIP 路径：')
    if bundle is None: fail('未输入迁移包路径。')
    bundle=bundle.expanduser().resolve()
    if not bundle.is_file(): fail('迁移包不存在。')
    base=(args.destination or (Path('D:/GPTProjects') if os.name=='nt' and Path('D:/').exists() else Path.home()/'GPTProjects')).expanduser().resolve()
    custom={}
    for spec in args.root or []:
        if '=' not in spec: fail('--root 格式为 root-001=目标目录')
        a,b=spec.split('=',1); custom[a]=b
    with zipfile.ZipFile(bundle) as z:
        identity=gui_zip_identity(args,z)
        validate_zip(z)
        bad=z.testzip()
        if bad: fail('ZIP 完整性检查失败：'+bad)
        m=read_json(z.read('manifest.json')); sd=read_json(z.read('migration/state.json')); hd=read_json(z.read('migration/history.json'))
        if m.get('mode')=='cli': fail('这是 CLI 专用迁移包，请选择 CLI 导入（菜单 11），不会写入桌面项目索引。')
        if m.get('format')!=1: fail('迁移包版本不兼容。')
        print(f'迁移方向：{platform_label(m.get("source_platform"))} → {platform_label()}；迁移包包含 {len(sd["projects"])} 个项目、{len(sd["threads"])} 条本地会话。')
        dests=map_roots(m,home,base,custom,not args.no_prompt)
        for k,v in dests.items(): print(k,'->',v)
        gui_import_plan(args,bundle,identity,m,sd,dests)
        if not args.dry_run:
            local_process_check()
            confirm('请确认已完全退出目标电脑上的 ChatGPT/Codex，且已登录与源电脑完全相同的账号及工作区。导入将合并所选项目及本地会话并备份原数据库。继续？',args.yes)
        if not home.is_dir(): fail('找不到目标 .codex 目录，请先启动并登录桌面应用一次。')
        report={'tool_version':VERSION,'source_platform':m.get('source_platform'),'target_platform':sys.platform,
                'different':False,'databases':{},'issues':[],'losses':[]}
        with tempfile.TemporaryDirectory(prefix='.gpt-migration-stage-',dir=home) as tmp:
            work=Path(tmp).resolve()
            try:
                files,roots,skipped,original_stamps,idx_stamp=stage_import(args,z,m,sd,hd,work,dests,report)
            finally:
                if report['different'] or report['issues'] or report['losses']:
                    write_compatibility_report(report,bundle)
            if hasattr(args,'gui_result'):
                if gui_zip_identity(args,z)!=identity: fail('迁移 ZIP 在检查期间发生变化，请重新预检。')
                args.gui_result['optional_losses']=report['losses']
            if args.dry_run:
                print('预检通过：兼容性、ID、路径、会话偏移及暂存数据库完整性校验成功。未修改原数据库或项目文件。')
                if report['losses']: print('注意：正式导入还需要确认上述附属元数据差异；原会话日志仍保留。')
                return
            if report['losses'] and not args.allow_optional_loss:
                if args.yes:
                    fail('目标版本不能表示部分附属元数据。请查阅报告，确认接受后使用 --allow-optional-loss 或交互菜单单独确认。')
                confirm('请确认接受上述附属元数据只保留在原迁移 ZIP 中（不修改目标数据库结构，不省略关键会话内容）。继续导入？',False)
            local_process_check()
            if any(db_stamps(home/n)!=st for n,st in original_stamps.items()) or file_stamp(home/INDEX)!=idx_stamp:
                fail('目标数据库或会话索引在预处理期间发生变化；请退出应用后重新导入。')
            def precommit():
                local_process_check()
                if any(db_stamps(home/n)!=st for n,st in original_stamps.items()) or file_stamp(home/INDEX)!=idx_stamp:
                    fail('复制项目文件期间目标数据库或索引已变化，已停止并恢复。')
            backup_dir=commit_import(home,files,roots,pre_commit_check=precommit)
        print('\n恢复完成。原数据库和会话索引的备份位于：',backup_dir)
        print('请启动 ChatGPT/Codex 并核对项目及会话。旧聊天中的历史工具路径仍可能显示源电脑的路径。')
        if skipped: print(f'{skipped} 条缺少原始日志的会话未写入目标数据库，仍可从 ZIP 的 conversations 手工阅读。')


def rollback_choices(home):
    backups=home/'migration-backups'
    if not backups.is_dir(): return []
    return sorted((p for p in backups.iterdir() if p.is_dir() and not is_link_or_reparse(p)
                   and (p/'restore-log.json').is_file() and not (p/'rollback-completed.txt').exists()),reverse=True)


def rollback(args):
    home=args.codex_home
    backups=home/'migration-backups'
    if not backups.is_dir(): fail('没有找到迁移备份。')
    if args.backup:
        chosen=args.backup.expanduser().resolve()
    else:
        choices=rollback_choices(home)
        if not choices: fail('没有可回滚的迁移备份。')
        for i,x in enumerate(choices,1): print(f'{i}. {x.name}')
        n=input('选择要回滚的迁移备份编号：').strip()
        if not n.isdecimal() or not 1<=int(n)<=len(choices): fail('无效备份编号。')
        chosen=choices[int(n)-1]
    if chosen.parent!=backups.resolve() or not (chosen/'restore-log.json').is_file() or (chosen/'rollback-completed.txt').exists():
        fail('无效或已使用的迁移备份目录。')
    log=read_json((chosen/'restore-log.json').read_text(encoding='utf-8'))
    local_process_check()
    if log.get('cli_only'):
        from cli_migration import verify_cli_rollback
        verify_cli_rollback(home,log)
    # Only allow data files in known app directories; leave project files untouched.
    def allowed(p):
        rel=path_under(p,home)
        if rel is None or not rel.parts: return False
        return (len(rel.parts)==1 and rel.name in (*APP_DATABASES,INDEX)) or (rel.parts[0] in ('sessions','archived_sessions') and rel.suffix=='.jsonl') or (len(rel.parts)==3 and rel.parts[:2]==('.chatgpt-projects','.metadata') and rel.suffix=='.json') or (len(rel.parts)==3 and rel.parts[0]=='generated_images' and rel.suffix.lower() in ('.png','.jpg','.jpeg','.webp','.gif'))
    installed=[Path(x).resolve() for x in log['installed_files']]
    if any(not allowed(x) for x in installed): fail('备份记录中含不允许的目标文件。')
    originals=[]
    for entry in log['original_files']:
        src=Path(entry['backup']).resolve(); dst=Path(entry['original']).resolve()
        sidecar=dst.parent==home and dst.name in tuple(n+s for n in APP_DATABASES for s in ('-wal','-shm','-journal'))
        if path_under(src,chosen) is None or not src.is_file() or (not allowed(dst) and not sidecar): fail('原始备份文件不完整或路径异常。')
        originals.append((src,dst))
    confirm('回滚会使 ChatGPT/Codex 恢复到迁移前的数据库状态；迁移后新增聊天暂时不再显示，但现有数据库与导入日志会保存到另一处备份。项目文件不会删除。已退出应用并继续？',args.yes)
    local_process_check()
    if log.get('cli_only'): verify_cli_rollback(home,log)
    vault=backups/('rollback-'+stamp()); vault.mkdir()
    moved=[]; restored=[]
    try:
        current=set(installed)
        for n in APP_DATABASES:
            if home/n in installed:
                current.update(home/(n+s) for s in ('-wal','-shm','-journal'))
        for dst in sorted(current,key=str):
            if dst.exists():
                rel=dst.relative_to(home); save=vault/'current'/rel; save.parent.mkdir(parents=True,exist_ok=True)
                dst.rename(save); moved.append((save,dst))
        for src,dst in originals:
            if dst.exists(): fail(f'回滚目标文件异常：{dst}')
            dst.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(src,dst); restored.append(dst)
        (chosen/'rollback-completed.txt').write_text(str(vault),encoding='utf-8')
    except BaseException:
        for p in reversed(restored): p.unlink(missing_ok=True)
        for src,dst in reversed(moved):
            if src.exists(): src.rename(dst)
        raise
    print('已恢复迁移前的应用数据库；迁移后的数据备份在：',vault)
    print('项目文件仍保留，请启动 ChatGPT/Codex 检查。')


def repair_ssh_images(args):
    from image_flow54 import repair

    repair(args)


def parser():
    p=argparse.ArgumentParser(description='ChatGPT/Codex 本地项目迁移工具（Mac / Windows / Linux 九种方向）')
    p.add_argument('--version',action='version',version=VERSION)
    p.add_argument('--codex-home',type=Path,default=default_home(),help='覆盖 .codex 数据目录（默认自动检测）')
    sub=p.add_subparsers(dest='command')
    from cli_migration import add_commands
    add_commands(sub)
    from ssh_migration import add_ssh_commands
    add_ssh_commands(sub)
    from ssh_server_prepare import add_server_prepare
    from ssh_desktop import add_desktop_commands
    from flow53 import add_commands as add_ssh_migrate
    add_server_prepare(sub)
    add_desktop_commands(sub)
    add_ssh_migrate(sub)
    images = sub.add_parser('ssh-images', help='为已迁移到 SSH 的会话补回历史图片')
    images.add_argument('--run', type=Path, help='本机迁移记录 run.json（默认取最近可用记录）')
    images.add_argument('--extra-dir', type=Path, help='可选的本机原始图片目录')
    images.add_argument('--bundle', type=Path, help='可选的原始项目迁移 ZIP')
    images.add_argument('--dry-run', action='store_true', help='只预检，显示目标和图片明细')
    images.add_argument('--yes', action='store_true', help='预检通过后直接修复，不另行确认')
    images.set_defaults(func=repair_ssh_images)
    s=sub.add_parser('scan',help='只读列出可导出的项目'); s.set_defaults(func=scan)
    e=sub.add_parser('export',help='在源电脑导出选定项目'); e.add_argument('--project',action='append',help='项目编号、唯一名称、ID 或 all，可重复'); e.add_argument('--output',type=Path); e.add_argument('--yes',action='store_true'); e.add_argument('--include-config',action='store_true',help='额外备份 config.toml，仅供审核，不自动恢复（可能含密钥）'); e.set_defaults(func=export_bundle)
    i=sub.add_parser('import',help='在目标电脑合并恢复'); i.add_argument('bundle',nargs='?',type=Path); i.add_argument('--destination',type=Path,help='默认项目父目录'); i.add_argument('--root',action='append',help='指定一个项目根目录：root-001=D:\\my-project'); i.add_argument('--dry-run',action='store_true',help='仅预检和暂存验证，不修改正式数据'); i.add_argument('--no-prompt',action='store_true',help='全部使用给定或默认目标目录'); i.add_argument('--yes',action='store_true'); i.add_argument('--strict-schema',action='store_true',help='仍要求源和目标的数据库结构完全一致'); i.add_argument('--allow-optional-loss',action='store_true',help='明确允许目标不支持的附属元数据仅保留在原 ZIP'); i.set_defaults(func=import_bundle)
    d=sub.add_parser('diagnose',help='只读检测应用数据库与 WAL 快照'); d.set_defaults(func=diagnose)
    side=sub.add_parser('repair-sidebar',help='修复已导入项目的桌面端侧边栏索引'); side.add_argument('--project',action='append'); side.add_argument('--dry-run',action='store_true'); side.add_argument('--yes',action='store_true'); side.set_defaults(func=repair_sidebar)
    from path_repair import repair_paths,export_assets
    paths=sub.add_parser('repair-paths',help='修复已迁移会话内部结构化路径'); paths.add_argument('bundle',nargs='?',type=Path); paths.add_argument('--assets',type=Path); paths.add_argument('--dry-run',action='store_true'); paths.add_argument('--no-prompt',action='store_true'); paths.add_argument('--yes',action='store_true'); paths.set_defaults(func=repair_paths)
    assets=sub.add_parser('export-images',help='导出旧迁移包引用的生成图片补充包'); assets.add_argument('bundle',nargs='?',type=Path); assets.add_argument('--output',type=Path); assets.add_argument('--yes',action='store_true'); assets.set_defaults(func=export_assets)
    r=sub.add_parser('rollback',help='从工具备份恢复到迁移前的数据库'); r.add_argument('--backup',type=Path); r.add_argument('--yes',action='store_true'); r.set_defaults(func=rollback)
    return p

def execute(args):
    try:
        if not hasattr(args,'func'): parser().print_help(); return 0
        if args.command != 'ssh-test':
            args.codex_home=args.codex_home.expanduser().resolve()
            check_storage_layout(args.codex_home)
        args.func(args); return 0
    except (MigrationError,OSError,sqlite3.Error,ValueError,KeyError,zipfile.BadZipFile) as e:
        print('\n操作停止：'+str(e),file=sys.stderr); return 1
    except KeyboardInterrupt:
        print('\n操作已取消。',file=sys.stderr); return 130

def ssh_sidebar_menu(choice):
    from cli_migration import valid_id

    if choice in ('19', '20'):
        directory = input_path('Linux 项目实际绝对路径：')
        thread = input('已恢复的会话 UUID：').strip()
        host_id = input('本机桌面登记的 SSH hostId（菜单 25 可查询）：').strip()
        receipt = input_path('输出 JSON 收据路径：')
        mode = input('模式（Enter 复制保留原会话，输入 transfer 转移本机归属）：').strip() or 'copy'
        if not directory or not valid_id(thread) or not host_id or not receipt or mode not in ('copy', 'transfer'):
            fail('请核对 Linux 路径、会话 UUID、主机 ID、收据路径和模式。')
        command = ['ssh-server-prepare', '--directory', str(directory), '--thread', thread,
                   '--host-id', host_id, '--receipt', str(receipt), '--mode', mode]
    elif choice in ('21', '22'):
        receipt = input_path('从 Linux SSH 目标传到本机的 JSON 收据路径：')
        if not receipt:
            fail('请填写收据路径。')
        command = ['ssh-desktop-associate', '--receipt', str(receipt)]
    elif choice in ('23', '24'):
        record = input_path('操作日志中的 undo.json 回滚记录路径：')
        if not record:
            fail('请填写回滚记录路径。')
        command = ['ssh-desktop-undo', '--record', str(record)]
    else:
        return ['ssh-desktop-projects']
    if choice in ('19', '21', '23'):
        command.append('--dry-run')
    return command


def ssh_images_menu():
    print('按迁移记录修复历史图片，保留远端后来新增的消息。')
    print('请等待远端任务结束，并关闭连接该远端的 Codex 客户端。')
    command = ['ssh-images']
    fields = (
        ('run', '本机迁移记录 run.json（Enter 使用最近可用记录）：'),
        ('extra-dir', '原始图片目录（可选，Enter 跳过）：'),
        ('bundle', '原始项目迁移 ZIP（可选，Enter 跳过）：'),
    )
    for option, prompt in fields:
        path = input_path(prompt)
        if path is not None:
            command.append(f'--{option}={path}')
    return command


def main():
    if os.name!='nt': os.umask(0o077)
    p=parser()
    if len(sys.argv)>1: return execute(p.parse_args())
    cmap={'1':['scan'],'2':['export'],'3':['import'],'4':['import','--dry-run'],'5':['rollback'],'6':['diagnose'],'7':['repair-sidebar'],'8':['repair-paths'],'9':['export-images'],'10':['cli-export'],'11':['cli-import'],'12':['cli-import','--dry-run'],'13':['cli-scan'],'14':['ssh-diagnose'],'15':['ssh-import','--register-projects'],'16':['ssh-import','--register-projects','--dry-run'],'17':['ssh-repair','--register-projects'],'18':['ssh-repair','--register-projects','--dry-run'],'26':['ssh-migrate']}
    while True:
        try:
            print(f'\nChatGPT/Codex 本地项目迁移工具 {VERSION} | 当前电脑：{platform_label()}')
            print('Mac / Windows / Linux：桌面项目与 CLI 会话均可迁移（桌面 1–9，CLI 10–13）')
            print('1. 查看本地项目\n2. 导出所选项目（源电脑）\n3. 导入迁移包（目标电脑）\n4. 预检迁移包（不修改数据）\n6. 诊断数据库\n7. 修复已导入项目侧边栏（无需重新迁移）\n8. 修复已迁移会话路径（无需重新导入）\n9. 导出旧迁移包引用的生成图片（源电脑）')
            print('5. 回滚上次迁移\n10. CLI 导出目录与会话\n11. CLI 导入迁移包（含桌面来源）\n12. CLI 导入预检（不修改数据）\n13. CLI 查看会话工作目录\n14. SSH 目标诊断\n15. SSH 导入、验证并注册项目\n16. SSH 导入预检\n17. SSH 修复已导入会话并注册项目\n18. SSH 修复预检')
            print('19. Linux SSH 收据预检\n20. Linux SSH 生成收据\n21. 本机桌面 SSH 归属预检\n22. 本机桌面 SSH 登记会话\n23. 本机桌面 SSH 回滚预检\n24. 本机桌面 SSH 精准回滚\n25. 查看本机已登记的 SSH 项目和主机 ID\n26. 一次迁移本机项目或旧 ZIP 到 SSH 桌面项目\n27. 测试 SSH 连接\n28. 修复已迁移到 SSH 的图片\n0. 退出')
            choice=input('请选择：').strip()
            if choice=='0': return 0
            try:
                if choice in ('19', '20', '21', '22', '23', '24', '25'):
                    command = ssh_sidebar_menu(choice)
                elif choice == '27':
                    alias = input('SSH Host 别名：').strip()
                    command = ['ssh-test', f'--ssh-host={alias}']
                elif choice == '28':
                    command = ssh_images_menu()
                elif choice in cmap:
                    command = cmap[choice]
                else:
                    print('无效选项，请重新选择。')
                    continue
                arguments=p.parse_args(command)
                if choice=='26': arguments.interactive=True
                execute(arguments)
            except (MigrationError, OSError, ValueError) as exc:
                print('操作停止：' + str(exc))
            input('\n按 Enter 返回主菜单……')
        except (KeyboardInterrupt,EOFError): return 0

if __name__=='__main__':
    # Keep one MigrationError class when command modules import this engine.
    sys.modules.setdefault('gpt_migrate',sys.modules[__name__])
    sys.exit(main())
