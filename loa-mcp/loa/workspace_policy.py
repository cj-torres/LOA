"""Unprivileged workspace authority, fixed at process launch by the operator."""
import configparser
from functools import lru_cache
import hashlib
import json
import os
import stat
from pathlib import Path
from .core import Denied, obj, string, integer, array, IDENT, validate

# Sensitive material, not general development/configuration directories.
EXCLUSIONS = ['.ssh', '.gnupg', '.aws', '.azure', '.kube', '.env', '.env.*',
              'id_rsa*', 'id_ed25519*', '*.p12', '*.pfx', '.loa-edit-*']
SCHEMA = obj({
    'version': {'const': 1},
    'roots': {'type': 'object', 'minProperties': 1, 'maxProperties': 16,
              'propertyNames': IDENT, 'additionalProperties': obj({
                  'path': string(4096), 'writable': {'type': 'boolean'}})},
    'state_dir': string(4096),
    'exclusions': array(string(128), 100),
    'commands': array(string(256, r'^(/usr/bin/[A-Za-z0-9_.+-]+|/runtimes/[A-Za-z0-9_.-]+/bin/[A-Za-z0-9_.+-]+)$'), 32),
    'runtimes': {'type': 'object', 'maxProperties': 8, 'propertyNames': IDENT, 'additionalProperties': string(4096)},
    'limits': obj({'file_bytes': integer(1024, 16777216),
                   'snapshot_bytes': integer(1024, 536870912),
                   'files': integer(1, 50000), 'job_seconds': integer(1, 600),
                   'job_output_bytes': integer(1024, 8388608),
                   'state_bytes': integer(1048576, 1073741824)})
}, ['version', 'roots', 'state_dir', 'exclusions', 'commands', 'limits'])

def inside(path, root):
    return path == root or root in path.parents


@lru_cache(maxsize=32)
def _registered_controls(config, revision):
    """Cache parsed settings until the operator edits or replaces the registration."""
    settings = configparser.ConfigParser(interpolation=None)
    with os.fdopen(os.open(config, os.O_RDONLY | os.O_NONBLOCK), encoding='utf-8') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None, ()
        settings.read_file(stream)
    value = settings.get('semantic', 'qdrant_api_key_file', fallback='').strip()
    files = [config.parent / Path(value).expanduser()] if value else []
    managed = settings.get('semantic', 'qdrant_managed_data', fallback='').strip()
    directory = (config.parent / Path(managed).expanduser()).resolve() if managed else None
    if directory:
        files.extend((directory / 'tls-key.pem', directory / 'api.key'))
    return directory, files


def _is_semantic_control(config, target):
    try:
        info = config.stat()
        if not stat.S_ISREG(info.st_mode):
            return False
        if target.exists() and os.path.samestat(info, target.stat()):
            return True
        directory, files = _registered_controls(config, (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size))
        if directory and inside(target, directory):
            return True
        return any(key.resolve() == target or (target.exists() and key.is_file() and key.samefile(target)) for key in files)
    except (configparser.Error, OSError, UnicodeError, ValueError, RuntimeError):
        # An unusable optional registration must not disable unrelated workspace files.
        return False


class WorkspacePolicy:
    def __init__(self, path):
        if os.geteuid() == 0:
            raise Denied('PRIVILEGED_PROCESS_DENIED', 'Run workspace-serve as your ordinary user, never with sudo.')
        self.path = Path(path).resolve(strict=True)
        info = self.path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Denied('CONFIG_PERMISSIONS', 'The operator must own the workspace config and set mode 0600.')
        raw = self.path.read_bytes()
        if len(raw) > 65536: raise Denied('INVALID_POLICY')
        self.hash = hashlib.sha256(raw).hexdigest()
        self.data = json.loads(raw)
        validate(self.data, SCHEMA)
        self.limits = self.data['limits']
        state = Path(self.data['state_dir'])
        if not state.is_absolute() or state != state.resolve(): raise Denied('INVALID_STATE_DIRECTORY')
        for item in self.data['roots'].values():
            root = Path(item['path'])
            if not root.is_absolute() or root != root.resolve(strict=True) or not root.is_dir():
                raise Denied('INVALID_ROOT', 'Register a canonical existing directory, resolving any project symlink first.')
            if root == Path('/'):
                raise Denied('ROOT_TOO_BROAD', 'Register meaningful locations, such as home, a project, or a data mount.')
        for runtime in self.data.get('runtimes', {}).values():
            path = Path(runtime)
            if not path.is_absolute() or path != path.resolve(strict=True) or not path.is_dir():
                raise Denied('INVALID_RUNTIME', 'Register a canonical dependency directory, such as a dedicated virtual environment.')
            if path in (Path('/'), Path('/home'), Path.home().resolve(), Path('/etc'), Path('/opt')) or inside(self.path, path) or inside(state, path):
                raise Denied('RUNTIME_TOO_BROAD', 'Runtime mounts must contain dependencies only, never home, config or state.')
        if state.exists():
            st = state.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise Denied('STATE_PERMISSIONS', 'Use a private operator-owned state directory (0700).')
        else: state.mkdir(mode=0o700, parents=True)
        self.state = state
        self.exclusions = list(dict.fromkeys(EXCLUSIONS + self.data['exclusions']))

    def fresh(self):
        if hashlib.sha256(self.path.read_bytes()).hexdigest() != self.hash:
            raise Denied('POLICY_STALE', 'Reconnect after the operator changes the workspace configuration.')

    def writable(self, root):
        if root not in self.data['roots']: raise Denied('ROOT_DENIED', 'Use workspace_capabilities to discover root IDs.')
        if not self.data['roots'][root]['writable']:
            raise Denied('READ_ONLY_ROOT', 'The operator must authorize writes in the launch configuration.')

    def target(self, root, path, write=False):
        import fnmatch
        if root not in self.data['roots']: raise Denied('ROOT_DENIED', 'Discover named locations with workspace_capabilities.')
        base = Path(self.data['roots'][root]['path'])
        candidate = Path(path) if Path(path).is_absolute() else base / path
        if '\0' in str(candidate): raise Denied('PATH_DENIED')
        resolved = candidate.resolve()
        scopes = [v for v in self.data['roots'].values() if inside(resolved, Path(v['path']))]
        if not scopes: raise Denied('PATH_DENIED', 'The resolved target is outside configured locations.')
        protected = [self.path, self.path.with_name('family.json'), self.path.with_name('semantic.ini'),
                     self.state, Path.home()/'.codex', Path.home()/'.config/loa-workspace',
                     Path.home()/'.local/share/loa-workspace', Path('/opt/loa'), Path('/etc/loa'),
                     Path(os.environ.get('XDG_DATA_HOME') or Path.home()/'.local/share')/'semantic-engine/qdrant',
                     Path('/etc/ridulian'), Path('/var/lib/ridulian')]
        if (any(inside(resolved, x.resolve()) for x in protected)
                or any((ancestor / 'personal-qdrant.json').is_file()
                       for ancestor in (resolved, *resolved.parents) if ancestor.is_dir())
                or _is_semantic_control(self.path.with_name('semantic.ini'), resolved)):
            raise Denied('CONTROL_PATH_DENIED', 'This contains credentials, LOA authority or installed control code; use trusted host controls.')
        if any(fnmatch.fnmatchcase(part.lower(), pattern.lower()) for part in resolved.parts for pattern in self.exclusions):
            raise Denied('SECRET_PATH_DENIED', 'This path is specifically excluded from file tools.')
        if write:
            self.writable(root)
            if not any(v['writable'] for v in scopes): raise Denied('READ_ONLY_ROOT')
            if (any(part in ('autostart', 'sudoers.d', 'systemd') for part in resolved.parts)
                or resolved.name in ('.bashrc', '.profile', '.bash_profile', '.zshrc', 'authorized_keys')
                or '.git/hooks' in str(resolved) or resolved.name.endswith('.desktop')):
                raise Denied('USER_ACTION_REQUIRED', 'This changes executable startup or access. Review the exact file change through trusted host controls; routine file tools do not grant this authority.')
        return resolved

    def executable(self, command):
        if command.startswith('/runtimes/'):
            parts = command.split('/')
            runtime = self.data.get('runtimes', {}).get(parts[2])
            if runtime is None: return None
            return str(Path(runtime) / 'bin' / parts[-1])
        return command

def example(root, state):
    return {'version': 1, 'roots': {'project': {'path': str(Path(root).resolve()), 'writable': True}},
            'state_dir': str(Path(state).resolve()), 'exclusions': [],
            'commands': ['/usr/bin/python3', '/usr/bin/git', '/usr/bin/node', '/usr/bin/npm',
                         '/usr/bin/make', '/usr/bin/cmake', '/usr/bin/ctest'],
            'limits': {'file_bytes': 4194304, 'snapshot_bytes': 134217728, 'files': 10000,
                       'job_seconds': 120, 'job_output_bytes': 1048576, 'state_bytes': 536870912}}
