import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import gpt_migrate as gm
from history53 import Message, SessionHistory, Turn, render_rollout
import image_patch54 as target


SOURCE = '10000000-0000-4000-8000-000000000000'
TARGET = '20000000-0000-4000-8000-000000000000'
OLD = '![图](/old/image.png)'
NEW = '![图](/new/path/to/image.png)'
SUFFIX = b'{"type":"event_msg","message":"![image](/old/image.png)"}\r\n\n\xff\xf0{partial'


def sha(data):
    return hashlib.sha256(data).hexdigest()


class ImagePrefixPatchTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.home = Path(root.name)
        source = SessionHistory(SOURCE, 'Title', '/old', 'ready', (), (
            Turn('turn1', (Message('user', 'user ' + OLD), Message('assistant', 'unchanged'),
                           Message('assistant', 'assistant ' + OLD + '\u2028newline\ncontinued'))),
            Turn('turn2', (Message('user', 'unchanged user'),)),
        ), '2025-07-21T00:00:00Z', 2, 2, 0, 0, True, 'legacy')
        path, self.prefix = render_rollout(source, TARGET, '/new')
        self.path = self.home / path
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(self.prefix + SUFFIX)
        self.path.chmod(0o640)
        self.original_hash = sha(self.prefix)

    def prepare(self, rewrite=lambda text: text.replace(OLD, NEW)):
        return target.prepare(self.home, self.path, TARGET, self.original_hash, rewrite)

    def install(self, plan, updated, guard=lambda: None):
        return Path(target.install(self.home, self.path, TARGET, plan, updated, guard))

    def test_read_only_prepare_and_atomic_install_preserve_any_suffix(self):
        called = []

        def rewrite(text):
            called.append(text)
            return text.replace(OLD, NEW)

        plan, updated = self.prepare(rewrite)
        self.assertEqual(len(called), 4)
        self.assertEqual(plan['changed'], 2)
        self.assertEqual(plan['suffix_bytes'], len(SUFFIX))
        self.assertEqual(plan['before'], sha(self.prefix + SUFFIX))
        self.assertEqual(plan['after'], sha(updated))
        self.assertEqual(json.loads(json.dumps(plan)), plan)
        self.assertEqual(self.path.read_bytes(), self.prefix + SUFFIX)
        self.assertFalse((self.home / target.BACKUPS).exists())
        self.assertTrue(updated.endswith(SUFFIX))
        rows = [json.loads(line) for line in updated[:plan['new_prefix_bytes']].split(b'\n') if line]
        self.assertEqual(rows[2]['payload']['content'][0]['text'], 'user ' + NEW)
        self.assertEqual(rows[3]['payload']['message'], 'user ' + NEW)
        self.assertEqual(rows[6]['payload']['content'][0]['text'], 'assistant ' + NEW + '\u2028newline\ncontinued')
        self.assertEqual(rows[7]['payload']['message'], rows[6]['payload']['content'][0]['text'])
        self.assertEqual(rows[8]['payload']['last_agent_message'], rows[7]['payload']['message'])
        self.assertEqual(updated.split(b'\n')[4:6], self.prefix.split(b'\n')[4:6])
        initial_inode = self.path.stat().st_ino
        backup = self.install(plan, updated)
        self.assertEqual(self.path.read_bytes(), updated)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(backup.read_bytes(), self.prefix + SUFFIX)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual((backup.parent / 'retained.jsonl').stat().st_ino, initial_inode)
        self.assertEqual(backup.parent.stat().st_mode & 0o777, 0o700)

    def test_unchanged_noop_without_backups(self):
        plan, updated = self.prepare(lambda text: text)
        self.assertEqual(plan['changed'], 0)
        self.assertEqual(plan['before'], plan['after'])
        self.assertIsNone(updated)
        self.assertFalse((self.home / target.BACKUPS).exists())

    def test_verified_chain_remains_idempotent_after_new_chat(self):
        first, updated = self.prepare()
        first_backup = self.install(first, updated)
        continuation = b'\nNew chat\n'
        with self.path.open('ab') as stream:
            stream.write(continuation)
        noop, replacement = self.prepare()
        self.assertEqual(noop['changed'], 0)
        self.assertIsNone(replacement)
        self.assertEqual(noop['suffix_bytes'], len(SUFFIX + continuation))
        second, updated = self.prepare(lambda text: text.replace(NEW, OLD))
        second_backup = self.install(second, updated)
        self.assertNotEqual(first_backup.parent, second_backup.parent)
        self.assertEqual(self.path.read_bytes(), self.prefix + SUFFIX + continuation)
        self.assertEqual(second_backup.read_bytes()[-len(SUFFIX + continuation):], SUFFIX + continuation)
        third, updated = self.prepare(lambda text: text.replace(OLD, NEW + ' title'))
        self.install(third, updated)
        fourth, updated = self.prepare(lambda text: text.replace(' title', ' TITLE'))
        self.install(fourth, updated)
        self.assertEqual(self.prepare(lambda text: text)[0]['prefix_before'], fourth['prefix_after'])

    def test_repaired_prefix_requires_unchanged_verified_backups(self):
        plan, updated = self.prepare()
        backup = self.install(plan, updated)
        with backup.open('ab') as stream:
            stream.write(b'changed')
        with self.assertRaises(gm.MigrationError):
            self.prepare()
        self.assertEqual(self.path.read_bytes(), updated)

    def test_unverified_or_incomplete_rollout_does_not_call_rewrite(self):
        def failure(_):
            self.fail('unverified message was submitted to the rewriter')

        cases = [self.prefix[:-1], self.prefix.replace(b'unchanged', b'altered'),
                 self.prefix.replace(b'task_complete', b'turn_completed')]
        for data in cases:
            with self.subTest(prefix=data[-100:]):
                self.path.write_bytes(data)
                with self.assertRaises(gm.MigrationError):
                    self.prepare(failure)
        self.assertFalse((self.home / target.BACKUPS).exists())

    def test_even_a_digest_match_requires_legacy_structure_and_mirrors(self):
        for old, new in ((b'"history_mode":"legacy"', b'"history_mode":"unknown"'),
                         (b'"message":"unchanged"', b'"message":"different"'),
                         (b'"last_agent_message":null', b'"last_agent_message":"bogus"'),
                         (TARGET.encode(), SOURCE.encode())):
            with self.subTest(old=old):
                data = self.prefix.replace(old, new)
                self.path.write_bytes(data + SUFFIX)
                self.original_hash = sha(data)
                with self.assertRaises(gm.MigrationError):
                    self.prepare(lambda _: self.fail('structurally invalid prefix was sent to the rewriter'))

    def test_stale_plan_rejects_edit_before_and_during_guard(self):
        plan, updated = self.prepare()
        edited = self.prefix + SUFFIX + b'extra'
        self.path.write_bytes(edited)
        with self.assertRaises(gm.MigrationError):
            self.install(plan, updated)
        self.assertEqual(self.path.read_bytes(), edited)
        self.assertFalse((self.home / target.BACKUPS).exists())
        plan, updated = self.prepare()
        newer = edited + b'later'
        with self.assertRaises(gm.MigrationError):
            self.install(plan, updated, lambda: self.path.write_bytes(newer))
        self.assertEqual(self.path.read_bytes(), newer)
        self.assertEqual(list((self.home / target.BACKUPS / TARGET).iterdir()), [])

    def test_rolled_out_file_and_its_directories_must_not_be_links(self):
        path2 = self.home / 'another.jsonl'
        os.link(self.path, path2)
        with self.assertRaises(gm.MigrationError):
            self.prepare()
        path2.unlink()
        self.path.rename(path2)
        self.path.symlink_to(path2)
        with self.assertRaises(OSError):
            self.prepare()
        self.path.unlink()
        path2.rename(self.path)
        original_dir = self.path.parent
        relocated_dir = original_dir.with_name('elsewhere')
        original_dir.rename(relocated_dir)
        original_dir.symlink_to(relocated_dir, target_is_directory=True)
        with self.assertRaises(OSError):
            self.prepare()

    def test_safe_exchange_unavailable_leaves_live_log_untouched(self):
        plan, updated = self.prepare()
        with patch.object(target, '_exchange', side_effect=OSError('unsupported filesystem')):
            with self.assertRaisesRegex(gm.MigrationError, 'unsupported filesystem'):
                self.install(plan, updated)
        self.assertEqual(self.path.read_bytes(), self.prefix + SUFFIX)
        self.assertEqual(self.prepare()[0]['prefix_before'], self.original_hash)

    def test_exchange_race_retains_late_bytes_in_displaced_inode(self):
        plan, updated = self.prepare()
        exchange = target._exchange
        late = b'late writer\n'

        def racing_exchange(*args):
            with self.path.open('ab') as stream:
                stream.write(late)
            exchange(*args)

        with patch.object(target, '_exchange', racing_exchange):
            with self.assertRaisesRegex(gm.MigrationError, '交换时原会话日志有变化'):
                self.install(plan, updated)
        retained, = (self.home / target.BACKUPS / TARGET).glob('*/retained.jsonl')
        self.assertEqual(retained.read_bytes(), self.prefix + SUFFIX + late)
        self.assertEqual(self.path.read_bytes(), updated)
        with self.assertRaises(gm.MigrationError):
            self.prepare()

    def test_writes_after_exchange_are_never_rolled_back(self):
        plan, updated = self.prepare()
        exchange = target._exchange
        late = b'late writer\n'

        def racing_exchange(*args):
            exchange(*args)
            with self.path.open('ab') as stream:
                stream.write(late)

        with patch.object(target, '_exchange', racing_exchange):
            with self.assertRaisesRegex(gm.MigrationError, '写入后的日志'):
                self.install(plan, updated)
        self.assertEqual(self.path.read_bytes(), updated + late)
        plan, result = self.prepare()
        self.assertIsNone(result)
        self.assertEqual(plan['suffix_bytes'], len(SUFFIX + late))


if __name__ == '__main__':
    unittest.main()
