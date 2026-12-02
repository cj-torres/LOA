"""Disposable user/mount namespace tests, requiring unprivileged bubblewrap."""
import os
import subprocess
import sys
from pathlib import Path


def test_readonly_and_same_device_bind_mount_denial(policy,tmp_path):
    root=Path(policy.data['roots']['docs']);(root/'nested').mkdir()
    outside=tmp_path/'outside';outside.mkdir();(outside/'secret.txt').write_text('outside root')
    source=Path(__file__).parents[1].resolve()
    libs=Path(sys.executable).parent.parent/'lib/python3.12/site-packages'
    code="""
import os,errno
from loa.files import beneath
from loa.core import Denied
try:
    os.open('/scope/hello.txt',os.O_WRONLY)
    raise AssertionError('Writable root')
except OSError as e:
    assert e.errno==errno.EROFS
fd=os.open('/scope',os.O_PATH|os.O_DIRECTORY)
try:
    beneath(fd,'nested/secret.txt',os.O_RDONLY)
    raise AssertionError('Nested bind mount escaped containment')
except Denied: pass
try:
    os.open('/etc/shadow',os.O_RDONLY)
    raise AssertionError('Host secret visible')
except FileNotFoundError:pass
import socket
try:
    socket.create_connection(('1.1.1.1',443),timeout=.1)
    raise AssertionError('Outbound network allowed')
except OSError:pass
print('kernel read-only, bind containment, hidden host secrets, network isolation verified')
"""
    cmd=['/usr/bin/bwrap','--unshare-user','--unshare-net','--die-with-parent','--ro-bind','/usr','/usr','--symlink','usr/bin','/bin','--symlink','usr/lib','/lib','--symlink','usr/lib64','/lib64','--proc','/proc','--dev','/dev','--dir','/etc','--ro-bind',str(root),'/scope','--ro-bind',str(outside),'/scope/nested','--ro-bind',str(source),'/app','--ro-bind',str(libs.resolve()),'/libs','--setenv','PYTHONPATH','/app:/libs','/usr/bin/python3','-c',code]
    result=subprocess.run(cmd,capture_output=True,text=True,timeout=10)
    assert result.returncode==0,result.stderr
