#!/usr/bin/env python3
"""Test sidebar-only repair with synthetic records, never actual user data."""
import json, pathlib, sqlite3, tempfile
from test_migration import create_db,run
from gpt_migrate import GLOBAL,STATE
from pathlib import Path

def main():
    with tempfile.TemporaryDirectory(prefix='sidebar-fixture-') as tmp:
        base=Path(tmp).resolve(); home=base/'target'; create_db(home)
        root=base/'project'; root.mkdir()
        with sqlite3.connect(home/STATE) as c:
            c.execute("INSERT INTO projects VALUES('p1','Migrated','{}',0,1,1)")
            c.execute("INSERT INTO project_roots VALUES('p1',0,?)",(str(root),))
            c.execute("INSERT INTO threads VALUES('t-user','old',?,'user','p1',NULL,'acct','usr',NULL,1)",(str(root),))
            c.execute("INSERT INTO threads VALUES('t-internal','old',?,'guardian','p1',NULL,'acct','usr','t-user',1)",(str(root),))
        with sqlite3.connect(home/GLOBAL) as c:
            c.execute('CREATE TABLE settings(scope TEXT NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(scope,key)) WITHOUT ROWID')
            for k,v in {
                'local-projects':{'original':{'id':'original','name':'Existing','rootPaths':[str(base/'existing')]}},
                'project-order':['original'],'thread-project-assignments':{'prior':{'projectKind':'remote','projectId':'remote'}},
                'thread-project-membership-host-ids':{'prior':'remote'},'projectless-thread-ids':[],
                'app-server-project-id-by-legacy-project-id-by-host':{'local:'+str(home):{'original':'old-project'}},
                'unrelated':{'preserve':True},
            }.items(): c.execute('INSERT INTO settings VALUES(?,?,?)',('global',k,json.dumps(v)))
            c.execute('INSERT INTO settings VALUES(?,?,?)',('electron-owner-atoms:synthetic','settings-workspace-owner-v1',json.dumps({json.dumps(['acct','usr','local']):True})))
            c.execute('INSERT INTO settings VALUES(?,?,?)',('electron-owner-atoms:synthetic','unified-sidebar-project-order-v1',json.dumps(['codex:project:original'])))
        state=(home/STATE).read_bytes(); original=(home/GLOBAL).read_bytes()
        run(home,'repair-sidebar','--project','p1','--dry-run','--yes')
        assert original==(home/GLOBAL).read_bytes()
        run(home,'repair-sidebar','--project','p1','--yes')
        assert state==(home/STATE).read_bytes()
        with sqlite3.connect(home/GLOBAL) as c:
            def get(k):return json.loads(c.execute("select value from settings where scope='global' and key=?",(k,)).fetchone()[0])
            ids=get('app-server-project-id-by-legacy-project-id-by-host')['local:'+str(home)]
            lid=next(k for k,v in ids.items() if v=='p1')
            assert get('thread-project-assignments')['t-user']['projectId']==lid
            assert 't-internal' not in get('thread-project-assignments')
            assert get('unrelated')=={'preserve':True}
            assert get('local-projects')['original']['name']=='Existing'
            assert get('project-order').count(lid)==1
        # Rollback the sidebar-only backup; leave the project/state untouched.
        back=next((home/'migration-backups').glob('*/restore-log.json')).parent
        run(home,'rollback','--backup',back,'--yes')
        assert original==(home/GLOBAL).read_bytes() and state==(home/STATE).read_bytes()
        assert root.is_dir()
        print('SIDEBAR REPAIR AND SIDEBAR-ONLY ROLLBACK PASSED')

if __name__=='__main__': main()
