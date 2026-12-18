#!/usr/bin/env python3
"""Headless checks for workstation-to-SSH migration and retry."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import gpt_migrate_gui as gui
from test_linux_desktop import create_source, snapshot
from test_ssh_gui52 import Variable
import transport53


CONNECTION = {"client": r"C:\工具 目录\OpenSSH\ssh.exe", "version": "OpenSSH fixture",
              "python": "Python 3.11.5", "hostname": "gpu.local"}


class SshFlowGuiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.home = str(self.base / "codex")
        self.bundle = str(self.base / "迁移包.zip")
        self.run_path = str(self.base / "ssh runs" / "run.json")
        self.remote_root = "/home/ssh user/GPTProjects/项目"
        self.plan = {
            "source": {
                "project_id": "all", "project_name": "项目", "source_root": "/local/项目",
                "sessions": [
                    {"source_thread_id": "ready-1", "status": "ready"},
                    {"source_thread_id": "ready-2", "status": "ready"},
                    {"source_thread_id": "missing-1", "status": "missing", "reasons": ["缺日志"]},
                    {"source_thread_id": "internal-1", "status": "internal"},
                ],
            },
            "source_titles": {
                "ready-1": "可恢复会话甲", "ready-2": "可恢复会话乙",
                "missing-1": "缺失的历史会话", "internal-1": "内部会话",
            },
            "ssh_host": "gpu",
            "host_id": "remote-ssh-discovered:gpu",
            "remote_root": self.remote_root,
            "counts": {"source": 3, "ready": 2, "missing": 1},
            "desktop": {"assignment_evidence": "same-host-remote-thread"},
            "backup": "/remote/backups",
        }
        window = gui.MigrationWindow.__new__(gui.MigrationWindow)
        self.window = window
        window.busy = False
        window.home = Variable(self.home)
        window.ssh_flow_source = Variable(gui.SSH_FLOW_PROJECT)
        window.ssh_flow_project = Variable("项目 [all]")
        window.ssh_flow_projects = {"项目 [all]": "all"}
        window.ssh_flow_bundle = Variable(self.bundle)
        window.ssh_flow_host = Variable("gpu")
        window.ssh_flow_root = Variable()
        window.ssh_flow_resume = Variable()
        window.ssh_flow_status = Variable()
        window.ssh_flow_review = None
        window.ssh_flow_retry_path = ""
        window.ssh_flow_undo_record = ""
        window.ssh_flow_project_select = Mock()
        window.ssh_flow_host_select = Mock()
        window.ssh_flow_root_select = Mock()
        window.submit = Mock()
        window.confirm = Mock(return_value=True)
        window.error = Mock()
        window.append_log = Mock()

    def preview(self, status=0):
        self.window.run_ssh_flow(True)
        args, _, callback = self.window.submit.call_args.args
        callback(status, {"ssh_migrate_plan": self.plan})
        return args

    def test_read_only_discovery_populates_projects_and_hosts(self):
        window = self.window
        window.ssh_flow_host.set("")
        window.refresh_ssh_flow_choices()
        args, _, callback = window.submit.call_args.args
        self.assertEqual(args, ["list-ssh-migrate-choices"])
        callback(0, {"ssh_migrate_choices": {
            "sources": [{"id": "p1", "name": "项目", "sessions": 2}],
            "hosts": ["gpu"],
            "targets": [{"alias": "gpu", "remote_root": self.remote_root}],
        }})
        self.assertEqual(window.ssh_flow_request().project, "p1")
        self.assertEqual(window.ssh_flow_request().ssh_host, "gpu")
        window.ssh_flow_root_select.configure.assert_called_with(values=[self.remote_root])
        window.confirm.assert_not_called()

    def test_connection_button_works_without_home_project_or_bundle(self):
        window = self.window
        window.home.set("")
        window.ssh_flow_project.set("")
        window.ssh_flow_bundle.set("")
        window.ssh_flow_host.set(" gpu ")
        window.run_ssh_test()
        args, _, finished = window.submit.call_args.args
        self.assertEqual(args, ["ssh-test", "--ssh-host=gpu"])
        finished(0, {"ssh_connection": {"ssh_host": "gpu", **CONNECTION}})
        self.assertIn("gpu.local", window.ssh_flow_status.get())
        self.assertIn(CONNECTION["python"], window.ssh_flow_status.get())
        self.assertNotIn("退出码 -1", window.ssh_flow_status.get())
        window.confirm.assert_not_called()
        window.error.assert_not_called()

    def test_connection_test_shows_when_verified_reply_overrides_exit_status(self):
        self.window.run_ssh_test()
        _, _, finished = self.window.submit.call_args.args
        finished(0, {"ssh_connection": {"ssh_host": "gpu", **CONNECTION, "exit_status_warning": True}})
        status = self.window.ssh_flow_status.get()
        self.assertIn("测试连接通过", status)
        self.assertIn("退出码 -1，远端响应已校验", status)

    def test_connection_worker_with_no_home_keeps_windows_path_unicode(self):
        request, result = self.base / "测试 请求.json", self.base / "测试 结果.json"
        request.write_text(json.dumps({"home": None, "arguments": ["ssh-test", "--ssh-host=gpu"]}),
                           encoding="utf-8")
        log = io.StringIO()
        with (patch.object(transport53, "check_connection", return_value=CONNECTION) as check,
              patch.object(gui.gm, "check_storage_layout") as storage, contextlib.redirect_stdout(log)):
            self.assertEqual(gui.engine_worker(request, result), 0)
        check.assert_called_once_with("gpu")
        storage.assert_not_called()
        self.assertIn(CONNECTION["client"], log.getvalue())
        output = json.loads(result.read_text(encoding="utf-8"))
        self.assertEqual(output, {"ssh_connection": {"ssh_host": "gpu", **CONNECTION}})

    def test_long_connection_failure_keeps_ssh_stage_visible_and_full_detail_in_log(self):
        request, result = self.base / "request.json", self.base / "result.json"
        request.write_text(json.dumps({"home": None, "arguments": ["ssh-test", "--ssh-host=gpu"]}),
                           encoding="utf-8")
        stage = "SSH 诊断：已记录 SSH 认证成功，已发送远端命令请求，未收到标准输出。"
        client_path = "C:\\OpenSSH\\" + ("tools-" * 70) + "ssh.exe"
        message = "Windows OpenSSH 会话失败（32 位退出码 -1）。" + ("请检查远端配置。" * 20)
        message += f" {stage} 当前客户端为 {client_path}。"
        log = io.StringIO()
        with (patch.object(transport53, "check_connection", side_effect=transport53.TransportError(message)),
              contextlib.redirect_stdout(log), contextlib.redirect_stderr(log)):
            self.assertEqual(gui.engine_worker(request, result), 1)
        outcome = json.loads(result.read_text(encoding="utf-8"))
        self.assertIn(message, log.getvalue())

        window = self.window
        window.run_ssh_test()
        _, _, standalone = window.submit.call_args.args
        window.run_ssh_flow(False)
        _, _, preflight = window.submit.call_args.args
        for callback in (standalone, preflight, window.finish_ssh_flow):
            with self.subTest(callback=callback.__name__):
                callback(1, outcome)
                status = window.ssh_flow_status.get()
                self.assertIn("连接测试失败", status)
                self.assertIn("退出码 -1", status)
                self.assertIn(stage, status)
                self.assertIn("完整诊断见日志", status)
                self.assertNotIn(client_path, status)
                self.assertLess(len(status), 180)
        window.confirm.assert_not_called()

    def test_connection_failure_stops_one_click_migration_without_confirmation(self):
        window = self.window
        window.run_ssh_flow(False)
        _, _, finished = window.submit.call_args.args
        window.submit.reset_mock()
        finished(1, {"ssh_connection_error": {"ssh_host": "gpu", "message": "SSH 认证失败"}})
        self.assertIn("本次未开始传输", window.ssh_flow_status.get())
        self.assertIn("连接测试失败", window.ssh_flow_status.get())
        self.assertIn("SSH 认证失败", window.ssh_flow_status.get())
        window.submit.assert_not_called()
        window.confirm.assert_not_called()
        self.assertIsNone(window.ssh_flow_review)

    def test_desktop_preflight_failure_shows_next_action_and_refuses_confirmation(self):
        window = self.window
        window.run_ssh_flow(False)
        _, _, finished = window.submit.call_args.args
        window.submit.reset_mock()
        failure = {"ssh_desktop_preflight_error": {"message": "完整本机归属诊断"}}
        finished(1, failure)
        status = window.ssh_flow_status.get()
        self.assertIn("本机桌面归属预检未通过", status)
        self.assertIn("本次未上传 ZIP", status)
        self.assertIn("重新预检", status)
        window.append_log.assert_not_called()
        window.submit.assert_not_called()
        window.confirm.assert_not_called()
        self.assertIsNone(window.ssh_flow_review)

        failure["ssh_migrate_result"] = {"status": "failed", "run_path": self.run_path}
        window.finish_ssh_flow(1, failure)
        self.assertEqual(window.ssh_flow_status.get(), status)
        self.assertEqual(window.ssh_flow_retry_path, self.run_path)
        window.append_log.assert_not_called()

    def test_discovery_worker_returns_actual_projects_without_writing(self):
        source, _, _, _ = create_source(self.base)
        before = snapshot(source)
        ssh = self.base / ".ssh"
        ssh.mkdir()
        (ssh / "config").write_text("Host gpu *.ignored\n  HostName example.invalid\n", encoding="utf-8")
        request, result = self.base / "request.json", self.base / "result.json"
        request.write_text(json.dumps({"home": str(source), "arguments": ["list-ssh-migrate-choices"]}),
                           encoding="utf-8")
        with patch.object(Path, "home", return_value=self.base), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gui.engine_worker(request, result), 0)
        choices = json.loads(result.read_text(encoding="utf-8"))["ssh_migrate_choices"]
        self.assertEqual(choices["hosts"], ["gpu"])
        self.assertEqual(choices["sources"][0]["id"], "p1")
        self.assertEqual(snapshot(source), before)

    def test_project_preview_shows_inferred_path_and_binds_exact_plan(self):
        window = self.window
        args = self.preview()
        self.assertEqual(args, ["ssh-migrate", "--project=all", "--ssh-host=gpu", "--dry-run"])
        self.assertIn(self.remote_root, window.ssh_flow_status.get())
        self.assertIn("缺日志", window.append_log.call_args.args[0])
        self.assertEqual(window.ssh_flow_root.get(), "")
        window.confirm.assert_not_called()

        window.run_ssh_flow(False)
        self.assertEqual(window.submit.call_args.args[0], [*args[:-1], "--yes"])
        self.assertIs(window.submit.call_args.kwargs["expected_plan"], self.plan)
        _, details, note = window.confirm.call_args.args
        self.assertIn(self.remote_root, details)
        self.assertIn("remote-ssh-discovered:gpu", details)
        self.assertIn("同一 SSH 主机的远端会话样本", details)
        self.assertIn("可恢复会话甲  可迁移", details)
        self.assertIn("可恢复会话乙  可迁移", details)
        self.assertNotIn("ready-1", details)
        self.assertNotIn("内部会话", details)
        self.assertIn("缺失的历史会话", details)
        self.assertIn("缺日志", details)
        self.assertIn("密钥", note)

    def test_confirmation_shows_desktop_assignment_warning_and_projection_source(self):
        window = self.window
        warning = "已忽略同一主机其他项目中不一致的桌面归属样本。"
        self.plan["desktop"]["assignment_evidence"] = "existing-target-pairs"
        self.plan["desktop"]["assignment_warning"] = warning
        self.plan["warnings"] = [warning]
        self.plan["origin"] = {"history_notes": {"ready-1": "可使用桌面分页历史"}}
        self.plan["source"]["sessions"][0]["reasons"] = ["包内缺少原始 JSONL"]
        self.preview()
        window.run_ssh_flow(False)
        details = window.confirm.call_args.args[1]
        self.assertIn("所有待关联副本已匹配该远端项目", details)
        self.assertIn("可恢复会话甲  可迁移  包内缺少原始 JSONL  可使用桌面分页历史", details)
        self.assertEqual(details.count(warning), 1)
        self.assertEqual(window.append_log.call_args.args[0].count(warning), 1)

    def test_manual_remote_path_and_zip_are_bound_after_preview(self):
        window = self.window
        window.ssh_flow_source.set(gui.SSH_FLOW_ZIP)
        window.ssh_flow_root.set(self.remote_root)
        args = self.preview()
        self.assertEqual(args, ["ssh-migrate", f"--bundle={self.bundle}", "--ssh-host=gpu",
                                 f"--remote-root={self.remote_root}", "--dry-run"])
        window.submit.reset_mock()
        window.ssh_flow_root.set("/changed")
        window.run_ssh_flow(False)
        self.assertEqual(window.submit.call_args.args[0], ["ssh-migrate", f"--bundle={self.bundle}",
                                                           "--ssh-host=gpu", "--remote-root=/changed", "--dry-run"])
        window.confirm.assert_not_called()
        self.preview(1)
        self.assertIsNone(window.ssh_flow_review)

    def test_main_button_automatically_previews_then_confirms_once(self):
        window = self.window
        window.run_ssh_flow(False)
        args, _, finished = window.submit.call_args.args
        self.assertEqual(args, ["ssh-migrate", "--project=all", "--ssh-host=gpu", "--dry-run"])
        window.confirm.assert_not_called()
        finished(0, {"ssh_migrate_plan": self.plan})
        window.confirm.assert_called_once()
        self.assertEqual(window.submit.call_args.args[0], [*args[:-1], "--yes"])
        self.assertIs(window.submit.call_args.kwargs["expected_plan"], self.plan)

    def test_failed_or_cancelled_confirmation_never_starts_write(self):
        window = self.window
        window.run_ssh_flow(False)
        _, _, finished = window.submit.call_args.args
        window.submit.reset_mock()
        finished(1, {"ssh_migrate_plan": self.plan})
        window.submit.assert_not_called()
        window.confirm.assert_not_called()
        window.confirm.return_value = False
        window.run_ssh_flow(False)
        _, _, finished = window.submit.call_args.args
        window.submit.reset_mock()
        finished(0, {"ssh_migrate_plan": self.plan})
        window.submit.assert_not_called()
        window.confirm.assert_called_once()
        self.assertIsNotNone(window.ssh_flow_review)

    def test_running_remote_clients_block_apply_until_new_preview(self):
        window = self.window
        self.plan["blockers"] = ["PID 1  Codex"]
        self.plan["warnings"] = ["PID 1  Codex"]
        window.run_ssh_flow(False)
        args, _, finished = window.submit.call_args.args
        self.assertEqual(args[-1], "--dry-run")
        window.submit.reset_mock()
        finished(0, {"ssh_migrate_plan": self.plan})
        self.assertIn("重新预检", window.ssh_flow_status.get())
        self.assertIn("PID 1", window.append_log.call_args.args[0])
        window.submit.assert_not_called()
        window.confirm.assert_not_called()
        self.assertIsNone(window.ssh_flow_review)

    def test_result_lists_missing_and_retries_by_record(self):
        window = self.window
        result = {
            "status": "partial", "run_path": self.run_path,
            "summary": "会话部分完成", "remote_root": self.remote_root,
            "counts": {"source": 3, "verified": 2, "bound": 2, "missing": 1},
            "missing": [self.plan["source"]["sessions"][2]], "warnings": ["附属图片缺失"],
            "files": {"added": 1, "preserved": 1, "issues": [
                {"path": "run.sh", "status": "preserved", "reason": "目标已有其他版本。"},
            ]},
            "undo_record": str(self.base / "undo.json"),
        }
        window.finish_ssh_flow(0, {"ssh_migrate_result": result})
        details = window.append_log.call_args.args[0]
        self.assertIn("missing-1", details)
        self.assertIn("缺日志", details)
        self.assertIn("附属图片缺失", details)
        self.assertIn("run.sh", details)
        self.assertIn("undo.json", details)
        self.assertIn(self.run_path, details)
        self.assertIn("本机已关联 2", window.ssh_flow_status.get())
        self.assertIn("重试", window.ssh_flow_status.get())
        window.retry_ssh_flow()
        args, _, finished = window.submit.call_args.args
        self.assertEqual(window.ssh_flow_source.get(), gui.SSH_FLOW_RESUME)
        self.assertEqual(window.ssh_flow_resume.get(), self.run_path)
        self.assertEqual(args, ["ssh-migrate", f"--resume={self.run_path}", "--dry-run"])
        window.confirm.assert_not_called()
        finished(0, {"ssh_migrate_plan": self.plan})
        window.confirm.assert_called_once()
        self.assertEqual(window.submit.call_args.args[0], [*args[:-1], "--yes"])
        window.finish_ssh_flow(0, {"ssh_migrate_result": dict(result, status="complete")})
        self.assertEqual(window.ssh_flow_retry_path, "")

    def test_binding_failure_labels_unbound_sessions_and_keeps_retry(self):
        window = self.window
        result = {
            "status": "failed", "run_path": self.run_path,
            "counts": {"source": 1, "verified": 1, "bound": 0, "missing": 1},
            "missing": [{"source_thread_id": "ready-1", "title": "远端会话", "status": "desktop-unbound",
                         "reason": "本机索引暂时无法写入"}],
        }
        window.finish_ssh_flow(1, {"ssh_migrate_result": result})
        self.assertIn("远端会话  待本机关联  本机索引暂时无法写入", window.append_log.call_args.args[0])
        status = window.ssh_flow_status.get()
        self.assertIn("远端已验证 1", status)
        self.assertIn("本机已关联 0", status)
        self.assertIn("待本机关联", status)
        window.retry_ssh_flow()
        self.assertEqual(window.submit.call_args.args[0], ["ssh-migrate", f"--resume={self.run_path}", "--dry-run"])

    def test_completed_run_record_displays_result_without_confirming(self):
        window = self.window
        window.ssh_flow_source.set(gui.SSH_FLOW_RESUME)
        window.ssh_flow_resume.set(self.run_path)
        window.run_ssh_flow(True)
        _, _, finished = window.submit.call_args.args
        finished(0, {"ssh_migrate_result": {"status": "complete", "run_path": self.run_path}})
        self.assertIn("迁移完成", window.ssh_flow_status.get())
        self.assertIsNone(window.ssh_flow_review)
        window.confirm.assert_not_called()

    def test_undo_previews_then_confirms_the_exact_associations(self):
        window = self.window
        record = str(self.base / "undo.json")
        window.ssh_flow_undo_record = record
        window.undo_ssh_flow()
        args, _, preview = window.submit.call_args.args
        self.assertEqual(args, ["ssh-desktop-undo", f"--record={record}", "--dry-run"])
        window.confirm.assert_not_called()
        plan = {"host_id": "remote-ssh-discovered:gpu", "remote_path": self.remote_root,
                "removed_targets": ["remote-1"], "remove_project": True}
        preview(0, {"repair_plan": plan})
        self.assertEqual(window.submit.call_args.args[0], [*args[:-1], "--yes"])
        self.assertIs(window.submit.call_args.kwargs["expected_plan"], plan)
        self.assertIn("remote-1", window.confirm.call_args.args[1])
        _, _, finished = window.submit.call_args.args
        finished(0, {"repair_plan": plan})
        self.assertIn("已撤销本机关联", window.ssh_flow_status.get())

    def test_worker_blocks_write_and_passes_review_to_orchestrator(self):
        request, result = self.base / "request.json", self.base / "result.json"

        def run(*arguments, plan=None):
            request.write_text(json.dumps({"home": self.home, "arguments": arguments,
                                           "expected_plan": plan}), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                return gui.engine_worker(request, result)

        with patch.object(gui.gm, "execute", return_value=0) as engine:
            for source in ("--project=all", f"--resume={self.run_path}"):
                arguments = ["ssh-migrate", source]
                if source.startswith("--project"):
                    arguments.append("--ssh-host=gpu")
                self.assertEqual(run(*arguments, "--yes"), 1)
                engine.assert_not_called()
                self.assertEqual(run(*arguments, "--dry-run"), 0)
                self.assertEqual(engine.call_args.args[0].gui_result, {})
                self.assertIsNone(engine.call_args.args[0].gui_ssh_migrate_plan)
                self.assertEqual(run(*arguments, "--yes", plan=self.plan), 0)
                self.assertEqual(engine.call_args.args[0].gui_ssh_migrate_plan, self.plan)
                engine.reset_mock()


if __name__ == "__main__":
    unittest.main()
