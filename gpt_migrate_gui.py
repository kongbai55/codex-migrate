#!/usr/bin/env python3
"""Optional Tk front end for the existing offline migration commands."""
import json
import os
import queue
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

import gpt_migrate as gm

SCRIPT = Path(__file__).resolve()
DESKTOP = "桌面项目"
CLI = "CLI 目录"
SSH_FLOW_PROJECT = "本机桌面项目"
SSH_FLOW_ZIP = "旧版迁移 ZIP"
SSH_FLOW_RESUME = "迁移记录（重试）"
SSH_FLOW_CONFIRMATION = (
    "请先完全退出本机 ChatGPT/Codex，并断开其他连接该远端的 Codex 客户端。"
    "确认后会通过 SSH 发送选定项目的文件和会话。发送前请确认项目文件中没有需要留在本机的密钥或其他敏感内容。"
    "应用账号与应用配置留在本机。"
)
SSH_IMAGE_GUIDANCE = (
    "按本机迁移记录补回 SSH 会话的历史图片，保留远端后来新增的消息。"
    "请等待远端任务结束，并关闭连接该远端的 Codex 客户端。"
)
SSH_IMAGE_STATUS = {
    "complete": "图片修复完成。请重新连接 SSH 项目并检查历史图片。",
    "partial": "部分图片已修复。请核对未修复项，再重新连接 SSH 项目。",
    "unchanged": "远端会话保持原样。请查看下面的明细。",
}
SSH_FLOW_DESKTOP_PREFLIGHT_FAILURE = (
    "本机桌面归属预检未通过，本次未上传 ZIP。\n"
    "请用原 SSH 别名核对桌面目标项目，完全退出本机 ChatGPT/Codex 后重新预检。详情见日志。"
)
SSH_FLOW_COUNT_LABELS = {
    "source": "来源普通会话",
    "ready": "可迁移",
    "partial": "部分可恢复",
    "missing": "缺失",
    "verified": "远端已验证",
    "bound": "本机已关联",
}
SSH_FLOW_SESSION_LABELS = {
    "ready": "可迁移",
    "partial": "部分恢复",
    "missing": "缺失",
    "failed": "失败",
    "verified": "已验证",
    "desktop-unbound": "待本机关联",
}
SSH_FLOW_FILE_LABELS = {
    "added": "新增",
    "unchanged": "已有相同文件",
    "preserved": "保留远端版本",
    "failed": "写入失败",
}
SSH_FLOW_EVIDENCE_LABELS = {
    "same-host-remote-thread": "同一 SSH 主机的远端会话样本",
    "known-registered-schema": "已登记 SSH 项目和本机会话中的已知归属结构",
    "existing-target-pairs": "所有待关联副本已匹配该远端项目",
}
SSH_IMPORT = "导入迁移包"
SSH_REPAIR = "修复已导入会话"
SSH_PREPARE = "1. Linux 端准备收据"
SSH_ASSOCIATE = "2. 本机桌面关联"
SSH_UNDO = "撤销本机桌面关联"
SSH_LINK_COMMANDS = {
    SSH_PREPARE: "ssh-server-prepare",
    SSH_ASSOCIATE: "ssh-desktop-associate",
    SSH_UNDO: "ssh-desktop-undo",
}
SSH_COPY = "复制（默认）"
SSH_TRANSFER = "转移（沿用 UUID）"
SSH_TRANSFER_WARNING = "转移沿用原会话 UUID。桌面关联后，本机原项目侧边栏中的该会话可能消失。原始会话日志会保留。"
ZIP_TYPES = [("ZIP 文件", "*.zip"), ("所有文件", "*")]
JSON_TYPES = [("JSON 文件", "*.json"), ("所有文件", "*")]
MAINTENANCE = {
    "诊断应用数据": "diagnose",
    "修复桌面侧边栏": "repair-sidebar",
    "修复会话路径和图片": "repair-paths",
    "从旧迁移包提取图片": "export-images",
    "回滚迁移或修复": "rollback",
}


def user_path(value):
    if not value.strip():
        raise ValueError("请填写所需的文件或目录。")
    return str(Path(value).expanduser().absolute())


@dataclass(frozen=True)
class ImportRequest:
    mode: str
    home: str
    bundle: str
    destination: str
    files_only: bool = False

    def arguments(self, *, dry_run):
        command = "cli-import" if self.mode == CLI else "import"
        args = [command, self.bundle, "--destination", self.destination, "--no-prompt"]
        args.append("--dry-run" if dry_run else "--yes")
        if self.files_only:
            args.append("--files-only")
        return args


@dataclass(frozen=True)
class ReviewedImport:
    request: ImportRequest
    plan: dict
    summary: str

    @classmethod
    def from_result(cls, request, status, result):
        plan = result.get("import_plan")
        if status == 0 and plan and not result.get("optional_losses"):
            return cls(request, plan, import_summary(result))
        return None


@dataclass(frozen=True)
class SshFlowRequest:
    home: str
    project: str = ""
    bundle: str = ""
    ssh_host: str = ""
    remote_root: str = ""
    resume: str = ""

    def arguments(self, *, dry_run):
        args = ["ssh-migrate"]
        for flag, value in (
            ("project", self.project), ("bundle", self.bundle), ("ssh-host", self.ssh_host),
            ("remote-root", self.remote_root), ("resume", self.resume),
        ):
            if value:
                args.append(f"--{flag}={value}")
        args.append("--dry-run" if dry_run else "--yes")
        return args


@dataclass(frozen=True)
class SshImageRequest:
    home: str
    run: str = ""
    extra_dir: str = ""
    bundle: str = ""

    def arguments(self, *, dry_run):
        args = ["ssh-images"]
        for flag, value in (("run", self.run), ("extra-dir", self.extra_dir), ("bundle", self.bundle)):
            if value:
                args.append(f"--{flag}={value}")
        args.append("--dry-run" if dry_run else "--yes")
        return args


def ssh_flow_choices(home, result):
    from flow53 import discover_targets

    scan_result = {}
    args = gm.parser().parse_args(["--codex-home", home, "scan"])
    args.gui_result = scan_result
    if gm.execute(args):
        print("本机项目列表暂不可用，仍可选择旧版迁移 ZIP。")
    try:
        found = discover_targets(Path(home).resolve())
    except (gm.MigrationError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"无法自动列出 SSH 主机：{exc}")
        found = {"hosts": [], "projects": []}
    result["ssh_migrate_choices"] = {
        "sources": scan_result.get("projects", []),
        "hosts": found["hosts"],
        "targets": found["projects"],
    }


def engine_worker(request_path, result_path):
    # Staged result and human logs use separate channels. Project names and paths
    # printed by the engine can never turn into protocol messages.
    if os.name != "nt":
        os.umask(0o077)
    request = json.loads(Path(request_path).read_text(encoding="utf-8"))
    arguments = request["arguments"]
    result = {}
    if arguments in (["list-backups"], ["list-ssh-migrate-choices"]):
        try:
            if arguments == ["list-backups"]:
                home = Path(request["home"]).expanduser().resolve()
                gm.check_storage_layout(home)
                result["backups"] = [backup_entry(path) for path in gm.rollback_choices(home)]
            else:
                ssh_flow_choices(request["home"], result)
            status = 0
        except (gm.MigrationError, OSError, sqlite3.Error, ValueError) as exc:
            print("操作停止：" + str(exc))
            status = 1
    else:
        home_options = ["--codex-home", request["home"]] if request["home"] is not None else []
        args = gm.parser().parse_args([*home_options, *arguments])
        args.gui_result = result
        args.gui_expected_plan = request.get("expected_plan")
        if args.command == "ssh-migrate":
            args.gui_ssh_migrate_plan = args.gui_expected_plan
        if args.command == "ssh-images":
            args.gui_image_plan = args.gui_expected_plan
        guarded = args.command in (
            "import", "cli-import", "repair-sidebar", "repair-paths", "ssh-import", "ssh-repair",
            "ssh-migrate", "ssh-images",
            *SSH_LINK_COMMANDS.values(),
        )
        if guarded and not args.dry_run and not args.gui_expected_plan:
            print("请先在窗口中完成预检。")
            status = 1
        else:
            status = gm.execute(args)
    Path(result_path).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return status


def run_engine(home, arguments, messages, expected_plan=None):
    status, result = 1, {}
    try:
        with tempfile.TemporaryDirectory(prefix="gpt-migration-gui-") as temp:
            directory = Path(temp)
            request_path = directory / "request.json"
            result_path = directory / "result.json"
            request_path.write_text(json.dumps({
                "home": home, "arguments": arguments, "expected_plan": expected_plan,
            }, ensure_ascii=False), encoding="utf-8")
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            command = [sys.executable, "-B", "-u", str(SCRIPT), "--engine-worker",
                       str(request_path), str(result_path)]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, env=env, creationflags=flags,
                                  text=True, encoding="utf-8", errors="replace") as process:
                for line in process.stdout:
                    messages.put(("log", line))
                status = process.wait()
            if result_path.is_file():
                result = json.loads(result_path.read_text(encoding="utf-8"))
            elif status == 0:
                raise ValueError("迁移进程没有返回结果。")
    except (OSError, ValueError) as exc:
        messages.put(("log", f"无法完成迁移进程：{exc}\n"))
        status = 1
    finally:
        messages.put(("done", (status, result)))


def terminal_command():
    command = [sys.executable, "-B", str(SCRIPT.with_name("gpt_migrate.py"))]
    if os.name == "nt":
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in command)
    return shlex.join(command)


def backup_entry(path):
    try:
        record = gm.read_json((path / "restore-log.json").read_text(encoding="utf-8"))
        if record.get("cli_only"):
            kind = "CLI 导入"
        elif record.get("installed_roots"):
            kind = "桌面导入"
        elif [Path(file).name for file in record["installed_files"]] == [gm.GLOBAL]:
            kind = "侧边栏修复"
        else:
            kind = "路径或图片修复"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        kind = "无法识别备份类型"
    return {"path": str(path), "label": f"{path.name} · {kind}"}


def import_summary(result):
    plan = result.get("import_plan")
    if not plan:
        return ""
    source_mode = CLI if plan["source_mode"] == "cli" else DESKTOP
    lines = [
        f"迁移包  {plan['bundle']}",
        f"来源  {plan['source_platform']} · {source_mode} · {plan['source_home']}",
        f"目标应用数据  {plan['home']}",
        f"包内记录  {plan['project_count']} 个项目，{plan['session_count']} 条本地会话",
        f"缺少原始日志  {plan['missing_logs']} 条；导出时跳过的文件条目  {plan['skipped_entries']} 个",
    ]
    if plan["files_only"]:
        lines.append("只恢复项目文件。会话、会话索引和生成图片均不导入。")
    elif "restorable_sessions" in result:
        lines.append(f"可恢复 CLI 会话  {result['restorable_sessions']} 条；跳过内部会话  {result['skipped_sessions']} 条")
    for root in plan["roots"]:
        lines.extend((f"项目  {root['name']}", f"  来源  {root['source']}", f"  目标  {root['target']}"))
    return "\n".join(lines)


def ssh_link_summary(home, action, args, plan):
    lines = [f"应用数据目录  {plan.get('home', home)}"]
    if action == SSH_PREPARE:
        fields = plan.get("context", {})
        lines.append(f"将保存收据  {plan.get('receipt') or args[args.index('--receipt') + 1]}")
    elif action == SSH_ASSOCIATE:
        fields = plan
        lines.append(f"收据  {args[args.index('--receipt') + 1]}")
    else:
        fields = plan
        lines.append(f"撤销记录  {plan.get('record') or args[args.index('--record') + 1]}")
    if fields.get("mode"):
        lines.append("模式  " + ("转移" if fields["mode"] == "transfer" else "复制"))
    for key, label in (
        ("host_id", "桌面 SSH 主机 ID"), ("remote_path", "Linux 项目目录"), ("cwd", "会话工作目录"),
        ("source_thread_id", "原会话 UUID"), ("target_thread_id", "关联会话 UUID"),
        ("linux_project_id", "Linux 项目 ID"), ("desktop_project_id", "桌面项目 ID"),
    ):
        if fields.get(key):
            lines.append(f"{label}  {fields[key]}")
    if action == SSH_PREPARE:
        target = plan.get("existing_target") or plan.get("pending_target")
        if isinstance(target, str):
            lines.append(f"关联会话 UUID  {target}")
    if plan.get("already_applied"):
        lines.append("预检发现该关联已存在。")
    if plan.get("already_undone"):
        lines.append("预检发现该关联已撤销。")
    if "removed_targets" in plan:
        lines.append(f"将撤销的本机关联  {len(plan['removed_targets'])} 条")
        if plan.get("remove_project"):
            lines.append("将移除本次新增、目前未使用的本机侧边栏项目。")
        if plan.get("retained_project"):
            lines.append("远端项目仍有本机关联，侧边栏项目将保留。")
        lines.extend(plan["removed_targets"])
    return "\n".join(lines)


def ssh_flow_counts(data, keys=SSH_FLOW_COUNT_LABELS):
    counts = data.get("counts", {})
    return " · ".join(f"{SSH_FLOW_COUNT_LABELS[key]} {counts[key]} 条" for key in keys if key in counts)


def ssh_connection_diagnostic(error):
    message = " ".join(error.get("message", "").split())
    if not message:
        return "请查看日志中的诊断。"
    summary, marker, stage = message.partition("SSH 诊断：")
    if not marker and len(message) <= 95:
        return message
    first_sentence, ending, _ = summary.strip().partition("。")
    lines = [first_sentence[:72] + ("…" if len(first_sentence) > 72 else ending)]
    if stage:
        clues = stage.partition("。")[0].strip()
        lines.append(f"{marker}{clues[:100]}{'…' if len(clues) > 100 else '。'}")
    lines.append("完整诊断见日志。")
    return "\n".join(filter(None, lines))


def ssh_flow_details(data, request=None):
    lines = []
    if request:
        source = data.get("source", {})
        if request.bundle:
            lines.append(f"旧版迁移 ZIP  {request.bundle}")
        if request.resume:
            lines.append(f"迁移记录  {request.resume}")
        if source.get("project_name") or source.get("project_id"):
            project = source.get("project_name") or source["project_id"]
            if source.get("project_id") and project != source["project_id"]:
                project += f"（{source['project_id']}）"
            lines.append(f"来源项目  {project}")
        if source.get("source_root"):
            lines.append(f"来源目录  {source['source_root']}")
        if data.get("ssh_host"):
            lines.append(f"SSH 主机  {data['ssh_host']}")
        if data.get("host_id"):
            lines.append(f"桌面 SSH 主机 ID  {data['host_id']}")
        target = data.get("remote", {}).get("target", {})
        if target.get("hostname"):
            lines.append(f"远端系统主机名  {target['hostname']}")
        if target.get("codex_home"):
            lines.append(f"远端应用数据目录  {target['codex_home']}")
        desktop = data.get("desktop", {})
        evidence = desktop.get("assignment_evidence")
        if evidence in SSH_FLOW_EVIDENCE_LABELS:
            lines.append(f"桌面归属依据  {SSH_FLOW_EVIDENCE_LABELS[evidence]}")
        if desktop.get("register_project"):
            lines.append("确认后将在本机桌面侧边栏登记该远端项目。")
    if data.get("remote_root"):
        lines.append(f"远端项目目录  {data['remote_root']}")
    if data.get("backup"):
        lines.append(f"迁移记录目录  {data['backup']}")
    if data.get("desktop_backup"):
        lines.append(f"本机侧边栏备份目录  {data['desktop_backup']}")
    if data.get("run_path"):
        lines.append(f"迁移记录  {data['run_path']}")
    if data.get("undo_record"):
        lines.append(f"撤销本机关联的记录  {data['undo_record']}")
    count_line = ssh_flow_counts(data, ("source", "ready", "partial", "missing") if request else SSH_FLOW_COUNT_LABELS)
    if count_line:
        lines.append(count_line)
    entries = data.get("missing") or (data.get("source", {}).get("sessions", []) if request else [])
    titles = data.get("source_titles", {})
    history_notes = data.get("origin", {}).get("history_notes", {})
    for entry in entries:
        if isinstance(entry, dict):
            entry_status = entry.get("status", "")
            if entry_status == "internal":
                continue
            source_id = entry.get("source_thread_id", "会话")
            session = entry.get("title") or titles.get(source_id) or source_id
            status = SSH_FLOW_SESSION_LABELS.get(entry_status, entry_status)
            reason = entry.get("reason") or "；".join(entry.get("reasons", []))
            lines.append("  ".join(str(item) for item in (session, status, reason, history_notes.get(source_id)) if item))
        else:
            lines.append(str(entry))
    files = data.get("files") or {}
    if files:
        count_line = " · ".join(f"{label} {files.get(key, 0)} 个" for key, label in SSH_FLOW_FILE_LABELS.items())
        lines.append(f"项目文件  {count_line}")
        for entry in files.get("issues", []):
            status = entry["status"]
            lines.append(f"{entry['path']}  {SSH_FLOW_FILE_LABELS.get(status, status)}  {entry['reason']}")
    if data.get("warnings"):
        lines.extend(str(warning) for warning in data["warnings"])
    return "\n".join(lines)


class SshImageDialog:
    def __init__(self, window, home, latest):
        self.window = window
        self.home = home
        self.reviewed = None
        self.running = False
        tk, ttk = window.tk, window.ttk
        self.dialog = dialog = tk.Toplevel(window.root)
        dialog.title("修复已迁移的图片")
        dialog.transient(window.root)
        dialog.geometry("730x490")
        dialog.minsize(580, 415)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)
        dialog.protocol("WM_DELETE_WINDOW", self.close)
        dialog.bind("<Escape>", lambda _event: self.close())

        frame = ttk.Frame(dialog, padding=12)
        frame.grid(sticky="nsew")
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(6, weight=1)
        ttk.Label(frame, text=SSH_IMAGE_GUIDANCE, justify="left", wraplength=540).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        self.run = tk.StringVar(master=dialog, value=str(latest) if latest else "")
        self.extra_dir = tk.StringVar(master=dialog)
        self.bundle = tk.StringVar(master=dialog)
        self.status = tk.StringVar(master=dialog)
        self.fields = []
        for row, (label, variable, kind) in enumerate((
            ("迁移记录 run.json", self.run, "open-run"),
            ("原始图片目录（可选）", self.extra_dir, "directory"),
            ("原始迁移 ZIP（可选）", self.bundle, "open"),
        ), 1):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
            entry = ttk.Entry(frame, textvariable=variable)
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            browse = ttk.Button(frame, text="浏览…", command=lambda v=variable, k=kind:
                               window.browse(v, k, parent=dialog))
            browse.grid(row=row, column=2, sticky="e", padx=(8, 0), pady=4)
            self.fields.extend((entry, browse))
            variable.trace_add("write", self.invalidate)
        ttk.Label(frame, text="迁移记录留空时，使用应用数据目录里最近可用的记录。",
                  justify="left", wraplength=540).grid(row=4, column=0, columnspan=3, sticky="w", pady=(4, 6))
        ttk.Label(frame, textvariable=self.status, justify="left", wraplength=540).grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(0, 6))

        self.details = tk.Text(frame, height=8, width=64, wrap="word", state="disabled")
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.details.yview)
        self.details.configure(yscrollcommand=scrollbar.set)
        self.details.grid(row=6, column=0, columnspan=2, sticky="nsew")
        scrollbar.grid(row=6, column=2, sticky="nsw")
        controls = ttk.Frame(frame)
        controls.grid(row=7, column=0, columnspan=3, sticky="e", pady=(8, 0))
        self.preview_button = ttk.Button(controls, text="预检", command=self.preview)
        self.preview_button.pack(side="left", padx=(0, 8))
        self.apply_button = ttk.Button(controls, text="确认修复", command=self.apply)
        self.apply_button.pack(side="left", padx=(0, 8))
        self.close_button = ttk.Button(controls, text="关闭", command=self.close)
        self.close_button.pack(side="left")

        self.invalidate()
        dialog.wait_visibility()
        dialog.grab_set()
        self.preview_button.focus_set()

    def close(self):
        if not self.running:
            self.dialog.destroy()

    def request(self):
        values = (self.run.get(), self.extra_dir.get(), self.bundle.get())
        return SshImageRequest(self.home, *(user_path(value) if value.strip() else "" for value in values))

    def show_details(self, text):
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", text.encode("utf-8", "replace").decode("utf-8"))
        self.details.configure(state="disabled")
        self.details.yview_moveto(0)

    def set_running(self, running):
        self.running = running
        state = "disabled" if running else "normal"
        for widget in (*self.fields, self.preview_button, self.close_button):
            widget.configure(state=state)
        self.apply_button.configure(state="normal" if self.reviewed and not running else "disabled")

    def invalidate(self, *_):
        self.reviewed = None
        self.apply_button.configure(state="disabled")
        self.status.set("请先预检，再核对 SSH 主机、会话和图片明细。")
        self.show_details("")

    def preview(self):
        if self.running or self.window.busy:
            return
        self.invalidate()
        try:
            request = self.request()
        except (ValueError, OSError) as exc:
            self.status.set(str(exc))
            return
        self.set_running(True)
        self.status.set("正在预检。")

        def finished(status, result):
            plan = result.get("image_plan") or {}
            if status == 0 and plan.get("details"):
                self.show_details(plan["details"])
                if plan.get("can_apply", True):
                    self.reviewed = request, plan
                    self.status.set("请核对预检明细，再点击“确认修复”。")
                else:
                    self.status.set("预检没有可执行的修复。请查看下面的明细。")
            else:
                self.status.set("预检停止。请查看下面的明细。")
                self.show_details(plan.get("details") or self.window.log.get("1.0", "end-1c"))
            self.set_running(False)

        self.window.submit(request.arguments(dry_run=True), "正在预检 SSH 历史图片", finished, home=request.home)

    def apply(self):
        if self.running or self.window.busy or self.reviewed is None:
            return
        request, plan = self.reviewed
        if request != self.request():
            self.invalidate()
            return
        self.reviewed = None
        self.set_running(True)
        self.status.set("正在修复 SSH 历史图片。")

        def finished(status, result):
            report = result.get("image_result") or {}
            headline = SSH_IMAGE_STATUS.get(report.get("status"))
            self.status.set(headline if status == 0 and headline else "修复停止。请查看下面的明细。")
            self.show_details(report.get("details") or self.window.log.get("1.0", "end-1c"))
            self.set_running(False)

        self.window.submit(request.arguments(dry_run=False), "正在修复 SSH 历史图片", finished,
                           home=request.home, expected_plan=plan)


class MigrationWindow:
    def __init__(self, root, tk, ttk, dialogs, alerts, scrolled_text):
        self.root = root
        self.tk = tk
        self.ttk = ttk
        self.dialogs = dialogs
        self.alerts = alerts
        self.widgets = []
        self.messages = queue.Queue()
        self.callback = None
        self.busy = False
        self.reviewed = None
        self.entries = []
        self.backups = []
        self.maintenance_review = None
        self.ssh_review = None
        self.ssh_link_review = None
        self.ssh_flow_review = None
        self.ssh_flow_retry_path = ""
        self.ssh_flow_undo_record = ""
        self.ssh_flow_projects = {}
        self.ssh_flow_targets = []

        self.mode = tk.StringVar(value=DESKTOP)
        self.home = tk.StringVar(value=str(gm.default_home()))
        self.export_root = tk.StringVar()
        self.export_output = tk.StringVar()
        self.export_files = tk.BooleanVar()
        self.bundle = tk.StringVar()
        default_dest = Path("D:/GPTProjects") if os.name == "nt" and Path("D:/").exists() else Path.home() / "GPTProjects"
        self.destination = tk.StringVar(value=str(default_dest))
        self.import_files = tk.BooleanVar()
        self.status = tk.StringVar(value="就绪")
        self.import_status = tk.StringVar()
        self.maintenance_action = tk.StringVar(value=next(iter(MAINTENANCE)))
        self.repair_bundle = tk.StringVar()
        self.assets = tk.StringVar()
        self.assets_output = tk.StringVar()
        self.backup = tk.StringVar()
        self.maintenance_note = tk.StringVar()
        self.ssh_action = tk.StringVar(value=SSH_REPAIR)
        self.ssh_bundle = tk.StringVar()
        self.ssh_destination = tk.StringVar(value=str(default_dest))
        self.ssh_directory = tk.StringVar()
        self.ssh_threads = tk.StringVar()
        self.ssh_register = tk.BooleanVar(value=True)
        self.ssh_status = tk.StringVar()
        self.ssh_link_action = tk.StringVar(value=SSH_PREPARE if sys.platform.startswith("linux") else SSH_ASSOCIATE)
        self.ssh_link_directory = tk.StringVar()
        self.ssh_link_thread = tk.StringVar()
        self.ssh_link_host = tk.StringVar()
        self.ssh_link_mode = tk.StringVar(value=SSH_COPY)
        self.ssh_link_output = tk.StringVar()
        self.ssh_link_receipt = tk.StringVar()
        self.ssh_link_record = tk.StringVar()
        self.ssh_link_note = tk.StringVar()
        self.ssh_link_status = tk.StringVar()
        self.ssh_flow_source = tk.StringVar(value=SSH_FLOW_PROJECT)
        self.ssh_flow_project = tk.StringVar()
        self.ssh_flow_bundle = tk.StringVar()
        self.ssh_flow_host = tk.StringVar()
        self.ssh_flow_root = tk.StringVar()
        self.ssh_flow_resume = tk.StringVar()
        self.ssh_flow_status = tk.StringVar()

        root.title(f"ChatGPT/Codex 本地迁移 {gm.VERSION}")
        root.minsize(690, 640)
        root.geometry("850x735")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=3)
        root.rowconfigure(3, weight=2)
        header = ttk.Frame(root, padding=(14, 12))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)
        ttk.Label(header, text="迁移模式").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.track(ttk.Combobox(header, textvariable=self.mode, values=[DESKTOP, CLI], width=16),
                   "readonly").grid(row=0, column=1, sticky="w")
        self.path_field(header, 1, "应用数据目录", self.home, "directory")

        self.tabs = ttk.Notebook(root)
        self.tabs.grid(row=1, column=0, sticky="nsew", padx=14)
        self.ssh_flow_page()
        self.export_page()
        self.import_page()
        self.maintenance_page()
        self.ssh_page()
        self.ssh_link_page()

        logbar = ttk.Frame(root, padding=(14, 8, 14, 4))
        logbar.grid(row=2, column=0, sticky="ew")
        ttk.Label(logbar, text="操作日志").pack(side="left")
        self.progress = ttk.Progressbar(logbar, mode="indeterminate", length=95)
        self.progress.pack(side="right")
        ttk.Button(logbar, text="复制日志", command=self.copy_log).pack(side="right", padx=(0, 10))
        self.log = scrolled_text(root, wrap="word", height=9, state="disabled")
        self.log.grid(row=3, column=0, sticky="nsew", padx=14)
        ttk.Label(root, textvariable=self.status, padding=(14, 8)).grid(row=4, column=0, sticky="ew")

        for variable in (self.mode, self.home):
            variable.trace_add("write", self.context_changed)
        for variable in (self.bundle, self.destination, self.import_files):
            variable.trace_add("write", self.invalidate_import)
        self.maintenance_action.trace_add("write", self.update_maintenance)
        for variable in (self.repair_bundle, self.assets, self.backup):
            variable.trace_add("write", self.invalidate_maintenance)
        for variable in (self.ssh_action, self.ssh_bundle, self.ssh_destination,
                         self.ssh_directory, self.ssh_threads, self.ssh_register):
            variable.trace_add("write", self.update_ssh)
        for variable in (self.ssh_link_action, self.ssh_link_directory, self.ssh_link_thread,
                         self.ssh_link_host, self.ssh_link_mode, self.ssh_link_output,
                         self.ssh_link_receipt, self.ssh_link_record):
            variable.trace_add("write", self.update_ssh_link)
        for variable in (self.ssh_flow_source, self.ssh_flow_project, self.ssh_flow_bundle,
                         self.ssh_flow_host, self.ssh_flow_root, self.ssh_flow_resume):
            variable.trace_add("write", self.update_ssh_flow)
        self.home.trace_add("write", self.ssh_flow_home_changed)
        self.context_changed()
        self.update_ssh_flow()
        self.root.after_idle(self.refresh_ssh_flow_choices)
        self.root.after(80, self.poll)

    def track(self, widget, state="normal"):
        self.widgets.append((widget, state))
        return widget

    def page(self, label):
        frame = self.ttk.Frame(self.tabs, padding=12)
        frame.columnconfigure(1, weight=1)
        self.tabs.add(frame, text=label)
        return frame

    def path_field(self, frame, row, label, variable, kind):
        ttk = self.ttk
        labels = ttk.Label(frame, text=label)
        labels.grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
        entry = self.track(ttk.Entry(frame, textvariable=variable))
        entry.grid(row=row, column=1, sticky="ew", pady=4)
        browse = self.track(ttk.Button(frame, text="浏览…", command=lambda: self.browse(variable, kind)))
        browse.grid(row=row, column=2, padx=(8, 0), pady=4)
        return labels, entry, browse

    def browse(self, variable, kind, *, parent=None):
        details = {"parent": parent if parent is not None else self.root}
        if kind == "directory":
            value = self.dialogs.askdirectory(**details)
        elif kind == "open":
            value = self.dialogs.askopenfilename(filetypes=ZIP_TYPES, **details)
        elif kind in ("open-json", "open-run"):
            if kind == "open-run" and self.home.get().strip():
                from flow53 import RUN_DIRECTORY
                runs = Path(self.home.get()).expanduser() / RUN_DIRECTORY
                if runs.is_dir():
                    details["initialdir"] = str(runs)
            value = self.dialogs.askopenfilename(filetypes=JSON_TYPES, **details)
        else:
            metadata = kind == "save-json"
            extension = ".json" if metadata else ".zip"
            prefix = "SSH-receipt" if metadata else "GPT"
            value = self.dialogs.asksaveasfilename(
                defaultextension=extension, filetypes=JSON_TYPES if metadata else ZIP_TYPES,
                initialfile=f"{prefix}-{gm.stamp()}{extension}", **details,
            )
        if value:
            variable.set(value)

    def ssh_flow_page(self):
        ttk = self.ttk
        page = self.page("迁移到 SSH")
        ttk.Label(page, text="迁移来源").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
        self.track(ttk.Combobox(
            page, textvariable=self.ssh_flow_source, width=23,
            values=(SSH_FLOW_PROJECT, SSH_FLOW_ZIP, SSH_FLOW_RESUME),
        ), "readonly").grid(row=0, column=1, sticky="w")
        self.track(ttk.Button(page, text="刷新项目和主机", command=self.refresh_ssh_flow_choices)).grid(
            row=0, column=2, sticky="e", padx=(8, 0))

        project_label = ttk.Label(page, text="桌面项目")
        project_label.grid(row=1, column=0, sticky="w", padx=(0, 8), pady=4)
        self.ssh_flow_project_select = self.track(
            ttk.Combobox(page, textvariable=self.ssh_flow_project), "readonly")
        self.ssh_flow_project_select.grid(row=1, column=1, columnspan=2, sticky="ew")
        self.ssh_flow_project_fields = project_label, self.ssh_flow_project_select
        self.ssh_flow_bundle_fields = self.path_field(page, 1, "迁移 ZIP", self.ssh_flow_bundle, "open")
        self.ssh_flow_resume_fields = self.path_field(page, 1, "迁移记录 JSON", self.ssh_flow_resume, "open-run")

        host_label = ttk.Label(page, text="SSH 主机别名")
        host_label.grid(row=2, column=0, sticky="w", padx=(0, 8), pady=4)
        self.ssh_flow_host_select = self.track(ttk.Combobox(page, textvariable=self.ssh_flow_host))
        self.ssh_flow_host_select.grid(row=2, column=1, sticky="ew")
        test_connection = self.track(ttk.Button(page, text="测试连接", command=self.run_ssh_test))
        test_connection.grid(row=2, column=2, sticky="e", padx=(8, 0))
        root_label = ttk.Label(page, text="远端目录（可选）")
        root_label.grid(row=3, column=0, sticky="w", padx=(0, 8), pady=4)
        self.ssh_flow_root_select = self.track(ttk.Combobox(page, textvariable=self.ssh_flow_root))
        self.ssh_flow_root_select.grid(row=3, column=1, columnspan=2, sticky="ew")
        self.ssh_flow_target_fields = (host_label, self.ssh_flow_host_select, test_connection,
                                       root_label, self.ssh_flow_root_select)

        ttk.Label(page, textvariable=self.ssh_flow_status, wraplength=575, justify="left").grid(
            row=4, column=0, columnspan=3, sticky="w", pady=(8, 6))
        buttons = ttk.Frame(page)
        buttons.grid(row=5, column=0, columnspan=3, sticky="w")
        self.track(ttk.Button(
            buttons, text="确认并迁移…", command=lambda: self.run_ssh_flow(False),
        )).pack(side="left", padx=(0, 8))
        self.track(ttk.Button(
            buttons, text="仅预检", command=lambda: self.run_ssh_flow(True),
        )).pack(side="left", padx=(0, 8))
        self.ssh_flow_retry = self.track(
            ttk.Button(buttons, text="重试未完成项…", command=self.retry_ssh_flow))
        self.ssh_flow_retry.pack(side="left", padx=(0, 8))
        self.track(ttk.Button(buttons, text="撤销本机关联…", command=self.undo_ssh_flow)).pack(side="left")
        self.track(ttk.Button(page, text="修复已迁移的图片…", command=self.open_ssh_images)).grid(
            row=6, column=0, columnspan=3, sticky="w", pady=(6, 0))

    def open_ssh_images(self):
        if self.busy:
            return
        from image_flow54 import latest_run

        try:
            home = user_path(self.home.get())
            latest = latest_run(Path(home).resolve())
        except (gm.MigrationError, ValueError, OSError) as exc:
            self.error(str(exc))
            return
        SshImageDialog(self, home, latest)

    def ssh_flow_home_changed(self, *_):
        self.ssh_flow_retry_path = ""
        self.ssh_flow_undo_record = ""
        self.ssh_flow_projects = {}
        self.ssh_flow_targets = []
        self.ssh_flow_project_select.configure(values=())
        self.ssh_flow_host_select.configure(values=())
        self.ssh_flow_project.set("")
        self.update_ssh_flow()

    def update_ssh_flow(self, *_):
        self.ssh_flow_review = None
        source = self.ssh_flow_source.get()
        self.set_visible(self.ssh_flow_project_fields, source == SSH_FLOW_PROJECT)
        self.set_visible(self.ssh_flow_bundle_fields, source == SSH_FLOW_ZIP)
        self.set_visible(self.ssh_flow_resume_fields, source == SSH_FLOW_RESUME)
        self.set_visible(self.ssh_flow_target_fields, source != SSH_FLOW_RESUME)
        self.update_ssh_flow_roots()
        self.ssh_flow_status.set(
            "先退出本机 ChatGPT/Codex，再选迁移记录预检。"
            if source == SSH_FLOW_RESUME else
            "测试连接时可保持 Codex 运行。迁移预检前请退出本机 ChatGPT/Codex。远端目录留空时会自动推断。")
        self.update_actions()

    def update_ssh_flow_roots(self):
        alias = self.ssh_flow_host.get().strip()
        paths = sorted({target["remote_root"] for target in self.ssh_flow_targets if target["alias"] == alias})
        self.ssh_flow_root_select.configure(values=paths)

    def refresh_ssh_flow_choices(self):
        if self.busy:
            return
        try:
            home = user_path(self.home.get())
        except (OSError, ValueError) as exc:
            self.error(str(exc))
            return

        def finished(status, result):
            if status != 0:
                self.ssh_flow_status.set("无法刷新项目和主机。请查看日志。SSH 主机别名可以手动输入。")
                return
            choices = result.get("ssh_migrate_choices", {})
            self.ssh_flow_projects = {}
            for entry in choices.get("sources", []):
                name = " ".join(str(entry["name"]).split())
                project_id = entry["id"]
                label = f"{name} · {entry['sessions']} 条会话 [{project_id}]"
                self.ssh_flow_projects[label] = project_id
            projects = tuple(self.ssh_flow_projects)
            self.ssh_flow_project_select.configure(values=projects)
            if self.ssh_flow_project.get() not in projects:
                self.ssh_flow_project.set(projects[0] if len(projects) == 1 else "")
            hosts = choices.get("hosts", [])
            self.ssh_flow_host_select.configure(values=hosts)
            self.ssh_flow_targets = choices.get("targets", [])
            if not self.ssh_flow_host.get() and len(hosts) == 1:
                self.ssh_flow_host.set(hosts[0])
            self.update_ssh_flow_roots()
            if not projects and self.ssh_flow_source.get() == SSH_FLOW_PROJECT:
                self.ssh_flow_status.set("未找到本机桌面项目。仍可测试 SSH 连接，也可选择旧版迁移 ZIP。")

        self.submit(["list-ssh-migrate-choices"], "正在读取本机项目和 SSH 主机", finished, home=home)

    def run_ssh_test(self):
        if self.busy:
            return
        alias = self.ssh_flow_host.get().strip()
        if not alias:
            self.error("请选择或输入 SSH 主机别名。")
            return
        self.ssh_flow_status.set(f"正在测试 {alias} 的 SSH 连接。")

        def finished(status, result):
            connection = result.get("ssh_connection", {})
            if status == 0 and connection.get("ssh_host") == alias:
                warning = "\nOpenSSH 退出码 -1，远端响应已校验。" if connection.get("exit_status_warning") else ""
                self.ssh_flow_status.set(
                    f"测试连接通过  {alias} → {connection['hostname']}\n"
                    f"远端 Python  {connection['python']}。SSH 客户端路径和版本见日志。{warning}")
                return
            self.ssh_flow_review = None
            diagnostic = ssh_connection_diagnostic(result.get("ssh_connection_error", {}))
            self.ssh_flow_status.set(f"{alias} 的 SSH 连接测试失败。\n{diagnostic}")

        self.submit(["ssh-test", f"--ssh-host={alias}"], "正在测试 SSH 连接", finished)

    def ssh_flow_request(self):
        home = user_path(self.home.get())
        source = self.ssh_flow_source.get()
        if source == SSH_FLOW_RESUME:
            return SshFlowRequest(home, resume=user_path(self.ssh_flow_resume.get()))
        alias = self.ssh_flow_host.get().strip()
        if not alias:
            raise ValueError("请选择或输入 SSH 主机别名。")
        remote_root = self.ssh_flow_root.get().strip()
        if source == SSH_FLOW_ZIP:
            return SshFlowRequest(home, bundle=user_path(self.ssh_flow_bundle.get()),
                                  ssh_host=alias, remote_root=remote_root)
        project = self.ssh_flow_projects.get(self.ssh_flow_project.get())
        if not project:
            raise ValueError("请从列表中选择本机桌面项目。若列表为空，请刷新项目和主机。")
        return SshFlowRequest(home, project=project, ssh_host=alias, remote_root=remote_root)

    def run_ssh_flow(self, dry_run):
        if self.busy:
            return
        try:
            request = self.ssh_flow_request()
        except (ValueError, OSError) as exc:
            self.error(str(exc))
            return
        if not dry_run and self.ssh_flow_review and self.ssh_flow_review[0] == request:
            self.confirm_ssh_flow(request, self.ssh_flow_review[1])
            return
        self.ssh_flow_review = None
        self.ssh_flow_status.set("正在预检项目、SSH 连接和远端目录。")

        def finished(status, result):
            if status == 0 and result.get("ssh_migrate_result"):
                self.finish_ssh_flow(status, result)
                return
            plan = result.get("ssh_migrate_plan")
            if status != 0 or not plan or not plan.get("remote_root"):
                connection_error = result.get("ssh_connection_error")
                if connection_error:
                    diagnostic = ssh_connection_diagnostic(connection_error)
                    self.ssh_flow_status.set(f"SSH 连接测试失败，本次未开始传输。\n{diagnostic}")
                elif result.get("ssh_desktop_preflight_error"):
                    self.ssh_flow_status.set(SSH_FLOW_DESKTOP_PREFLIGHT_FAILURE)
                else:
                    self.ssh_flow_status.set("预检未通过。请查看日志中的原因。")
                return
            self.append_log("\n预检结果\n" + ssh_flow_details(plan, request) + "\n")
            if plan.get("blockers"):
                self.ssh_flow_status.set(
                    f"远端目录  {plan['remote_root']}\n"
                    "请关闭日志所列的 Codex 客户端后重新预检。")
                return
            self.ssh_flow_review = request, plan
            self.ssh_flow_status.set(f"远端目录  {plan['remote_root']}\n预检通过。请核对后确认迁移。")
            if not dry_run:
                self.confirm_ssh_flow(request, plan)

        self.submit(request.arguments(dry_run=True), "正在 SSH 预检", finished, home=request.home)

    def confirm_ssh_flow(self, request, plan):
        if self.confirm("确认迁移到 SSH", ssh_flow_details(plan, request), SSH_FLOW_CONFIRMATION):
            self.ssh_flow_review = None
            self.ssh_flow_retry_path = ""
            self.ssh_flow_undo_record = ""
            self.ssh_flow_status.set("正在迁移，请查看日志。")
            self.submit(request.arguments(dry_run=False), "正在迁移到 SSH", self.finish_ssh_flow,
                        home=request.home, expected_plan=plan)

    def finish_ssh_flow(self, status, result):
        data = result.get("ssh_migrate_result", {})
        outcome = data.get("status")
        if outcome == "complete" and status == 0:
            headline = "迁移完成"
        elif outcome == "partial":
            headline = "迁移部分完成"
        else:
            headline = "迁移停止"
        self.ssh_flow_retry_path = data.get("run_path", "") if headline != "迁移完成" else ""
        self.ssh_flow_undo_record = data.get("undo_record") or ""
        if result.get("ssh_desktop_preflight_error"):
            self.ssh_flow_status.set(SSH_FLOW_DESKTOP_PREFLIGHT_FAILURE)
            return
        counts = ssh_flow_counts(data, ("source", "verified", "bound", "missing"))
        connection_error = result.get("ssh_connection_error")
        if connection_error:
            hint = f"SSH 连接测试失败，本次未开始传输。\n{ssh_connection_diagnostic(connection_error)}"
        elif self.ssh_flow_retry_path:
            hint = "可重试未完成项。会话详情和迁移记录见日志。"
            if any(entry.get("status") == "desktop-unbound" for entry in data.get("missing", [])
                   if isinstance(entry, dict)):
                hint = f"待本机关联。{hint}"
        elif headline == "迁移完成":
            hint = "请重开桌面应用并使用原 SSH 主机别名连接，以核对项目和会话。"
        else:
            hint = "详情见日志。"
        self.ssh_flow_status.set("\n".join(filter(None, (headline, counts, hint))))
        details = ssh_flow_details(data)
        summary = data.get("summary")
        guidance = "如需撤销本机侧边栏关联，请点击本页的“撤销本机关联…”。" if self.ssh_flow_undo_record else ""
        self.append_log("\n" + "\n".join(filter(None, (headline, summary, details, guidance))) + "\n")

    def retry_ssh_flow(self):
        if self.busy or not self.ssh_flow_retry_path:
            return
        self.ssh_flow_source.set(SSH_FLOW_RESUME)
        self.ssh_flow_resume.set(self.ssh_flow_retry_path)
        self.run_ssh_flow(False)

    def undo_ssh_flow(self):
        if self.busy:
            return
        try:
            home = user_path(self.home.get())
            record = self.ssh_flow_undo_record
            if not record:
                from desktop53 import BACKUPS
                details = {"parent": self.root, "filetypes": JSON_TYPES}
                backups = Path(home) / BACKUPS
                if backups.is_dir():
                    details["initialdir"] = str(backups)
                record = self.dialogs.askopenfilename(title="选择撤销记录 undo.json", **details)
                if not record:
                    return
            record = user_path(record)
        except (ValueError, OSError) as exc:
            self.error(str(exc))
            return
        args = ["ssh-desktop-undo", f"--record={record}"]

        def finish_undo(status, result):
            if status == 0 and result.get("repair_plan"):
                self.ssh_flow_undo_record = ""
                self.ssh_flow_status.set("已撤销本机关联。请重开桌面应用并核对侧边栏。")
            else:
                self.ssh_flow_status.set("撤销停止。请查看日志。")

        def finish_preview(status, result):
            plan = result.get("repair_plan")
            if status != 0 or not plan:
                self.ssh_flow_status.set("撤销预检未通过。请查看日志。")
                return
            if plan.get("already_undone"):
                self.ssh_flow_undo_record = ""
                self.ssh_flow_status.set("本机已无该记录可撤销的关联。")
                return
            details = ssh_link_summary(home, SSH_UNDO, ["--record", record], plan)
            note = "请完全退出本机 ChatGPT/Codex。远端项目文件和会话保留在服务器上。"
            if self.confirm("撤销本机 SSH 关联", details, note):
                self.submit([*args, "--yes"], "正在撤销本机关联", finish_undo, home=home, expected_plan=plan)
            else:
                self.ssh_flow_status.set("已取消撤销。")

        self.submit([*args, "--dry-run"], "正在预检撤销记录", finish_preview, home=home)

    def export_page(self):
        ttk = self.ttk
        page = self.page("导出")
        page.rowconfigure(1, weight=1)
        self.scan_button = self.track(ttk.Button(page, text="扫描可导出的项目", command=self.scan))
        self.scan_button.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 7))
        listing = ttk.Frame(page)
        listing.grid(row=1, column=0, columnspan=3, sticky="nsew")
        scroll = ttk.Scrollbar(listing, orient="vertical")
        scroll.pack(side="right", fill="y")
        self.projects = ttk.Treeview(listing, columns=("sessions", "roots"), selectmode="extended",
                                     yscrollcommand=scroll.set, height=5)
        self.projects.heading("#0", text="项目")
        self.projects.heading("sessions", text="普通会话")
        self.projects.heading("roots", text="工作目录")
        self.projects.column("#0", width=150, minwidth=100)
        self.projects.column("sessions", width=85, minwidth=80, anchor="center", stretch=False)
        self.projects.column("roots", width=380, minwidth=150)
        scroll.configure(command=self.projects.yview)
        self.projects.pack(fill="both", expand=True)
        self.projects.bind("<<TreeviewSelect>>", self.project_selected)
        self.export_root_widgets = self.path_field(page, 2, "项目文件夹", self.export_root, "directory")
        self.export_files_widget = self.track(ttk.Checkbutton(page, text="仅导出文件", variable=self.export_files))
        self.export_files_widget.grid(row=3, column=1, columnspan=2, sticky="w")
        self.path_field(page, 4, "保存迁移 ZIP", self.export_output, "save")
        self.track(ttk.Button(page, text="确认并导出…", command=self.export)).grid(
            row=5, column=2, sticky="e", pady=(5, 0))

    def import_page(self):
        ttk = self.ttk
        page = self.page("导入")
        self.path_field(page, 0, "迁移 ZIP", self.bundle, "open")
        self.path_field(page, 1, "项目父目录", self.destination, "directory")
        self.import_files_widget = self.track(ttk.Checkbutton(page, text="仅恢复文件", variable=self.import_files))
        self.import_files_widget.grid(row=2, column=1, columnspan=2, sticky="w")
        self.import_note = ttk.Label(page, wraplength=610, justify="left")
        self.import_note.grid(row=3, column=0, columnspan=3, sticky="w", pady=5)
        ttk.Label(page, textvariable=self.import_status, wraplength=610, justify="left").grid(
            row=4, column=0, columnspan=3, sticky="w", pady=5)
        actions = ttk.Frame(page)
        actions.grid(row=5, column=0, columnspan=3, sticky="e", pady=(5, 0))
        self.track(ttk.Button(actions, text="预检迁移包", command=self.preflight)).pack(side="left", padx=(0, 8))
        self.apply_button = self.track(ttk.Button(actions, text="确认并导入…", command=self.apply))
        self.apply_button.pack(side="left")

    def maintenance_page(self):
        ttk = self.ttk
        page = self.page("维护与回滚")
        ttk.Label(page, text="维护操作").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.maintenance_select = self.track(ttk.Combobox(page, textvariable=self.maintenance_action,
                                                          values=list(MAINTENANCE)), "readonly")
        self.maintenance_select.grid(row=0, column=1, columnspan=2, sticky="ew")
        self.repair_bundle_widgets = self.path_field(page, 1, "原迁移 ZIP", self.repair_bundle, "open")
        self.assets_widgets = self.path_field(page, 2, "图片补充包（可选）", self.assets, "open")
        self.assets_output_widgets = self.path_field(page, 2, "保存图片 ZIP", self.assets_output, "save")
        backup_label = ttk.Label(page, text="迁移或修复备份")
        backup_label.grid(row=1, column=0, sticky="w", padx=(0, 8))
        self.backup_select = self.track(ttk.Combobox(page, textvariable=self.backup), "readonly")
        self.backup_select.grid(row=1, column=1, sticky="ew")
        backups_button = self.track(ttk.Button(page, text="刷新列表", command=self.list_backups))
        backups_button.grid(row=1, column=2, padx=(8, 0))
        self.backup_widgets = backup_label, self.backup_select, backups_button
        ttk.Label(page, textvariable=self.maintenance_note, wraplength=610, justify="left").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=9)
        actions = ttk.Frame(page)
        actions.grid(row=4, column=0, columnspan=3, sticky="e")
        self.repair_preview = self.track(ttk.Button(actions, text="预检修复", command=lambda: self.maintain(True)))
        self.repair_preview.pack(side="left", padx=(0, 8))
        self.run_maintenance = self.track(ttk.Button(actions, command=lambda: self.maintain(False)))
        self.run_maintenance.pack(side="left")

    def ssh_page(self):
        page = self.page("SSH 目标")
        ttk = self.ttk
        note = ("请在桌面 SSH 所连接的 Linux 主机运行本页，并使用上方实际 CODEX_HOME。"
                if gm.sys.platform.startswith("linux") else
                "请先 SSH 登录 Linux 目标，在远端运行本工具的终端菜单，或在远端图形桌面使用本页。")
        ttk.Label(page, text=note, wraplength=630, justify="left").grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        ttk.Label(page, text="操作").grid(row=1, column=0, sticky="w")
        self.track(ttk.Combobox(page, textvariable=self.ssh_action, values=[SSH_REPAIR, SSH_IMPORT]),
                   "readonly").grid(row=1, column=1, sticky="w")
        self.ssh_bundle_fields = self.path_field(page, 2, "迁移 ZIP", self.ssh_bundle, "open")
        self.ssh_destination_fields = self.path_field(page, 3, "项目目标父目录", self.ssh_destination, "directory")
        self.ssh_directory_fields = self.path_field(page, 2, "已导入项目根目录", self.ssh_directory, "directory")
        thread_label = ttk.Label(page, text="会话 UUID（选填）")
        thread_label.grid(row=3, column=0, sticky="w", pady=4)
        thread_entry = self.track(ttk.Entry(page, textvariable=self.ssh_threads))
        thread_entry.grid(row=3, column=1, sticky="ew", pady=4)
        self.ssh_thread_fields = (thread_label, thread_entry)
        self.track(ttk.Checkbutton(page, text="注册远端项目并关联已验证会话", variable=self.ssh_register)).grid(
            row=4, column=1, columnspan=2, sticky="w", pady=4)
        ttk.Label(page, textvariable=self.ssh_status, wraplength=630, justify="left").grid(
            row=5, column=0, columnspan=3, sticky="w", pady=4)
        buttons = ttk.Frame(page)
        buttons.grid(row=6, column=0, columnspan=3, sticky="w", pady=4)
        self.ssh_diagnose = self.track(ttk.Button(buttons, text="诊断目标",
                                                 command=self.diagnose_ssh))
        self.ssh_preview = self.track(ttk.Button(buttons, text="预检", command=lambda: self.run_ssh(True)))
        self.ssh_apply = self.track(ttk.Button(buttons, text="确认并执行…", command=lambda: self.run_ssh(False)))
        for button in (self.ssh_diagnose, self.ssh_preview, self.ssh_apply):
            button.pack(side="left", padx=(0, 8))

    def update_ssh(self, *_):
        self.ssh_review = None
        importing = self.ssh_action.get() == SSH_IMPORT
        self.set_visible((*self.ssh_bundle_fields, *self.ssh_destination_fields), importing)
        self.set_visible((*self.ssh_directory_fields, *self.ssh_thread_fields), not importing)
        self.ssh_status.set("请先预检。修复时可用空格分隔多个 UUID，留空会选择该目录下所有受支持的普通会话。")
        self.update_actions()

    def diagnose_ssh(self):
        args = ["ssh-diagnose"]
        if self.ssh_action.get() == SSH_REPAIR and self.ssh_directory.get().strip():
            try:
                args.extend(("--directory", user_path(self.ssh_directory.get())))
            except (ValueError, OSError) as exc:
                self.error(str(exc))
                return
        self.submit(args, "正在诊断 SSH")

    def run_ssh(self, dry_run):
        importing = self.ssh_action.get() == SSH_IMPORT
        try:
            home = user_path(self.home.get())
            if importing:
                args = ["ssh-import", user_path(self.ssh_bundle.get()), "--destination",
                        user_path(self.ssh_destination.get()), "--no-prompt"]
            else:
                from cli_migration import valid_id

                args = ["ssh-repair", "--directory", user_path(self.ssh_directory.get())]
                for tid in self.ssh_threads.get().replace(",", " ").split():
                    if not valid_id(tid):
                        raise ValueError("会话 UUID 格式不正确。")
                    args.extend(("--thread", tid))
            if self.ssh_register.get():
                args.append("--register-projects")
        except (ValueError, OSError) as exc:
            self.error(str(exc))
            return
        request = (home, tuple(args))
        if dry_run:
            self.ssh_review = None

            def finished(status, result):
                plan = result.get("import_plan" if importing else "repair_plan")
                if status == 0 and plan:
                    if importing:
                        summary = import_summary(result)
                    else:
                        lines = [f"主机 {plan['target']['hostname']} · UID {plan['target']['uid']}",
                                 f"CODEX_HOME {plan['home']}"]
                        lines.extend(f"{session['id']}  {session['cwd']}" for session in plan["sessions"])
                        summary = "\n".join(lines)
                    self.ssh_review = (request, plan, summary)
                    self.ssh_status.set("预检通过。请核对日志中的主机、实际目录和会话范围，再确认执行。")
                else:
                    self.ssh_status.set("预检未通过，请查看日志。")
            self.submit([*args, "--dry-run"], "正在预检 SSH 目标", finished, home=home)
            return
        if self.ssh_review is None or self.ssh_review[0] != request:
            self.error("SSH 设置已变化，请重新预检。")
            return
        _, plan, summary = self.ssh_review
        from ssh_migration import INDEX_WARNING

        confirmation = "请先断开桌面 SSH 连接和其他远端 Codex 客户端。" + INDEX_WARNING
        if self.ssh_register.get():
            confirmation += "将使用远端 Codex 的项目协议登记目录并关联已验证会话。"
        if self.confirm("确认 SSH 目标操作", summary, confirmation):
            self.update_ssh()
            self.submit([*args, "--yes"], "正在验证 SSH 目标", home=home, expected_plan=plan)

    def ssh_link_page(self):
        page = self.page("SSH 双端关联")
        ttk = self.ttk
        ttk.Label(page, text="步骤").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.track(ttk.Combobox(page, textvariable=self.ssh_link_action, values=tuple(SSH_LINK_COMMANDS),
                                width=25), "readonly").grid(row=0, column=1, sticky="w")
        ttk.Label(page, textvariable=self.ssh_link_note, wraplength=610, justify="left").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(5, 4))
        directory_fields = self.path_field(page, 2, "Linux 项目目录", self.ssh_link_directory, "directory")
        thread_label = ttk.Label(page, text="会话 UUID")
        thread_label.grid(row=3, column=0, sticky="w", pady=4)
        thread_entry = self.track(ttk.Entry(page, textvariable=self.ssh_link_thread))
        thread_entry.grid(row=3, column=1, columnspan=2, sticky="ew", pady=4)
        host_label = ttk.Label(page, text="桌面 SSH 主机 ID")
        host_label.grid(row=4, column=0, sticky="w", pady=4)
        host_entry = self.track(ttk.Entry(page, textvariable=self.ssh_link_host))
        host_entry.grid(row=4, column=1, columnspan=2, sticky="ew", pady=4)
        mode_label = ttk.Label(page, text="准备模式")
        mode_label.grid(row=5, column=0, sticky="w", pady=4)
        mode_select = self.track(ttk.Combobox(page, textvariable=self.ssh_link_mode,
                                               values=(SSH_COPY, SSH_TRANSFER), width=22), "readonly")
        mode_select.grid(row=5, column=1, sticky="w", pady=4)
        output_fields = self.path_field(page, 6, "保存收据 JSON", self.ssh_link_output, "save-json")
        self.ssh_link_prepare_fields = (*directory_fields, thread_label, thread_entry,
                                        host_label, host_entry, mode_label, mode_select, *output_fields)
        self.ssh_link_receipt_fields = self.path_field(page, 2, "Linux 收据 JSON", self.ssh_link_receipt, "open-json")
        self.ssh_link_record_fields = self.path_field(page, 2, "撤销记录 JSON", self.ssh_link_record, "open-json")
        ttk.Label(page, textvariable=self.ssh_link_status, wraplength=610, justify="left").grid(
            row=7, column=0, columnspan=3, sticky="w", pady=4)
        buttons = ttk.Frame(page)
        buttons.grid(row=8, column=0, columnspan=3, sticky="e", pady=(4, 0))
        self.ssh_link_projects = self.track(ttk.Button(buttons, text="查看本机 SSH 项目和主机 ID",
                                                      command=self.list_ssh_link_projects))
        self.ssh_link_projects.pack(side="left", padx=(0, 8))
        self.ssh_link_preview = self.track(ttk.Button(buttons, text="预检", command=lambda: self.run_ssh_link(True)))
        self.ssh_link_preview.pack(side="left", padx=(0, 8))
        self.ssh_link_apply = self.track(ttk.Button(buttons, text="确认并执行…", command=lambda: self.run_ssh_link(False)))
        self.ssh_link_apply.pack(side="left")

    def ssh_link_platform_note(self, action):
        linux = sys.platform.startswith("linux")
        if action == SSH_PREPARE and not linux:
            return "请 SSH 登录 Linux 目标并运行 ssh-server-prepare，或在该 Linux 主机的图形桌面使用此步骤。"
        if action != SSH_PREPARE and not linux and sys.platform not in ("win32", "darwin"):
            return "请在发起 SSH 连接的 Windows、macOS 或 Linux 桌面电脑上运行此步骤。"
        return ""

    def update_ssh_link(self, *_):
        self.ssh_link_review = None
        action = self.ssh_link_action.get()
        self.set_visible(self.ssh_link_prepare_fields, action == SSH_PREPARE)
        self.set_visible(self.ssh_link_receipt_fields, action == SSH_ASSOCIATE)
        self.set_visible(self.ssh_link_record_fields, action == SSH_UNDO)
        notes = {
            SSH_PREPARE: (
                "在 Linux 端使用桌面 SSH 实际登录的账号。核对上方 CODEX_HOME 和项目绝对路径。"
                "在连接发起电脑查看 SSH 项目，复制实际主机 ID（示例 remote-ssh-discovered:gpu）。"
            ),
            SSH_ASSOCIATE: (
                "将 Linux 收据复制到这台电脑。在桌面应用登记收据中的 SSH 主机与项目绝对路径，"
                "确保侧边栏已有一条同主机的远端项目会话供核验。"
                "完全退出 ChatGPT/Codex 后预检。"
            ),
            SSH_UNDO: "完全退出 ChatGPT/Codex，选择关联时生成的撤销记录。使用关联时的应用数据目录。",
        }
        note = self.ssh_link_platform_note(action) or notes[action]
        if action == SSH_PREPARE and self.ssh_link_mode.get() == SSH_TRANSFER:
            note += "\n" + SSH_TRANSFER_WARNING
        self.ssh_link_note.set(note)
        self.ssh_link_status.set("请先预检，核对日志中的主机、项目路径和会话。")
        self.update_actions()

    def list_ssh_link_projects(self):
        self.submit(["ssh-desktop-projects"], "正在查看本机登记的 SSH 项目")

    def ssh_link_request(self, action):
        home = user_path(self.home.get())
        args = [SSH_LINK_COMMANDS[action]]
        if action == SSH_PREPARE:
            from ssh_receipt import remote_host, thread_id

            directory = self.ssh_link_directory.get().strip()
            if not directory.startswith("/"):
                raise ValueError("请填写 Linux 项目的绝对路径，例如 /home/user/project。")
            tid = self.ssh_link_thread.get().strip().lower()
            if not thread_id(tid):
                raise ValueError("请填写一个完整的会话 UUID，例如 01234567-89ab-4cde-8123-456789abcdef。")
            host = self.ssh_link_host.get().strip()
            if not remote_host(host):
                raise ValueError("请填写桌面 SSH 记录中的实际主机 ID。")
            mode = "transfer" if self.ssh_link_mode.get() == SSH_TRANSFER else "copy"
            args.extend(("--directory", directory, "--thread", tid, f"--host-id={host}",
                         "--receipt", user_path(self.ssh_link_output.get()), "--mode", mode))
        elif action == SSH_ASSOCIATE:
            args.extend(("--receipt", user_path(self.ssh_link_receipt.get())))
        else:
            args.extend(("--record", user_path(self.ssh_link_record.get())))
        return home, tuple(args)

    def run_ssh_link(self, dry_run):
        if self.busy:
            return
        action = self.ssh_link_action.get()
        try:
            platform_note = self.ssh_link_platform_note(action)
            if platform_note:
                raise ValueError(platform_note)
            request = self.ssh_link_request(action)
        except (ValueError, OSError) as exc:
            self.error(str(exc))
            return
        home, args = request
        if dry_run:
            self.ssh_link_review = None
            self.ssh_link_status.set("正在预检，请查看日志。")

            def reviewed(status, result):
                plan = result.get("repair_plan")
                if status == 0 and plan and plan.get("command") == args[0]:
                    self.ssh_link_review = request, plan
                    self.ssh_link_status.set("预检通过。核对日志，再确认执行。")
                else:
                    self.ssh_link_status.set("未取得可执行的预检，详见日志。")

            self.submit([*args, "--dry-run"], "正在预检 SSH 双端关联", reviewed, home=home)
            return
        if self.ssh_link_review is None or self.ssh_link_review[0] != request:
            self.error("SSH 双端关联设置已变化，请重新预检。")
            return
        _, plan = self.ssh_link_review
        details = ssh_link_summary(home, action, args, plan)
        notes = {
            SSH_PREPARE: "保持桌面 SSH 断开并退出其他使用该远端账号的 Codex 客户端。",
            SSH_ASSOCIATE: "保持桌面 ChatGPT/Codex 退出。关联后请重新打开应用并核对项目与会话。",
            SSH_UNDO: "保持桌面 ChatGPT/Codex 退出。执行后请重新打开应用并核对侧边栏。",
        }
        note = notes[action]
        if (action == SSH_PREPARE and args[-1] == "transfer") or (
            action == SSH_ASSOCIATE and plan.get("mode") == "transfer"
        ):
            note += "\n" + SSH_TRANSFER_WARNING
        if self.confirm(action, details, note):
            self.ssh_link_review = None
            self.ssh_link_status.set("正在执行，请查看日志。")
            self.submit([*args, "--yes"], "正在执行 SSH 双端关联",
                        lambda status, result: self.finish_ssh_link(action, args, status, result),
                        home=home, expected_plan=plan)

    def finish_ssh_link(self, action, args, status, result):
        if status != 0:
            self.ssh_link_status.set("操作停止。请查阅日志中的验证结果和文件位置。")
            return
        if action == SSH_PREPARE:
            if not result.get("ssh_receipt"):
                self.ssh_link_status.set("未取得已生成的收据信息。请查看日志。")
                return
            receipt = result.get("repair_plan", {}).get("receipt") or args[args.index("--receipt") + 1]
            self.ssh_link_status.set("请将此收据复制到发起 SSH 连接的电脑，再执行步骤 2。")
            self.append_log(f"Linux 收据 JSON  {receipt}\n")
        elif action == SSH_ASSOCIATE:
            record = result.get("ssh_desktop_record")
            if record:
                self.ssh_link_record.set(record)
                self.ssh_link_status.set("已填写撤销记录路径。请重开桌面应用，连接同一 SSH 主机并核对项目与会话。")
                self.append_log(f"撤销记录 JSON  {record}\n")
            elif result.get("repair_plan", {}).get("already_applied"):
                self.ssh_link_status.set("关联已存在。请重开桌面应用并核对项目与会话。")
            else:
                self.ssh_link_status.set("未取得撤销记录路径。请查看日志中的关联结果。")
        else:
            self.ssh_link_status.set("请重开桌面应用并核对侧边栏。")

    def set_visible(self, widgets, visible):
        for widget in widgets:
            if visible:
                widget.grid()
            else:
                widget.grid_remove()

    def context_changed(self, *_):
        cli = self.mode.get() == CLI
        self.projects.configure(selectmode="browse" if cli else "extended")
        self.scan_button.configure(text="查看 CLI 工作目录" if cli else "扫描可导出的项目")
        self.projects.heading("#0", text="目录" if cli else "项目")
        self.set_visible((*self.export_root_widgets, self.export_files_widget, self.import_files_widget), cli)
        self.import_note.configure(text=(
            "接受桌面迁移包和 CLI 迁移包。导入的普通会话可通过终端续聊。桌面侧边栏需使用桌面项目模式恢复。"
            if cli else "桌面迁移包会使用各项目的实际目标目录。托管项目使用应用目录中的指定位置。CLI 迁移包请选择 CLI 目录模式。"
        ))
        self.entries = []
        self.projects.delete(*self.projects.get_children())
        self.clear_backups()
        self.invalidate_import()
        self.update_maintenance()
        self.update_ssh()
        self.update_ssh_link()

    def invalidate_import(self, *_):
        self.reviewed = None
        self.import_status.set("运行预检以核对来源、实际目标目录和兼容性。")
        self.update_actions()

    def invalidate_maintenance(self, *_):
        self.maintenance_review = None
        self.update_actions()

    def clear_backups(self):
        self.backups = []
        self.backup_select.configure(values=())
        self.backup.set("")

    def update_maintenance(self, *_):
        action = MAINTENANCE[self.maintenance_action.get()]
        self.set_visible(self.repair_bundle_widgets, action in ("repair-paths", "export-images"))
        self.set_visible(self.assets_widgets, action == "repair-paths")
        self.set_visible(self.assets_output_widgets, action == "export-images")
        self.set_visible(self.backup_widgets, action == "rollback")
        if action in ("repair-paths", "repair-sidebar"):
            self.repair_preview.pack(side="left", before=self.run_maintenance, padx=(0, 8))
        else:
            self.repair_preview.pack_forget()
        self.run_maintenance.configure(text="运行诊断" if action == "diagnose" else "确认并执行…")
        notes = {
            "diagnose": ("检查 CLI 会话目录和应用数据布局。" if self.mode.get() == CLI
                         else "检查桌面数据库、独立快照及侧边栏结构。"),
            "repair-sidebar": self.sidebar_note(),
            "repair-paths": "使用此前导入的原包修复结构化路径。可同时补充源电脑上生成的图片。",
            "export-images": "在源电脑从原迁移 ZIP 提取它引用的历史生成图片，保存为单独的补充包。",
            "rollback": "刷新列表并选中备份。项目文件将保留。后续会话或索引若已变化，CLI 回滚可能停止。",
        }
        self.maintenance_note.set(notes[action])
        self.invalidate_maintenance()

    def update_actions(self):
        if not hasattr(self, "run_maintenance"):
            return
        for widget, enabled in self.widgets:
            widget.configure(state="disabled" if self.busy else enabled)
        if self.busy or not self.reviewed:
            self.apply_button.configure(state="disabled")
        if not self.ssh_flow_retry_path:
            self.ssh_flow_retry.configure(state="disabled")
        action = MAINTENANCE[self.maintenance_action.get()]
        desktop_only = self.mode.get() == CLI and action in ("repair-sidebar", "repair-paths")
        if desktop_only:
            self.repair_preview.configure(state="disabled")
        if (desktop_only or (action == "rollback" and not self.backup.get())
                or (action in ("repair-sidebar", "repair-paths") and not self.maintenance_review)):
            self.run_maintenance.configure(state="disabled")
        if not gm.sys.platform.startswith("linux"):
            for button in (self.ssh_diagnose, self.ssh_preview, self.ssh_apply):
                button.configure(state="disabled")
        elif not self.ssh_review:
            self.ssh_apply.configure(state="disabled")
        link_unavailable = self.ssh_link_platform_note(self.ssh_link_action.get())
        if self.ssh_link_platform_note(SSH_ASSOCIATE):
            self.ssh_link_projects.configure(state="disabled")
        if link_unavailable:
            self.ssh_link_preview.configure(state="disabled")
        if link_unavailable or not self.ssh_link_review:
            self.ssh_link_apply.configure(state="disabled")

    def scan(self):
        command = "cli-scan" if self.mode.get() == CLI else "scan"
        self.entries = []
        self.projects.delete(*self.projects.get_children())
        if MAINTENANCE[self.maintenance_action.get()] == "repair-sidebar":
            self.update_maintenance()
        self.submit([command], "正在扫描", self.finish_scan)

    def finish_scan(self, status, result):
        if status != 0:
            return
        if self.mode.get() == CLI:
            self.entries = result.get("directories", [])
            for index, entry in enumerate(self.entries):
                name = Path(entry["path"]).name or entry["path"]
                path = entry["path"] + ("" if entry["exists"] else " [目录不存在]")
                self.projects.insert("", "end", iid=str(index), text=name, values=(entry["sessions"], path))
        else:
            self.entries = result.get("projects", [])
            for index, entry in enumerate(self.entries):
                paths = [r["path"] + ("" if r["exists"] else " [目录不存在]") for r in entry["roots"]]
                self.projects.insert("", "end", iid=str(index), text=entry["name"],
                                     values=(entry["sessions"], "；".join(paths)))

    def project_selected(self, _event):
        selected = self.selected_projects()
        if self.busy:
            return
        if self.mode.get() == CLI and selected:
            self.export_root.set(selected[-1]["path"])
        if MAINTENANCE[self.maintenance_action.get()] == "repair-sidebar":
            self.update_maintenance()

    def selected_projects(self):
        return [self.entries[int(index)] for index in self.projects.selection()]

    def sidebar_note(self):
        selected = self.selected_projects() if self.mode.get() == DESKTOP else []
        if not selected:
            return "请在桌面项目模式下打开导出页，扫描并选中要修复的项目。"
        return "修复项目来自导出页当前选择。已选：" + "、".join(item["name"] for item in selected)

    def export(self):
        try:
            output = user_path(self.export_output.get())
            home = user_path(self.home.get())
            if self.mode.get() == CLI:
                source = user_path(self.export_root.get())
                args = ["cli-export", "--directory", source]
                if self.export_files.get():
                    args.append("--files-only")
            else:
                selected = self.selected_projects()
                if not selected:
                    raise ValueError("请扫描并选择至少一个桌面项目。")
                source = "\n".join(f"{item['name']} · "
                                   + "；".join(root["path"] for root in item["roots"]) for item in selected)
                args = ["export"]
                for item in selected:
                    args.append("--project=" + item["id"])
        except (ValueError, OSError) as exc:
            self.error(str(exc))
            return
        contents = "项目文件" if self.mode.get() == CLI and self.export_files.get() else "项目文件和本地会话"
        if self.confirm("确认导出", f"来源应用数据目录\n{home}\n\n导出来源\n{source}\n\n保存到\n{output}",
                        f"ZIP 包含{contents}，可能有敏感内容。请完全退出 ChatGPT/Codex，仅在可信设备间传输。"):
            self.submit([*args, "--output", output, "--yes"], "正在导出", home=home)

    def import_request(self):
        mode = self.mode.get()
        return ImportRequest(mode, user_path(self.home.get()), user_path(self.bundle.get()),
                             user_path(self.destination.get()), mode == CLI and self.import_files.get())

    def preflight(self):
        try:
            request = self.import_request()
        except (ValueError, OSError) as exc:
            self.error(str(exc))
            return
        self.invalidate_import()
        self.import_status.set("正在预检。")

        def finished(status, result):
            self.reviewed = ReviewedImport.from_result(request, status, result)
            summary = import_summary(result)
            if summary:
                self.append_log("\n" + summary + "\n")
            if self.reviewed:
                self.import_status.set("预检通过。请核对日志中的来源、实际目标目录和缺失提示，再确认导入。")
            elif status == 0 and result.get("optional_losses"):
                self.import_status.set("目标版本缺少部分附属元数据字段，须在终端中查看报告并单独确认。")
                self.append_log("\n若接受上述差异，请在终端打开迁移菜单，按提示单独确认。\n"
                                + terminal_command() + "\n")
            else:
                self.import_status.set("预检未通过。请查看日志并解决冲突后重新预检。")
        self.submit(request.arguments(dry_run=True), "正在预检导入", finished, home=request.home)

    def apply(self):
        try:
            request = self.import_request()
        except (ValueError, OSError) as exc:
            self.error(str(exc))
            return
        review = self.reviewed
        if review is None or request != review.request:
            self.invalidate_import()
            self.error("导入设置已变化，请重新预检。")
            return
        note = ("请完全退出 ChatGPT/Codex，并核对目标账号和工作区与来源相同。原有应用数据会备份。")
        if request.files_only:
            note += "\n只恢复所选项目文件。会话、索引和生成图片均不导入。"
        elif request.mode == CLI:
            note += "\nCLI 导入产生文件和可续聊的日志，桌面侧边栏请使用桌面项目模式。"
        if self.confirm("确认导入", review.summary, note):
            self.invalidate_import()
            self.submit(request.arguments(dry_run=False), "正在导入", home=request.home,
                        expected_plan=review.plan)

    def list_backups(self):
        self.clear_backups()

        def finished(status, result):
            if status != 0:
                return
            self.backups = result.get("backups", [])
            self.backup_select.configure(values=[entry["label"] for entry in self.backups])
            if self.backups:
                self.append_log(f"当前应用数据目录有 {len(self.backups)} 个可供选择的备份。\n")
            else:
                self.append_log("当前应用数据目录没有可回滚的备份。\n")

        self.submit(["list-backups"], "正在刷新备份列表", finished)

    def maintain(self, dry_run):
        action = MAINTENANCE[self.maintenance_action.get()]
        try:
            home = user_path(self.home.get())
            args = [action]
            if action == "diagnose":
                self.submit(["cli-scan" if self.mode.get() == CLI else "diagnose"], "正在诊断", home=home)
                return
            if action == "rollback":
                chosen = next((entry for entry in self.backups if entry["label"] == self.backup.get()), None)
                if chosen is None:
                    raise ValueError("请刷新并选择备份。")
                args += ["--backup", chosen["path"]]
                details = f"{chosen['label']}\n{chosen['path']}"
                note = ("请完全退出 ChatGPT/Codex。项目文件会保留。迁移后新增聊天可能暂时不再显示，当前应用数据会保存到另一处备份。"
                        "如果 CLI 数据库、日志或索引在迁移后发生变化，回滚会停止。")
            elif action == "repair-sidebar":
                selected = self.selected_projects()
                if not selected:
                    raise ValueError("请先在桌面项目的导出页扫描并选中要修复的项目。")
                args += ["--project=" + item["id"] for item in selected]
                details = "\n".join(f"{item['name']} · {item['id']}" for item in selected)
                note = "请完全退出 ChatGPT/Codex。原侧边栏数据库会备份。"
            else:
                bundle = user_path(self.repair_bundle.get())
                args.append(bundle)
                details = f"原包  {bundle}"
                if action == "export-images":
                    output = user_path(self.assets_output.get())
                    args += ["--output", output]
                    details += f"\n图片补充包  {output}"
                    note = "从当前应用数据提取原迁移包引用的本地生成图片。图片可能包含敏感内容。"
                else:
                    args.append("--no-prompt")
                    if self.assets.get().strip():
                        assets = user_path(self.assets.get())
                        args += ["--assets", assets]
                        details += f"\n图片补充包  {assets}"
                    note = "请完全退出 ChatGPT/Codex。被改写的数据库和会话日志会备份。"
        except (ValueError, OSError) as exc:
            self.error(str(exc))
            return
        review = home, tuple(args)
        if dry_run:
            self.maintenance_review = None

            def finished(status, result):
                plan = result.get("repair_plan")
                if status == 0 and plan:
                    self.maintenance_review = review, plan

            self.submit([*args, "--dry-run"], "正在预检修复", finished, home=home)
            return
        plan = None
        if action in ("repair-sidebar", "repair-paths"):
            if not self.maintenance_review or self.maintenance_review[0] != review:
                self.error("修复设置已变化，请重新预检。")
                return
            plan = self.maintenance_review[1]
            if action == "repair-sidebar":
                details = "\n".join(f"{p['name']} · {p['id']}\n" + "\n".join(p["roots"]) for p in plan["projects"])
            else:
                details += "\n\n将更新的本地文件\n" + ("\n".join(plan["affected_files"]) or "没有需要更新的文件")
        if self.confirm(self.maintenance_action.get(), f"应用数据目录\n{home}\n\n{details}", note):
            self.maintenance_review = None
            callback = (lambda *_: self.clear_backups()) if action == "rollback" else None
            self.submit([*args, "--yes"], "正在执行维护", callback, home=home, expected_plan=plan)

    def confirm(self, title, message, note):
        # Native message boxes give long lists very little room and may clip them.
        # A scrollable confirmation lets the reader verify every destination.
        dialog = self.tk.Toplevel(self.root)
        dialog.title(title)
        dialog.transient(self.root)
        dialog.geometry("610x375")
        dialog.minsize(430, 300)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)
        frame = self.ttk.Frame(dialog, padding=12)
        frame.grid(sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        details = self.tk.Text(frame, height=10, width=68, wrap="word")
        scrollbar = self.ttk.Scrollbar(frame, orient="vertical", command=details.yview)
        details.configure(yscrollcommand=scrollbar.set)
        details.insert("1.0", message)
        details.configure(state="disabled")
        details.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.ttk.Label(frame, text=note, wraplength=395, justify="left").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=8)
        controls = self.ttk.Frame(frame)
        controls.grid(row=2, column=0, columnspan=2, sticky="e")
        confirmed = False

        def accept():
            nonlocal confirmed
            confirmed = True
            dialog.destroy()

        cancel = self.ttk.Button(controls, text="取消", command=dialog.destroy)
        cancel.pack(side="left", padx=(0, 8))
        self.ttk.Button(controls, text="确认执行", command=accept).pack(side="left")
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.wait_visibility()
        dialog.grab_set()
        cancel.focus_set()
        self.root.wait_window(dialog)
        return confirmed

    def error(self, message):
        self.alerts.showerror("检查输入", message, parent=self.root)

    def submit(self, arguments, title, callback=None, *, home=None, expected_plan=None):
        if self.busy:
            return
        if arguments[0] != "ssh-test":
            try:
                home = home or user_path(self.home.get())
            except (ValueError, OSError) as exc:
                self.error(str(exc))
                return
        self.busy = True
        self.callback = callback
        self.update_actions()
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self.status.set(title + "…")
        self.progress.start(12)
        threading.Thread(target=run_engine, args=(home, arguments, self.messages, expected_plan)).start()

    def poll(self):
        lines = []
        # Limit each pass so a large log cannot monopolize the Tk event loop.
        for _ in range(250):
            try:
                kind, payload = self.messages.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                lines.append(payload)
                continue
            self.append_log("".join(lines))
            lines.clear()
            status, result = payload
            self.busy = False
            self.progress.stop()
            self.status.set("操作完成" if status == 0 else f"操作停止（退出码 {status}）。请查看日志。")
            callback, self.callback = self.callback, None
            if callback:
                callback(status, result)
            self.update_actions()
        self.append_log("".join(lines))
        self.root.after(80, self.poll)

    def append_log(self, text):
        if text:
            self.log.configure(state="normal")
            # Tcl/Tk 8.5 rejects some Unicode strings containing surrogates.
            self.log.insert("end", text.encode("utf-8", "replace").decode("utf-8"))
            self.log.configure(state="disabled")
            self.log.see("end")

    def copy_log(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.log.get("1.0", "end-1c"))

    def close(self):
        if self.busy:
            self.status.set("操作正在运行。请等待完成后关闭窗口。")
        else:
            self.root.destroy()


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) == 3 and arguments[0] == "--engine-worker":
        return engine_worker(*arguments[1:])
    if sys.version_info < (3, 9):
        print("需要 Python 3.9 或以上。", file=sys.stderr)
        return 1
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk
    except ImportError as exc:
        print(f"当前 Python 缺少 Tkinter，无法打开窗口（{exc}）。\n终端模式：\n{terminal_command()}",
              file=sys.stderr)
        return 1
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"无法打开图形窗口（{exc}）。\n终端模式：\n{terminal_command()}", file=sys.stderr)
        return 1
    MigrationWindow(root, tk, ttk, filedialog, messagebox, scrolledtext.ScrolledText)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
