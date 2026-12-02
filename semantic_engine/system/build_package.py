"""Build the offline amd64 runtime shared by the Sapho and Ridulian installers."""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile

SYSTEM = Path(__file__).resolve().parent
ENGINE = SYSTEM.parent
QDRANT_SHA256 = '8019db3c315d27fe663d639a6cdc6f60dff2ae903312daea492b159b553ad66f'


def build_runtime(dest: Path, qdrant: Path, site_packages: Path):
    """Stage relocatable engine, local tokenizer and native Qdrant 1.16.3."""
    with qdrant.open('rb') as source:
        if hashlib.file_digest(source, 'sha256').hexdigest() != QDRANT_SHA256:
            raise ValueError('Expected the pinned upstream Qdrant 1.16.3 GNU/Linux x86_64 executable.')
    dest.mkdir(parents=True, exist_ok=True)
    package = dest / 'semantic_engine'
    package.mkdir()
    for item in ENGINE.glob('*.py'):
        shutil.copyfile(item, package / item.name)
    vendor = dest / 'vendor'
    vendor.mkdir()
    for name in ('inference_client', 'tokenizers'):
        shutil.copytree(site_packages / name, vendor / name, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        metadata, = site_packages.glob(name + '-*.dist-info')
        shutil.copytree(metadata, vendor / metadata.name, ignore=shutil.ignore_patterns('direct_url.json', 'RECORD', 'INSTALLER'))
    tokenizer = dest / '.runtime/models/harrier-0.6b'
    tokenizer.mkdir(parents=True)
    shutil.copyfile(ENGINE.parent / '.runtime/models/harrier-0.6b/tokenizer.json', tokenizer / 'tokenizer.json')
    native = dest / '.runtime/bin/qdrant'
    native.parent.mkdir()
    shutil.copyfile(qdrant, native)
    native.chmod(0o755)
    licenses = dest / 'licenses'
    licenses.mkdir()
    for name in ('QDRANT-LICENSE', 'HARRIER-LICENSE', 'THIRD_PARTY'):
        shutil.copyfile(SYSTEM / name, licenses / name)
    launcher = dest / 'semantic-engine'
    shutil.copyfile(SYSTEM / 'semantic-engine', launcher)
    launcher.chmod(0o755)
    return dest


def build_deb(output, qdrant, site_packages):
    with tempfile.TemporaryDirectory(prefix='ridulian-package-') as tmp:
        pkg = Path(tmp) / 'root'
        lib = build_runtime(pkg / 'usr/lib/ridulian-index', qdrant, site_packages)
        for name in ('directory-service', 'system_qdrant.py', 'configure_storage.py'):
            shutil.copy2(SYSTEM / name, lib / name)
        def put(source, target):
            path = pkg / target
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SYSTEM / source, path)
        for name in ('ridulian-index.socket', 'ridulian-index@.service', 'ridulian-qdrant.service'):
            put(name, 'usr/lib/systemd/system/' + name)
        for name in ('control', 'postinst', 'prerm', 'postrm', 'conffiles', 'templates', 'config'):
            put(name, 'DEBIAN/' + name)
        put('index.ini', 'etc/ridulian/index.ini')
        # Build umask must not affect the installed interpreter, modules or native assets.
        pkg.chmod(0o755)
        for entry in pkg.rglob('*'):
            entry.chmod(0o755 if entry.is_dir() or entry.stat().st_mode & 0o111 else 0o644)
        output.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['dpkg-deb', '--root-owner-group', '-Zgzip', '-z4', '--build', pkg, output], check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ENGINE / 'dist/ridulian-index_0.3.0_amd64.deb')
    parser.add_argument('--qdrant', type=Path, default=Path('/opt/loa/qdrant'))
    parser.add_argument('--site-packages', type=Path, default=Path('/opt/loa/venv/lib/python3.12/site-packages'))
    args = parser.parse_args()
    build_deb(args.output, args.qdrant, args.site_packages)
