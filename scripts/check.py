"""Portable release checks. No real desktop, SSH connection or profile required."""
import ast
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from build import ROOT, VERSION, FILES, MODULES, LAUNCHERS, read_source


def check(ok, message):
    if not ok:
        raise ValueError(message)


def main():
    for name in FILES:
        read_source(name)
    license_text = read_source('LICENSE').decode('utf-8')
    for term in ('Codex Migrate Noncommercial License 1.0', '禁止商业使用', 'Commercial use is prohibited'):
        check(term in license_text, 'Missing noncommercial license terms')
    for path, label in [('README.md', '[仅限非商业使用](LICENSE)'),
                        ('README.en.md', '[Noncommercial use only](LICENSE)')]:
        check(label in read_source(path).decode('utf-8'), f'Check license notice in {path}')
    check(set(MODULES) == {p.stem for p in ROOT.glob('*.py')}, 'Review release module list')
    for folder in (ROOT, ROOT / 'scripts', ROOT / 'tests'):
        for path in folder.glob('*.py'):
            source = path.read_text(encoding='utf-8')
            ast.parse(source, filename=str(path), feature_version=(3, 9))
            compile(source, str(path), 'exec')
    for name in LAUNCHERS:
        raw = (ROOT / name).read_bytes()
        if name.endswith('.bat'):
            check(b'\r\n' in raw and b'\n' not in raw.replace(b'\r\n', b''), name + ' needs CRLF')
        else:
            check(b'\r' not in raw and raw.startswith(b'#!'), name + ' needs LF and shebang')
            shell = 'zsh' if name.endswith('.command') else 'sh'
            if os.name == 'posix' and shutil.which(shell):
                subprocess.run([shell, '-n', name], cwd=ROOT, check=True)
    ET.parse(ROOT / 'docs/banner.svg')
    for name in FILES:
        if not name.endswith('.md'):
            continue
        path = ROOT / name
        text = path.read_text(encoding='utf-8')
        if name.startswith('README') or name == 'CHANGELOG.md':
            check(VERSION in text, f'Stale version in {name}')
        for link in re.findall(r'\]\(([^)\s]+)\)', text):
            if link.startswith(('https://', 'http://')):
                continue
            part, _, anchor = link.partition('#')
            target = (path.parent / part).resolve() if part else path
            check(target.is_relative_to(ROOT) and target.is_file(), f'{name}: broken link {link}')
            if anchor:
                check(f'id="{anchor}"' in target.read_text(encoding='utf-8'), f'{name}: missing {link}')
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, HOME=tmp, USERPROFILE=tmp, CODEX_HOME=str(Path(tmp) / 'profile'),
                   PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1')
        def run(*args):
            return subprocess.check_output([sys.executable, '-B', *args], cwd=ROOT, env=env,
                                           encoding='utf-8')
        check(run('gpt_migrate.py', '--version').strip() == VERSION, 'Version mismatch')
        run('-c', 'import gpt_migrate_gui, transport53')
        for command in ('scan', 'export', 'import', 'cli-scan', 'cli-export', 'cli-import',
                        'ssh-test', 'ssh-migrate', 'ssh-images', 'rollback'):
            check(command in run('gpt_migrate.py', command, '--help'), f'CLI: {command}')
        check(not (Path(tmp) / 'profile').exists(), 'Help touched a profile')
    print(f'OK: v{VERSION}, docs, {len(LAUNCHERS)} launchers, GUI imports and CLI help')


if __name__ == '__main__':
    main()
