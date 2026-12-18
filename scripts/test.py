"""Run both script-style regressions and unittest files with disposable homes."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    if not sys.platform.startswith('linux'):
        raise SystemExit('Run the full regression suite on Linux. Portable checks: python scripts/check.py')
    failures = []
    tests = sorted((ROOT / 'tests').glob('test_*.py'))
    for test in tests:
        with tempfile.TemporaryDirectory(prefix='codex-migrate-test-') as tmp:
            home = Path(tmp).resolve()
            (home / 'proc').mkdir()
            (home / 'tmp').mkdir()
            env = dict(os.environ, HOME=str(home), TMPDIR=str(home / 'tmp'), CODEX_HOME=str(home / '.codex'),
                       XDG_CONFIG_HOME=str(home / 'config'), XDG_DATA_HOME=str(home / 'data'),
                       PYTHONPATH=str(ROOT), PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1')
            for key in ('PYTHONOPTIMIZE', 'CODEX_SQLITE_HOME', 'OPENAI_API_KEY',
                        'CODEX_API_KEY', 'SSH_AUTH_SOCK', 'GITHUB_TOKEN', 'GH_TOKEN'):
                env.pop(key, None)
            try:
                run = subprocess.run([sys.executable, '-B', str(test)], cwd=ROOT, env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     encoding='utf-8', errors='replace', timeout=180)
            except subprocess.TimeoutExpired:
                print('TIMEOUT', test.name)
                failures.append(test.name)
                continue
            if run.returncode:
                print('FAIL', test.name, run.stdout[-2800:])
                failures.append(test.name)
            else:
                print('PASS', test.name, ' '.join(line for line in run.stdout.splitlines()
                                                  if line.startswith(('Ran ', 'OK (skipped'))), flush=True)
    if failures or not tests:
        raise SystemExit('Failed tests or missing test files: ' + ', '.join(failures))
    print(f'Passed {len(tests)} test files.')


if __name__ == '__main__':
    main()
