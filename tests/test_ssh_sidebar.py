"""Exercise the SSH side-by-side copy, transfer and precise desktop undo."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import uuid

import gpt_migrate as gm
from ssh_desktop import ASSIGNMENTS, LEGACY, MEMBERSHIP, PROJECTLESS, PROJECTS, RECORD_FORMAT
from ssh_receipt import read_metadata
import ssh_server_prepare as server
from ssh_app_server import VerificationError
from test_ssh import log


def uid():
    return str(uuid.uuid4())


def run(home, *arguments, ok=True, expected_plan=None):
    args = gm.parser().parse_args(['--codex-home', str(home), *map(str, arguments)])
    args.gui_result = {}
    args.gui_expected_plan = expected_plan
    stream = StringIO()
    with redirect_stdout(stream), redirect_stderr(stream):
        status = gm.execute(args)
    assert (status == 0) == ok, stream.getvalue()
    assert 'private fixture message' not in stream.getvalue()
    return args.gui_result, stream.getvalue()


class FakeServer:
    def __init__(self, home, root, project, source, *, wrong_history=False, ambiguous=False):
        self.home = home
        self.root = root
        self.project = project
        self.source = source
        self.process = SimpleNamespace(pid=999999)
        self.forks = 0
        self.enters = 0
        self.wrong_history = wrong_history
        self.ambiguous = ambiguous

    def __call__(self, *_):
        return self

    def __enter__(self):
        self.enters += 1
        return self

    def __exit__(self, *_):
        pass

    def register(self, tid):
        log(self.home, self.root, tid)
        path, = (self.home / 'sessions').rglob('*' + tid + '.jsonl')
        with sqlite3.connect(self.home / gm.STATE) as conn:
            conn.execute('INSERT INTO threads VALUES (?,?,?,?,0)', (tid, str(self.root), str(path), self.project))
        return self.thread(tid)

    def thread(self, tid):
        with sqlite3.connect(self.home / gm.STATE) as conn:
            id_, cwd, path, project, archived = conn.execute('SELECT * FROM threads WHERE id=?', (tid,)).fetchone()
        return {'id': id_, 'cwd': cwd, 'path': path, 'projectId': project, 'ephemeral': False,
                'forkedFromId': self.source if tid != self.source else None}

    def request(self, method, params):
        if method == 'project/read':
            assert params['projectId'] == self.project
            return {'project': {'id': self.project, 'roots': [{'path': str(self.root)}]}}
        if method == 'thread/list':
            assert params['projectId'] == self.project and params['useStateDbOnly']
            with sqlite3.connect(self.home / gm.STATE) as conn:
                result = [self.thread(row[0]) for row in conn.execute('SELECT id FROM threads')]
            return {'data': result, 'nextCursor': None}
        if method == 'thread/read':
            assert params['includeTurns'] is False
            return {'thread': self.thread(params['threadId'])}
        if method == 'thread/turns/list':
            assert params['sortDirection'] == 'asc' and params['itemsView'] == 'full'
            tid = params['threadId']
            kind = 'agentMessage' if params.get('cursor') else 'userMessage'
            plain = 'private fixture message' if not self.wrong_history or tid == self.source else 'mismatch'
            item = {'type': kind, 'text': plain, 'content': [{'type': 'text', 'text': plain}]}
            return {'data': [{'id': kind, 'status': 'completed', 'items': [item]}],
                    'nextCursor': None if params.get('cursor') else 'next'}
        if method == 'thread/fork':
            assert params == {'threadId': self.source, 'cwd': str(self.root),
                              'excludeTurns': True, 'deferGoalContinuation': True}
            self.forks += 1
            fork = self.register(uid())
            if self.ambiguous:
                raise VerificationError('synthetic transport failure')
            return {'thread': fork}
        raise AssertionError(method)


def desktop(home, source, project, host, remote_path):
    fixture_id = uid()
    local_project = uid()
    data = {
        PROJECTS: [{'id': project, 'hostId': host, 'remotePath': remote_path, 'label': '示例项目'}],
        ASSIGNMENTS: {source: {'projectKind': 'local', 'projectId': local_project},
                      fixture_id: {'projectKind': 'remote', 'projectId': project}},
        MEMBERSHIP: {source: 'local', fixture_id: host},
        PROJECTLESS: [],
        LEGACY: {'local:' + str(home): {local_project: uid()}},
        'unrelated': {'keep': True},
    }
    with sqlite3.connect(home / gm.GLOBAL) as connection:
        connection.execute('CREATE TABLE settings(scope TEXT, key TEXT, value TEXT, PRIMARY KEY(scope,key))')
        connection.executemany('INSERT INTO settings VALUES (?,?,?)',
                               [('global', key, json.dumps(value)) for key, value in data.items()])
    return fixture_id


def all_settings(home):
    with sqlite3.connect(home / gm.GLOBAL) as connection:
        return {key: json.loads(value) for key, value in connection.execute('SELECT key,value FROM settings')}


def setting(home, key, value):
    with sqlite3.connect(home / gm.GLOBAL) as connection:
        connection.execute("UPDATE settings SET value=? WHERE scope='global' AND key=?", (json.dumps(value), key))


def main():
    if not sys.platform.startswith('linux'):
        return
    with TemporaryDirectory(prefix='gpt-ssh-sidebar-fixture-') as temporary:
        base = Path(temporary)
        linux, local, root = (base / name for name in ('linux', 'desktop', '项目'))
        for directory in (linux, local, root):
            directory.mkdir()
        with sqlite3.connect(linux / gm.STATE) as connection:
            connection.execute('CREATE TABLE threads(id TEXT PRIMARY KEY,cwd TEXT,rollout_path TEXT,project_id TEXT,archived INTEGER)')
        source = uid()
        project = uid()
        host = 'remote-ssh-discovered:test'
        fake = FakeServer(linux, root, project, source)
        original = Path(fake.register(source)['path']).read_bytes()
        receipt_path = base / 'copy.json'
        prep = ('ssh-server-prepare', '--directory', root, '--thread', source,
                '--host-id', host, '--receipt', receipt_path)
        with patch.object(server, 'target_context', return_value={'codex': 'fake-codex'}), \
             patch.object(server, 'check_processes'), patch.object(server, 'AppServer', fake):
            plan, _ = run(linux, *prep, '--dry-run')
            assert not receipt_path.exists() and not fake.enters
            result, _ = run(linux, *prep, '--yes', expected_plan=plan['repair_plan'])
            receipt = result['ssh_receipt']
            assert fake.forks == 1 and fake.enters == 2
            assert receipt['source_thread_id'] == source != receipt['target_thread_id']
            assert receipt['visible_messages'] == 2
            assert Path(fake.thread(source)['path']).read_bytes() == original
            assert not receipt_path.with_name('copy.json.pending').exists()
            run(linux, *prep, '--yes')
            assert fake.forks == 1
            transfer_path = base / 'transfer.json'
            run(linux, *prep, '--receipt', transfer_path, '--mode', 'transfer', '--yes')
            assert fake.forks == 1 and read_metadata(transfer_path)['target_thread_id'] == source
            fake.wrong_history = True
            retry_path = base / 'retry.json'
            run(linux, *prep, '--receipt', retry_path, '--yes', ok=False)
            pending = read_metadata(base / 'retry.json.pending')
            assert fake.forks == 2 and pending['target'] != source and not retry_path.exists()
            fake.wrong_history = False
            run(linux, *prep, '--receipt', retry_path, '--yes')
            assert fake.forks == 2 and read_metadata(retry_path)['target_thread_id'] == pending['target']
            fake.ambiguous = True
            uncertain = base / 'uncertain.json'
            run(linux, *prep, '--receipt', uncertain, '--yes', ok=False)
            run(linux, *prep, '--receipt', uncertain, '--yes', ok=False)
            assert fake.forks == 3 and not uncertain.exists()

        desktop_project = uid()
        fixture = desktop(local, source, desktop_project, host, str(root))
        initial = all_settings(local)
        legacy_peer = 'legacy-desktop-project'
        peer = {'id': legacy_peer, 'hostId': host, 'remotePath': str(root / 'peer'),
                'label': 'private fixture peer label'}
        malformed, unsupported, orphan = 'private malformed key', uid(), uid()
        extra = 'private fixture assignment detail'
        desired = initial[ASSIGNMENTS][fixture]
        setting(local, PROJECTS, [*initial[PROJECTS], peer])
        setting(local, ASSIGNMENTS, {**initial[ASSIGNMENTS], malformed: desired,
                                     unsupported: {**desired, 'extra': extra}})
        setting(local, MEMBERSHIP, {**initial[MEMBERSHIP], malformed: host, unsupported: host, orphan: host})
        assign = ('ssh-desktop-associate', '--receipt', receipt_path)
        target = receipt['target_thread_id']
        with patch.object(gm, 'local_process_check'):
            listed, report = run(local, *gm.ssh_sidebar_menu('25'))
            observed = all_settings(local)
            assert listed['ssh_desktop_projects'] == observed[PROJECTS]
            assert f'{host}  {root}  {desktop_project}' in report
            assert f'{host}  {root / "peer"}  {legacy_peer}' in report
            assert '本项目 1 · 同主机其他项目 0' in report
            assert '本项目 0 · 同主机其他项目 1' in report
            assert ('已忽略 3（会话 UUID 格式异常 1、仅主机记录 1、归属格式不支持 1）' in report)
            assert not any(value in report for value in (source, target, fixture, malformed, unsupported,
                                                         orphan, extra, peer['label']))
            with sqlite3.connect(local / gm.GLOBAL) as connection:
                connection.execute('DELETE FROM settings WHERE key=?', (MEMBERSHIP,))
            listing_only, report = run(local, 'ssh-desktop-projects')
            assert listing_only == listed and '归属样本' not in report
            with sqlite3.connect(local / gm.GLOBAL) as connection:
                connection.execute('INSERT INTO settings VALUES (?,?,?)',
                                   ('global', MEMBERSHIP, json.dumps(observed[MEMBERSHIP])))
            assert all_settings(local) == observed
            run(local, *assign, '--dry-run')
            setting(local, ASSIGNMENTS, {**observed[ASSIGNMENTS], fixture: {**desired, 'projectId': legacy_peer}})
            original_settings = all_settings(local)
            plan, _ = run(local, *assign, '--dry-run')
            assert all_settings(local) == original_settings
            setting(local, PROJECTLESS, [target])
            run(local, *assign, '--yes', expected_plan=plan['repair_plan'], ok=False)
            setting(local, PROJECTLESS, [])
            result, _ = run(local, *assign, '--yes', expected_plan=plan['repair_plan'])
            assert all_settings(local)[ASSIGNMENTS][target]['projectId'] == desktop_project != project
            assert all_settings(local)[ASSIGNMENTS][source] == original_settings[ASSIGNMENTS][source]
            assert all_settings(local)[MEMBERSHIP][source] == 'local'
            assert 'ssh_desktop_record' not in run(local, *assign, '--yes')[0]
            record = result['ssh_desktop_record']
            assert read_metadata(Path(record))['format'] == RECORD_FORMAT
            with sqlite3.connect(local / gm.GLOBAL) as connection:
                connection.execute('UPDATE settings SET value=? WHERE key=?', ('{"changed":true}', 'unrelated'))
            run(local, 'ssh-desktop-undo', '--record', record, '--yes')
            run(local, 'ssh-desktop-undo', '--record', record, '--yes')
            assert all_settings(local)[MEMBERSHIP] == original_settings[MEMBERSHIP]
            assert all_settings(local)[ASSIGNMENTS] == original_settings[ASSIGNMENTS]
            assert all_settings(local)['unrelated'] == {'changed': True}
            changed, _ = run(local, 'ssh-desktop-associate', '--receipt', transfer_path, '--yes')
            assert all_settings(local)[MEMBERSHIP][source] == host
            run(local, 'ssh-desktop-undo', '--record', changed['ssh_desktop_record'], '--yes')
            assert all_settings(local)[MEMBERSHIP][source] == 'local'
            setting(local, MEMBERSHIP, {**original_settings[MEMBERSHIP], fixture: 'wrong-host'})
            no_remote_evidence = all_settings(local)
            _, report = run(local, *assign, '--yes', ok=False)
            assert '缺少该 SSH 主机上一致的远程会话归属样本' in report
            assert all_settings(local) == no_remote_evidence
            setting(local, ASSIGNMENTS, {**no_remote_evidence[ASSIGNMENTS], source: desired, target: desired})
            setting(local, MEMBERSHIP, {**no_remote_evidence[MEMBERSHIP], source: host, target: host})
            _, report = run(local, *assign, '--dry-run', ok=False)
            assert '缺少该 SSH 主机上一致的远程会话归属样本' in report
    print('SSH COPY, TRANSFER, PERSISTENCE, RETRY, SIDEBAR CONFLICT, AND EXACT UNDO PASSED')


if __name__ == '__main__':
    main()
