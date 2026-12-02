"""0.3 product acceptance: real user files, preferences, recovery and worktrees."""
import json
import os
from pathlib import Path
import subprocess
import time
import uuid
import pytest
from test_workspace import workspace, call, finish
from loa.workspace_server import Workspace
from loa.workspace_files import sha

@pytest.mark.parametrize('kind,source,key,new,expected',[
 ('json','{\n  "theme": "light",\n  "token": "KEEP-THIS-SECRET",\n  "other": 7\n}\n',['theme'],'dark','  "token": "KEEP-THIS-SECRET",'),
 ('ini','; untouched comment\n[appearance]\ntheme = light ; theme comment\ntoken = KEEP-THIS-SECRET\n',['appearance','theme'],'dark','theme = dark ; theme comment'),
 ('toml','# untouched comment\n[appearance]\ntheme = "light" # theme comment\ntoken = "KEEP-THIS-SECRET"\n',['appearance','theme'],'dark','theme = "dark" # theme comment'),
])
def test_config_roundtrip_secret_preservation_and_undo(workspace,kind,source,key,new,expected):
 app,root,_=workspace;path='settings.'+kind;(root/path).write_text(source)
 current=call(app,'config_get',root='project',path=path)
 assert 'KEEP-THIS-SECRET' not in json.dumps(current)
 changed=call(app,'config_set',root='project',path=path,key=key,value=new,expected_sha256=current['sha256'])
 assert changed['verified'] and 'KEEP-THIS-SECRET' not in json.dumps(changed)
 assert expected in (root/path).read_text() and 'KEEP-THIS-SECRET' in (root/path).read_text()
 assert call(app,'config_get',root='project',path=path,key=key)['value']==new
 call(app,'undo',transaction_id=changed['transaction_id'])
 assert (root/path).read_text()==source
 assert call(app,'undo',transaction_id=changed['transaction_id'])['replayed']

@pytest.mark.parametrize('key',['first','middle','last'])
def test_json_reset_removes_only_selected_override(workspace,key):
 app,root,_=workspace;source='{ "first":1, "middle":2, "last":3 }\n';(root/'settings.json').write_text(source)
 result=call(app,'config_reset',root='project',path='settings.json',key=[key])
 assert key not in json.loads((root/'settings.json').read_text())
 call(app,'undo',transaction_id=result['transaction_id']);assert (root/'settings.json').read_text()==source

def test_config_conflict_and_effect_handoff(workspace):
 app,root,_=workspace;(root/'settings.json').write_text('{"theme":"light","remoteAccess":false,"token":"hidden"}')
 old=call(app,'config_get',root='project',path='settings.json')
 (root/'settings.json').write_text('{"theme":"blue","remoteAccess":false,"token":"hidden"}')
 result=app.call('workspace_config_set',{'root':'project','path':'settings.json','key':['theme'],'value':'dark','expected_sha256':old['sha256']})
 assert result['error']['code']=='EDIT_CONFLICT'
 for key,value in [('remoteAccess',True),('token','new')]:
  result=app.call('workspace_config_set',{'root':'project','path':'settings.json','key':[key],'value':value})
  assert result['error']['code']=='USER_ACTION_REQUIRED'
 assert json.loads((root/'settings.json').read_text())['theme']=='blue'

def test_multiline_toml_is_not_silently_rewritten(workspace):
 app,root,_=workspace;source='theme = """light\ntext"""\n';(root/'settings.toml').write_text(source)
 result=app.call('workspace_config_set',{'root':'project','path':'settings.toml','key':['theme'],'value':'dark'})
 assert result['error']['code']=='ROUNDTRIP_UNSUPPORTED' and (root/'settings.toml').read_text()==source

def test_preferences_survive_reconnect_without_losing_results(workspace):
 app,_,config=workspace;page=call(app,'list',root='project')['result_id']
 changed=call(app,'preferences',key='result_limit',value=10)
 other=Workspace(config)
 try:
  assert call(other,'preferences')['values']['result_limit']==10
  assert call(other,'result',result_id=page)['entries']
 finally:other.close()
 call(app,'preferences',**changed['undo']['arguments'])

def test_native_project_dependencies_outputs_streaming_cancel(workspace):
 app,root,_=workspace
 (root/'.venv').mkdir();(root/'.venv/python').symlink_to('/usr/bin/python3')
 (root/'module.py').write_text('ANSWER=42\n')
 code="import module;from pathlib import Path;assert module.ANSWER==42;assert 'NoNewPrivs:\\t1' in Path('/proc/self/status').read_text();Path('real-output').write_text('done');print('native passed')"
 job=call(app,'run',root='project',argv=['.venv/python','-c',code])
 assert job['state']=='completed' and 'native passed' in job['output']['text']
 assert (root/'real-output').read_text()=='done'
 job=call(app,'run',root='project',argv=['python3','-c','import time;print("progress",flush=True);time.sleep(20)'],wait_ms=0)
 deadline=time.monotonic()+3
 while time.monotonic()<deadline:
  output=call(app,'job_output',job_id=job['job_id'])
  if 'progress' in output['text']:break
  time.sleep(.05)
 assert 'progress' in output['text'] and output['state']=='running' and output['next_offset'] is not None
 call(app,'job_cancel',job_id=job['job_id']);assert finish(app,job)['state']=='cancelled'

def test_binary_move_trash_restore_and_conflicts(workspace):
 app,root,_=workspace;(root/'image.bin').write_bytes(bytes(range(256)))
 revision=call(app,'stat',root='project',path='image.bin')['sha256']
 moved=call(app,'transfer',root='project',path='image.bin',destination='renamed.bin',expected_sha256=revision)
 assert not (root/'image.bin').exists() and (root/'renamed.bin').exists()
 call(app,'restore',operation_id=moved['operation_id']);assert (root/'image.bin').exists()
 trashed=call(app,'transfer',root='project',path='image.bin',trash=True,expected_sha256=revision)
 assert not (root/'image.bin').exists()
 (root/'image.bin').write_text('later user edit')
 result=app.call('workspace_restore',{'operation_id':trashed['operation_id']})
 assert result['error']['code']=='EDIT_CONFLICT'
 (root/'image.bin').unlink();call(app,'restore',operation_id=trashed['operation_id'])
 assert (root/'image.bin').read_bytes()==bytes(range(256))
 assert call(app,'restore',operation_id=trashed['operation_id'])['replayed']

def test_selective_edit_link_and_hardlink_replacement(workspace):
 app,root,_=workspace;(root/'link').symlink_to(root/'hello.txt');os.link(root/'hello.txt',root/'hard')
 before=(root/'hard').read_text()
 result=call(app,'edit',root='project',path='link',replacements=[{'old':'hello world','new':'good morning'}])
 assert (root/'link').is_symlink() and (root/'hello.txt').read_text().startswith('good morning')
 assert (root/'hard').read_text()==before
 call(app,'undo',transaction_id=result['transaction_id']);assert (root/'hello.txt').read_text()==before

def test_find_large_file_and_read_many_partial(workspace):
 app,root,_=workspace
 with (root/'large.bin').open('wb') as f:f.truncate(10000000)
 assert any(e['path']=='large.bin' for e in call(app,'find',root='project',glob='*.bin')['entries'])
 result=call(app,'read_many',root='project',paths=['hello.txt','missing'])
 assert result['entries'][0]['ok'] and not result['entries'][1]['ok']

def test_optional_backend_and_audit_do_not_block_diagnostics(workspace,monkeypatch):
 app,_,_=workspace
 monkeypatch.setattr(app.store,'audit',lambda *a,**k:(_ for _ in ()).throw(OSError('offline')))
 assert call(app,'diagnostics',operation='memory_status')['memory']['MemTotal']
 assert call(app,'service',operation='status',scope='user',unit='unrelated-missing.service')['operation']=='status'
 assert app.call('workspace_service',{'operation':'restart','scope':'system','unit':'ssh.service'})['error']['code']=='USER_ACTION_REQUIRED'

def test_scope_revocation_blocks_undo(workspace):
 app,root,config=workspace
 result=call(app,'edit',root='project',path='hello.txt',replacements=[{'old':'hello world','new':'updated'}])
 app.policy.data['roots']['project']['writable']=False
 assert app.call('workspace_undo',{'transaction_id':result['transaction_id']})['error']['code']=='READ_ONLY_ROOT'

def test_real_linked_git_worktree_and_staging(workspace):
 app,root,_=workspace
 repo=root/'repo';repo.mkdir()
 def git(*args):return subprocess.run(['/usr/bin/git',*args],check=True,capture_output=True)
 git('init','-q',str(repo));git('-C',str(repo),'config','user.name','Test');git('-C',str(repo),'config','user.email','test@example.invalid')
 (repo/'file.txt').write_text('initial');git('-C',str(repo),'add','.');git('-C',str(repo),'commit','-qm','initial')
 tree=root/'tree';git('-C',str(repo),'worktree','add','-qb','feature',str(tree))
 (tree/'file.txt').write_text('changed')
 assert 'file.txt' in call(app,'git',root='project',cwd='tree',operation='status')['stdout']
 assert call(app,'git',root='project',cwd='tree',operation='stage',paths=['file.txt'])['exit_code']==0
 assert call(app,'git',root='project',cwd='tree',operation='commit',message='typed commit')['exit_code']==0
 assert call(app,'git',root='project',cwd='tree',operation='create_branch',branch='next')['exit_code']==0

def test_background_search_results_and_readonly_scope(workspace):
 app,_,_=workspace
 # Worker reloads the host configuration; parent read-only flag tests runner admission.
 app.policy.data['roots']['project']['writable']=False
 job=call(app,'search_start',root='project',query='hello')
 assert finish(app,job)['state']=='completed'
 result=call(app,'search_result',job_id=job['job_id'])
 assert len(result['entries'])==2

def test_desktop_adapter_effects_and_undo_with_test_backend(workspace,monkeypatch):
 app,_,_=workspace;values={'color-scheme':"'default'"}
 def command(*args):
  op=args[0]
  if op=='list-schemas':return 'org.gnome.desktop.interface'
  if op=='list-keys':return 'color-scheme'
  if op=='get':return values[args[2]]
  if op=='range':return "enum\n'default'\n'prefer-dark'"
  if op=='writable':return 'true'
  if op=='set':values[args[2]]=repr(json.loads(args[3])) if args[3].startswith('"') else args[3];return ''
  if op=='reset':values[args[2]]="'default'";return ''
 monkeypatch.setattr(app.desktop,'command',command)
 assert call(app,'desktop')['entries'][0]['key']=='color-scheme'
 result=call(app,'desktop',operation='set',schema='org.gnome.desktop.interface',key='color-scheme',value='prefer-dark')
 assert result['verified']
 assert call(app,'desktop_undo',operation_id=result['operation_id'])['verified']
 assert app.call('workspace_desktop',{'operation':'set','schema':'org.gnome.desktop.interface','key':'remote-login','value':True})['error']['code']=='USER_ACTION_REQUIRED'
