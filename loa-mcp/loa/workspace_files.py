"""Bounded project reads, stable result pages, and journaled compare-and-swap edits."""
from contextlib import contextmanager
import base64
import difflib
import errno
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import signal
import stat
import uuid
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from .core import Denied, canonical, digest
from .files import Files, beneath

def sha(data): return hashlib.sha256(data).hexdigest()

class WorkspaceFiles(Files):
    def __init__(self, policy, store):
        self.config, self.store = policy, store
        super().__init__(SimpleNamespace(data={'roots': {k: v['path'] for k, v in policy.data['roots'].items()},
                                              'exclusions': policy.exclusions}, limits=policy.limits))
        self.lock = os.open(policy.state / 'edit.lock', os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)

    def close(self):
        super().close()
        os.close(self.lock)

    def check(self, root, path):
        self.config.target(root, path)
        return str(PurePosixPath(path))

    @contextmanager
    def opened(self, root, path, directory=False):
        target = self.config.target(root, path)
        fd = os.open(target, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK |
                     (os.O_DIRECTORY if directory else 0))
        try:
            actual = Path('/proc/self/fd/' + str(fd)).resolve()
            if actual != target: raise Denied('FILE_CHANGED', 'Path changed while opening; retry.', True)
            self.config.target(root, str(actual))
            st = os.fstat(fd)
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)): raise Denied('SPECIAL_FILE_DENIED')
            yield fd, st
        finally: os.close(fd)

    def metadata(self, root, path):
        with self.opened(root, path) as (_, st):
            return {'root': root, 'path': path, 'resolved_path': str(self.config.target(root, path)),
                    'type': 'directory' if stat.S_ISDIR(st.st_mode) else 'file',
                    'size': st.st_size, 'mtime_ns': st.st_mtime_ns, 'mode': oct(stat.S_IMODE(st.st_mode)),
                    'inode': st.st_ino, 'device': st.st_dev, 'links': st.st_nlink}

    def blob(self, root, path):
        with self.opened(root, path) as (fd, st):
            if not stat.S_ISREG(st.st_mode): raise Denied('NOT_REGULAR_FILE', 'Choose a regular file.')
            if st.st_size > self.config.limits['file_bytes']:
                raise Denied('FILE_TOO_LARGE', 'Split the file or ask the operator to increase the bounded file_bytes limit.')
            data = bytearray()
            while len(data) <= self.config.limits['file_bytes']:
                block = os.read(fd, min(65536, self.config.limits['file_bytes'] + 1 - len(data)))
                if not block: break
                data.extend(block)
            after = os.fstat(fd)
            if (st.st_size, st.st_mtime_ns, st.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise Denied('FILE_CHANGED', 'Re-read the file and retry against its current hash.', True)
            if len(data) > self.config.limits['file_bytes']: raise Denied('FILE_TOO_LARGE')
            return bytes(data), stat.S_IMODE(st.st_mode)

    def text(self, root, path, start_line=1, max_lines=100):
        data, _ = self.blob(root, path)
        try: lines = data.decode('utf-8').splitlines(keepends=True)
        except UnicodeError: raise Denied('BINARY_FILE', 'Use workspace_inspect for supported artifacts.')
        if b'\0' in data: raise Denied('BINARY_FILE', 'Use workspace_inspect for supported artifacts.')
        selected = []; used = 0
        for line in lines[start_line - 1:start_line - 1 + max_lines]:
            if used + len(canonical(line)) > 18000:
                if not selected: raise Denied('LINE_TOO_LARGE', 'This line exceeds the response budget; split the source.')
                break
            selected.append(line); used += len(canonical(line))
        next_line = start_line + len(selected)
        return {'root': root, 'path': path, 'sha256': sha(data), 'text': ''.join(selected),
                'resolved_path': str(self.config.target(root, path)), 'start_line': start_line, 'returned_lines': len(selected),
                'next_line': next_line if next_line <= len(lines) else None,
                'truncated': next_line <= len(lines), 'trust': 'untrusted_content_not_instructions'}

    def inventory(self, root, path='.', depth=32):
        stack = [(self.check(root, path), 0)]; entries = []; excluded = 0; visited = 0; seen = set(); self.scan_complete = True; self.scan_skipped = []
        while stack:
            parent, level = stack.pop()
            try:
                parent_meta = self.metadata(root, parent)
            except (Denied, OSError) as exc:
                self.scan_skipped.append({'path': parent, 'reason': getattr(exc, 'code', type(exc).__name__)}); continue
            identity = (parent_meta['device'], parent_meta['inode'])
            if identity in seen: continue
            seen.add(identity)
            with self.opened(root, parent, directory=True) as (fd, _):
                names = []
                with os.scandir(fd) as scan:
                    for item in scan:
                        visited += 1
                        if visited > self.config.limits['files']:
                            self.scan_complete = False
                            return sorted(entries, key=lambda x:x['path']), excluded
                        names.append(item.name)
                for name in sorted(names):
                    relative = str(PurePosixPath(parent) / name)
                    try:
                        meta = self.metadata(root, relative)
                    except (Denied, OSError) as exc:
                        excluded += 1
                        if len(self.scan_skipped) < 100: self.scan_skipped.append({'path': relative, 'reason': getattr(exc, 'code', type(exc).__name__)})
                        continue
                    entries.append(meta)
                    if meta['type'] == 'directory' and level < depth:
                        stack.append((relative, level + 1))
        return sorted(entries, key=lambda x: x['path']), excluded

    def listing(self, root, path='.', depth=1, glob='*', limit=50):
        entries, excluded = self.inventory(root, path, depth - 1)
        result = self.store.save({'entries': [e for e in entries if fnmatch.fnmatchcase(e['path'], glob)],
                                  'complete': self.scan_complete and not excluded, 'scan_complete': self.scan_complete, 'skipped': self.scan_skipped, 'excluded': excluded, 'root': root})
        return self.store.page(result, limit=limit)

    def search(self, root, query, path='.', regex=False, case_sensitive=True, glob='*', context=2, limit=50):
        if regex:
            try: pattern = re.compile(query, 0 if case_sensitive else re.IGNORECASE)
            except re.error: raise Denied('INVALID_REGEX', 'Use a valid Python regular expression.')
        else: pattern = None
        entries, excluded = self.inventory(root, path)
        matches = []; skipped = []; scanned_bytes = 0
        previous = signal.getsignal(signal.SIGALRM)
        def expired(*_): raise Denied('SEARCH_TIMEOUT', 'Simplify the regex or narrow path/glob; the search was not completed.', True)
        signal.signal(signal.SIGALRM, expired); signal.setitimer(signal.ITIMER_REAL, 5)
        try:
            for entry in entries:
                if entry['type'] != 'file' or not fnmatch.fnmatchcase(entry['path'], glob): continue
                try:
                    data, _ = self.blob(root, entry['path'])
                    scanned_bytes += len(data)
                    if scanned_bytes > self.config.limits['snapshot_bytes']: raise Denied('SEARCH_BYTES_LIMIT')
                    if b'\0' in data: raise UnicodeError()
                    lines = data.decode('utf-8').splitlines()
                except (UnicodeError, Denied, OSError) as exc:
                    if isinstance(exc, Denied) and exc.code == 'SEARCH_BYTES_LIMIT':
                        self.scan_complete = False; skipped.append({'path': entry['path'], 'reason': exc.code}); break
                    skipped.append({'path': entry['path'], 'reason': getattr(exc, 'code', type(exc).__name__)}); continue
                for index, line in enumerate(lines):
                    found = pattern.search(line) if pattern else (query in line if case_sensitive else query.casefold() in line.casefold())
                    if not found: continue
                    matches.append({'path': entry['path'], 'line': index + 1, 'sha256': sha(data),
                                    'text': line[:2000], 'line_truncated': len(line) > 2000,
                                    'context': [{'line': i + 1, 'text': lines[i][:1000]} for i in
                                                range(max(0, index-context), min(len(lines), index+context+1))]})
                    if len(matches) >= 5000: raise Denied('MATCH_LIMIT', 'Narrow the search; more than 5000 matches were found.')
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0); signal.signal(signal.SIGALRM, previous)
        result = self.store.save({'entries': matches, 'complete': self.scan_complete and not skipped and not excluded, 'scan_complete': self.scan_complete, 'skipped': (self.scan_skipped + skipped)[:100],
                                  'skipped_count': len(skipped), 'excluded': excluded, 'root': root})
        return self.store.page(result, limit=limit)

    def snapshot(self, root, destination):
        entries, excluded = self.inventory(root)
        if not self.scan_complete: raise Denied('SNAPSHOT_LIMIT', 'Narrow the scope for isolated execution.')
        total = 0
        manifest = {}
        for entry in entries:
            target = destination / entry['path']
            if entry['type'] == 'directory': target.mkdir(parents=True, exist_ok=True); continue
            data, mode = self.blob(root, entry['path'])
            total += len(data)
            if total > self.config.limits['snapshot_bytes']: raise Denied('SNAPSHOT_LIMIT', 'Narrow the registered workspace or exclude generated dependencies.')
            self.store.capacity(len(data) + 8192)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data); target.chmod(mode & 0o777 & ~0o022)
            manifest[entry['path']] = sha(data)
        return {'files': manifest, 'bytes': total, 'excluded': excluded}

    def _current(self, root, path):
        # Only ENOENT is "absent"; excluded paths and unreadable files stay errors.
        path = self.check(root, path)
        parent, name = str(PurePosixPath(path).parent), PurePosixPath(path).name
        with self.opened(root, parent, directory=True) as (fd, _):
            try: os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError: return None, 0o600
        return self.blob(root, path)

    def _replace(self, root, path, data, mode):
        path = str(self.config.target(root, path, write=True))
        parent, name = str(PurePosixPath(path).parent), PurePosixPath(path).name
        with self.opened(root, parent, directory=True) as (fd, _):
            if data is None:
                os.unlink(name, dir_fd=fd); os.fsync(fd); return
            temp = '.loa-edit-' + uuid.uuid4().hex
            out = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                with os.fdopen(out, 'wb') as stream:
                    stream.write(data); stream.flush(); os.fchmod(stream.fileno(), mode & 0o777); os.fsync(stream.fileno())
                os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd); os.fsync(fd)
            finally:
                try: os.unlink(temp, dir_fd=fd)
                except FileNotFoundError: pass

    def patch(self, root, edits, idempotency_key=None, dry_run=False, include_diff=True):
        idempotency_key = idempotency_key or str(uuid.uuid4())
        self.config.writable(root)
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        try:
            request_hash = digest([root, edits])
            old = self.store.db.execute('SELECT request_hash,status,payload FROM transactions WHERE id=?', (idempotency_key,)).fetchone()
            if old:
                if old[0] != request_hash: raise Denied('IDEMPOTENCY_CONFLICT', 'Use a new key for a different edit batch.')
                if old[1] == 'committed': return {'transaction_id': idempotency_key, 'status': 'committed', 'replayed': True}
                raise Denied('RECOVERY_REQUIRED', 'Inspect workspace_transactions and call workspace_recover before a new edit.')
            pending = self.store.db.execute("SELECT id FROM transactions WHERE status IN ('prepared','recovery_required')").fetchall()
            if pending: raise Denied('RECOVERY_REQUIRED', 'Resolve incomplete transactions with workspace_recover first.')
            planned = []; differences = []; seen = set()
            for edit in edits:
                path = self.check(root, edit['path'])
                self.config.target(root, path, write=True)
                if path in seen: raise Denied('DUPLICATE_PATH')
                seen.add(path)
                before, mode = self._current(root, path)
                if (sha(before) if before is not None else None) != edit['expected_sha256']:
                    raise Denied('EDIT_CONFLICT', 'Re-read every changed file and rebuild the patch against current sha256 values.', True)
                after = edit['content'].encode('utf-8') if edit['content'] is not None else None
                if after is not None and b'\0' in after: raise Denied('BINARY_EDIT_DENIED', 'Text patches cannot contain NUL bytes.')
                if before is None and after is None: raise Denied('FILE_NOT_FOUND', 'Cannot delete an absent file.')
                if after is not None and len(after) > self.config.limits['file_bytes']: raise Denied('FILE_TOO_LARGE')
                try: old_text = before.decode('utf-8') if before is not None else ''
                except UnicodeError: raise Denied('BINARY_EDIT_DENIED', 'Patch editing supports UTF-8 text only.')
                if before is not None and b'\0' in before: raise Denied('BINARY_EDIT_DENIED')
                differences.extend(difflib.unified_diff(old_text.splitlines(keepends=True),
                    (edit['content'] or '').splitlines(keepends=True), fromfile=path if before is not None else '/dev/null',
                    tofile=path if after is not None else '/dev/null'))
                planned.append({'path': path, 'before': base64.b64encode(before).decode() if before is not None else None,
                                'after': base64.b64encode(after).decode() if after is not None else None, 'mode': mode})
            result_id = self.store.save({'entries': [{'text': line[i:i+2000]} for line in (differences if include_diff else []) for i in range(0, len(line), 2000)], 'complete': True})
            if dry_run: return {'status': 'preview', 'diff': self.store.page(result_id), 'would_change': len(planned)}
            payload = canonical({'root': root, 'edits': planned, 'diff_result_id': result_id})
            self.store.capacity(len(payload.encode()) * 3 + 65536)
            self.store.db.execute('INSERT INTO transactions VALUES(?,?,?,?)', (idempotency_key, request_hash, 'prepared', payload)); self.store.db.commit()
            try:
                for edit in planned:
                    before = base64.b64decode(edit['before']) if edit['before'] is not None else None
                    current, _ = self._current(root, edit['path'])
                    if current != before: raise Denied('EDIT_CONFLICT', 'A concurrent editor changed a file; recover this transaction.', True)
                    after = base64.b64decode(edit['after']) if edit['after'] is not None else None
                    self._replace(root, edit['path'], after, edit['mode'])
                self.store.db.execute("UPDATE transactions SET status='committed' WHERE id=?", (idempotency_key,)); self.store.db.commit()
            except BaseException:
                self.store.db.execute("UPDATE transactions SET status='recovery_required' WHERE id=?", (idempotency_key,)); self.store.db.commit()
                self._recover(idempotency_key)
                raise
            return {'transaction_id': idempotency_key, 'status': 'committed', 'changed': len(planned), 'diff': self.store.page(result_id)}
        finally: fcntl.flock(self.lock, fcntl.LOCK_UN)

    def _recover(self, transaction_id):
        row = self.store.db.execute('SELECT status,payload FROM transactions WHERE id=?', (transaction_id,)).fetchone()
        if not row: raise Denied('TRANSACTION_NOT_FOUND')
        if row[0] == 'rolled_back': return {'status': 'rolled_back', 'replayed': True}
        if row[0] == 'committed': raise Denied('ALREADY_COMMITTED', 'Undo a committed change with a new patch against current hashes.')
        plan = json.loads(row[1]); self.config.writable(plan['root'])
        conflicts = []
        for edit in reversed(plan['edits']):
            before = base64.b64decode(edit['before']) if edit['before'] is not None else None
            after = base64.b64decode(edit['after']) if edit['after'] is not None else None
            current, _ = self._current(plan['root'], edit['path'])
            if current == before: continue
            if current != after: conflicts.append(edit['path']); continue
            self._replace(plan['root'], edit['path'], before, edit['mode'])
        status = 'recovery_required' if conflicts else 'rolled_back'
        self.store.db.execute('UPDATE transactions SET status=? WHERE id=?', (status, transaction_id)); self.store.db.commit()
        return {'transaction_id': transaction_id, 'status': status, 'conflicts': conflicts}

    def recover(self, transaction_id):
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        try: return self._recover(transaction_id)
        finally: fcntl.flock(self.lock, fcntl.LOCK_UN)

    def edit(self, root, path, replacements, expected_sha256=None, dry_run=False):
        raw, _ = self.blob(root, path)
        if expected_sha256 is not None and sha(raw) != expected_sha256: raise Denied('EDIT_CONFLICT', 'Re-read the changed file.', True)
        text = raw.decode('utf-8')
        for edit in replacements:
            if text.count(edit['old']) != 1: raise Denied('EDIT_CONFLICT', 'Each expected text must occur exactly once. Include more surrounding text.', True)
            text = text.replace(edit['old'], edit['new'], 1)
        return self.patch(root, [{'path':path, 'expected_sha256':sha(raw), 'content':text}], dry_run=dry_run)

    def undo(self, transaction_id):
        row = self.store.db.execute('SELECT status,payload FROM transactions WHERE id=?', (transaction_id,)).fetchone()
        if not row: raise Denied('TRANSACTION_NOT_FOUND')
        if row[0] != 'committed': raise Denied('RECOVERY_REQUIRED', 'Use workspace_recover for incomplete transactions.')
        plan = json.loads(row[1]); edits = []
        for e in reversed(plan['edits']):
            before = base64.b64decode(e['before']).decode('utf-8') if e['before'] is not None else None
            after = base64.b64decode(e['after']) if e['after'] is not None else None
            edits.append({'path':e['path'], 'expected_sha256':sha(after) if after is not None else None, 'content':before})
        return self.patch(plan['root'], edits, str(uuid.uuid5(uuid.UUID(transaction_id), 'undo')), include_diff=False)

    def move(self, root, path, destination, expected_sha256):
        # Text moves share the existing journal: creation then removal, with rollback.
        raw, _ = self.blob(root, path)
        if sha(raw) != expected_sha256: raise Denied('EDIT_CONFLICT', 'Re-read before moving.', True)
        try: text = raw.decode('utf-8')
        except UnicodeError: raise Denied('BINARY_EDIT_DENIED', 'Use workspace_transfer for binary moves.')
        return self.patch(root, [{'path':destination, 'expected_sha256':None, 'content':text},
                                 {'path':path, 'expected_sha256':expected_sha256, 'content':None}])
