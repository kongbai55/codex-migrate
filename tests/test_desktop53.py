"""Exercise V5.3 desktop association only against synthetic SQLite state."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import desktop53 as d
import gpt_migrate as gm
from ssh_desktop import ASSIGNMENTS, LEGACY, MEMBERSHIP, PROJECTLESS, PROJECTS
from ssh_receipt import RECEIPT_FORMAT
from test_ssh_sidebar import all_settings, desktop, run, setting, uid


HOST = 'remote-ssh-discovered:gpu'
ROOT = '/home/demo/GPTProjects/示例项目'
OTHER_ROOT = '/home/demo/GPTProjects/临时项目'


class DesktopBatchTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='desktop53-fixture-')
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        process_check = patch.object(gm, 'local_process_check')
        process_check.start()
        self.addCleanup(process_check.stop)
        self.sources = [uid(), uid()]
        self.targets = [uid(), uid()]
        self.project = uid()
        self.linux_project = uid()
        self.example = desktop(self.home, self.sources[0], self.project, HOST, ROOT)
        self.receipts = [self.receipt(source, target) for source, target in zip(self.sources, self.targets)]

    def receipt(self, source, target, root=ROOT):
        return {'format': RECEIPT_FORMAT, 'mode': 'copy', 'host_id': HOST,
                'remote_path': root, 'cwd': root + '/docs', 'linux_project_id': self.linux_project,
                'source_thread_id': source, 'target_thread_id': target, 'visible_messages': 2}

    def preflight(self, **kwargs):
        return d.preflight(self.home, host_id=HOST, source_ids=self.sources,
                           remote_path=kwargs.pop('remote_path', ROOT), **kwargs)

    def test_existing_project_round_trip_without_remote_sample(self):
        before = all_settings(self.home)
        before[ASSIGNMENTS].pop(self.example)
        before[MEMBERSHIP].pop(self.example)
        for key in (ASSIGNMENTS, MEMBERSHIP):
            setting(self.home, key, before[key])
        plan = self.preflight()
        self.assertEqual(plan['assignment_evidence'], 'known-registered-schema')
        self.assertEqual(all_settings(self.home), before)
        self.assertFalse((self.home / d.BACKUPS).exists())
        preview = d.preview_bind(self.home, self.receipts[::-1], preflight_plan=plan,
                                 linux_project_id=self.linux_project)
        result = d.bind(self.home, self.receipts, preflight_plan=plan, binding_plan=preview,
                        linux_project_id=self.linux_project)
        self.assertEqual(result['bound_count'], 2)
        self.assertFalse(result['registered_project'])
        after = all_settings(self.home)
        desired = {'projectKind': 'remote', 'projectId': self.project}
        self.assertEqual(after[ASSIGNMENTS], {**before[ASSIGNMENTS], **dict.fromkeys(self.targets, desired)})
        self.assertEqual(after[MEMBERSHIP], {**before[MEMBERSHIP], **dict.fromkeys(self.targets, HOST)})
        for key in (PROJECTS, PROJECTLESS, LEGACY, 'unrelated'):
            self.assertEqual(after[key], before[key])
        retry = d.bind(self.home, self.receipts, preflight_plan=self.preflight())
        self.assertEqual(retry['bound_count'], 0)
        self.assertIsNone(retry['undo_record'])
        record = result['undo_record']
        undo = d.undo(self.home, record, dry_run=True)
        self.assertEqual(set(undo['removed_targets']), set(self.targets))
        self.assertEqual(all_settings(self.home), after)
        unrelated = {'later_change': True}
        setting(self.home, 'unrelated', unrelated)
        d.undo(self.home, record, expected_plan=undo)
        self.assertEqual(all_settings(self.home), {**before, 'unrelated': unrelated})
        self.assertTrue(d.undo(self.home, record)['already_undone'])

    def test_receipt_scope_partial_and_cas(self):
        before = all_settings(self.home)
        plan = self.preflight()
        first, second = self.receipts
        alterations = ({'host_id': HOST + '-other'}, {'remote_path': ROOT + '/docs'},
                       {'source_thread_id': uid()}, {'target_thread_id': self.sources[1]},
                       {'target_thread_id': second['target_thread_id']}, {'linux_project_id': uid()})
        for alteration in alterations:
            with self.subTest(alteration=alteration), self.assertRaises(gm.MigrationError):
                d.preview_bind(self.home, [{**first, **alteration}, second], preflight_plan=plan)
        with self.assertRaises(gm.MigrationError):
            d.preview_bind(self.home, [first], preflight_plan=plan)
        with self.assertRaises(gm.MigrationError):
            d.preview_bind(self.home, self.receipts, preflight_plan=plan, linux_project_id=uid())
        self.assertEqual(all_settings(self.home), before)
        options = {'preflight_plan': plan, 'verified_source_ids': [self.sources[0]],
                   'linux_project_id': self.linux_project}
        partial = d.preview_bind(self.home, [first], **options)
        setting(self.home, PROJECTLESS, [uid()])
        with self.assertRaises(gm.MigrationError):
            d.bind(self.home, [first], binding_plan=partial, **options)
        self.assertFalse((self.home / d.BACKUPS).exists())
        setting(self.home, PROJECTLESS, [])
        result = d.bind(self.home, [first], binding_plan=partial, **options)
        self.assertEqual(result['target_thread_ids'], [self.targets[0]])
        self.assertEqual(d.bind(self.home, self.receipts, preflight_plan=self.preflight())['bound_count'], 1)
        d.undo(self.home, result['undo_record'])
        self.assertIn(self.targets[1], all_settings(self.home)[ASSIGNMENTS])
        self.assertNotIn(self.targets[0], all_settings(self.home)[ASSIGNMENTS])

    def test_registration_requires_same_host_and_preserves_later_use(self):
        with self.assertRaises(gm.MigrationError):
            self.preflight(remote_path=OTHER_ROOT)
        plan = self.preflight(remote_path=OTHER_ROOT, allow_register=True)
        self.assertTrue(plan['register_project'])
        self.assertEqual(plan['assignment_evidence'], 'same-host-remote-thread')
        self.assertEqual(plan, self.preflight(remote_path=OTHER_ROOT, allow_register=True,
                                             new_id=plan['desktop_project_id']))
        with self.assertRaises(gm.MigrationError):
            d.preflight(self.home, host_id=HOST + '-unknown', remote_path=OTHER_ROOT,
                        source_ids=self.sources, allow_register=True)
        receipts = [self.receipt(source, target, OTHER_ROOT) for source, target in zip(self.sources, self.targets)]
        result = d.bind(self.home, receipts, preflight_plan=plan)
        self.assertTrue(result['registered_project'])
        self.assertEqual(all_settings(self.home)[PROJECTS][-1], plan['project'])
        setting(self.home, 'unrelated', {'selectedProject': result['desktop_project_id']})
        undo = d.undo(self.home, result['undo_record'])
        self.assertTrue(undo['retained_project'])
        self.assertEqual(set(undo['removed_targets']), set(self.targets))
        setting(self.home, 'unrelated', {'keep': True})
        undo = d.undo(self.home, result['undo_record'])
        self.assertTrue(undo['remove_project'])
        self.assertEqual([entry['id'] for entry in all_settings(self.home)[PROJECTS]], [self.project])
        self.assertTrue(d.undo(self.home, result['undo_record'])['already_undone'])

    def test_remote_sample_and_local_collision(self):
        before = all_settings(self.home)
        bad_membership = {**before[MEMBERSHIP], self.example: 'local'}
        setting(self.home, MEMBERSHIP, bad_membership)
        with self.assertRaises(gm.MigrationError):
            self.preflight()
        setting(self.home, MEMBERSHIP, before[MEMBERSHIP])
        (self.home / gm.INDEX).write_text('{"id":"' + self.targets[0].upper() + '"}\n', encoding='utf-8')
        with self.assertRaises(gm.MigrationError):
            d.preview_bind(self.home, self.receipts, preflight_plan=self.preflight())
        self.assertFalse((self.home / d.BACKUPS).exists())
        self.assertEqual(all_settings(self.home), before)

    def test_scoped_fallback_preserves_mixed_samples_and_rolls_back_partial_copy(self):
        before = all_settings(self.home)
        peer = uid()
        projectless, extra, missing, orphan, invalid = uid(), uid(), uid(), uid(), 'old-thread-key'
        before[PROJECTS].append({'id': peer, 'hostId': HOST, 'remotePath': '/home/demo', 'label': 'Home'})
        peer_pair = {'projectKind': 'remote', 'projectId': peer}
        before[ASSIGNMENTS].update({extra: {**peer_pair, 'privateField': 'fixture-private'},
                                    missing: peer_pair, invalid: peer_pair, projectless: peer_pair})
        before[MEMBERSHIP].update({self.example: 'local', projectless: HOST, extra: HOST,
                                   orphan: HOST, invalid: HOST})
        before[PROJECTLESS] = [projectless.upper()]
        for key in (PROJECTS, ASSIGNMENTS, MEMBERSHIP, PROJECTLESS):
            setting(self.home, key, before[key])

        plan = self.preflight(planned_target_ids=self.targets)
        counts = plan['assignment_diagnostics']
        self.assertEqual(counts['basis'], 'registration-and-local-sample')
        self.assertEqual(counts['ignored_samples'], 6)
        for key in ('projectless', 'unsupported_shape', 'missing_membership', 'orphan_membership',
                    'malformed_uuid', 'host_or_project_mismatch', 'local_samples'):
            self.assertEqual(counts[key], 1, key)
        self.assertIn('6 条', plan['assignment_warning'])
        diagnostics = json.dumps(counts) + plan['assignment_warning']
        for private in ('fixture-private', 'old-thread-key', HOST, self.example, peer, ROOT):
            self.assertNotIn(private, diagnostics)
        self.assertEqual(all_settings(self.home), before)

        first, second = self.receipts
        with self.assertRaisesRegex(gm.MigrationError, '未列入独立预检'):
            d.preview_bind(self.home, [first, {**second, 'target_thread_id': uid()}], preflight_plan=plan)
        options = {'preflight_plan': plan, 'verified_source_ids': [self.sources[0]]}
        preview = d.preview_bind(self.home, [first], **options)
        result = d.bind(self.home, [first], binding_plan=preview, **options)
        self.assertEqual(result['bound_count'], 1)
        record = Path(result['undo_record'])
        self.assertCountEqual(json.loads(record.read_text())['planned_target_ids'], self.targets)
        retry = d.bind(self.home, self.receipts, preflight_plan=self.preflight(planned_target_ids=self.targets))
        self.assertEqual(retry['bound_count'], 1)
        d.undo(self.home, retry['undo_record'])
        self.assertEqual(d.undo(self.home, record)['removed_targets'], self.targets[:1])
        self.assertEqual(all_settings(self.home), before)

    def test_scoped_targets_cannot_supply_evidence_for_new_pairs(self):
        desired = {'projectKind': 'remote', 'projectId': self.project}
        setting(self.home, ASSIGNMENTS, {self.targets[0]: desired,
                                        self.sources[0]: {'projectKind': 'local', 'projectId': self.project}})
        setting(self.home, MEMBERSHIP, {self.targets[0]: HOST, self.sources[0]: 'local'})
        with self.assertRaisesRegex(gm.MigrationError, '无法验证所选'):
            self.preflight(planned_target_ids=self.targets)
        before = all_settings(self.home)
        setting(self.home, ASSIGNMENTS, {**before[ASSIGNMENTS], self.targets[1]: desired})
        setting(self.home, MEMBERSHIP, {**before[MEMBERSHIP], self.targets[1]: HOST})
        plan = self.preflight(planned_target_ids=self.targets)
        self.assertEqual(plan['assignment_evidence'], 'existing-target-pairs')
        self.assertEqual(plan['assignment_diagnostics']['existing_targets'], 2)
        result = d.bind(self.home, self.receipts, preflight_plan=plan)
        self.assertEqual(result['bound_count'], 0)
        self.assertIsNone(result['undo_record'])

    def test_new_registration_uses_standard_peer_pair_and_skips_stale_samples(self):
        before = all_settings(self.home)
        stale_project, stale_thread = uid(), uid()
        before[PROJECTS].append({'id': stale_project, 'hostId': HOST, 'remotePath': '/home/demo',
                                 'label': 'Home', 'unrecognized': True})
        before[ASSIGNMENTS][stale_thread] = {'projectKind': 'old-remote', 'projectId': stale_project}
        before[MEMBERSHIP][stale_thread] = HOST
        for key in (PROJECTS, ASSIGNMENTS, MEMBERSHIP):
            setting(self.home, key, before[key])
        setting(self.home, MEMBERSHIP, {**before[MEMBERSHIP], self.example: 'local'})
        with self.assertRaisesRegex(gm.MigrationError, '新登记的标准远程会话'):
            self.preflight(planned_target_ids=self.targets, remote_path=OTHER_ROOT, allow_register=True)
        setting(self.home, MEMBERSHIP, before[MEMBERSHIP])
        plan = self.preflight(planned_target_ids=self.targets, remote_path=OTHER_ROOT, allow_register=True)
        self.assertEqual(plan['assignment_diagnostics']['basis'], 'same-host-peer')
        self.assertEqual(plan['assignment_diagnostics']['ignored_samples'], 1)
        receipts = [self.receipt(source, target, OTHER_ROOT) for source, target in zip(self.sources, self.targets)]
        result = d.bind(self.home, receipts, preflight_plan=plan)
        d.undo(self.home, result['undo_record'])
        self.assertEqual(all_settings(self.home), before)

    def test_legacy_undo_snapshot_can_use_exact_non_uuid_peer(self):
        before = all_settings(self.home)
        peer = 'legacy-peer'
        before[PROJECTS].append({'id': peer, 'hostId': HOST, 'remotePath': '/home/demo', 'label': 'Home'})
        before[ASSIGNMENTS][self.example]['projectId'] = peer
        before[ASSIGNMENTS].pop(self.sources[0])
        before[MEMBERSHIP].pop(self.sources[0])
        for key in (PROJECTS, ASSIGNMENTS, MEMBERSHIP):
            setting(self.home, key, before[key])
        with self.assertRaisesRegex(gm.MigrationError, '无法验证所选'):
            self.preflight(planned_target_ids=self.targets)

        association = d._association

        def legacy_association(*args, **kwargs):
            return association(*args, **{**kwargs, 'require_project_uuid': False})

        with patch.object(d, '_association', legacy_association):
            result = d.bind(self.home, self.receipts, preflight_plan=self.preflight())
        record = Path(result['undo_record'])
        self.assertNotIn('planned_target_ids', json.loads(record.read_text()))
        self.assertCountEqual(d.undo(self.home, record)['removed_targets'], self.targets)
        self.assertEqual(all_settings(self.home), before)

    def test_planned_targets_require_canonical_uuids_distinct_from_sources(self):
        for targets in ([], self.targets[:1], self.targets[:1] * 2, self.sources,
                        [self.targets[0].upper(), self.targets[1]], [self.project, self.targets[1]]):
            with self.subTest(targets=targets), self.assertRaises(gm.MigrationError):
                self.preflight(planned_target_ids=targets)

    def test_preflight_and_transaction_recheck_all_planned_local_collisions(self):
        plan = self.preflight(planned_target_ids=self.targets)
        options = {'preflight_plan': plan, 'verified_source_ids': [self.sources[0]]}
        preview = d.preview_bind(self.home, self.receipts[:1], **options)
        before = all_settings(self.home)
        rollout = self.home / 'archived_sessions' / f'rollout-2025-01-01-{self.targets[1].upper()}.jsonl.zst'
        rollout.parent.mkdir()
        rollout.touch()
        with self.assertRaisesRegex(gm.MigrationError, '已有会话日志'):
            self.preflight(planned_target_ids=self.targets)
        rollout.unlink()
        with closing(sqlite3.connect(self.home / gm.STATE)) as connection, connection:
            connection.execute('CREATE TABLE threads(id TEXT)')
            connection.execute('INSERT INTO threads VALUES (?)', (self.targets[1].upper(),))
        with self.assertRaisesRegex(gm.MigrationError, '已有会话数据库记录'):
            d.bind(self.home, self.receipts[:1], binding_plan=preview, **options)
        self.assertFalse((self.home / d.BACKUPS).exists())
        self.assertEqual(all_settings(self.home), before)

    def test_readonly_preflight_checks_wal_without_touching_original(self):
        db = self.home / gm.GLOBAL
        with closing(sqlite3.connect(db)) as connection:
            self.assertEqual(connection.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        self.preflight()
        self.assertEqual(list(self.home.iterdir()), [db])
        with closing(sqlite3.connect(db)) as connection:
            connection.execute('PRAGMA wal_autocheckpoint=0')
            connection.execute("UPDATE settings SET value=? WHERE scope='global' AND key=?",
                               (json.dumps([self.targets[0]]), PROJECTLESS))
            connection.commit()
            before = {file: file.read_bytes() for file in self.home.iterdir()}
            with self.assertRaisesRegex(gm.MigrationError, '无项目'):
                d.preview_bind(self.home, self.receipts, preflight_plan=self.preflight())
            self.assertEqual({file: file.read_bytes() for file in self.home.iterdir()}, before)

    def test_undo_rejects_updated_target_and_modified_snapshot(self):
        plan = self.preflight()
        result = d.bind(self.home, self.receipts, preflight_plan=plan)
        after = all_settings(self.home)
        target = self.targets[0]
        setting(self.home, ASSIGNMENTS, {**after[ASSIGNMENTS], target: {'projectKind': 'local', 'projectId': uid()}})
        changed = all_settings(self.home)
        with self.assertRaises(gm.MigrationError):
            d.undo(self.home, result['undo_record'])
        self.assertEqual(all_settings(self.home), changed)
        setting(self.home, ASSIGNMENTS, after[ASSIGNMENTS])
        snapshot = Path(result['undo_record']).with_name(gm.GLOBAL)
        with snapshot.open('ab') as stream:
            stream.write(b'changed')
        with self.assertRaises(gm.MigrationError):
            d.undo(self.home, result['undo_record'])
        self.assertEqual(all_settings(self.home), after)

    def test_legacy_undo_command_dispatches_to_batch(self):
        before = all_settings(self.home)
        result = d.bind(self.home, self.receipts, preflight_plan=self.preflight())
        command = ('ssh-desktop-undo', '--record', result['undo_record'])
        preview, _ = run(self.home, *command, '--dry-run')
        expected = preview['repair_plan']
        self.assertEqual(expected['desktop_project_id'], self.project)
        self.assertEqual(expected['remote_path'], ROOT)
        self.assertEqual(set(expected['removed_targets']), set(self.targets))
        run(self.home, *command, '--yes', expected_plan=expected)
        self.assertEqual(all_settings(self.home), before)


if __name__ == '__main__':
    unittest.main()
