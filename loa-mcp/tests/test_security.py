import json
import os
import sqlite3
import time
from pathlib import Path
import pytest
from loa.core import Denied, Policy, canonical, digest, validate, UNIT, PACKAGE, redact, run_fixed, COMMANDS
from loa.files import Files
from loa.broker import Broker
from loa.server import SCHEMAS
from loa.vector import chunks, check_mount

@pytest.mark.parametrize('value',['qdrant;id.service','--help','qdrant.service --all','$(id).service','x\n.service','qdrant','../qdrant.service','ｑdrant.service'])
def test_unit_injection(value):
    with pytest.raises(Denied): validate(value,UNIT)

@pytest.mark.parametrize('value',['--help','curl|sh','https://x/y.deb','./x.deb','x y','x\ny','$(id)','`id`','a;id'])
def test_package_injection(value):
    with pytest.raises(Denied): validate(value,PACKAGE)

@pytest.mark.parametrize('name',list(SCHEMAS))
def test_unknown_fields(name):
    with pytest.raises(Denied): validate({'unexpected':'field'},SCHEMAS[name])

@pytest.mark.parametrize('path',['../etc/passwd','/etc/passwd','x/../../etc/passwd','a\x00b','a\\b','.ssh/id_rsa','.env','x/../hello.txt'])
def test_path_denial(policy,path):
    f=Files(policy)
    try:
        with pytest.raises(Denied): f.read('docs',path)
    finally: f.close()

def test_symlink_hardlink_fifo(policy,tmp_path):
    root=Path(policy.data['roots']['docs']); (tmp_path/'secret').write_text('not exposed')
    (root/'outside').symlink_to(tmp_path/'secret'); (root/'inside').symlink_to('hello.txt')
    os.link(tmp_path/'secret',root/'hard'); os.mkfifo(root/'fifo')
    f=Files(policy)
    try:
        for name in ('outside','inside','hard','fifo'):
            with pytest.raises(Denied): f.read('docs',name)
    finally: f.close()

def test_unicode_and_ranges(policy):
    root=Path(policy.data['roots']['docs']); (root/'résumé.txt').write_text('Unicode ✓')
    f=Files(policy)
    try:
        assert f.read('docs','résumé.txt')['text']=='Unicode ✓'
        assert f.read('docs','hello.txt',2,1)['text']=='second line\n'
        assert f.walk('docs',text='second')['entries'][0]['matches'][0]['line']==2
    finally:f.close()

def test_binary_limit(policy):
    root=Path(policy.data['roots']['docs']);(root/'bin').write_bytes(b'x\0x');(root/'big').write_text('x\n'*50000)
    f=Files(policy)
    try:
        with pytest.raises(Denied):f.read('docs','bin')
        assert f.read('docs','big')['truncated']
    finally:f.close()

def test_pinned_directory_survives_rename(policy,tmp_path):
    f=Files(policy);root=Path(policy.data['roots']['docs']);root.rename(tmp_path/'old');root.symlink_to('/etc')
    try:
        assert 'hello' in f.read('docs','hello.txt')['text']
        with pytest.raises(Denied):f.read('docs','passwd')
    finally:f.close()

def edit(broker,content='new\n',key='one'):
    return broker.request('caller','request_file_edit',{'path':broker.policy.data['edit_files'][0],'content':content,'format':'text','reason':'test change','idempotency_key':key})

def approve_execute(broker,r):
    broker.approve(r['operation_id'],r['plan_hash'],'test-operator')
    return broker.execute(r['operation_id'])

def test_exact_hash_and_idempotency(broker):
    assert digest({'a':1,'b':2})==digest({'b':2,'a':1})
    r=edit(broker);assert edit(broker)['operation_id']==r['operation_id']
    with pytest.raises(Denied):edit(broker,'changed')
    with pytest.raises(Denied):broker.execute(r['operation_id'])
    with pytest.raises(Denied):broker.approve(r['operation_id'],'0'*64,'attacker')
    assert approve_execute(broker,r)['state']=='SUCCEEDED'
    with pytest.raises(Denied):broker.execute(r['operation_id'])
    with pytest.raises(Denied):broker.approve(r['operation_id'],r['plan_hash'],'attacker')
    assert edit(broker)['state']=='SUCCEEDED'

def test_substitution(broker):
    r=edit(broker); broker.approve(r['operation_id'],r['plan_hash'],'operator')
    row=broker.db.execute('SELECT plan FROM operations WHERE id=?',(r['operation_id'],)).fetchone()
    plan=json.loads(row[0]);plan['arguments']['content']='substituted'
    broker.db.execute('UPDATE operations SET plan=? WHERE id=?',(canonical(plan),r['operation_id']))
    with pytest.raises(Denied):broker.execute(r['operation_id'])

def test_precondition_change_and_replay(broker):
    r=edit(broker);broker.approve(r['operation_id'],r['plan_hash'],'operator')
    Path(broker.policy.data['edit_files'][0]).write_text('externally changed')
    assert broker.execute(r['operation_id'])['state']=='FAILED'
    assert Path(broker.policy.data['edit_files'][0]).read_text()=='externally changed'
    with pytest.raises(Denied):broker.execute(r['operation_id'])

def test_expiration(broker,monkeypatch):
    r=edit(broker);now=time.time();monkeypatch.setattr(time,'time',lambda:now+999)
    with pytest.raises(Denied):broker.approve(r['operation_id'],r['plan_hash'],'operator')
    assert broker.status('caller',r['operation_id'])['state']=='EXPIRED'

def test_policy_change(broker):
    r=edit(broker);p=broker.policy.data.copy();p['revision']+=1;broker.policy.path.write_text(json.dumps(p))
    with pytest.raises(Denied):broker.approve(r['operation_id'],r['plan_hash'],'operator')

def test_cancel_and_identity(broker):
    r=edit(broker)
    with pytest.raises(Denied):broker.status('different-caller',r['operation_id'])
    broker.transition(r['operation_id'],'CANCELLED')
    with pytest.raises(Denied):broker.approve(r['operation_id'],r['plan_hash'],'operator')

def test_edit_backup_validation_restore(broker):
    r=edit(broker);assert approve_execute(broker,r)['state']=='SUCCEEDED'
    path=Path(broker.policy.data['edit_files'][0]);assert path.read_text()=='new\n'
    restore=broker.request('caller','request_restore',{'operation_id':r['operation_id'],'idempotency_key':'restore','reason':'recover'})
    assert approve_execute(broker,restore)['state']=='SUCCEEDED'
    assert path.read_text()=='hello world\nsecond line\n'
    with pytest.raises(Denied):broker.request('caller','request_file_edit',{'path':str(path),'content':'{broken','format':'json','reason':'bad','idempotency_key':'invalid'})
    assert path.read_text().startswith('hello')

def test_quarantine_restart_restore(broker):
    path=Path(broker.policy.data['quarantine_files'][0])
    r=broker.request('caller','request_quarantine',{'path':str(path),'idempotency_key':'q','reason':'quarantine'})
    assert approve_execute(broker,r)['state']=='SUCCEEDED';assert not path.exists()
    b2=Broker(broker.policy,broker.directory)
    try:
        restore=b2.request('caller','request_restore',{'operation_id':r['operation_id'],'idempotency_key':'restore','reason':'recover'})
        assert approve_execute(b2,restore)['state']=='SUCCEEDED';assert path.read_text().startswith('hello')
    finally:b2.close()

def test_redaction():
    value='token=abc123 password=hunter2 Authorization: Bearer abcsecret\n-----BEGIN PRIVATE KEY-----\nsecret key\n-----END PRIVATE KEY-----'
    out=redact(value)
    for secret in ['abc123','hunter2','abcsecret','secret key']: assert secret not in out

def test_no_arbitrary_executor():
    with pytest.raises(Denied):run_fixed(['/usr/bin/python3','-c','print(1)'])

def test_missing_policy(tmp_path):
    with pytest.raises(FileNotFoundError):Policy(tmp_path/'absent')

def test_unknown_policy(policy):
    p=policy.data.copy();p['typo']=1;policy.path.write_text(json.dumps(p))
    with pytest.raises(Denied):Policy(policy.path)

def test_audit_full_blocks_proposal(broker):
    broker.policy.limits['audit_max_bytes']=1
    with pytest.raises(Denied):edit(broker)
    assert broker.db.execute('SELECT count(*) FROM operations').fetchone()[0]==0

def test_global_rate_limit(broker):
    broker.policy.limits['calls_per_minute']=1
    broker.audit('caller','read_text','event',digest({}),'started')
    with pytest.raises(Denied):broker.audit('caller','read_text','event2',digest({}),'started')

def test_event_chain(broker):
    r=edit(broker);approve_execute(broker,r)
    prev='0'*64
    for row in broker.db.execute('SELECT * FROM events ORDER BY seq'):
        assert row['previous']==prev
        assert digest([row['at'],row['correlation'],row['kind'],row['payload'],prev])==row['hash']
        prev=row['hash']

def test_missing_vector_mount(policy):
    with pytest.raises(Denied):check_mount(policy.data['vector'])

def test_deterministic_chunks():
    text='x'*4000
    assert chunks(text)==chunks(text)
    assert len(chunks(text))==4

def test_terminal_state_cannot_be_overwritten(broker):
    r=edit(broker);approve_execute(broker,r)
    with pytest.raises(Denied):broker.transition(r['operation_id'],'DENIED')
    assert broker.status('caller',r['operation_id'])['state']=='SUCCEEDED'


def test_read_pagination_beyond_first_buffer(policy):
    root=Path(policy.data['roots']['docs']);(root/'pages').write_text(''.join(str(i)+'\n' for i in range(30000)))
    f=Files(policy)
    try:
        result=f.read('docs','pages',25001,2)
        assert result['text']=='25000\n25001\n'
        assert result['next_line']==25003
    finally:f.close()

@pytest.mark.parametrize('path',['/etc/sudoers.d/bad','/etc/passwd','/etc/polkit-1/rules.d/bad.rules','/etc/fstab','/etc/systemd/system/loa-broker.service'])
def test_tier4_path_denied_even_if_allowlisted(broker,path):
    with pytest.raises(Denied):broker.safe_parent(path,[path])

def test_target_lock_serializes_approved_changes(broker):
    import fcntl
    r=edit(broker);broker.approve(r['operation_id'],r['plan_hash'],'operator')
    directory=broker.directory/'locks';directory.mkdir(mode=0o700)
    identity=r['plan']['preconditions']
    target=f"file:{identity['device']}:{identity['inode']}"
    fd=os.open(directory/digest(target),os.O_RDWR|os.O_CREAT,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with pytest.raises(Denied) as error:broker.execute(r['operation_id'])
        assert error.value.code=='TARGET_BUSY'
        assert broker.status('caller',r['operation_id'])['state']=='APPROVED'
    finally:os.close(fd)
    assert broker.execute(r['operation_id'])['state']=='SUCCEEDED'
