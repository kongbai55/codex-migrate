#!/usr/bin/env python3
"""SSH migration regressions on synthetic logs and a fake app-server process."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
from unittest.mock import patch
import uuid

import gpt_migrate as gm
from gpt_migrate_gui import engine_worker


APP_SERVER = """
import json
import os
from pathlib import Path
import sys

home = Path(os.environ['CODEX_HOME'])
assert sys.argv[1:] == ['app-server', '--listen', 'stdio://']
assert not any(Path.cwd() == x for x in (home, home.parent / 'project'))
(home / 'started').touch()
catalog = home / 'fake-catalog.json'
state = json.loads(catalog.read_text()) if catalog.exists() else {'threads': {}, 'projects': []}
mode = os.environ.get('FAKE_CODEX_MODE')
for line in sys.stdin:
    request = json.loads(line)
    method = request['method']
    params = request['params']
    if method == 'initialized':
        continue
    if method == 'initialize':
        assert params['capabilities']['experimentalApi']
        result = {'codexHome': str(home.parent if mode == 'wrong-home' else home)}
    elif method == 'thread/list':
        assert params['currentAccountOnly'] and params['modelProviders'] == []
        assert params['sourceKinds'] == ['cli', 'vscode', 'appServer', 'exec']
        if not params['useStateDbOnly']:
            for log in (home / 'sessions').rglob('*.jsonl'):
                with log.open() as f:
                    meta = json.loads(f.readline())['payload']
                state['threads'].setdefault(meta['id'], {
                    'id': meta['id'], 'cwd': meta['cwd'], 'path': str(log), 'projectId': None,
                })
        data = [row for row in state['threads'].values() if row['cwd'] == params['cwd']
                and ('projectId' not in params or params['projectId'] == row['projectId'])]
        if mode == 'wrong-cwd':
            data = [dict(row, cwd='/wrong') for row in data]
        result = {'data': data, 'nextCursor': 'same' if mode == 'loop' else None}
    elif method == 'thread/read':
        assert params['includeTurns'] is False
        result = {'thread': state['threads'][params['threadId']]}
    elif method == 'project/list':
        if mode == 'old':
            print(json.dumps({'id': request['id'], 'error': {'code': -32601}}), flush=True)
            continue
        result = {'data': state['projects'], 'nextCursor': None}
    elif method == 'project/import':
        assert params['idempotencyKey'].startswith('gpt-migration-ssh-v1:')
        project = {'id': 'test-' + str(len(state['projects'])), 'roots': params['roots']}
        state['projects'].append(project)
        for tid in params['threads']:
            state['threads'][tid]['projectId'] = project['id']
        result = {'project': project}
    elif method == 'thread/metadata/update':
        state['threads'][params['threadId']]['projectId'] = params['projectId']
        result = {'thread': state['threads'][params['threadId']]}
    elif method == 'project/read':
        result = {'project': next(p for p in state['projects'] if p['id'] == params['projectId'])}
    else:
        raise AssertionError(method)
    catalog.write_text(json.dumps(state))
    print(json.dumps({'method': 'test/notification', 'params': {}}), flush=True)
    print(json.dumps({'id': request['id'], 'result': result}), flush=True)
"""


def log(home, cwd, tid=None, *, archived=False):
    tid = tid or str(uuid.uuid4())
    directory = home / 'archived_sessions' if archived else home / 'sessions' / '2026' / '12' / '18'
    directory.mkdir(parents=True, exist_ok=True)
    filename = directory / ('rollout-2026-12-18T12-00-00-' + tid + '.jsonl')
    meta = {'type': 'session_meta', 'payload': {'id': tid, 'cwd': str(cwd), 'source': 'cli'}}
    filename.write_text(json.dumps(meta) + '\n' + '{"type":"secret fixture body"}\n')
    return tid


def run(home, *argv, ok=True, mode=''):
    args = gm.parser().parse_args(['--codex-home', str(home), *map(str, argv)])
    args.gui_result = {}
    output = io.StringIO()
    with redirect_stdout(output), redirect_stderr(output), patch.dict(os.environ, {'FAKE_CODEX_MODE': mode}):
        status = gm.execute(args)
    assert (status == 0) == ok, output.getvalue()
    assert 'secret fixture body' not in output.getvalue()
    return args.gui_result, output.getvalue()


def main():
    if os.name == 'nt':
        print('SSH migration tests require a Unix host.')
        return
    with tempfile.TemporaryDirectory(prefix='gpt-ssh-test-') as tmp:
        base = Path(tmp).resolve()
        home = base / 'codex_home'
        home.mkdir()
        binary = base / 'codex'
        binary.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' "$(dirname "$0")/fake_server.py" "$@"\n')
        binary.chmod(0o700)
        (base / 'fake_server.py').write_text(APP_SERVER)
        project = base / 'project'
        child = project / 'nested'
        child.mkdir(parents=True)
        other = base / 'project-extra'
        other.mkdir()
        first, second, excluded = log(home, project), log(home, child), log(home, other)
        flags = ('ssh-repair', '--directory', project, '--register-projects')
        environment = {'PATH': str(base) + os.pathsep + os.environ['PATH']}
        with patch.object(sys, 'platform', 'linux'), patch.object(gm, 'linux_app_processes', return_value=[]), patch.dict(os.environ, environment):
            preview, _ = run(home, *flags, '--dry-run')
            assert set(row['id'] for row in preview['repair_plan']['sessions']) == {first, second}
            run(home, 'ssh-diagnose', '--directory', project)
            assert not (home / 'started').exists() and not (home / '.gpt-migration-ssh.lock').exists()
            for mode in ('wrong-home', 'loop', 'wrong-cwd', 'old'):
                bad, _ = run(home, *flags, '--yes', ok=False, mode=mode)
                assert not bad['ssh_report']['folders'][0]['registered']
            report, _ = run(home, *flags, '--yes')
            assert report['ssh_report']['folders'][0]['registered']
            assert not report['ssh_report']['desktop_verified']
            assert all(row['listed'] and row['readable'] for row in report['ssh_report']['sessions'])
            new = log(home, child)
            run(home, *flags, '--thread', new, '--yes')
            catalog = json.loads((home / 'fake-catalog.json').read_text())
            assert len(catalog['projects']) == 1
            assert catalog['threads'][first]['projectId'] == catalog['threads'][new]['projectId']
            assert catalog['threads'][excluded]['projectId'] is None
            catalog['threads'][second]['projectId'] = 'another-project'
            (home / 'fake-catalog.json').write_text(json.dumps(catalog))
            run(home, *flags, '--yes', ok=False)
            catalog = json.loads((home / 'fake-catalog.json').read_text())
            assert catalog['threads'][second]['projectId'] == 'another-project'
            run(home, *flags, '--thread', excluded, '--dry-run', ok=False)
            alias = project / 'escape'
            alias.symlink_to(other, target_is_directory=True)
            escaped = log(home, alias)
            run(home, *flags, '--thread', escaped, '--dry-run', ok=False)
            log(home, project, first, archived=True)
            run(home, *flags, '--thread', first, '--dry-run', ok=False)
            request, result = base / 'request.json', base / 'worker-result.json'
            request.write_text(json.dumps({'home': str(home), 'arguments': [*map(str, flags), '--thread', new, '--yes']}))
            with redirect_stdout(io.StringIO()):
                assert engine_worker(request, result) == 1
            request.write_text(json.dumps({'home': str(home), 'arguments': [*map(str, flags), '--thread', new, '--dry-run']}))
            with redirect_stdout(io.StringIO()):
                assert engine_worker(request, result) == 0
            plan = json.loads(result.read_text())['repair_plan']
            request.write_text(json.dumps({'home': str(home), 'arguments': [*map(str, flags), '--thread', new, '--yes'],
                                           'expected_plan': plan}))
            with redirect_stdout(io.StringIO()):
                assert engine_worker(request, result) == 0
            assert json.loads(result.read_text())['ssh_report']['folders'][0]['registered']

        fake_proc = base / 'proc'
        fake_proc.mkdir()
        for pid, parent in ((91001, 1), (91002, 91001), (91003, 1)):
            directory = fake_proc / str(pid)
            directory.mkdir()
            (directory / 'comm').write_text('codex')
            (directory / 'cmdline').write_bytes(b'codex\0app-server\0')
            (directory / 'stat').write_text(f'{pid} (codex) S {parent} 0 0')
        assert gm.linux_app_processes(fake_proc, details=True, exclude=(91001,)) == [
            {'pid': 91003, 'ppid': 1, 'type': 'app-server'},
        ]
    print('SSH PREVIEW, SCOPE, APP SERVER, IDEMPOTENT REGISTRATION, CONFLICT, GUI WORKER, AND PROC PASSED')


if __name__ == '__main__':
    main()
