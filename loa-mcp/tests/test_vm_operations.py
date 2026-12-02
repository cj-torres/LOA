"""Real mutations ONLY in the disposable VM named loa-disposable-tests."""
import json
import os
import pathlib
import pty
import selectors
import socket
import subprocess
import time
import pytest
from loa.core import Policy,Denied
from loa.broker import Broker

pytestmark=pytest.mark.skipif(socket.gethostname()!='loa-disposable-tests' or not pathlib.Path('/var/tmp/loa-vm-ready').exists(),reason='Requires the explicitly disposable acceptance VM')

@pytest.fixture
def vm_broker():
    assert os.geteuid()==0 and socket.gethostname()=='loa-disposable-tests'
    root=pathlib.Path('/var/lib/loa-vm-tests');root.mkdir(mode=0o700,exist_ok=True)
    config=pathlib.Path('/etc/loa-vm-tests');config.mkdir(mode=0o755,exist_ok=True)
    data=json.loads(pathlib.Path('/opt/loa/deploy/policy.json').read_text())
    demo=root/'demo.json';demo.write_text('{"original":true}\n');demo.chmod(0o644)
    data.update(profile='production',service_actions={'appliance-fixture.service':['start','stop','restart']},edit_files=[str(demo)],quarantine_files=[str(demo)],packages=['jq','libjq1','libonig5'])
    path=config/'policy.json';path.write_text(json.dumps(data));path.chmod(0o644)
    b=Broker(Policy(path),root/('state-'+str(time.time_ns())))
    yield b
    b.close()

def review_through_tty(b,r):
    master,slave=pty.openpty()
    proc=subprocess.Popen(['/opt/loa/venv/bin/python','-I','-m','loa','--policy',str(b.policy.path),'review',r['operation_id'],'--state',str(b.directory)],stdin=slave,stdout=slave,stderr=slave,close_fds=True)
    os.close(slave);selector=selectors.DefaultSelector();selector.register(master,selectors.EVENT_READ)
    os.write(master,('Approve once '+r['plan_hash']+'\n').encode())
    output=bytearray();deadline=time.monotonic()+120
    try:
        while time.monotonic()<deadline:
            if selector.select(.1):
                try:block=os.read(master,8192)
                except OSError:break
                if not block:break
                output.extend(block)
                if len(output)>262144:raise AssertionError('Unbounded operator output')
            if proc.poll() is not None:break
        proc.wait(timeout=5)
        assert proc.returncode==0,output.decode(errors='replace')
        return b.status('vm-model',r['operation_id'])
    finally:
        selector.close();os.close(master)
        if proc.poll() is None:proc.kill();proc.wait()

def test_real_service_approval_and_terminal_job(vm_broker):
    b=vm_broker
    unit=pathlib.Path('/etc/systemd/system/appliance-fixture.service')
    unit.write_text('[Unit]\nDescription=Disposable LOA acceptance fixture\n[Service]\nType=oneshot\nExecStart=/usr/bin/true\nRemainAfterExit=yes\n')
    subprocess.run(['systemctl','daemon-reload'],check=True)
    try:
        r=b.request('vm-model','request_service_action',{'unit':unit.name,'action':'start','idempotency_key':'start','reason':'VM acceptance test'})
        with pytest.raises(Denied):b.execute(r['operation_id'])
        assert b.service_state(unit.name)['ActiveState']=='inactive'
        result=review_through_tty(b,r)
        assert result['state']=='SUCCEEDED',result
        assert result['result']['job_id'].startswith('/org/freedesktop/systemd1/job/')
        assert b.service_state(unit.name)['ActiveState']=='active'
        with pytest.raises(Denied):b.execute(r['operation_id'])
    finally:
        subprocess.run(['systemctl','stop',unit.name],check=True)
        unit.unlink();subprocess.run(['systemctl','daemon-reload'],check=True)

def test_real_apt_exact_transaction_commit(vm_broker):
    b=vm_broker
    before=subprocess.run(['dpkg-query','-W','jq'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    assert before.returncode!=0,'VM must begin without jq installed'
    r=b.request('vm-model','request_package_install',{'package':'jq','idempotency_key':'install-jq','reason':'Disposable VM native APT acceptance test'})
    transaction=r['plan']['transaction']
    assert {'jq','libjq1','libonig5'}=={p['name'] for p in transaction['changes']}
    with pytest.raises(Denied):b.execute(r['operation_id'])
    result=review_through_tty(b,r)
    assert result['state']=='SUCCEEDED',result
    for package in transaction['changes']:
        version=subprocess.check_output(['dpkg-query','-W','-f=${Version}',package['name']],text=True)
        assert version==package['version']
    assert subprocess.check_output(['jq','--version'],text=True).startswith('jq-')
    with pytest.raises(Denied):b.execute(r['operation_id'])

def test_production_edit_quarantine_restore_via_operator_tty(vm_broker):
    b=vm_broker;path=b.policy.data['edit_files'][0]
    r=b.request('vm-model','request_file_edit',{'path':path,'content':'{"edited":true}\n','format':'json','idempotency_key':'edit','reason':'VM test'})
    assert review_through_tty(b,r)['state']=='SUCCEEDED'
    q=b.request('vm-model','request_quarantine',{'path':path,'idempotency_key':'quarantine','reason':'VM test'})
    assert review_through_tty(b,q)['state']=='SUCCEEDED'
    assert not pathlib.Path(path).exists()
    restore=b.request('vm-model','request_restore',{'operation_id':q['operation_id'],'idempotency_key':'restore','reason':'VM test'})
    assert review_through_tty(b,restore)['state']=='SUCCEEDED'
    assert json.loads(pathlib.Path(path).read_text())=={'edited':True}

def test_production_refuses_exposed_state_directory(vm_broker):
    b=vm_broker;b.directory.chmod(0o777)
    try:
        with pytest.raises(Denied) as error:Broker(b.policy,b.directory)
        assert error.value.code=='UNPROTECTED_STATE'
    finally:b.directory.chmod(0o700)
