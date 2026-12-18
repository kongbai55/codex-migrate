#!/usr/bin/env python3
"""Synthetic end-to-end integration test. Does not access real user data."""
import json, pathlib, sqlite3, subprocess, sys, tempfile, zipfile
from pathlib import Path
from gpt_migrate import rewrite_path, mapped_path, backup, rewrite_meta_and_copy, adjust_offset, validate_zip
from pathlib import PureWindowsPath, PurePosixPath
from fixture_command import cli_command
HERE=Path(__file__).resolve().parents[1]
STATE='state_5.sqlite'; HISTORY='thread_history_1.sqlite'
def create_db(home):
    home.mkdir()
    with sqlite3.connect(home/STATE) as c:
        c.executescript('''
        CREATE TABLE projects(id TEXT PRIMARY KEY,name TEXT,metadata TEXT,position INTEGER,created_at_ms INTEGER,updated_at_ms INTEGER);
        CREATE TABLE project_roots(project_id TEXT REFERENCES projects(id),position INTEGER,path TEXT,PRIMARY KEY(project_id,position));
        CREATE TABLE thread_sections(id TEXT PRIMARY KEY,name TEXT);
        CREATE TABLE thread_read_receipts(thread_id TEXT PRIMARY KEY,first_unread_turn TEXT,revision TEXT NOT NULL,last_published_turn TEXT);
        CREATE TABLE threads(id TEXT PRIMARY KEY,rollout_path TEXT,cwd TEXT,title TEXT,project_id TEXT REFERENCES projects(id),thread_section_id TEXT REFERENCES thread_sections(id),creator_account_id TEXT,creator_user_id TEXT,attached_thread_parent_id TEXT,updated_at INTEGER);
        ''')
    with sqlite3.connect(home/HISTORY) as c:
        c.executescript('''
        CREATE TABLE thread_turns(thread_id TEXT,turn_id TEXT,rollout_byte_offset INTEGER,rollout_end_byte_offset INTEGER,PRIMARY KEY(thread_id,turn_id));
        CREATE TABLE thread_items(thread_id TEXT,item_id TEXT,rollout_ordinal INTEGER,item_type TEXT,item_json TEXT,PRIMARY KEY(thread_id,item_id));
        CREATE TABLE thread_history_projection_state(thread_id TEXT PRIMARY KEY,next_rollout_byte_offset INTEGER,items_revision_byte_offset INTEGER);
        CREATE TABLE thread_realtime_items(thread_id TEXT,item_id TEXT,PRIMARY KEY(thread_id,item_id));
        ''')
def run(home,*args,ok=True):
    if sys.platform.startswith('linux') and args[0] in ('scan','export','import') and not (home/'.codex-global-state.sqlite').exists():
        with sqlite3.connect(home/'.codex-global-state.sqlite') as c:
            c.execute('CREATE TABLE settings(scope TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(scope,key)) WITHOUT ROWID')
            for k,v in {'local-projects':{'fixture':{'id':'fixture','name':'fixture','rootPaths':[str(home.parent/'fixture-local-project')]}},'app-server-project-id-by-legacy-project-id-by-host':{'local:'+str(home):{'fixture':'fixture-initialized'}}}.items():
                c.execute('INSERT INTO settings VALUES(?,?,?)',('global',k,json.dumps(v)))
    p=subprocess.run(cli_command(home)+['--codex-home',str(home),*map(str,args)],capture_output=True,text=True)
    print(' '.join(map(str,args)), '=>',p.returncode)
    if (p.returncode==0)!=ok:
        print(p.stdout,p.stderr); raise AssertionError('unexpected result')
    return p
def main():
    assert rewrite_path('/a/b/c', [('/a/b',PureWindowsPath('D:/project'))],'darwin')==r'D:\project\c'
    assert rewrite_path('/a/b/c', [('/a/b',PurePosixPath('/new/project'))],'darwin')=='/new/project/c'
    assert rewrite_path(r'c:\Work\Demo\file', [(r'C:\work\demo',PureWindowsPath('D:/Project'))],'win32')==r'D:\Project\file'
    assert rewrite_path(r'c:\Work\Demo\file', [(r'C:/work/demo',PurePosixPath('/Users/B/Project'))],'win32')=='/Users/B/Project/file'
    assert rewrite_path(r'\\server\share\Folder\x', [(r'\\SERVER\Share\folder',PurePosixPath('/new'))],'win32')=='/new/x'
    assert rewrite_path(r'\\?\C:\work\demo\file', [(r'C:/work/demo',PurePosixPath('/new'))],'win32')=='/new/file'
    assert mapped_path('/a/b/c',[('/a/b',PurePosixPath('/a/b'))],'darwin')==('/a/b/c',True)
    assert mapped_path('/a/bogus/file',[('/a/b',PurePosixPath('/new'))],'darwin')[1] is False
    print('ALL FOUR OS PATH ROUTES PASSED')
    with tempfile.TemporaryDirectory(prefix='migration-test-') as tmp:
        b=Path(tmp).resolve(); mac=b/'mac'; win=b/'win'; create_db(mac); create_db(win)
        root=b/'原项目'; root.mkdir(); (root/'测试.txt').write_text('测试',encoding='utf-8'); (root/'.git').mkdir(); (root/'.git'/'HEAD').write_text('ref: refs/heads/main'); (root/'空目录').mkdir()
        link_created=False
        try:
            (root/'skip-link').symlink_to(root/'测试.txt')
            link_created=True
        except OSError: pass
        out=mac/'sessions/2026/12/18/rollout-test.jsonl'; out.parent.mkdir(parents=True)
        header=(json.dumps({'type':'session_meta','payload':{'cwd':str(root),'runtime_workspace_roots':[str(root)]}},ensure_ascii=False)+'\n').encode()
        body=b'{"type":"event_msg","payload":{"text":"historical path remains"}}\n'
        out.write_bytes(header+body)
        with sqlite3.connect(mac/STATE) as c:
            c.execute('INSERT INTO projects VALUES(?,?,?,?,?,?)',('p1','test','{}',0,1,1))
            c.execute('INSERT INTO project_roots VALUES(?,?,?)',('p1',0,str(root)))
            c.execute('INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?,?)',('t1',str(out),str(root),'test thread',None,None,'acct','user',None,100))
            c.execute('INSERT INTO thread_read_receipts VALUES(?,?,?,?)',('t1','turn1','r1',None))
            c.execute('INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?,?)',('t-missing',str(out.parent/'missing.jsonl'),str(root),'missing',None,None,'acct','user',None,100))
        with sqlite3.connect(mac/HISTORY) as c:
            c.execute('INSERT INTO thread_turns VALUES(?,?,?,?)',('t1','turn1',len(header),len(header+body)))
            c.execute('INSERT INTO thread_history_projection_state VALUES(?,?,?)',('t1',len(header+body),len(header+body)))
            c.execute('INSERT INTO thread_items VALUES(?,?,?,?,?)',('t1','i1',1,'agentMessage',json.dumps({'text':'测试回复'})))
        (mac/'session_index.jsonl').write_text(json.dumps({'id':'t1','thread_name':'test thread','updated_at':'2026-12-18'})+'\n')
        with sqlite3.connect(win/STATE) as c:
            c.execute('INSERT INTO projects VALUES(?,?,?,?,?,?)',('existing','existing','{}',2,1,1))
            c.execute('INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?,?)',('existing-thread','existing-path','existing-root','existing',None,None,'acct','user',None,100))
        pkg=b/'migration.zip'; dest=b/'WinProjects'
        run(mac,'scan'); run(mac,'export','--project','all','--output',pkg,'--yes')
        with zipfile.ZipFile(pkg) as z:
            data=json.loads(z.read('manifest.json')); assert len(data['missing_rollouts'])==1; assert len(data['skipped'])==int(link_created)
            assert z.testzip() is None; assert 'migration/state.json' in z.namelist()
        before=(win/STATE).read_bytes()
        run(win,'import',pkg,'--destination',dest,'--dry-run','--no-prompt','--yes')
        assert before==(win/STATE).read_bytes() and not dest.exists()
        run(win,'import',pkg,'--destination',dest,'--no-prompt','--yes')
        assert (dest/'原项目'/'测试.txt').read_text()=='测试'; assert (dest/'原项目'/'.git'/'HEAD').exists(); assert (dest/'原项目'/'空目录').is_dir(); assert not (dest/'原项目'/'skip-link').exists()
        with sqlite3.connect(win/STATE) as c:
            assert c.execute('select count(*) from projects').fetchone()[0]==2
            cwd,rollout,project=c.execute('select cwd,rollout_path,project_id from threads where id=?',('t1',)).fetchone()
            assert cwd==str(dest/'原项目') and project=='p1'
            assert c.execute('select count(*) from threads').fetchone()[0]==2
            assert c.execute('pragma integrity_check').fetchone()[0]=='ok'
        new=Path(rollout).read_bytes(); first,tail=new.split(b'\n',1); assert json.loads(first)['payload']['cwd']==cwd and tail==body
        with sqlite3.connect(win/HISTORY) as c:
            assert c.execute('select rollout_byte_offset from thread_turns').fetchone()[0]==len(first)+1
            assert c.execute('select next_rollout_byte_offset from thread_history_projection_state').fetchone()[0]==len(new)
        assert (win/'session_index.jsonl').exists()
        assert list((win/'migration-backups').glob('*/restore-log.json'))
        state_after=(win/STATE).read_bytes()
        run(win,'import',pkg,'--destination',dest,'--no-prompt','--yes',ok=False)
        assert state_after==(win/STATE).read_bytes()
        # Simulate an archive from Windows (including a nested cwd and
        # Windows-style structured session header) and restore to this OS.
        wpackage=b/'windows-source.zip'
        with zipfile.ZipFile(pkg) as zin, zipfile.ZipFile(wpackage,'w',zipfile.ZIP_DEFLATED) as zout:
            man=json.loads(zin.read('manifest.json')); st=json.loads(zin.read('migration/state.json')); hs=json.loads(zin.read('migration/history.json'))
            winroot=r'D:\Work\原项目'; man['source_platform']='win32'; man['source_codex_home']=r'C:\Users\Source\.codex'
            man['roots'][0]['source']=winroot
            st['project_roots'][0]['path']=winroot
            for t in st['threads']: t['cwd']=winroot+r'\空目录'
            log_name='rollouts/'+man['rollouts']['t1']
            old=zin.read(log_name); first,tail=old.split(b'\n',1)
            obj=json.loads(first); obj['payload']['cwd']=winroot+r'\空目录'; obj['payload']['runtime_workspace_roots']=[winroot]
            new_header=(json.dumps(obj,ensure_ascii=False)+'\n').encode(); boundary=len(first)+1; delta=len(new_header)-boundary
            for n,fields in {'thread_turns':['rollout_byte_offset','rollout_end_byte_offset'],'thread_history_projection_state':['next_rollout_byte_offset','items_revision_byte_offset']}.items():
                for row in hs[n]:
                    for name in fields: row[name]=adjust_offset(row[name],boundary,delta)
            replacements={'manifest.json':json.dumps(man,ensure_ascii=False),'migration/state.json':json.dumps(st,ensure_ascii=False),'migration/history.json':json.dumps(hs,ensure_ascii=False),log_name:new_header+tail}
            for i in zin.infolist(): zout.writestr(i,replacements[i.filename] if i.filename in replacements else zin.read(i.filename))
        wtarget=b/'reverse_target'; create_db(wtarget); wdest=b/'reverse_projects'
        run(wtarget,'import',wpackage,'--destination',wdest,'--dry-run','--no-prompt','--yes')
        run(wtarget,'import',wpackage,'--destination',wdest,'--no-prompt','--yes')
        with sqlite3.connect(wtarget/STATE) as c:
            cwd,rl=c.execute("select cwd,rollout_path from threads where id='t1'").fetchone()
            assert cwd==str(wdest/'原项目'/'空目录')
        line,body2=Path(rl).read_bytes().split(b'\n',1)
        assert json.loads(line)['payload']['cwd']==cwd and body2==body
        # Windows target path conversion and offset changes, independent of host.
        src=b/'win-header-input.jsonl'; dst=b/'win-header-output.jsonl'
        src.write_bytes(new_header+tail)
        start,shift=rewrite_meta_and_copy(src,dst,[(winroot,PureWindowsPath('E:/Restored'))],'win32')
        first,after=dst.read_bytes().split(b'\n',1)
        assert json.loads(first)['payload']['cwd']==r'E:\Restored\空目录'
        assert start==len(new_header) and start+shift==len(first)+1 and after==tail
        # Regression: WAL database closed without a WAL/SHM (original report),
        # plus a live database with committed rows held in the WAL.
        wal=b/'wal.sqlite'; conn=sqlite3.connect(wal)
        assert conn.execute('pragma journal_mode=wal').fetchone()[0]=='wal'
        conn.execute('create table sample(x integer)'); conn.execute('insert into sample values (7)'); conn.commit()
        snap1=b/'snap1.sqlite'; backup(wal,snap1)
        with sqlite3.connect(snap1) as cc:
            assert cc.execute('select x from sample').fetchone()==(7,)
            assert cc.execute('pragma journal_mode').fetchone()[0]=='delete'
        assert conn.execute('pragma wal_checkpoint(TRUNCATE)').fetchone()[0]==0
        conn.close()
        # SQLite builds may preserve an empty WAL; remove only synthetic sidecars.
        wp=Path(str(wal)+'-wal')
        if wp.exists():
            assert wp.stat().st_size==0
            wp.unlink()
        Path(str(wal)+'-shm').unlink(missing_ok=True)
        assert not wp.exists()
        assert wal.read_bytes()[18:20]==b'\x02\x02'
        src_bytes=wal.read_bytes(); snap2=b/'snap2.sqlite'; backup(wal,snap2)
        assert wal.read_bytes()==src_bytes and not Path(str(wal)+'-shm').exists()
        with sqlite3.connect(snap2) as cc:
            assert cc.execute('select x from sample').fetchone()==(7,)
            assert cc.execute('pragma journal_mode').fetchone()[0]=='delete'
        print('WAL / CLOSED WAL REGRESSION PASSED')
        # Schema compatibility: a newer target's nullable/defaulted fields
        # and migration bookkeeping must be retained, not overwritten.
        other=b/'different'; create_db(other)
        with sqlite3.connect(other/STATE) as c:
            c.execute('ALTER TABLE projects ADD COLUMN extra TEXT')
            c.execute("ALTER TABLE threads ADD COLUMN new_default TEXT NOT NULL DEFAULT 'target-default'")
            c.execute('CREATE TABLE _sqlx_migrations(version INTEGER PRIMARY KEY,checksum BLOB)')
            c.execute('INSERT INTO _sqlx_migrations VALUES(700,?)',(b'dummy-checksum',))
        od=b/'different-dest'
        run(other,'import',pkg,'--destination',od,'--no-prompt','--dry-run','--yes')
        assert not od.exists()
        run(other,'import',pkg,'--destination',od,'--no-prompt','--yes','--strict-schema',ok=False)
        assert not od.exists()
        run(other,'import',pkg,'--destination',od,'--no-prompt','--yes')
        with sqlite3.connect(other/STATE) as c:
            assert c.execute('SELECT new_default FROM threads').fetchone()==('target-default',)
            assert c.execute('SELECT version,checksum FROM _sqlx_migrations').fetchone()==(700,b'dummy-checksum')
            assert c.execute('SELECT extra FROM projects').fetchone()==(None,)
        # Older target without an optional table: preflight passes, but
        # formal import requires an explicit separate acknowledgement.
        older=b/'older'; create_db(older)
        with sqlite3.connect(older/STATE) as c: c.execute('DROP TABLE thread_read_receipts')
        old_dest=b/'older-dest'
        original=(older/STATE).read_bytes()
        run(older,'import',pkg,'--destination',old_dest,'--no-prompt','--dry-run','--yes')
        run(older,'import',pkg,'--destination',old_dest,'--no-prompt','--yes',ok=False)
        assert not old_dest.exists() and original==(older/STATE).read_bytes()
        run(older,'import',pkg,'--destination',old_dest,'--no-prompt','--yes','--allow-optional-loss')
        with sqlite3.connect(older/STATE) as c:
            assert c.execute("SELECT COUNT(*) FROM threads").fetchone()==(1,)
            assert c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='thread_read_receipts'").fetchone()==(0,)
        with sqlite3.connect(older/HISTORY) as c:
            assert c.execute('SELECT count(*) FROM thread_items').fetchone()==(1,)
        # A target schema that lacks a core field/has a new mandatory field
        # must fail without altering existing databases or writing files.
        bad=b/'bad'; create_db(bad)
        with sqlite3.connect(bad/STATE) as c:
            c.execute('ALTER TABLE projects ADD COLUMN mandatory TEXT NOT NULL')
        bad_dest=b/'bad-dest'; before=(bad/STATE).read_bytes()
        run(bad,'import',pkg,'--destination',bad_dest,'--no-prompt','--yes',ok=False)
        assert not bad_dest.exists() and (bad/STATE).read_bytes()==before
        bad2=b/'bad2'; create_db(bad2)
        with sqlite3.connect(bad2/STATE) as c: c.execute('ALTER TABLE threads DROP COLUMN project_id')
        run(bad2,'import',pkg,'--destination',b/'bad2-dest','--no-prompt','--yes',ok=False)
        assert not (b/'bad2-dest').exists()
        reports=list(b.glob('GPT-数据库兼容性报告-*.json'))
        assert reports and all('databases' in json.loads(x.read_text(encoding='utf-8')) for x in reports)
        print('SCHEMA COMPATIBILITY, REQUIRED FIELDS, OPTIONAL LOSS AND STRICT MODE PASSED')
        backup_dir=next((win/'migration-backups').glob('*/restore-log.json')).parent
        run(win,'rollback','--backup',backup_dir,'--yes')
        with sqlite3.connect(win/STATE) as c:
            assert c.execute('select count(*) from projects').fetchone()[0]==1
            assert c.execute('select id from threads').fetchone()[0]=='existing-thread'
        assert (dest/'原项目'/'测试.txt').exists()
        assert not Path(rollout).exists()
        assert list((win/'migration-backups').glob('rollback-*/current/state_5.sqlite'))
        print('ALL SYNTHETIC TESTS PASSED')
if __name__=='__main__': main()
