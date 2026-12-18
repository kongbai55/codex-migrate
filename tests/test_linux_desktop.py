#!/usr/bin/env python3
"""Desktop Linux workflows; disposable synthetic DBs only. On non-Linux hosts
simulate platform branch; Windows source archive path syntax is simulated."""
import json,os,sqlite3,subprocess,sys,tempfile,uuid,zipfile
from pathlib import Path,PureWindowsPath
import gpt_migrate as gm
from test_migration import create_db
from test_cli import route_tests

from fixture_command import cli_command
HERE=Path(__file__).resolve().parents[1]
def run(home,*args,linux=False,ok=True):
    if linux and sys.platform!='linux':
        command=[sys.executable,'-B','-c',"import gpt_migrate as g; g.sys.platform='linux'; g.linux_app_processes=lambda: []; raise SystemExit(g.main())"]
    else:command=cli_command(home)
    p=subprocess.run(command+['--codex-home',str(home),*map(str,args)],cwd=HERE,text=True,capture_output=True)
    if (p.returncode==0)!=ok:
        print(p.stdout,p.stderr);raise AssertionError('unexpected exit')
    return p

def sidebar(home,root,pid,existing_name='已有项目'):
    with sqlite3.connect(home/gm.GLOBAL) as c:
        c.execute('CREATE TABLE settings(scope TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(scope,key)) WITHOUT ROWID')
        for k,v in {
            'local-projects':{'original':{'id':'original','name':existing_name,'rootPaths':[str(root)]}},
            'project-order':['original'],'thread-project-assignments':{'existing-thread':{'projectKind':'local','projectId':'original'}},
            'thread-project-membership-host-ids':{'existing-thread':'local'},'projectless-thread-ids':[],
            'app-server-project-id-by-legacy-project-id-by-host':{'local:'+str(home):{'original':pid}},
            'unrelated':{'preserve':True},
        }.items():c.execute('INSERT INTO settings VALUES(?,?,?)',('global',k,json.dumps(v)))
        c.execute('INSERT INTO settings VALUES(?,?,?)',('electron-owner-atoms:synthetic','settings-workspace-owner-v1',json.dumps({json.dumps(['acct','user','local']):True})))
        c.execute('INSERT INTO settings VALUES(?,?,?)',('electron-owner-atoms:synthetic','unified-sidebar-project-order-v1',json.dumps(['codex:project:original'])))

def create_source(base):
    home=base/'source-home';create_db(home);root=base/'项目';root.mkdir()
    script=root/'run.sh';script.write_text('#!/bin/sh\necho hello\n')
    if os.name!='nt':script.chmod(0o700)
    sub=root/'nested';sub.mkdir()
    user,child=str(uuid.uuid4()),str(uuid.uuid4())
    with sqlite3.connect(home/gm.STATE) as c:
        c.execute("INSERT INTO projects VALUES('p1','测试迁移项目','{}',0,1,1)")
        c.execute("INSERT INTO project_roots VALUES('p1',0,?)",(str(root),))
        for tid,parent in [(user,None),(child,user)]:
            log=home/'sessions'/'2026'/'12'/'18'/('rollout-2026-12-18T12-00-00-'+tid+'.jsonl');log.parent.mkdir(parents=True,exist_ok=True)
            image=home/'generated_images'/tid/'test.png';image.parent.mkdir(parents=True,exist_ok=True);image.write_bytes(b'fixture-png')
            meta={'type':'session_meta','payload':{'id':tid,'cwd':str(sub),'runtime_workspace_roots':[str(root)]}}
            item={'type':'imageGeneration','savedPath':str(image),'inputImages':[{'path':str(script)}],'revisedPrompt':str(root)}
            event={'type':'event_msg','payload':{'type':'item_completed','item':item}}
            first=(json.dumps(meta,ensure_ascii=False)+'\n').encode()
            second=(json.dumps(event,ensure_ascii=False)+'\n').encode()
            log.write_bytes(first+second)
            c.execute('INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?,?)',(tid,str(log),str(sub),'ordinary' if parent is None else 'internal','p1',None,'acct','user',parent,100))
            with sqlite3.connect(home/gm.HISTORY) as hist:
                hist.execute('INSERT INTO thread_turns VALUES(?,?,?,?)',(tid,'turn1',len(first),len(first+second)))
                hist.execute('INSERT INTO thread_history_projection_state VALUES(?,?,?)',(tid,len(first+second),len(first+second)))
                hist.execute('INSERT INTO thread_items VALUES(?,?,?,?,?)',(tid,'i1',1,'imageGeneration',json.dumps(item,ensure_ascii=False)))
    sidebar(home,root,'p1','测试迁移项目')
    (home/gm.INDEX).write_text(json.dumps({'id':user,'thread_name':'ordinary','updated_at':'2026-12-18'})+'\n')
    return home,root,user,child

def create_target(base,label,renderer=True):
    home=base/(label+'-home');create_db(home);oldroot=base/(label+'-existing');oldroot.mkdir()
    with sqlite3.connect(home/gm.STATE) as c:
        c.execute("INSERT INTO projects VALUES('existing','已有项目','{}',0,1,1)")
        c.execute("INSERT INTO project_roots VALUES('existing',0,?)",(str(oldroot),))
        c.execute("INSERT INTO threads VALUES('existing-thread','existing-log',?,'existing','existing',NULL,'acct','user',NULL,100)",(str(oldroot),))
    if renderer:sidebar(home,oldroot,'existing')
    (home/gm.INDEX).write_text(json.dumps({'id':'existing-thread','thread_name':'existing','updated_at':'2026-12-18'})+'\n')
    return home

def snapshot(home):
    return {name:(home/name).read_bytes() for name in (*gm.APP_DATABASES,gm.INDEX) if (home/name).is_file()}

def check_import(base,label,bundle,root,user,child,linux):
    target=create_target(base,label);dest=base/(label+'-dest');initial=snapshot(target)
    run(target,'import',bundle,'--destination',dest,'--no-prompt','--dry-run','--yes',linux=linux)
    assert snapshot(target)==initial and not dest.exists()
    run(target,'import',bundle,'--destination',dest,'--no-prompt','--yes',linux=linux)
    restored=dest/root.name
    assert (restored/'run.sh').read_bytes()==(root/'run.sh').read_bytes()
    if os.name!='nt':assert (restored/'run.sh').stat().st_mode&0o100
    with sqlite3.connect(target/gm.STATE) as c:
        assert c.execute("SELECT path FROM project_roots WHERE project_id='p1'").fetchone()[0]==str(restored)
        assert c.execute("SELECT COUNT(*) FROM threads").fetchone()[0]==3
        assert c.execute("PRAGMA integrity_check").fetchone()[0]=='ok'
        logs={r[0]:r[1:] for r in c.execute("SELECT id,rollout_path,cwd FROM threads WHERE project_id='p1'")}
    with sqlite3.connect(target/gm.HISTORY) as c:
        for tid,(log,cwd) in logs.items():
            assert cwd==str(restored/'nested')
            lines=Path(log).read_bytes().splitlines(keepends=True)
            assert json.loads(lines[0])['payload']['cwd']==cwd
            event=json.loads(lines[1])['payload']['item']
            rec=json.loads(c.execute("SELECT item_json FROM thread_items WHERE thread_id=?",(tid,)).fetchone()[0])
            for item in (event,rec):
                assert item['savedPath']==str(target/'generated_images'/tid/'test.png')
                assert item['inputImages'][0]['path']==str(restored/'run.sh')
                assert item['revisedPrompt']==str(root)
            assert c.execute("SELECT rollout_byte_offset,rollout_end_byte_offset FROM thread_turns WHERE thread_id=?",(tid,)).fetchone()==(len(lines[0]),sum(map(len,lines)))
            assert (target/'generated_images'/tid/'test.png').read_bytes()==b'fixture-png'
        assert c.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
    with sqlite3.connect(target/gm.GLOBAL) as c:
        get=lambda k:json.loads(c.execute("SELECT value FROM settings WHERE scope='global' AND key=?",(k,)).fetchone()[0])
        mapping=get('app-server-project-id-by-legacy-project-id-by-host')['local:'+str(target)]
        lid=next(k for k,v in mapping.items() if v=='p1')
        assert get('local-projects')[lid]['rootPaths']==[str(restored)]
        assert get('thread-project-assignments')[user]['projectId']==lid and child not in get('thread-project-assignments')
        assert get('unrelated')=={'preserve':True} and get('thread-project-assignments')['existing-thread']['projectId']=='original'
    # Sidebar repair idempotent logical result; dry-run only.
    run(target,'repair-sidebar','--project','p1','--dry-run','--yes',linux=linux)
    run(target,'repair-paths',bundle,'--no-prompt','--dry-run','--yes',linux=linux)
    before=snapshot(target)
    run(target,'import',bundle,'--destination',base/(label+'-duplicate'),'--no-prompt','--yes',linux=linux,ok=False)
    assert snapshot(target)==before
    backup=next((target/'migration-backups').glob('*/restore-log.json')).parent
    run(target,'rollback','--backup',backup,'--yes',linux=linux)
    assert snapshot(target)==initial and restored.is_dir()
    print(label,'FULL SYNTHETIC DESKTOP FLOW PASSED')

def windows_bundle(source,bundle,root,home):
    winroot=r'D:\Work\项目';winhome=r'C:\Users\Source\.codex'
    def translated(x):
        if isinstance(x,str):
            for old,new in ((str(root),winroot),(str(home),winhome)):
                if x==old or x.startswith(old+'/'):
                    return str(PureWindowsPath(new)/Path(x).relative_to(old))
            return x
        if isinstance(x,list):return [translated(v) for v in x]
        if isinstance(x,dict):return {k:translated(v) for k,v in x.items()}
        return x
    with zipfile.ZipFile(source) as a,zipfile.ZipFile(bundle,'w',zipfile.ZIP_DEFLATED) as b:
        m=json.loads(a.read('manifest.json'));m.pop('mode',None);m=translated(m);m['source_platform']='win32'
        sd=translated(json.loads(a.read('migration/state.json')))
        hd=json.loads(a.read('migration/history.json'))
        changed={}
        for tid,rel in m['rollouts'].items():
            name='rollouts/'+rel
            lines=a.read(name).splitlines(keepends=True)
            new=[]
            for raw in lines:
                obj=json.loads(raw)
                if obj.get('type')=='event_msg':
                    item=obj['payload']['item'];prompt=item['revisedPrompt'];obj=translated(obj);obj['payload']['item']['revisedPrompt']=prompt
                else:obj=translated(obj)
                new.append((json.dumps(obj,ensure_ascii=False)+'\n').encode())
            offsets={0:0};i=j=0
            for old,n in zip(lines,new):i+=len(old);j+=len(n);offsets[i]=j
            changed[name]=b''.join(new)
            for table,fields in (('thread_turns',('rollout_byte_offset','rollout_end_byte_offset')),('thread_history_projection_state',('next_rollout_byte_offset','items_revision_byte_offset'))):
                for r in hd[table]:
                    if r['thread_id']==tid:
                        for field in fields:
                            if field in r:r[field]=offsets[r[field]]
        for r in hd['thread_items']:
            item=json.loads(r['item_json']);prompt=item['revisedPrompt'];item=translated(item);item['revisedPrompt']=prompt;r['item_json']=json.dumps(item,ensure_ascii=False)
        changed.update({'manifest.json':json.dumps(m,ensure_ascii=False),'migration/state.json':json.dumps(sd,ensure_ascii=False),'migration/history.json':json.dumps(hd,ensure_ascii=False)})
        for zi in a.infolist():b.writestr(zi,changed.get(zi.filename,a.read(zi.filename)))

def main():
    route_tests()
    with tempfile.TemporaryDirectory(prefix='linux-desktop-test-') as td:
        base=Path(td).resolve();home,root,user,child=create_source(base)
        before=snapshot(home)
        linuxzip=base/'linux.zip';maczip=base/'mac.zip';winzip=base/'windows.zip'
        run(home,'scan',linux=True);run(home,'diagnose',linux=True)
        run(home,'export','--project','all','--output',linuxzip,'--yes',linux=True)
        run(home,'export','--project','all','--output',maczip,'--yes')
        assert snapshot(home)==before
        with zipfile.ZipFile(linuxzip) as z:assert json.loads(z.read('manifest.json'))['source_platform'].startswith('linux')
        # On native Linux the "Mac" fixture uses Linux path syntax; on macOS
        # it is an actual macOS-host export. Windows archive always simulated.
        windows_bundle(maczip,winzip,root,home)
        check_import(base,'Linux_to_Linux',linuxzip,root,user,child,True)
        check_import(base,'macOS_to_Linux',maczip,root,user,child,True)
        check_import(base,'Linux_to_host',linuxzip,root,user,child,False)
        check_import(base,'Windows_format_to_Linux',winzip,root,user,child,True)
        for label,kind in [('missing','missing'),('unknown','unknown'),('wronghost','wronghost')]:
            bad=create_target(base,label,renderer=kind!='missing')
            if kind=='unknown':
                with sqlite3.connect(bad/gm.GLOBAL) as c:c.execute('DROP TABLE settings')
            if kind=='wronghost':
                with sqlite3.connect(bad/gm.GLOBAL) as c:c.execute("UPDATE settings SET value=? WHERE key='app-server-project-id-by-legacy-project-id-by-host'",(json.dumps({'local:/some/other/.codex':{'original':'existing'}}),))
            initial=snapshot(bad);dest=base/(label+'-dest')
            run(bad,'import',maczip,'--destination',dest,'--no-prompt','--dry-run','--yes',linux=True,ok=False)
            run(bad,'import',maczip,'--destination',dest,'--no-prompt','--yes',linux=True,ok=False)
            assert snapshot(bad)==initial and not dest.exists()
        # Duplicate orphaned session UUID in archive, even without a DB entry.
        dup=create_target(base,'orphan');orphan=dup/'archived_sessions'/('rollout-2026-01-01T00-00-00-'+user+'.jsonl');orphan.parent.mkdir();orphan.write_text('{}\n')
        before=snapshot(dup)
        run(dup,'import',maczip,'--destination',base/'orphan-dest','--no-prompt','--dry-run','--yes',linux=True,ok=False)
        assert snapshot(dup)==before and orphan.exists()
        # A symlink in the target session tree is not allowed even in preflight.
        if os.name!='nt':
            linked=create_target(base,'linked');outside=base/'outside';outside.mkdir();(linked/'sessions').mkdir()
            (linked/'sessions'/'2026').symlink_to(outside,target_is_directory=True)
            run(linked,'import',maczip,'--destination',base/'linked-dest','--no-prompt','--dry-run','--yes',linux=True,ok=False)
            assert not any(outside.iterdir())
        # A different session ID embedded in a same-size header is rejected.
        mismatch=base/'bad-uuid.zip'
        with zipfile.ZipFile(maczip) as a,zipfile.ZipFile(mismatch,'w',zipfile.ZIP_DEFLATED) as b:
            m=json.loads(a.read('manifest.json'));member='rollouts/'+m['rollouts'][user]
            for zi in a.infolist():
                data=a.read(zi.filename)
                if zi.filename==member:data=data.replace(user.encode(),child.encode(),1)
                b.writestr(zi,data)
        badid=create_target(base,'badid')
        run(badid,'import',mismatch,'--destination',base/'badid-dest','--no-prompt','--dry-run','--yes',linux=True,ok=False)
        assert not (base/'badid-dest').exists()
        # A missing working subdirectory in the archive should fail preflight.
        broken=base/'no-cwd.zip'
        with zipfile.ZipFile(maczip) as a,zipfile.ZipFile(broken,'w',zipfile.ZIP_DEFLATED) as b:
            for zi in a.infolist():
                if zi.filename!='projects/root-001/nested/':b.writestr(zi,a.read(zi.filename))
        badcwd=create_target(base,'badcwd')
        run(badcwd,'import',broken,'--destination',base/'badcwd-dest','--no-prompt','--dry-run','--yes',linux=True,ok=False)
        assert not (base/'badcwd-dest').exists()
        # Legacy CLI layout, no renderer: desktop must not export it.
        cli=create_target(base,'cli-only',renderer=False)
        run(cli,'export','--output',base/'bad-export.zip','--project','all','--yes',linux=True,ok=False)
        assert not (base/'bad-export.zip').exists()
    print('LINUX DESKTOP STRICT SIDEBAR GUARDS AND CLI SEPARATION PASSED')
if __name__=='__main__':main()
