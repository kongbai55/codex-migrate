#!/usr/bin/env python3
"""Synthetic regression for image paths, preserved text and log offsets."""
import json,tempfile
from pathlib import Path,PureWindowsPath
from path_repair import PathTranslator,rewrite_log

def main():
    m={'source_platform':'darwin','source_codex_home':'/Users/Source/.codex'}
    tr=PathTranslator(m,[('/Users/Source/project',PureWindowsPath('D:/Projects/demo'))],PureWindowsPath('C:/Users/Target/.codex'),'win32')
    image={'type':'imageGeneration','savedPath':'/Users/Source/.codex/generated_images/thread/image.png',
           'inputImages':[{'path':'/Users/Source/project/input.png','sha256':'example'}],
           'revisedPrompt':'Do not rewrite /Users/Source/project/input.png in this prompt'}
    tr.item(image)
    assert image['savedPath']==r'C:\Users\Target\.codex\generated_images\thread\image.png'
    assert image['inputImages'][0]['path']==r'D:\Projects\demo\input.png'
    assert image['revisedPrompt'].endswith('/Users/Source/project/input.png in this prompt')
    cmd={'type':'commandExecution','cwd':'/Users/Source/project','command':'cat /Users/Source/project/input.png','aggregatedOutput':'/Users/Source/project/input.png','commandActions':[{'path':'..'}]}
    tr.item(cmd)
    assert cmd['cwd']==r'D:\Projects\demo'
    assert cmd['command']=='cat /Users/Source/project/input.png'
    assert cmd['aggregatedOutput']=='/Users/Source/project/input.png'
    assert cmd['commandActions']==[{'path':'..'}]
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp); src=root/'source.jsonl';dest=root/'dest.jsonl'
        a=(json.dumps({'type':'session_meta','payload':{'cwd':'/Users/Source/project'}})+'\n').encode()
        b=(json.dumps({'type':'event_msg','payload':{'type':'item_completed','item':{'type':'imageGeneration','savedPath':'/Users/Source/.codex/generated_images/thread/image.png','inputImages':[{'path':'/Users/Source/project/input.png'}]}}})+'\n').encode()
        c=b'{"type":"response_item","payload":{"text":"/Users/Source/project/input.png"}}\n'
        src.write_bytes(a+b+c)
        offsets,n=rewrite_log(src,dest,tr)
        lines=dest.read_bytes().splitlines(keepends=True)
        assert n==2 and lines[-1]==c
        assert offsets[len(a)]==len(lines[0])
        assert offsets[len(a+b)]==len(lines[0])+len(lines[1])
        assert offsets[len(a+b+c)]==dest.stat().st_size
        assert PureWindowsPath(json.loads(lines[1])['payload']['item']['savedPath']).is_absolute()
        ext=tr.translate('/Users/Source/other/private.txt','historical.policy')
        assert ext.startswith(r'C:\Users\Target\.codex\migration-history-references')
        assert tr.translate(ext,'historical.policy')==ext
    print('WINDOWS STRUCTURED PATHS, UNCHANGED CHAT/COMMAND TEXT, LOG OFFSETS, EXTERNAL REFERENCES PASSED')

if __name__=='__main__':main()
