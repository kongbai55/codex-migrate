import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import uuid
import zipfile

import gpt_migrate as gm
import history53
import remote53
from ssh_app_server import AppServer
from ssh_receipt import receipt_payload


PROJECT = 'project-one'
SOURCE = r'C:\migration\测试项目'
WHEN = '2026-11-20T21:18:45.000Z'
BINARY = Path(os.environ.get('CODEX_TEST_BINARY', '/opt/codex/bin/codex'))
THREAD_IDS = [str(uuid.UUID(int=i)) for i in range(1, 5)]


def make_bundle(path, stamp=WHEN, source_ids=THREAD_IDS):
    root = {'key': 'root-001', 'project_id': PROJECT, 'source': SOURCE, 'name': '测试项目'}
    projects = [{'id': PROJECT, 'name': '测试项目'}]
    turns, items, threads = [], [], []
    for index, tid in enumerate(source_ids):
        data = {'id': tid, 'project_id': PROJECT, 'title': f'测试会话 {index + 1}',
                'cwd': SOURCE if index != 1 else SOURCE + r'\notes',
                'source': 'cli', 'created_at': 1795209525}
        if index == 3:
            data['thread_source'] = 'subagent'
        threads.append(data)
        if index in (2, 3):
            continue
        # Forces thread/turns/list to paginate on the real server.
        for turn_index in range(35 if index == 0 else 1):
            turn_id = str(uuid.uuid5(uuid.UUID(tid), str(turn_index)))
            turns.append({'thread_id': tid, 'turn_id': turn_id, 'rollout_ordinal': 8 * turn_index,
                          'status': 'completed'})
            for ordinal, item in enumerate((
                {'type': 'userMessage', 'content': [{'type': 'text', 'text': f'用户 {turn_index}'}]},
                {'type': 'agentMessage', 'text': f'回复 {turn_index}'},
            )):
                item_id = str(uuid.uuid4())
                items.append({'thread_id': tid, 'turn_id': turn_id, 'item_id': item_id,
                              'rollout_ordinal': 8 * turn_index + ordinal + 1,
                              'item_json': json.dumps(dict(item, id=item_id))})
    manifest = {'format': 1, 'mode': 'desktop', 'source_platform': 'win32', 'created_at': stamp,
                'roots': [root], 'assignment': {tid: PROJECT for tid in source_ids}, 'rollouts': {}}
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('manifest.json', json.dumps(manifest))
        z.writestr('migration/state.json', json.dumps({'projects': projects, 'threads': threads}))
        z.writestr('migration/history.json', json.dumps({'thread_turns': turns, 'thread_items': items}))
        z.writestr('projects/root-001/edited.txt', 'source version')
        z.writestr('projects/root-001/notes/new.txt', 'missing in old import')
        z.writestr('projects/root-001/blocked/outside.txt', 'must not follow')


def source_probe(package):
    with zipfile.ZipFile(package) as z:
        project = history53.load_bundle(z, PROJECT)
        return remote53.source_metadata(project, gm.file_digest(package), remote53.package_digest(z))


class FileAndPlanTests(unittest.TestCase):
    def test_project_merge_preserves_existing_and_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp)
            project = stage / 'project'
            outside = stage / 'outside'
            project.mkdir()
            outside.mkdir()
            (project / 'edited.txt').write_text('target edit')
            (project / 'blocked').symlink_to(outside, target_is_directory=True)
            package = stage / 'input.zip'
            make_bundle(package)
            with zipfile.ZipFile(package) as archive:
                result = remote53.merge_files(archive, project, 'root-001')
                again = remote53.merge_files(archive, project, 'root-001')
            self.assertEqual((result['added'], result['preserved'], result['failed']), (1, 1, 1))
            self.assertEqual((again['added'], again['unchanged']), (0, 1))
            self.assertEqual((project / 'edited.txt').read_text(), 'target edit')
            self.assertEqual(list(outside.iterdir()), [])

    def test_detects_old_journal_and_keeps_stable_copy_ids(self):
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp)
            home, old = stage / 'codex-home', stage / 'old-project'
            home.mkdir()
            old.mkdir()
            old_backup = home / 'migration-backups' / 'old'
            old_backup.mkdir(parents=True)
            tid = THREAD_IDS[0]
            (old_backup / 'restore-log.json').write_text(json.dumps({
                'installed_files': [str(home / 'sessions' / f'rollout-{tid}.jsonl')],
                'installed_roots': [str(old)],
            }))
            package = stage / 'input.zip'
            make_bundle(package)
            source = source_probe(package)
            request = {'host_id': 'ssh:example', 'dry_run': True}
            plan = remote53.build_plan(request, home, {}, source)
            self.assertEqual(plan['root'], str(old))
            self.assertEqual(len(plan['copies']), 2)
            copy = plan['copies'][tid]
            self.assertEqual(copy['cwd'], str(old))
            self.assertNotIn(copy['id'], THREAD_IDS)
            self.assertEqual(copy, remote53.build_plan(request, home, {}, source)['copies'][tid])
            different = remote53.build_plan(dict(request, directory=str(stage / 'other')), home, {}, source)
            self.assertNotEqual(copy['id'], different['copies'][tid]['id'])

    def test_refuses_different_package_before_creating_project(self):
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp)
            home = stage / 'codex-home'
            home.mkdir()
            project = stage / 'project'
            package = stage / 'input.zip'
            make_bundle(package)
            source = source_probe(package)
            request = {'host_id': 'ssh:example', 'dry_run': True, 'source': source,
                       'directory': str(project), 'codex_home': str(home)}
            with patch.object(remote53, 'checked_identity', return_value=(home, {})), \
                    patch.object(remote53, 'check_processes', return_value=[]):
                plan = remote53.run(request)['plan']
                make_bundle(package, stamp='2026-12-20T21:18:45.000Z')
                with self.assertRaisesRegex(gm.MigrationError, '不一致'):
                    remote53.run(dict(request, dry_run=False, approved_plan=plan), package)
            self.assertFalse(project.exists())
            self.assertFalse((home / remote53.INTENTS).exists())

    def test_source_cwd_missing_does_not_invalidate_other_sessions(self):
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp)
            package = stage / 'input.zip'
            make_bundle(package)
            source = source_probe(package)
            source['sessions'][0]['source_cwd'] = None
            self.assertIs(remote53.validate_source(source), source)

    def test_finds_unique_standalone_when_ssh_path_has_no_codex(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / '.codex'
            releases = home / 'packages/standalone/releases'
            binary = releases / '0.177.4-x86_64-unknown-linux-musl/bin/codex'
            binary.parent.mkdir(parents=True)
            binary.write_text('#!/bin/sh\n')
            binary.chmod(0o700)
            with patch.dict(os.environ, {'HOME': temp, 'PATH': '/nonexistent'}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(remote53.checked_identity({'codex_home': str(home)})[1]['codex'], str(binary))
                other = releases / '0.178.0-x86_64-unknown-linux-musl/bin/codex'
                other.parent.mkdir(parents=True)
                other.write_text('#!/bin/sh\n')
                other.chmod(0o700)
                with self.assertRaisesRegex(gm.MigrationError, '多个独立安装'):
                    remote53.checked_identity({'codex_home': str(home)})


@unittest.skipUnless(os.environ.get('GPT_TEST_REAL_CODEX53') == '1' and BINARY.is_file(),
                     'Enable GPT_TEST_REAL_CODEX53=1 to run the isolated real Codex test')
class RealCodexTests(unittest.TestCase):
    def test_paginated_history_copy_restart_receipt_and_retry(self):
        with tempfile.TemporaryDirectory(prefix='gpt-remote53-test-') as temp:
            stage = Path(temp).resolve()
            home, old = stage / 'home' / '.codex', stage / 'project'
            home.mkdir(parents=True)
            old.mkdir()
            (old / 'edited.txt').write_text('target edit')
            original_tid = THREAD_IDS[0]
            # Simulate the prior migration's same UUID with incomplete history.
            old_ts = datetime.datetime.fromisoformat(WHEN.replace('Z', '+00:00'))
            session = history53.SessionHistory(
                str(uuid.uuid4()), '', str(old), 'ready', (),
                (history53.Turn(str(uuid.uuid4()), (history53.Message('user', '旧版对话'),)),),
                old_ts.isoformat().replace('+00:00', 'Z'), 1, 0, 0, 0, True, 'rollout',
            )
            original_rel, original_bytes = history53.render_rollout(session, original_tid, str(old))
            original_path = home / original_rel
            original_path.parent.mkdir(parents=True)
            original_path.write_bytes(original_bytes)
            package = stage / 'input.zip'
            make_bundle(package)
            request = {'host_id': 'ssh:example', 'dry_run': True, 'source': source_probe(package),
                       'directory': str(old), 'codex_home': str(home)}
            # Ignore unrelated processes in this test runner. Both app-server
            # instances use only the synthetic HOME and CODEX_HOME.
            with patch.dict(os.environ, {'HOME': str(home.parent), 'CODEX_HOME': str(home),
                                         'PATH': str(BINARY.parent) + os.pathsep + os.environ['PATH']}), \
                    patch.object(remote53, 'check_processes', return_value=[]), \
                    contextlib.redirect_stdout(io.StringIO()):
                def execute():
                    plan = remote53.run(request)['plan']
                    return remote53.run(dict(request, dry_run=False, approved_plan=plan), package)

                self.assertFalse((home / gm.STATE).exists())
                first = execute()
                self.assertEqual([row['status'] for row in first['sessions']],
                                 ['verified', 'verified', 'missing', 'internal'], first)
                self.assertEqual([row.get('title_restored') for row in first['sessions'][:2]], [True, True])
                self.assertEqual(first['files']['added'], 2)
                self.assertEqual(first['files']['preserved'], 1)
                self.assertEqual([receipt_payload(x)['visible_messages'] for x in first['receipts']], [70, 2])
                targets = [row['target_thread_id'] for row in first['receipts']]
                self.assertNotIn(original_tid, targets)
                with AppServer(str(BINARY), home, str(stage)) as server:
                    server.request('thread/name/set', {'threadId': targets[1], 'name': '远端修改过的标题'})
                before = {path: path.stat().st_mtime_ns for path in home.rglob('*')
                          if path.name.startswith('rollout-') or path.parent.name == remote53.INTENTS}
                second = execute()
                after = {path: path.stat().st_mtime_ns for path in before}
                self.assertEqual(first['receipts'], second['receipts'])
                self.assertTrue(all(row.get('reused') for row in second['sessions'][:2]))
                self.assertTrue(all('title_restored' not in row for row in second['sessions'][:2]))
                self.assertEqual(before, after)
                with AppServer(str(BINARY), home, str(stage)) as server:
                    thread = server.request('thread/read', {'threadId': targets[1], 'includeTurns': False})['thread']
                    self.assertEqual(thread['name'], '远端修改过的标题')

                edited = next(path for path in before if targets[0] in path.name and path.suffix == '.jsonl')
                with edited.open('ab') as stream:
                    stream.write(b'\n')
                third = execute()
                self.assertEqual([entry['target_thread_id'] for entry in third['receipts']], targets[1:])
                self.assertEqual(third['sessions'][0]['status'], 'failed')
                self.assertTrue(edited.read_bytes().endswith(b'\n\n'))
            self.assertEqual(original_path.read_bytes(), original_bytes)
            self.assertEqual((old / 'edited.txt').read_text(), 'target edit')
            with contextlib.closing(sqlite3.connect(home / gm.STATE)) as connection:
                projects = connection.execute('SELECT count(*) FROM projects').fetchone()[0]
            self.assertEqual(projects, 1)


if __name__ == '__main__':
    unittest.main()
