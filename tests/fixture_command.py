"""Isolate subprocess tests from the developer's running Codex instance."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def cli_command(home):
    normal = [sys.executable, '-B', str(ROOT / 'gpt_migrate.py')]
    sandbox = Path.home().resolve()
    if not (sys.platform == 'linux' and sandbox.name.startswith('codex-migrate-test-')
            and Path(home).resolve().is_relative_to(sandbox / 'tmp')
            and os.environ.get('TMPDIR') == str(sandbox / 'tmp')):
        return normal
    # Use the real process detector against the empty, synthetic proc directory.
    # The detector itself is exercised with synthetic PIDs by test_cli.
    code = """from pathlib import Path
from functools import partial
import gpt_migrate as gm
gm.linux_app_processes = partial(gm.linux_app_processes, proc=Path.home() / 'proc')
raise SystemExit(gm.main())"""
    return [sys.executable, '-B', '-c', code]
