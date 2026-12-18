#!/usr/bin/env python3
"""Headless checks for the two-ended SSH controls and worker guard."""
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import gpt_migrate_gui as gui
from test_linux_desktop import create_target, snapshot


THREAD = "01234567-89ab-4cde-8123-456789abcdef"
HOST = "remote-ssh-discovered:gpu"


class Variable:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class SshGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        window = gui.MigrationWindow.__new__(gui.MigrationWindow)
        self.window = window
        self.receipt = str(self.base / "SSH 收据.json")
        self.record = str(self.base / "撤销记录.json")
        window.busy = False
        window.ssh_link_review = None
        window.home = Variable(str(self.base / "codex"))
        window.ssh_link_action = Variable(gui.SSH_PREPARE)
        window.ssh_link_directory = Variable("/home/ssh user/project")
        window.ssh_link_thread = Variable(THREAD.upper())
        window.ssh_link_host = Variable(HOST)
        window.ssh_link_mode = Variable(gui.SSH_COPY)
        window.ssh_link_output = Variable(self.receipt)
        window.ssh_link_receipt = Variable(self.receipt)
        window.ssh_link_record = Variable()
        window.ssh_link_note = Variable()
        window.ssh_link_status = Variable()
        window.submit = Mock()
        window.error = Mock()
        window.confirm = Mock(return_value=True)
        window.append_log = Mock()

    def preview(self, plan):
        self.window.run_ssh_link(True)
        args, _, callback = self.window.submit.call_args.args
        self.assertEqual(args[-1], "--dry-run")
        callback(0, {"repair_plan": plan})
        return args

    def test_prepare_binds_confirmation_to_exact_inputs(self):
        window = self.window
        plan = {"command": "ssh-server-prepare", "context": {"source_thread_id": THREAD,
                "host_id": HOST, "remote_path": "/home/ssh user/project", "mode": "copy"}}
        with patch.object(gui.sys, "platform", "linux"):
            window.run_ssh_link(False)
            window.submit.assert_not_called()
            args = self.preview(plan)
            self.assertEqual(args, ["ssh-server-prepare", "--directory", "/home/ssh user/project",
                                   "--thread", THREAD, f"--host-id={HOST}", "--receipt", self.receipt,
                                   "--mode", "copy", "--dry-run"])
            window.ssh_link_mode.set(gui.SSH_TRANSFER)
            window.submit.reset_mock()
            window.run_ssh_link(False)
            window.submit.assert_not_called()

            plan["context"]["mode"] = "transfer"
            args = self.preview(plan)
            self.assertEqual(args[-2], "transfer")
            window.run_ssh_link(False)
            self.assertEqual(window.submit.call_args.kwargs["expected_plan"], plan)
            self.assertEqual(window.submit.call_args.args[0], [*args[:-1], "--yes"])
            self.assertIn(gui.SSH_TRANSFER_WARNING, window.confirm.call_args.args[2])
            self.assertIn(HOST, window.confirm.call_args.args[1])
            finished = window.submit.call_args.args[2]
            finished(0, {})
            window.append_log.assert_not_called()
            finished(0, {"ssh_receipt": {"target_thread_id": THREAD}})
            self.assertIn(self.receipt, window.append_log.call_args.args[0])

    def test_associate_receipt_and_offer_reported_undo_record(self):
        window = self.window
        window.ssh_link_action.set(gui.SSH_ASSOCIATE)
        plan = {"command": "ssh-desktop-associate", "target_thread_id": THREAD, "mode": "transfer"}
        with patch.object(gui.sys, "platform", "darwin"):
            args = self.preview(plan)
            self.assertEqual(args, ["ssh-desktop-associate", "--receipt", self.receipt, "--dry-run"])
            window.run_ssh_link(False)
            self.assertEqual(window.submit.call_args.kwargs["expected_plan"], plan)
            self.assertIn(gui.SSH_TRANSFER_WARNING, window.confirm.call_args.args[2])
            finished = window.submit.call_args.args[2]
            finished(1, {"ssh_desktop_record": self.record})
            self.assertEqual(window.ssh_link_record.get(), "")
            finished(0, {"ssh_desktop_record": self.record})
            self.assertEqual(window.ssh_link_record.get(), self.record)
            self.assertIn(self.record, window.append_log.call_args.args[0])

            window.ssh_link_action.set(gui.SSH_UNDO)
            plan = {"command": "ssh-desktop-undo", "target_thread_id": THREAD, "record": self.record}
            args = self.preview(plan)
            self.assertEqual(args, ["ssh-desktop-undo", "--record", self.record, "--dry-run"])
            window.run_ssh_link(False)
            self.assertEqual(window.submit.call_args.kwargs["expected_plan"], plan)

    def test_unavailable_prepare_and_failed_preflight_block_apply(self):
        window = self.window
        with patch.object(gui.sys, "platform", "win32"):
            window.run_ssh_link(True)
            window.submit.assert_not_called()
            self.assertIn("Linux", window.error.call_args.args[0])
        with patch.object(gui.sys, "platform", "linux"):
            window.run_ssh_link(True)
            callback = window.submit.call_args.args[2]
            callback(1, {"repair_plan": {"command": "ssh-server-prepare"}})
            self.assertIsNone(window.ssh_link_review)
            callback(0, {})
            self.assertIsNone(window.ssh_link_review)
            callback(0, {"repair_plan": {"command": "ssh-desktop-associate"}})
            self.assertIsNone(window.ssh_link_review)

    def test_list_registered_ssh_projects_uses_read_only_command(self):
        window = self.window
        window.list_ssh_link_projects()
        arguments = window.submit.call_args.args[0]
        self.assertEqual(arguments, ["ssh-desktop-projects"])
        window.confirm.assert_not_called()
        home = create_target(self.base, "ssh-desktop")
        projects = [{"id": "gpu-project", "hostId": HOST, "remotePath": "/home/user/project"}]
        with sqlite3.connect(home / gui.gm.GLOBAL) as connection:
            connection.execute("INSERT INTO settings VALUES(?,?,?)",
                               ("global", "remote-projects", json.dumps(projects)))
        before = snapshot(home)
        request, result = self.base / "request.json", self.base / "result.json"
        request.write_text(json.dumps({"home": str(home), "arguments": arguments}), encoding="utf-8")
        with patch.object(gui.gm, "local_process_check"), contextlib.redirect_stdout(io.StringIO()) as logs:
            self.assertEqual(gui.engine_worker(request, result), 0)
        self.assertIn(HOST, logs.getvalue())
        self.assertEqual(json.loads(result.read_text(encoding="utf-8"))["ssh_desktop_projects"], projects)
        self.assertEqual(snapshot(home), before)

    def test_worker_requires_plan_for_all_writes(self):
        home = str(self.base / "codex")
        request, result = self.base / "request.json", self.base / "result.json"
        cases = (
            ["ssh-server-prepare", "--directory", "/home/user/project", "--thread", THREAD,
             f"--host-id={HOST}", "--receipt", self.receipt, "--mode", "copy"],
            ["ssh-desktop-associate", "--receipt", self.receipt],
            ["ssh-desktop-undo", "--record", self.record],
        )

        def run(arguments, expected_plan):
            request.write_text(json.dumps({"home": home, "arguments": arguments,
                                           "expected_plan": expected_plan}), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                return gui.engine_worker(request, result)

        with patch.object(gui.gm, "execute", return_value=0) as engine:
            for arguments in cases:
                with self.subTest(command=arguments[0]):
                    engine.reset_mock()
                    self.assertEqual(run([*arguments, "--yes"], None), 1)
                    engine.assert_not_called()
                    self.assertEqual(run([*arguments, "--dry-run"], None), 0)
                    self.assertTrue(engine.call_args.args[0].dry_run)
                    plan = {"command": arguments[0], "home": home}
                    self.assertEqual(run([*arguments, "--yes"], plan), 0)
                    self.assertEqual(engine.call_args.args[0].gui_expected_plan, plan)


if __name__ == "__main__":
    unittest.main()
