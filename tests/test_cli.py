#!/usr/bin/env python3
"""CLI migration regression: synthetic data only; no real app/account files."""
import json, os, sqlite3, subprocess, sys, tempfile, uuid, zipfile
from pathlib import Path,PureWindowsPath,PurePosixPath
from unittest.mock import patch
import gpt_migrate as gm
from path_repair import PathTranslator

from fixture_command import cli_command
HERE=Path(__file__).resolve().parents[1]
def run(home,*args,ok=True,linux=False):
    if linux and sys.platform!='linux':
        program="import gpt_migrate as g; g.sys.platform='linux'; g.linux_app_processes=lambda: []; raise SystemExit(g.main())"
        cmd=[sys.executable,'-B','-c',program]
    else:cmd=cli_command(home)
    p=subprocess.run(cmd+['--codex-home',str(home),*map(str,args)],cwd=HERE,capture_output=True,text=True)
    if (p.returncode==0)!=ok:
        print(p.stdout,p.stderr);raise AssertionError('unexpected exit')
    return p
def route_tests():
    systems={'darwin':(PurePosixPath('/Users/Source/project'),PurePosixPath('/Users/Target/project'),PurePosixPath('/Users/Source/.codex'),PurePosixPath('/Users/Target/.codex')),
             'win32':(PureWindowsPath('C:/Work/Source'),PureWindowsPath('D:/Work/Target'),PureWindowsPath('C:/Users/Source/.codex'),PureWindowsPath('C:/Users/Target/.codex')),
             'linux':(PurePosixPath('/home/source/project'),PurePosixPath('/home/target/project'),PurePosixPath('/home/source/.codex'),PurePosixPath('/home/target/.codex'))}
    for a,(root,_,home,__) in systems.items():
        for b,(_,target,__,targethome) in systems.items():
            m={'source_platform':a,'source_codex_home':str(home)}
            tr=PathTranslator(m,[(str(root),target)],targethome,b,quarantine_unmapped=True)
            item={'type':'imageGeneration','savedPath':str(home/'generated_images'/'test'/'img.png'),'inputImages':[{'path':str(root/'样例.png')}],'revisedPrompt':str(root)}
            tr.item(item)
            assert item['savedPath']==str(targethome/'generated_images'/'test'/'img.png')
            assert item['inputImages'][0]['path']==str(target/'样例.png')
            assert item['revisedPrompt']==str(root)
            old=json.dumps(item);tr.item(item);assert old==json.dumps(item)
            assert gm.rewrite_path(str(root/'nested'/'a'),[(str(root),target)],a)==str(target/'nested'/'a')
    for m in [ [('/a',PurePosixPath('/a/b'))], [('/a',PurePosixPath('/b')),('/b',PurePosixPath('/c'))] ]:
        try:gm.validate_root_mappings(m,'linux')
        except gm.MigrationError:pass
        else:raise AssertionError('overlapping mappings accepted')
    print('NINE PATH ROUTES AND AMBIGUOUS ROOT REJECTION PASSED')
def main():
    route_tests()
    with tempfile.TemporaryDirectory(prefix='gpt-cli-test-') as tmp:
        base=Path(tmp).resolve()
        source=base/'source-home';source.mkdir()
        target=base/'target-home';target.mkdir()
        project=base/'项目';project.mkdir()
        script=project/'run.sh';script.write_text('#!/bin/sh\necho test\n')
        if os.name!='nt':script.chmod(0o700)
        tid=str(uuid.uuid4());p=source/'sessions'/'2026'/'12'/'18'/('rollout-2026-12-18T12-00-00-'+tid+'.jsonl');p.parent.mkdir(parents=True)
        image=source/'generated_images'/tid/'test.png';image.parent.mkdir(parents=True);image.write_bytes(b'synthetic-image')
        meta={'type':'session_meta','payload':{'id':tid,'cwd':str(project),'source':'cli','history_base':None}}
        event={'type':'event_msg','payload':{'type':'item_completed','item':{'type':'imageGeneration','savedPath':str(image),'inputImages':[{'path':str(project/'run.sh')}],'revisedPrompt':str(project)}}}
        data='\n'.join(json.dumps(v,ensure_ascii=False) for v in (meta,event))+'\n'
        p.write_text(data,encoding='utf-8')
        source_before=p.read_bytes()
        (source/gm.INDEX).write_text(json.dumps({'id':tid,'thread_name':'合成测试','updated_at':'2026-12-18T12:00:00Z'})+'\n')
        with sqlite3.connect(target/'state_5.sqlite') as c:c.execute('CREATE TABLE threads(id TEXT PRIMARY KEY)')
        initial=(target/'state_5.sqlite').read_bytes()
        out=base/'cli.zip';dest=base/'restored'
        # Exercise the Linux-specific platform branch on a non-Linux host via
        # simulation. The separate fake /proc test exercises process parsing.
        run(source,'cli-export','--directory',project,'--output',out,'--yes',linux=True)
        with zipfile.ZipFile(out) as z:assert json.loads(z.read('manifest.json'))['source_platform'].startswith('linux');assert z.testzip() is None
        assert source_before==p.read_bytes()
        # Explicit files-only must not include conversations or images even when present.
        filespkg=base/'only-files.zip'
        run(source,'cli-export','--directory',project,'--output',filespkg,'--files-only','--yes',linux=True)
        with zipfile.ZipFile(filespkg) as z:
            assert not json.loads(z.read('manifest.json'))['rollouts']
            assert not any(x.startswith(('rollouts/','generated-assets/')) for x in z.namelist())
        ft=base/'files-target';ft.mkdir()
        run(ft,'cli-import',out,'--destination',base/'files-restored','--files-only','--no-prompt','--yes',linux=True)
        assert not (ft/'sessions').exists() and not (ft/gm.INDEX).exists()
        # Source desktop-format zip with Windows path syntax → Linux CLI.
        desktop=base/'desktop-format.zip'
        winroot=r'D:\Work\Demo';winhome=r'C:\Users\source\.codex'
        with zipfile.ZipFile(out) as a,zipfile.ZipFile(desktop,'w',zipfile.ZIP_DEFLATED) as b:
            man=json.loads(a.read('manifest.json'));man.pop('mode');man['source_platform']='win32';man['source_codex_home']=winhome
            man['roots'][0]['source']=winroot
            state=json.loads(a.read('migration/state.json'))
            state['threads'][0]['cwd']=winroot
            hist=json.loads(a.read('migration/history.json'))
            for row in hist['thread_items']:
                v=json.loads(row['item_json']);v['savedPath']=str(PureWindowsPath(winhome)/'generated_images'/tid/'test.png');v['inputImages'][0]['path']=str(PureWindowsPath(winroot)/'run.sh');row['item_json']=json.dumps(v)
            logname='rollouts/'+man['rollouts'][tid]
            newmeta=json.loads(json.dumps(meta));newmeta['payload']['cwd']=winroot
            newevent=json.loads(json.dumps(event));newevent['payload']['item']=json.loads(hist['thread_items'][0]['item_json'])
            patchfiles={'manifest.json':json.dumps(man),'migration/state.json':json.dumps(state),'migration/history.json':json.dumps(hist),logname:json.dumps(newmeta)+'\n'+json.dumps(newevent)+'\n'}
            for zi in a.infolist():b.writestr(zi,patchfiles.get(zi.filename,a.read(zi.filename)))
        dt=base/'desktop-target';dt.mkdir()
        result=run(dt,'cli-import',desktop,'--destination',base/'from-desktop','--no-prompt','--yes',linux=True)
        assert 'CODEX_HOME=' in result.stdout or '$env:CODEX_HOME=' in result.stdout
        ds=next((dt/'sessions').rglob('*.jsonl'))
        dsmeta=json.loads(ds.read_text().splitlines()[0]);assert dsmeta['payload']['cwd']==str(base/'from-desktop'/project.name)
        run(target,'cli-import',out,'--destination',dest,'--no-prompt','--dry-run','--yes',linux=True)
        assert not dest.exists() and not (target/gm.INDEX).exists() and initial==(target/'state_5.sqlite').read_bytes()
        run(target,'cli-import',out,'--destination',dest,'--no-prompt','--yes',linux=True)
        assert initial==(target/'state_5.sqlite').read_bytes()
        restored=next((target/'sessions').rglob('*.jsonl'));lines=[json.loads(l) for l in restored.read_text().splitlines()]
        root=dest/project.name
        assert lines[0]['payload']['cwd']==str(root) and lines[0]['payload']['id']==tid
        item=lines[1]['payload']['item'];assert item['savedPath']==str(target/'generated_images'/tid/'test.png')
        assert item['inputImages'][0]['path']==str(root/'run.sh') and item['revisedPrompt']==str(project)
        assert (target/'generated_images'/tid/'test.png').read_bytes()==b'synthetic-image'
        assert (root/'run.sh').read_bytes()==script.read_bytes()
        if os.name!='nt':assert (root/'run.sh').stat().st_mode&0o100
        # Migration must refuse duplicate UUID, even at a different dest.
        run(target,'cli-import',out,'--destination',base/'another','--no-prompt','--yes',ok=False,linux=True)
        assert not (base/'another').exists()
        backup=next((target/'migration-backups').glob('*/restore-log.json')).parent
        # Refuse rollback once imported log changes.
        original=restored.read_bytes();restored.write_bytes(original+b'{}\n')
        run(target,'rollback','--backup',backup,'--yes',linux=True,ok=False)
        restored.write_bytes(original)
        run(target,'rollback','--backup',backup,'--yes',linux=True)
        assert not restored.exists() and not (target/gm.INDEX).exists() and root.is_dir() and initial==(target/'state_5.sqlite').read_bytes()
        # Desktop mode must not ingest CLI-only pseudo metadata.
        run(target,'import',out,'--dry-run','--no-prompt','--destination',base/'refuse',ok=False)
        if os.name!='nt':
            fake=base/'proc';fake.mkdir()
            for n,comm,argv in [('10001','chatgpt',['/opt/chatgpt/chatgpt']),('10002','python3',['python3','gpt_migrate.py','codex']),('10003','node',['node','/usr/bin/codex.js'])]:
                folder=fake/n;folder.mkdir();(folder/'comm').write_text(comm);(folder/'cmdline').write_bytes(b'\0'.join(x.encode() for x in argv)+b'\0')
            assert len(gm.linux_app_processes(fake))==2
        with patch.dict(os.environ,{'CODEX_SQLITE_HOME':str(base/'other')},clear=False):
            try:gm.check_storage_layout(target)
            except gm.MigrationError:pass
            else:raise AssertionError('split sqlite home was accepted')
    print('CLI EXPORT / IMPORT / PREVIEW / DUPLICATE / IMAGE / EXECUTABLE / ROLLBACK / PROC / SPLIT SQLITE PASSED')
if __name__=='__main__':main()
