"""Trusted sandbox entrypoint, executed by system Python with no LOA imports.

stdout is the command log; stderr is a bounded JSON artifact manifest. Both are
untrusted to the host, which validates all paths and never auto-applies results.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

def main():
    spec = json.loads(Path('/job.json').read_text())
    shutil.copytree('/input', '/workspace', dirs_exist_ok=True)
    child = subprocess.Popen(spec['argv'], cwd='/workspace/' + spec['cwd'],
                             stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stdout,
                             close_fds=True, shell=False)
    code = child.wait()
    changed = []; observed = set(); used = 0; visited = 0; complete = True
    for parent, dirs, files in os.walk('/workspace', followlinks=False):
        dirs[:] = sorted(d for d in dirs if not Path(parent, d).is_symlink())
        for name in sorted(files):
            visited += 1
            if visited > spec['max_files']: complete = False; break
            path = Path(parent, name); relative = str(path.relative_to('/workspace'))
            observed.add(relative)
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > spec['file_bytes']:
                complete = False; continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream: data = stream.read(spec['file_bytes'] + 1)
            if len(data) > spec['file_bytes']: complete = False; continue
            if hashlib.sha256(data).hexdigest() == spec['manifest'].get(relative): continue
            used += len(data)
            if used > spec['artifact_bytes']: complete = False; continue
            changed.append({'path': relative, 'content_base64': base64.b64encode(data).decode(),
                            'expected_sha256': spec['manifest'].get(relative), 'sha256': hashlib.sha256(data).hexdigest()})
        if visited > spec['max_files']: break
    if complete:
        changed.extend({'path': p, 'content_base64': None, 'expected_sha256': h, 'sha256': None}
                       for p, h in spec['manifest'].items() if p not in observed)
    sys.stderr.write(json.dumps({'exit_code': code, 'changes': changed, 'complete': complete}))
    return code

if __name__ == '__main__':
    try: sys.exit(main())
    except Exception as exc:
        sys.stderr.write(json.dumps({'runner_error': type(exc).__name__, 'complete': False, 'changes': []}))
        sys.exit(125)
