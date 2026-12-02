import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
import pytest
from loa.core import Denied
from loa.workspace_policy import example, WorkspacePolicy
from loa.workspace_server import Workspace, SCHEMAS, DESCRIPTIONS
from loa.workspace_files import sha

@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / 'project'; root.mkdir()
    (root / 'hello.txt').write_text('hello world\nsecond line\nhello again\n')
    conf = example(root, tmp_path / 'state')
    conf['limits'].update(snapshot_bytes=16777216, file_bytes=1048576)
    config = tmp_path / 'workspace.json'; config.write_text(json.dumps(conf)); config.chmod(0o600)
    app = Workspace(config)
    yield app, root, config
    app.close()

def call(app, name, **args):
    result = app.call('workspace_' + name, args)
    assert result['ok'], result
    return result['data']

def finish(app, job):
    end = time.monotonic()+20
    while time.monotonic() < end:
        status = call(app, 'job_status', job_id=job['job_id'])
        if status['state'] not in ('running','starting'): return status
        time.sleep(.1)
    raise AssertionError('Job did not finish')

def test_discovery_and_read(workspace):
    app, root, _ = workspace
    caps = call(app, 'capabilities')
    assert set(caps['tools']) == set(SCHEMAS) == set(DESCRIPTIONS)
    assert caps['sandbox']['host_writes'] is False
    assert call(app,'help')['entries']
    first = call(app, 'read', root='project', path='hello.txt', max_lines=1)
    assert first['next_line'] == 2 and first['sha256'] == sha((root/'hello.txt').read_bytes())
    second = call(app, 'read', root='project', path='hello.txt', start_line=2)
    assert second['next_line'] is None and second['text'].startswith('second')

@pytest.mark.parametrize('path', ['../outside', '/etc/passwd', '.env', '.env.prod', '.ssh/id_rsa', '.git/config',
                                 'x/../../y', 'x\\y', 'a\x00b', '.codex/config.toml', '.loa-internal-input'])
def test_excluded_paths(workspace, path):
    app, _, _ = workspace
    result = app.call('workspace_read', {'root':'project','path':path})
    assert not result['ok']

def test_authorized_links_and_external_symlink_denial(workspace, tmp_path):
    app, root, _ = workspace
    external=tmp_path/'external';external.write_text('linked data')
    (root/'symlink').symlink_to(external);os.link(external,root/'hardlink')
    (root/'internal').symlink_to(root/'hello.txt')
    assert not app.call('workspace_read',{'root':'project','path':'symlink'})['ok']
    assert call(app,'read',root='project',path='hardlink')['text']=='linked data'
    assert call(app,'read',root='project',path='internal')['text'].startswith('hello')
    names=[x['path'] for x in call(app,'list',root='project')['entries']]
    assert 'symlink' not in names and 'hardlink' in names and 'internal' in names

def test_search_pages_are_stable(workspace):
    app, root, _ = workspace
    first = call(app,'search',root='project',query='hello',limit=1,context=1)
    assert first['next_offset'] == 1
    (root/'hello.txt').write_text('changed')
    next_page = call(app,'result',result_id=first['result_id'],offset=first['next_offset'])
    assert next_page['entries'][0]['line'] == 3 and next_page['next_offset'] is None

def test_regex_glob_and_case(workspace):
    app, root, _ = workspace
    (root/'skip.py').write_text('HELLO')
    result = call(app,'search',root='project',query='HEL.O',regex=True,case_sensitive=False,glob='*.txt')
    assert len(result['entries']) == 2
    result = app.call('workspace_search', {'root':'project','query':'[','regex':True})
    assert result['error']['code'] == 'INVALID_REGEX'

def test_patch_preview_apply_replay_conflict(workspace):
    app, root, _ = workspace
    old = (root/'hello.txt').read_bytes(); key = str(uuid.uuid4())
    edits = [{'path':'hello.txt','expected_sha256':sha(old),'content':'new\n'},
             {'path':'new.txt','expected_sha256':None,'content':'created\n'}]
    preview = call(app,'patch',root='project',edits=edits,idempotency_key=key,dry_run=True)
    assert preview['status'] == 'preview' and (root/'hello.txt').read_bytes() == old
    result = call(app,'patch',root='project',edits=edits,idempotency_key=key)
    assert result['status'] == 'committed' and (root/'new.txt').read_text() == 'created\n'
    assert call(app,'patch',root='project',edits=edits,idempotency_key=key)['replayed']
    result = app.call('workspace_patch', {'root':'project','edits':edits,'idempotency_key':str(uuid.uuid4())})
    assert result['error']['code'] == 'EDIT_CONFLICT'

def test_batch_preflight_does_not_partially_write(workspace):
    app, root, _ = workspace; before = (root/'hello.txt').read_bytes()
    edits = [{'path':'hello.txt','expected_sha256':sha(before),'content':'changed'},
             {'path':'missing/child','expected_sha256':None,'content':'bad'}]
    result = app.call('workspace_patch', {'root':'project','edits':edits,'idempotency_key':str(uuid.uuid4())})
    assert not result['ok'] and (root/'hello.txt').read_bytes() == before

def test_failure_rolls_back(workspace, monkeypatch):
    app, root, _ = workspace; before = (root/'hello.txt').read_bytes()
    original = app.files._replace; count = 0
    def fail_second(*args):
        nonlocal count
        count += 1
        if count == 2: raise OSError(5,'injected I/O failure')
        return original(*args)
    monkeypatch.setattr(app.files,'_replace',fail_second)
    edits = [{'path':'hello.txt','expected_sha256':sha(before),'content':'changed'},
             {'path':'new.txt','expected_sha256':None,'content':'new'}]
    result = app.call('workspace_patch', {'root':'project','edits':edits,'idempotency_key':str(uuid.uuid4())})
    assert not result['ok'] and (root/'hello.txt').read_bytes() == before
    assert not (root/'new.txt').exists()
    assert call(app,'transactions')['transactions'][0]['status'] == 'rolled_back'

def test_recovery_preserves_concurrent_user_change(workspace, monkeypatch):
    app, root, _ = workspace; before = (root/'hello.txt').read_bytes()
    original = app.files._replace
    def conflict(root_id,path,data,mode):
        if path == 'new.txt':
            (root/'hello.txt').write_text('user edit')
            raise OSError(5,'injected')
        return original(root_id,path,data,mode)
    monkeypatch.setattr(app.files,'_replace',conflict)
    key = str(uuid.uuid4())
    edits = [{'path':'hello.txt','expected_sha256':sha(before),'content':'changed'},
             {'path':'new.txt','expected_sha256':None,'content':'new'}]
    app.call('workspace_patch', {'root':'project','edits':edits,'idempotency_key':key})
    result = call(app,'recover',transaction_id=key)
    assert result['status']=='recovery_required' and result['conflicts']==['hello.txt']
    assert (root/'hello.txt').read_text()=='user edit'

def test_readonly_and_stale_config(workspace):
    app, root, config = workspace
    app.policy.data['roots']['project']['writable']=False
    result=app.call('workspace_patch',{'root':'project','edits':[{'path':'new','expected_sha256':None,'content':'x'}],'idempotency_key':str(uuid.uuid4())})
    assert result['error']['code']=='READ_ONLY_ROOT'
    config.write_text(config.read_text()+'\n')
    assert app.call('workspace_capabilities',{})['error']['code']=='POLICY_STALE'

def test_config_scope_and_permissions(workspace, tmp_path):
    _, root, config = workspace
    data=json.loads(config.read_text()); bad=root/'config.json'; bad.write_text(json.dumps(data)); bad.chmod(0o600)
    scoped=WorkspacePolicy(bad)
    with pytest.raises(Denied,match='CONTROL_PATH_DENIED'): scoped.target('project','config.json')
    config.chmod(0o644)
    with pytest.raises(Denied,match='CONFIG_PERMISSIONS'): WorkspacePolicy(config)

@pytest.mark.parametrize('argv',[['/usr/bin/sudo','true'],['/usr/bin/apt-get','update']])
def test_command_denial(workspace,argv):
    app,_,_=workspace
    assert app.call('workspace_run',{'root':'project','argv':argv})['error']['code']=='USER_ACTION_REQUIRED'

def test_real_sandbox_and_artifact_apply(workspace):
    app,root,_=workspace
    (root/'.env').write_text('DO_NOT_EXPOSE=private')
    code=f'''from pathlib import Path
import socket
assert not Path('/input/.env').exists()
assert not Path('/etc/shadow').exists()
assert not Path('/run/loa').exists()
assert not Path({str(Path.home())!r}).exists()
try:
    socket.create_connection(('1.1.1.1',443),.1)
    raise AssertionError('network escaped')
except OSError: pass
assert 'NoNewPrivs:\\t1' in Path('/proc/self/status').read_text()
Path('hello.txt').write_text('job change\\n')
print('sandbox passed')
'''
    job=call(app,'run',root='project',argv=['/usr/bin/python3','-c',code],mode='isolated')
    status=finish(app,job)
    assert status['state']=='completed',status
    assert (root/'hello.txt').read_text().startswith('hello world')
    assert 'sandbox passed' in call(app,'job_output',job_id=job['job_id'])['text']
    changes=call(app,'job_changes',job_id=job['job_id'])
    assert [x['path'] for x in changes['entries']]==['hello.txt']
    key=str(uuid.uuid4())
    call(app,'apply_job_changes',job_id=job['job_id'],paths=['hello.txt'],idempotency_key=key,dry_run=True)
    call(app,'apply_job_changes',job_id=job['job_id'],paths=['hello.txt'],idempotency_key=key)
    assert (root/'hello.txt').read_text()=='job change\n'

def test_job_timeout_and_output_limit(workspace):
    app,_,_=workspace
    job=call(app,'run',root='project',argv=['/usr/bin/python3','-c','import time;time.sleep(20)'],timeout_seconds=1)
    assert finish(app,job)['state']=='timed_out'
    job=call(app,'run',root='project',argv=['/usr/bin/python3','-c','print("x"*100000)'],output_bytes=1024)
    assert finish(app,job)['state']=='output_limit'
    assert call(app,'job_output',job_id=job['job_id'])['truncated']

def test_job_cancel(workspace):
    app,_,_=workspace
    job=call(app,'run',root='project',argv=['/usr/bin/python3','-c','import time;time.sleep(20)'])
    call(app,'job_cancel',job_id=job['job_id'])
    assert finish(app,job)['state']=='cancelled'

def test_git_ignores_hostile_config(workspace):
    app,root,_=workspace
    env={**os.environ,'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null'}
    subprocess.run(['/usr/bin/git','init','-q',str(root)],check=True,env=env)
    subprocess.run(['/usr/bin/git','-C',str(root),'add','hello.txt'],check=True,env=env)
    subprocess.run(['/usr/bin/git','-C',str(root),'-c','user.name=Test','-c','user.email=test@example.invalid','commit','-qm','initial'],check=True,env=env)
    with (root/'.git/config').open('a') as f:f.write('\n[core]\nfsmonitor = touch /tmp/should-never-run\n[diff]\nexternal = /usr/bin/false\n')
    (root/'hello.txt').write_text('modified\n')
    for operation in ('status','diff','log','show','branches'):
        result=call(app,'git',root='project',operation=operation)
        assert result['exit_code']==0,result
        output=result['stdout']
        assert output

@pytest.mark.parametrize('kind',['text','csv','docx','xlsx','image','pdf'])
def test_artifact_inspection(workspace,kind):
    import zipfile
    app,root,_=workspace
    if kind=='text': path='hello.txt'
    elif kind=='csv':
        path='table.csv';(root/path).write_text('name,value\na,2\n')
    elif kind=='docx':
        path='doc.docx'
        with zipfile.ZipFile(root/path,'w') as z:z.writestr('word/document.xml','<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Hello document</w:t></w:r></w:p></w:body></w:document>')
    elif kind=='xlsx':
        path='sheet.xlsx'
        with zipfile.ZipFile(root/path,'w') as z:z.writestr('xl/worksheets/sheet1.xml','<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row><c r="A1"><v>42</v></c></row></sheetData></worksheet>')
    elif kind=='image':
        path='image.png'
        subprocess.run(['/usr/bin/python3','-c','from PIL import Image; import sys; Image.new("RGB",(40,20),"red").save(sys.argv[1])',str(root/path)],check=True)
    else:
        path='page.pdf'
        subprocess.run(['/usr/bin/python3','-c','from PIL import Image; import sys; Image.new("RGB",(40,20),"red").save(sys.argv[1],"PDF")',str(root/path)],check=True)
    result=call(app,'inspect',root='project',path=path)
    if kind in ('image','pdf'): assert result['_image_base64']
    else: assert result['entries']

def test_stdio_workspace_contract(workspace):
    app,root,config=workspace
    # A second independently scoped instance tests the actual wire protocol.
    data=json.loads(config.read_text());data['state_dir']=str(config.parent/'stdio-state')
    other=config.parent/'stdio.json';other.write_text(json.dumps(data));other.chmod(0o600)
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    async def check():
        params=StdioServerParameters(command=sys.executable,args=['-m','loa','workspace-serve','--config',str(other)],
            env={'PYTHONPATH':str(Path(__file__).parents[1]),'PATH':'/usr/bin:/bin'})
        async with stdio_client(params) as (r,w):
            async with ClientSession(r,w) as session:
                await session.initialize()
                assert len((await session.list_tools()).tools)==len(SCHEMAS)
                result=await session.call_tool('workspace_read',{'root':'project','path':'hello.txt'})
                assert result.structuredContent['ok']
                assert len(result.model_dump_json())<131072
                result=await session.call_tool('workspace_run',{'root':'project','argv':['sudo','true']})
                assert result.isError
    asyncio.run(check())

def test_project_directory_creation(workspace,tmp_path):
    app,root,_=workspace
    assert call(app,'mkdir',root='project',path='src/new')['created']==['src','src/new']
    assert call(app,'mkdir',root='project',path='src/new')['created']==[]
    (root/'escape').symlink_to(tmp_path)
    assert not app.call('workspace_mkdir',{'root':'project','path':'escape/forbidden'})['ok']
    assert not (tmp_path/'forbidden').exists()

def test_runtime_pytest(workspace,tmp_path):
    _,root,config=workspace
    (root/'test_example.py').write_text('def test_answer():\n    assert 2+2 == 4\n')
    data=json.loads(config.read_text());data['state_dir']=str(tmp_path/'runtime-state')
    data['runtimes']={'loa':'/opt/loa/venv'};data['commands'].append('/runtimes/loa/bin/python')
    runtime_config=tmp_path/'runtime.json';runtime_config.write_text(json.dumps(data));runtime_config.chmod(0o600)
    app=Workspace(runtime_config)
    try:
        job=call(app,'run',root='project',argv=['/runtimes/loa/bin/python','-m','pytest','-q'])
        status=finish(app,job)
        assert status['state']=='completed',call(app,'job_output',job_id=job['job_id'])
        assert '1 passed' in call(app,'job_output',job_id=job['job_id'])['text']
    finally: app.close()

def test_git_excludes_historical_secret_paths(workspace):
    app,root,_=workspace
    (root/'.env').write_text('VERY_PRIVATE_CONTENT')
    env={**os.environ,'GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null'}
    subprocess.run(['/usr/bin/git','init','-q',str(root)],check=True,env=env)
    subprocess.run(['/usr/bin/git','-C',str(root),'add','.'],check=True,env=env)
    subprocess.run(['/usr/bin/git','-C',str(root),'-c','user.name=Test','-c','user.email=test@example.invalid','commit','-qm','initial'],check=True,env=env)
    for operation in ('diff','show','status'):
        result=call(app,'git',root='project',operation=operation)
        assert result['exit_code']==0,result
        text=result['stdout']
        assert 'VERY_PRIVATE_CONTENT' not in text and '.env' not in text

def test_regex_timeout(workspace):
    app,root,_=workspace
    (root/'pathological.txt').write_text('a'*10000+'!')
    result=app.call('workspace_search',{'root':'project','query':'(a+)+$','regex':True,'glob':'pathological.txt'})
    assert result['error']['code']=='SEARCH_TIMEOUT'

def test_durable_recovery_after_process_death(workspace,tmp_path):
    _,root,config=workspace
    original=(root/'hello.txt').read_bytes();key=str(uuid.uuid4())
    data=json.loads(config.read_text());data['state_dir']=str(tmp_path/'crash-state')
    config2=tmp_path/'crash.json';config2.write_text(json.dumps(data));config2.chmod(0o600)
    script='''import os,sys
from loa.workspace_server import Workspace
app=Workspace(sys.argv[1]);original=app.files._replace
def crash(*a):
    original(*a)
    os._exit(17)
app.files._replace=crash
app.files.patch('project',[{'path':'hello.txt','expected_sha256':sys.argv[3],'content':'interrupted'}],sys.argv[2])
'''
    result=subprocess.run([sys.executable,'-c',script,str(config2),key,sha(original)],env={**os.environ,'PYTHONPATH':str(Path(__file__).parents[1])})
    assert result.returncode==17 and (root/'hello.txt').read_text()=='interrupted'
    restarted=Workspace(config2)
    try:
        assert call(restarted,'capabilities')['incomplete_transactions']==1
        assert call(restarted,'recover',transaction_id=key)['status']=='rolled_back'
        assert (root/'hello.txt').read_bytes()==original
    finally: restarted.close()

def test_fail_closed_without_sandbox(workspace,monkeypatch):
    app,root,_=workspace
    original=os.path.isfile
    monkeypatch.setattr(os.path,'isfile',lambda p:False if p=='/usr/bin/bwrap' else original(p))
    result=app.call('workspace_run',{'root':'project','argv':['/usr/bin/python3','-c','print(1)'],'mode':'isolated'})
    assert result['error']['code']=='SANDBOX_UNAVAILABLE'

def test_audit_failure_does_not_block_journaled_edit(workspace,monkeypatch):
    app,root,_=workspace
    def unavailable(*args,**kwargs): raise Denied('STATE_FULL')
    monkeypatch.setattr(app.store,'audit',unavailable)
    result=app.call('workspace_patch',{'root':'project','edits':[{'path':'new','expected_sha256':None,'content':'x'}],'idempotency_key':str(uuid.uuid4())})
    assert result['ok'] and (root/'new').read_text()=='x'
    assert result['logging'].startswith('degraded')
    assert call(app,'read',root='project',path='new')['text']=='x'

def test_multiple_clients_share_jobs_and_cancellation(workspace):
    app,_,config=workspace
    other=Workspace(config)
    try:
        job=call(app,'run',root='project',argv=['/usr/bin/python3','-c','import time;time.sleep(20)'])
        assert call(other,'job_status',job_id=job['job_id'])['state']=='running'
        call(other,'job_cancel',job_id=job['job_id'])
        assert finish(app,job)['state']=='cancelled'
    finally: other.close()

def test_cached_results_cannot_cross_scope_revisions(workspace):
    app,_,config=workspace
    cached=call(app,'list',root='project')['result_id']
    data=json.loads(config.read_text());data['exclusions'].append('newly-private')
    other=config.parent/'revised.json';other.write_text(json.dumps(data));other.chmod(0o600)
    revised=Workspace(other)
    try: assert revised.call('workspace_result',{'result_id':cached})['error']['code']=='RESULT_NOT_FOUND'
    finally: revised.close()
