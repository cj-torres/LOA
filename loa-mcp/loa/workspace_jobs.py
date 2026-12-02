"""Native project jobs by default; explicit bounded offline bubblewrap mode."""
import base64
import fcntl
import json
import os
from pathlib import Path
import shutil
import selectors
import signal
import subprocess
import threading
import time
import uuid
from .core import Denied, canonical, redact

class Jobs:
    def __init__(self, policy, files, store):
        self.policy, self.files, self.store = policy, files, store
        self.live = {}; self.guard = threading.Lock()
        self.root = policy.state / 'jobs'; self.root.mkdir(mode=0o700, exist_ok=True)
        self.scheduler = os.open(policy.state / 'scheduler.lock', os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
        self.owner = {'pid': os.getpid(), 'start': self.process_start(os.getpid())}
        fcntl.flock(self.scheduler, fcntl.LOCK_EX)
        try: self._reconcile()
        finally: fcntl.flock(self.scheduler, fcntl.LOCK_UN)

    @staticmethod
    def process_start(pid):
        try: return Path('/proc', str(pid), 'stat').read_text().rsplit(')',1)[1].split()[19]
        except (OSError, IndexError): return None

    def _reconcile(self):
        for path in self.root.glob('*/status.json'):
            status = json.loads(path.read_text())
            owner = status.get('owner', {})
            if status['state'] in ('running', 'starting') and (not owner or self.process_start(owner['pid']) != owner['start']):
                status.update(state='interrupted', hint='Server stopped; reconnecting never restarts a command.')
                self._status(path.parent, status)

    @staticmethod
    def _status(folder, value):
        tmp = folder / 'status.tmp'; tmp.write_text(canonical(value)); os.replace(tmp, folder / 'status.json')

    def sandbox(self, folder, seconds):
        for command in ('/usr/bin/bwrap', '/usr/bin/prlimit', '/usr/bin/python3', '/usr/bin/systemd-run'):
            if not os.path.isfile(command):
                raise Denied('SANDBOX_UNAVAILABLE', 'Operator: provide bubblewrap, util-linux and an active systemd user manager. LOA never falls back to host execution.')
        memory = min(402653184, self.policy.limits['snapshot_bytes'] * 2 + 16777216)
        args = ['/usr/bin/systemd-run', '--user', '--scope', '--quiet', '--collect',
                '--unit=loa-workspace-' + folder.name, '--property=MemoryMax=805306368',
                '--property=MemorySwapMax=0', '--property=TasksMax=64', '--property=CPUQuota=200%',
                '--property=RuntimeMaxSec=' + str(seconds + 5), '--',
                '/usr/bin/prlimit', '--as=2147483648',
                '--fsize=' + str(self.policy.limits['file_bytes']), '--nofile=128', '--core=0',
                '--cpu=' + str(seconds + 5), '--', '/usr/bin/bwrap',
                '--unshare-all', '--unshare-user', '--disable-userns', '--assert-userns-disabled',
                '--die-with-parent', '--new-session', '--cap-drop', 'ALL',
                '--ro-bind', '/usr', '/usr', '--symlink', 'usr/bin', '/bin',
                '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib64', '/lib64',
                '--proc', '/proc', '--dev', '/dev', '--size', '16777216', '--tmpfs', '/tmp',
                '--size', str(memory), '--tmpfs', '/workspace', '--dir', '/home/worker',
                '--ro-bind', str(folder / 'input'), '/input',
                '--ro-bind', str(folder / 'spec.json'), '/job.json',
                '--ro-bind', str(Path(__file__).with_name('workspace_runner.py')), '/runner.py',
                '--clearenv', '--setenv', 'PATH', '/usr/bin:/bin', '--setenv', 'HOME', '/home/worker',
                '--setenv', 'LANG', 'C.UTF-8', '--setenv', 'LC_ALL', 'C.UTF-8',
                '--setenv', 'CI', '1', '--setenv', 'GIT_CONFIG_NOSYSTEM', '1',
                '--setenv', 'GIT_CONFIG_GLOBAL', '/dev/null', '--setenv', 'GIT_TERMINAL_PROMPT', '0',
                '--setenv', 'GIT_OPTIONAL_LOCKS', '0', '--setenv', 'GIT_ATTR_NOSYSTEM', '1',
                '--chdir', '/workspace', '--', '/usr/bin/python3', '-I', '/runner.py']
        mounts = []
        for name, path in self.policy.data.get('runtimes', {}).items():
            mounts.extend(['--ro-bind', path, '/runtimes/' + name])
        insertion = args.index('--chdir')
        args[insertion:insertion] = mounts
        return args

    def start(self, root, argv, cwd='.', timeout_seconds=None, output_bytes=None, prepare=None, mode='native', wait_ms=800, internal_read=False):
        fcntl.flock(self.scheduler, fcntl.LOCK_EX)
        try:
            self._reconcile()
            count = sum(json.loads(p.read_text())['state'] in ('running','starting') for p in self.root.glob('*/status.json'))
            if count >= 2: raise Denied('JOB_LIMIT', 'Two jobs are already active for this workspace configuration. Wait or cancel one.', True)
            result = (self._native(root, argv, cwd, timeout_seconds, output_bytes, internal_read) if mode == 'native' and prepare is None
                      else self._start(root, argv, cwd, timeout_seconds, output_bytes, prepare))
        finally: fcntl.flock(self.scheduler, fcntl.LOCK_UN)
        deadline = time.monotonic() + wait_ms / 1000
        while wait_ms and time.monotonic() < deadline:
            current = self.status(result['job_id'])
            if current['state'] not in ('starting','running'):
                return {**current, 'output':self.output(result['job_id'])}
            time.sleep(.025)
        return self.status(result['job_id'])

    def _native(self, root, argv, cwd, timeout_seconds, output_bytes, internal_read=False):
        if not internal_read: self.policy.writable(root)
        if not argv or any('\0' in a for a in argv): raise Denied('INVALID_ARGUMENT')
        forbidden = {'sudo','su','doas','pkexec','apt','apt-get','dnf','yum','mount','umount','reboot','poweroff','shutdown','docker','podman'}
        if Path(argv[0]).name in forbidden or (Path(argv[0]).name == 'systemctl' and '--user' not in argv):
            raise Denied('USER_ACTION_REQUIRED', 'Requested command can require elevated or administrative authority. Run the reviewed operation yourself; LOA never elevates.')
        directory = self.policy.target(root, cwd, write=not internal_read)
        if not directory.is_dir(): raise Denied('NOT_DIRECTORY')
        executable = self.policy.executable(argv[0])
        if '/' not in executable: executable = shutil.which(executable)
        elif not Path(executable).is_absolute(): executable = str(directory/executable)
        if not executable or not os.path.isfile(executable): raise Denied('EXECUTABLE_UNAVAILABLE', 'Choose an installed command or a project virtual-environment executable.')
        if not os.path.isfile('/usr/bin/setpriv'): raise Denied('RUNNER_UNAVAILABLE', 'Native runner needs util-linux setpriv for no-new-privileges.')
        seconds = min(timeout_seconds or self.policy.limits['job_seconds'], self.policy.limits['job_seconds'])
        cap = min(output_bytes or self.policy.limits['job_output_bytes'], self.policy.limits['job_output_bytes'])
        self.store.capacity(cap*2 + 65536)
        key = str(uuid.uuid4()); folder = self.root/key; folder.mkdir(mode=0o700)
        status = {'job_id':key,'root':root,'state':'starting','created_at':time.time(),'owner':self.owner,
                  'mode':'native','cwd':str(directory),'isolation':'delegated ordinary-account execution; real files, dependencies and network; no-new-privileges'}
        self._status(folder,status)
        try:
            proc = subprocess.Popen(['/usr/bin/setpriv','--no-new-privs','--',executable,*argv[1:]],
                                    cwd=directory, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env={**os.environ,'PYTHONUNBUFFERED':'1'}, start_new_session=True, close_fds=True)
        except Exception:
            status['state']='failed_to_start'; self._status(folder,status); raise
        status['state']='running'; self._status(folder,status)
        cancel=threading.Event()
        thread=threading.Thread(target=self._watch,args=(folder,proc,status,seconds,cap,cancel),daemon=True)
        with self.guard: self.live[key]=(proc,cancel,thread)
        thread.start()
        return status

    def _start(self, root, argv, cwd, timeout_seconds, output_bytes, prepare):
        if not argv or argv[0] not in self.policy.data['commands']:
            raise Denied('COMMAND_DENIED', 'Use an exact executable listed by workspace_capabilities. Sudo and system administration belong to the operator.')
        if argv[0].rsplit('/', 1)[-1] in ('sudo', 'su', 'doas', 'pkexec', 'systemctl', 'apt', 'apt-get', 'mount'):
            raise Denied('OPERATOR_REQUIRED', 'Run privileged administration yourself; workspace jobs cannot request elevation.')
        executable = self.policy.executable(argv[0])
        if not executable or not os.path.isfile(executable): raise Denied('EXECUTABLE_UNAVAILABLE', 'The executable/runtime is unavailable. The operator can prepare dependencies without sudo and register a read-only runtime.')
        if any('\0' in a for a in argv): raise Denied('INVALID_ARGUMENT')
        with self.guard:
            if len(self.live) >= 2: raise Denied('JOB_LIMIT', 'Wait for or cancel a running job.', True)
        seconds = min(timeout_seconds or self.policy.limits['job_seconds'], self.policy.limits['job_seconds'])
        cap = min(output_bytes or self.policy.limits['job_output_bytes'], self.policy.limits['job_output_bytes'])
        self.files.check(root, cwd)
        with self.files.opened(root, cwd, directory=True): pass
        self.store.capacity(self.policy.limits['snapshot_bytes'] + 2 * cap + 16777216)
        key = str(uuid.uuid4()); folder = self.root / key; folder.mkdir(mode=0o700)
        source = folder / 'input'; source.mkdir()
        try:
            manifest = self.files.snapshot(root, source)
            if prepare: prepare(source)
            spec = {'argv': argv, 'cwd': cwd, 'manifest': manifest['files'], 'max_files': self.policy.limits['files'],
                    'file_bytes': self.policy.limits['file_bytes'], 'artifact_bytes': 8388608}
            (folder / 'spec.json').write_text(canonical(spec))
            status = {'job_id': key, 'root': root, 'state': 'starting', 'created_at': time.time(), 'owner': self.owner,
                      'mode':'isolated', 'snapshot_files': len(manifest['files']), 'snapshot_excluded': manifest['excluded'],
                      'isolation': 'offline tmpfs snapshot; host workspace unchanged'}
            self._status(folder, status)
            proc = subprocess.Popen(self.sandbox(folder, seconds), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
                                    start_new_session=True, close_fds=True,
                                    env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8',
                                         'XDG_RUNTIME_DIR': '/run/user/' + str(os.getuid()),
                                         'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/' + str(os.getuid()) + '/bus'})
            status['state'] = 'running'; self._status(folder, status)
            cancel = threading.Event()
            thread = threading.Thread(target=self._watch, args=(folder, proc, status, seconds, cap, cancel), daemon=True)
            with self.guard: self.live[key] = (proc, cancel, thread)
            thread.start()
            return status
        except Exception:
            self._status(folder, {'job_id': key, 'state': 'failed_to_start', 'root': root})
            raise

    def _watch(self, folder, proc, status, seconds, cap, cancel):
        started = time.monotonic(); selector = selectors.DefaultSelector(); output = bytearray(); artifacts = bytearray()
        selector.register(proc.stdout, selectors.EVENT_READ, 'output'); selector.register(proc.stderr, selectors.EVENT_READ, 'output' if status.get('mode') == 'native' else 'artifacts')
        reason = None
        try:
            while selector.get_map():
                if cancel.is_set() or (folder / 'cancel-requested').exists(): reason = 'cancelled'; break
                if time.monotonic() - started > seconds: reason = 'timed_out'; break
                for selected, _ in selector.select(.05):
                    block = os.read(selected.fileobj.fileno(), 8192)
                    if not block: selector.unregister(selected.fileobj); continue
                    buf = output if selected.data == 'output' else artifacts
                    bound = cap if selected.data == 'output' else 12582912
                    left = bound - len(buf); buf.extend(block[:left])
                    if selected.data == 'output':
                        temporary = folder/'output.tmp'; temporary.write_text(redact(output.decode('utf-8','replace'))); os.replace(temporary,folder/'output.txt')
                    if len(block) > left: reason = 'output_limit'; break
                if reason: break
            if proc.poll() is None:
                if reason: os.killpg(proc.pid, signal.SIGKILL)
                else:
                    try: proc.wait(timeout=max(.1, seconds - (time.monotonic() - started)))
                    except subprocess.TimeoutExpired:
                        reason = 'timed_out'; os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            log = redact(output.decode('utf-8', 'replace'))
            (folder / 'output.txt').write_text(log)
            try:
                parsed = {'changes':[], 'complete':True, 'mode':'native'} if status.get('mode')=='native' else json.loads(artifacts)
                if not isinstance(parsed, dict) or not isinstance(parsed.get('changes'), list): raise ValueError()
            except (ValueError, UnicodeError):
                parsed = {'changes': [], 'complete': False, 'sandbox_error': redact(artifacts.decode('utf-8', 'replace')[:2000])}
            (folder / 'artifacts.json').write_text(canonical(parsed))
            status.update(state=reason or ('completed' if proc.returncode == 0 else 'failed'),
                          exit_code=proc.returncode, duration_ms=round((time.monotonic()-started)*1000),
                          output_bytes=len(log.encode()), artifacts_complete=bool(parsed.get('complete')),
                          output_truncated=reason == 'output_limit')
            if parsed.get('sandbox_error'): status['hint'] = parsed['sandbox_error']
            self._status(folder, status)
        except Exception as exc:
            try:
                status.update(state='failed', hint='Job monitor failed: ' + type(exc).__name__ + '. Inspect state before retrying.')
                self._status(folder, status)
            except OSError: pass
        finally:
            try: os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            if proc.poll() is None: proc.wait()
            selector.close(); proc.stdout.close(); proc.stderr.close()
            with self.guard: self.live.pop(status['job_id'], None)

    def folder(self, job_id):
        if str(uuid.UUID(job_id)) != job_id: raise Denied('INVALID_JOB_ID')
        folder = self.root / job_id
        if not (folder / 'status.json').exists(): raise Denied('JOB_NOT_FOUND', 'Use a job_id returned by workspace_run.')
        return folder

    def status(self, job_id): return json.loads((self.folder(job_id) / 'status.json').read_text())

    def output(self, job_id, offset=0, limit=4000):
        folder = self.folder(job_id); status = self.status(job_id)
        path = folder / 'output.txt'
        if not path.exists(): return {**status, 'text': '', 'next_offset': offset, 'hint': 'Output becomes available when the bounded job finishes.'}
        text = path.read_text(); end = min(len(text), offset + limit)
        return {'job_id': job_id, 'text': text[offset:end], 'offset': offset,
                'next_offset': end if end < len(text) or status['state'] in ('starting','running') else None, 'state':status['state'], 'total_characters': len(text),
                'truncated': end < len(text) or status.get('output_truncated', False)}

    def cancel(self, job_id):
        folder = self.folder(job_id)
        active = self.status(job_id)['state'] in ('running','starting')
        if active: (folder / 'cancel-requested').touch(mode=0o600)
        with self.guard:
            live = self.live.get(job_id)
            if live: live[1].set()
        return {'job_id': job_id, 'cancel_requested': active, 'status': self.status(job_id)}

    def changes(self, job_id, limit=50):
        folder = self.folder(job_id); status = self.status(job_id)
        if status.get('mode') == 'native': return {'job_id':job_id,'entries':[], 'complete':True,'hint':'Native outputs already exist in the real project. Use list/read or git diff; no import step is needed.'}
        if status['state'] in ('running', 'starting'): raise Denied('JOB_RUNNING', 'Wait for the job to finish.', True)
        path = folder / 'artifacts.json'
        if not path.exists(): raise Denied('ARTIFACTS_UNAVAILABLE', 'This interrupted job did not produce an artifact manifest.')
        parsed = json.loads(path.read_text()); entries = []; excluded = 0
        for entry in parsed.get('changes', [])[:self.policy.limits['files']]:
            try:
                relative = self.files.check(status['root'], entry['path'])
                raw = base64.b64decode(entry['content_base64'], validate=True) if entry['content_base64'] is not None else None
                if raw is not None and len(raw) > self.policy.limits['file_bytes']: raise ValueError()
                text = raw.decode('utf-8') if raw is not None else None
                # Never return oversized edit content in a single page.
                entries.append({'path': relative, 'expected_sha256': entry['expected_sha256'],
                                'sha256': entry['sha256'], 'size': len(raw) if raw is not None else 0,
                                'content': text if text is None or len(text) < 12000 else None,
                                'content_omitted': text is not None and len(text) >= 12000,
                                'deleted': raw is None})
            except (Denied, ValueError, KeyError, TypeError, UnicodeError): excluded += 1
        key = self.store.save({'entries': entries, 'complete': bool(parsed.get('complete')) and not excluded,
                               'excluded': excluded, 'job_id': job_id,
                               'hint': 'Review and apply UTF-8 changes with workspace_patch and their original expected hashes.'})
        return self.store.page(key, limit=limit)

    def close(self):
        with self.guard: live = list(self.live.values())
        for _, cancel, _ in live: cancel.set()
        for _, _, thread in live: thread.join(timeout=3)
        os.close(self.scheduler)
