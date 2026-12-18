"""Headless CLI and GUI tests for SSH history image repair."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import gpt_migrate as gm
import gpt_migrate_gui as gui
from test_ssh_gui52 import Variable


class SshImageGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = str(self.root / "Codex 数据")
        self.record = self.root / "上次 迁移" / "run.json"
        self.extra = self.root / "生成 图片"
        self.bundle = self.root / "原始 项目.zip"
        self.plan = {
            "details": "SSH 主机 gpu\n历史会话 01\n图片 路径 1\n图片 路径 2",
            "can_apply": True,
        }
        self.dialog = gui.SshImageDialog.__new__(gui.SshImageDialog)
        self.dialog.window = SimpleNamespace(busy=False, submit=Mock(), log=Mock())
        self.dialog.home = self.home
        self.dialog.running = False
        self.dialog.reviewed = None
        self.dialog.run = Variable(str(self.record))
        self.dialog.extra_dir = Variable(str(self.extra))
        self.dialog.bundle = Variable(str(self.bundle))
        self.dialog.status = Variable()
        self.dialog.fields = [Mock(), Mock()]
        self.dialog.preview_button = Mock()
        self.dialog.apply_button = Mock()
        self.dialog.close_button = Mock()
        self.dialog.show_details = Mock()

    def test_cli_parser_preserves_optional_paths(self):
        parsed = gm.parser().parse_args([
            "--codex-home", self.home, "ssh-images", f"--run={self.record}",
            "--extra-dir", str(self.extra), "--bundle", str(self.bundle), "--dry-run",
        ])
        self.assertEqual((parsed.run, parsed.extra_dir, parsed.bundle), (self.record, self.extra, self.bundle))
        self.assertTrue(parsed.dry_run)
        self.assertFalse(parsed.yes)
        defaults = gm.parser().parse_args(["ssh-images"])
        self.assertEqual((defaults.run, defaults.extra_dir, defaults.bundle), (None, None, None))

    def test_menu_28_keeps_paths_and_requires_confirm(self):
        with patch.object(sys, "argv", ["gpt_migrate.py"]), patch("builtins.input", side_effect=[
            "28", str(self.record), str(self.extra), str(self.bundle), "", "0",
        ]), patch.object(gm, "execute") as execute, contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertEqual(gm.main(), 0)
        args, = execute.call_args.args
        self.assertEqual(args.command, "ssh-images")
        self.assertEqual((args.run, args.extra_dir, args.bundle), (self.record, self.extra, self.bundle))
        self.assertFalse(args.yes)
        self.assertIn("28. 修复已迁移到 SSH 的图片", log.getvalue())

    def test_open_prefills_latest_for_selected_codex_home(self):
        window = gui.MigrationWindow.__new__(gui.MigrationWindow)
        window.busy = False
        window.home = Variable(self.home)
        latest_run = Mock(return_value=self.record)
        with patch.dict(sys.modules, {"image_flow54": SimpleNamespace(latest_run=latest_run)}):
            with patch.object(gui, "SshImageDialog") as dialog:
                window.open_ssh_images()
        latest_run.assert_called_once_with(Path(self.home))
        dialog.assert_called_once_with(window, self.home, self.record)

    def test_modal_preview_then_apply_retains_exact_review(self):
        self.dialog.apply()
        submit = self.dialog.window.submit
        submit.assert_not_called()
        self.dialog.preview()
        preview, _, on_preview = submit.call_args.args
        self.assertEqual(preview, [
            "ssh-images", f"--run={self.record}", f"--extra-dir={self.extra}", f"--bundle={self.bundle}", "--dry-run",
        ])
        self.assertEqual(submit.call_args.kwargs, {"home": self.home})
        self.dialog.apply_button.configure.assert_called_with(state="disabled")
        on_preview(0, {"image_plan": self.plan})
        self.dialog.show_details.assert_called_with(self.plan["details"])
        self.dialog.apply_button.configure.assert_called_with(state="normal")

        self.dialog.apply()
        change, _, on_apply = submit.call_args.args
        self.assertEqual(change, [*preview[:-1], "--yes"])
        self.assertIs(submit.call_args.kwargs["expected_plan"], self.plan)
        partial = {"details": "已补 1 张\n缺失 1 张\n备份 /tmp/test-backup", "status": "partial"}
        on_apply(0, {"image_result": partial})
        self.assertIn("部分图片已修复", self.dialog.status.get())
        self.dialog.show_details.assert_called_with(partial["details"])
        self.dialog.apply_button.configure.assert_called_with(state="disabled")

    def test_changed_input_invalidates_review_before_apply(self):
        self.dialog.preview()
        submit = self.dialog.window.submit
        submit.call_args.args[2](0, {"image_plan": self.plan})
        self.dialog.bundle.set(str(self.root / "不同 ZIP.zip"))
        self.dialog.apply()
        submit.assert_called_once()
        self.assertIsNone(self.dialog.reviewed)

    def test_no_safe_actions_cannot_be_confirmed(self):
        self.dialog.preview()
        submit = self.dialog.window.submit
        submit.call_args.args[2](0, {"image_plan": dict(self.plan, can_apply=False)})
        self.dialog.apply()
        submit.assert_called_once()
        self.dialog.show_details.assert_called_with(self.plan["details"])
        self.dialog.apply_button.configure.assert_called_with(state="disabled")

    def test_worker_rejects_unreviewed_apply_and_passes_reviewed_plan(self):
        request_path = self.root / "request.json"
        result_path = self.root / "result.json"

        def repair(args):
            self.assertEqual(args.gui_image_plan, self.plan)
            self.assertTrue(args.yes)
            self.assertFalse(args.dry_run)
            args.gui_result["image_result"] = {"status": "complete", "details": "远端已检查"}

        request = {"home": self.home, "arguments": ["ssh-images", f"--run={self.record}", "--yes"]}
        request_path.write_text(json.dumps(request), encoding="utf-8")
        fake = SimpleNamespace(repair=Mock(side_effect=repair))
        with patch.dict(sys.modules, {"image_flow54": fake}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gui.engine_worker(request_path, result_path), 1)
            fake.repair.assert_not_called()
            request["expected_plan"] = self.plan
            request_path.write_text(json.dumps(request), encoding="utf-8")
            self.assertEqual(gui.engine_worker(request_path, result_path), 0)
        self.assertEqual(json.loads(result_path.read_text(encoding="utf-8"))["image_result"]["status"], "complete")


if __name__ == "__main__":
    unittest.main()
