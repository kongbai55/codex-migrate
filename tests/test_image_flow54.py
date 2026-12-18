"""Exercise a continued Linux copy through the remote request boundary."""
from pathlib import Path
import os
import sys
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import patch
import zipfile

if sys.platform.startswith("linux"):
    import gpt_migrate as gm
    import image_remote54 as service
    import remote53 as worker
    from test_images54 import png
    from history53 import Message, SessionHistory, Turn


def uid():
    return str(uuid.uuid4())


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux worker")
class ContinuedThreadTest(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        base = Path(box.name).resolve()
        home = self.home = base / '.codex'
        root = self.root = base / '原 项目'
        home.mkdir(mode=0o700)
        root.mkdir()
        (root / 'part.png').write_bytes(png(4))
        session = SessionHistory(uid(), '示例', '/old', 'ready', (), (
            Turn(uid(), (Message('user', '第一问'), Message('assistant', '![原图](/old/part.png)'))),
        ), '2026-12-18T20:01:00Z', 1, 1, 0, 0, True, 'legacy')
        tid = self.tid = worker.target_id(session.source_id, session.signature, root, root, home)
        options = dict(root=str(root), source=dict(source_root='/old', source_platform='darwin'))
        candidate, _ = worker.bind_candidate(session, dict(id=tid, cwd=str(root)), options, home, {})
        self.path = candidate.session.path
        self.suffix = '{"type":"event_msg","message":"新消息 ![新图](/old/part.png)"}\r\n'.encode()
        self.full = self.path.read_bytes() + self.suffix
        self.path.write_bytes(self.full)
        pid = uid()
        db = sqlite3.connect(home / gm.STATE)
        with db:
            db.execute('CREATE TABLE project_roots(project_id TEXT, path TEXT)')
            db.execute('INSERT INTO project_roots VALUES (?,?)', (pid, str(root)))
            db.execute('CREATE TABLE threads(id TEXT,rollout_path TEXT,cwd TEXT,project_id TEXT,archived INTEGER)')
            db.execute('INSERT INTO threads VALUES (?,?,?,?,0)', (tid, str(self.path), str(root), pid))
        db.close()
        identity = dict(hostname='machine', uid=os.getuid(), home=str(base), codex_home=str(home))
        host = 'remote-ssh-discovered:test'
        receipt = dict(format=worker.RECEIPT_FORMAT, mode='copy', host_id=host, remote_path=str(root),
                       cwd=str(root), linux_project_id=pid, source_thread_id=session.source_id,
                       target_thread_id=tid, visible_messages=2)
        self.req = dict(identity=dict(identity), host_id=host, root=str(root), dry_run=True, files={}, refs=[],
                        targets=[dict(receipt=receipt, signature=session.signature, planned_cwd=str(root))])
        self.zip = base / 'images.zip'
        with zipfile.ZipFile(self.zip, 'w'):
            pass
        for handle in (patch.object(worker, 'checked_identity', return_value=(home, identity)),
                       patch.object(service, 'check_processes', return_value=[])):
            handle.start()
            self.addCleanup(handle.stop)

    def preview(self):
        return service.run(self.req, None)['plan']

    def apply(self, plan):
        return service.run(dict(self.req, dry_run=False, approved_plan=plan), self.zip)

    def test_no_source_zip_and_continued_thread(self):
        old_state = (self.home / gm.STATE).read_bytes()
        plan = self.preview()
        self.assertEqual(plan['sessions'][0]['changed'], 1)
        self.assertTrue(plan['refs'][0]['linked'])
        self.assertEqual(self.path.read_bytes(), self.full)
        result = self.apply(plan)
        self.assertEqual(Path(result['completed'][0]['backup']).read_bytes(), self.full)
        self.assertTrue(self.path.read_bytes().endswith(self.suffix))
        self.assertIn(b'GPT-Recovered-Images/', self.path.read_bytes())
        self.assertEqual((self.home / gm.STATE).read_bytes(), old_state)
        self.assertEqual(self.preview()['sessions'], [])

    def test_changed_after_preview(self):
        plan = self.preview()
        self.path.write_bytes(self.full + self.suffix)
        with self.assertRaises(gm.MigrationError):
            self.apply(plan)
        self.assertEqual(self.path.read_bytes(), self.full + self.suffix)
        self.assertFalse((self.root / service.FOLDER).exists())

    def test_projected_thread_only_gets_gallery(self):
        db = sqlite3.connect(self.home / gm.HISTORY)
        with db:
            db.execute('CREATE TABLE thread_items(thread_id TEXT)')
            db.execute('INSERT INTO thread_items VALUES (?)', (self.tid,))
        db.close()
        plan = self.preview()
        self.assertEqual(plan['sessions'][0]['changed'], 0)
        self.assertIn('分页', plan['sessions'][0]['note'])
        self.assertFalse(plan['refs'][0]['linked'])
        self.assertEqual(self.apply(plan)['completed'], [])
        self.assertTrue(Path(plan['index']).is_file())
        self.assertEqual(self.path.read_bytes(), self.full)

    def test_wrong_identity(self):
        self.req['identity']['hostname'] = 'other'
        with self.assertRaises(gm.MigrationError):
            self.preview()

    def test_unknown_zip_member(self):
        plan = self.preview()
        with zipfile.ZipFile(self.zip, 'a') as z:
            z.writestr('unexpected', 'test')
        with self.assertRaises(gm.MigrationError):
            self.apply(plan)
        self.assertFalse((self.root / service.FOLDER).exists())
        self.assertEqual(self.path.read_bytes(), self.full)


if __name__ == '__main__':
    unittest.main()
