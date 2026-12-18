"""Build and verify a portable source archive from an explicit file list."""
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MODULES = """
cli_migration desktop53 flow53 gpt_migrate gpt_migrate_gui history53
image_flow54 image_patch54 image_remote54 images54 path_repair remote53
ssh_app_server ssh_desktop ssh_diagnostics ssh_migration ssh_receipt
ssh_server_prepare transport53
""".split()
LAUNCHERS = ['启动_' + kind + name for name in ('Linux.sh', 'Mac.command', 'Windows.bat')
             for kind in ('', 'GUI_')]
DOCS = ['LICENSE', 'README.md', 'README.en.md', 'SECURITY.md', 'CONTRIBUTING.md',
        'CHANGELOG.md', 'docs/guide.zh-CN.md', 'docs/banner.svg', 'docs/release.md']
FILES = sorted(DOCS + LAUNCHERS + [name + '.py' for name in MODULES] +
               ['scripts/build.py', 'scripts/check.py'])
VERSION = re.search(r"""^VERSION\s*=\s*['"](\d+\.\d+\.\d+)['"]""",
                    (ROOT / 'gpt_migrate.py').read_text(encoding='utf-8'), re.M).group(1)


def read_source(name):
    path = ROOT / name
    if not path.is_file() or path.resolve() != path:
        raise ValueError(f'Invalid release input: {name}')
    content = path.read_bytes().replace(b'\r\n', b'\n')
    return content.replace(b'\n', b'\r\n') if name.endswith('.bat') else content


def build():
    dist = ROOT / 'dist'
    if dist.resolve() != dist:
        raise ValueError('Refusing redirected dist/')
    dist.mkdir(exist_ok=True)
    name = f'codex-migrate-v{VERSION}'
    with tempfile.TemporaryDirectory(dir=dist) as tmp:
        base = Path(tmp)
        path = base / (name + '.zip')
        with zipfile.ZipFile(path, 'x') as archive:
            for item in FILES:
                data = read_source(item)
                info = zipfile.ZipInfo(f'{name}/{item}', (1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.external_attr = (0o100755 if item.endswith(('.sh', '.command')) else 0o100644) << 16
                archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        with zipfile.ZipFile(path) as archive:
            if archive.testzip() or archive.namelist() != [f'{name}/{item}' for item in FILES]:
                raise ValueError('Invalid archive contents')
            archive.extractall(base)
        folder = base / name
        subprocess.run([sys.executable, '-B', 'scripts/check.py'], cwd=folder, check=True)
        checksum = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest = path.with_suffix('.zip.sha256')
        manifest.write_bytes(f'{checksum}  {path.name}\n'.encode('ascii'))
        for f in (path, manifest):
            f.replace(dist / f.name)
        print(f'{len(FILES)} files, {checksum}  dist/{path.name}')


if __name__ == '__main__':
    build()
