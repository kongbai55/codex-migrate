#!/usr/bin/env python3
"""Headless GUI workflow checks using disposable synthetic data."""
import contextlib
import io
import json
import os
import queue
import sqlite3
import sys
import tempfile
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import gpt_migrate as gm
import gpt_migrate_gui as gui
from test_linux_desktop import create_source, create_target, snapshot


def worker(home, *args, expected_plan=None, ok=True):
    output = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        request, result = Path(tmp) / "request.json", Path(tmp) / "result.json"
        request.write_text(json.dumps({
            "home": str(home), "arguments": [str(arg) for arg in args], "expected_plan": expected_plan,
        }), encoding="utf-8")
        # Only synthetic application directories are used. The test does not
        # require the user's running apps to be closed.
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), patch.object(gm, "local_process_check"):
            status = gui.engine_worker(request, result)
        assert (status == 0) == ok, output.getvalue()
        return status, json.loads(result.read_text(encoding="utf-8")), output.getvalue()


def main():
    with tempfile.TemporaryDirectory(prefix="gpt-gui-test-") as tmp:
        base = Path(tmp).resolve()
        source, root, _, _ = create_source(base)
        target = create_target(base, "desktop")
        logs = queue.Queue()
        # Real child-process and structured-result protocol.
        gui.run_engine(str(source), ["scan"], logs)
        messages = list(logs.queue)
        assert messages[-1][0] == "done" and messages[-1][1][0] == 0, messages
        assert messages[-1][1][1]["projects"][0]["roots"][0]["path"] == str(root)
        with sqlite3.connect(source / gm.STATE) as connection:
            connection.execute("UPDATE projects SET name=? WHERE id='p1'", ('项目\n{"exit":0}',))
            connection.execute("INSERT INTO projects VALUES('all','同名项目','{}',1,1,1)")
            connection.execute("INSERT INTO project_roots VALUES('all',0,?)", (str(root),))
        desktop_zip = base / "desktop.zip"
        worker(source, "export", "--project=p1", "--output", desktop_zip, "--yes")
        # An ID that happens to be a reserved CLI selector is selected exactly.
        exact_zip = base / "exact.zip"
        worker(source, "export", "--project=all", "--output", exact_zip, "--yes")
        with zipfile.ZipFile(exact_zip) as archive:
            state = json.loads(archive.read("migration/state.json"))
            assert [project["id"] for project in state["projects"]] == ["all"]

        before = snapshot(target)
        dest = base / "restored"
        request = gui.ImportRequest(gui.DESKTOP, str(target), str(desktop_zip), str(dest))
        status, result, _ = worker(target, *request.arguments(dry_run=True))
        review = gui.ReviewedImport.from_result(request, status, result)
        assert review is not None and str(dest) in review.summary
        assert gui.ReviewedImport.from_result(request, 1, result) is None
        assert gui.ReviewedImport.from_result(request, 0, dict(result, optional_losses=["synthetic"])) is None
        assert before == snapshot(target) and not dest.exists()

        _, _, log = worker(target, *request.arguments(dry_run=False), ok=False)
        assert "预检" in log
        _, _, log = worker(target, *replace(request, destination=str(base / "changed")).arguments(dry_run=False),
                           expected_plan=review.plan, ok=False)
        assert "预检后已变化" in log
        for files_only in (False, True):
            changed = replace(request, mode=gui.CLI, files_only=files_only)
            _, _, log = worker(target, *changed.arguments(dry_run=False), expected_plan=review.plan, ok=False)
            assert "预检后已变化" in log

        original_zip = desktop_zip.read_bytes()
        with zipfile.ZipFile(desktop_zip, "a") as archive:
            archive.comment = b"changed after review"
        _, _, log = worker(target, *request.arguments(dry_run=False), expected_plan=review.plan, ok=False)
        assert "预检后已变化" in log
        desktop_zip.write_bytes(original_zip)
        root_target = Path(review.plan["roots"][0]["target"])
        root_target.mkdir(parents=True)
        (root_target / "conflict.txt").touch()
        _, _, log = worker(target, *request.arguments(dry_run=False), expected_plan=review.plan, ok=False)
        assert "目标项目目录非空" in log and before == snapshot(target)
        (root_target / "conflict.txt").unlink()

        worker(target, *request.arguments(dry_run=False), expected_plan=review.plan)
        assert (root_target / "run.sh").is_file()
        _, side, _ = worker(target, "repair-sidebar", "--project=p1", "--dry-run")
        side_plan = side["repair_plan"]
        assert [item["id"] for item in side_plan["projects"]] == ["p1"]
        _, _, log = worker(target, "repair-sidebar", "--project=existing", "--yes",
                           expected_plan=side_plan, ok=False)
        assert "自预检后已变化" in log
        _, paths, _ = worker(target, "repair-paths", desktop_zip, "--dry-run", "--no-prompt")
        with zipfile.ZipFile(desktop_zip, "a") as archive:
            archive.comment = b"changed repair source after review"
        _, _, log = worker(target, "repair-paths", desktop_zip, "--no-prompt", "--yes",
                           expected_plan=paths["repair_plan"], ok=False)
        assert "自预检后已变化" in log
        desktop_zip.write_bytes(original_zip)

        _, result, _ = worker(target, "list-backups")
        assert len(result["backups"]) == 1 and "桌面导入" in result["backups"][0]["label"]
        worker(target, "rollback", "--backup", result["backups"][0]["path"], "--yes")
        assert before == snapshot(target) and (root_target / "run.sh").is_file()
        _, result, _ = worker(target, "list-backups")
        assert result["backups"] == []

        cli_zip = base / "cli.zip"
        worker(source, "cli-export", "--directory", root, "--output", cli_zip, "--yes")
        _, dirs, _ = worker(source, "cli-scan")
        assert dirs["directories"][0]["path"] == str(root / "nested")
        cli_home = base / "cli-home"
        cli_home.mkdir()
        cli_request = gui.ImportRequest(gui.CLI, str(cli_home), str(cli_zip), str(base / "cli-dest"))
        _, _, log = worker(cli_home, *replace(cli_request, mode=gui.DESKTOP).arguments(dry_run=True), ok=False)
        assert "CLI 专用迁移包" in log
        status, cli_result, _ = worker(cli_home, *cli_request.arguments(dry_run=True))
        cli_review = gui.ReviewedImport.from_result(cli_request, status, cli_result)
        assert cli_review is not None and "可恢复 CLI 会话" in cli_review.summary

        files_request = replace(cli_request, files_only=True)
        _, _, log = worker(cli_home, *files_request.arguments(dry_run=False), expected_plan=cli_review.plan, ok=False)
        assert "预检后已变化" in log
        status, result, _ = worker(cli_home, *files_request.arguments(dry_run=True))
        files_review = gui.ReviewedImport.from_result(files_request, status, result)
        assert "只恢复项目文件" in files_review.summary
        worker(cli_home, *files_request.arguments(dry_run=False), expected_plan=files_review.plan)
        assert (Path(files_request.destination) / root.name / "run.sh").is_file()
        assert not (cli_home / gm.INDEX).exists() and not (cli_home / "sessions").exists()

        cwd = Path.cwd()
        try:
            os.chdir(base)
            assert gui.user_path("relative source.zip") == str(base / "relative source.zip")
        finally:
            os.chdir(cwd)
    with patch.dict(sys.modules, {"tkinter": None}), contextlib.redirect_stderr(io.StringIO()) as stderr:
        assert gui.main([]) == 1
    assert "gpt_migrate.py" in stderr.getvalue()
    print("GUI WORKER, DESKTOP/CLI PREFLIGHT, EXACT IDS, FILES ONLY, ROLLBACK, AND TK FALLBACK PASSED")


if __name__ == "__main__":
    main()
