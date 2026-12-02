import base64,json
from pathlib import Path
import pytest
from loa.core import Denied,Policy
from loa.files import Files
from loa.inference import Inference,SCHEMAS,media_schema


def settings(policy):
    policy.data['inference']={'enabled':True,'socket_path':'/test/inference.sock','timeout_seconds':5,'input_bytes':1024}
    return policy

class API:
    def __init__(self,*args,**kwargs):self.calls=[];self.cancel=False;self.fail=False
    def call(self,method,params,**kwargs):
        self.calls.append((method,params))
        if method=='input.begin':return {'blob_id':'b_'+'a'*32}
        if method=='input.chunk':return {'offset':params['offset']+len(base64.b64decode(params['data_base64']))}
        if method=='infer.submit':return {'job_id':'j_'+'a'*32}
        return {}
    def wait(self,*args,**kwargs):
        if self.fail:
            from inference_client import Fault
            raise Fault('DEADLINE_EXCEEDED','test')
        return {'task':'scoring','scores':[1],'receipt':{'model_id':'model-id'}}

def model():
    return {'model_id':'model-id','task':'scoring','io':{'inference_method':'infer.submit','input_schema':{'type':'object','properties':{'parts':{'type':'array','items':{'type':'object','properties':{'type':{'const':'image'},'blob_id':{'type':'string'}},'required':['type','blob_id'],'additionalProperties':False}}},'required':['parts'],'additionalProperties':False},'options_schema':{'type':'object','maxProperties':0},'output_schema':{'type':'object','required':['task','scores','receipt']}}}


def test_only_three_execution_and_discovery_tools():
    assert set(SCHEMAS)=={'list_models','describe_model','run_model'}
    assert not any('socket' in s['properties'] or 'method' in s['properties'] for s in SCHEMAS.values())


def test_only_real_message_media_resolves_files():
    from loa.inference import map_media_parts

    file_data = {"type": "image", "file": {"location": "docs", "path": "private.png"}}
    tool_call = {"id": "demo", "name": "inspect", "arguments": {"parts": [file_data]}}
    value = {
        "tools": [{"name": "inspect", "inputSchema": {"type": "object", "default": file_data}}],
        "messages": [
            {"role": "user", "parts": [file_data]},
            {"role": "assistant", "parts": [], "tool_calls": [tool_call]},
            {"role": "tool", "tool_call_id": "demo", "parts": [{"type": "text", "text": json.dumps(file_data)}]},
        ],
    }
    uploaded = []
    def upload(part):
        uploaded.append(part)
        return {"type": "image", "blob_id": "uploaded"}
    actual = map_media_parts(value, upload)
    assert uploaded == [file_data]
    assert actual["messages"][0]["parts"] == [{"type": "image", "blob_id": "uploaded"}]
    assert actual["messages"][1:] == value["messages"][1:]
    assert actual["tools"] == value["tools"]


def test_media_upload_is_daemon_only_and_released(policy):
    settings(policy);api=API()
    with_files=Files(policy)
    try:
        bridge=Inference(policy,with_files)
        result=bridge.run(api,model(),{'model':'example','input':{'parts':[{'type':'image','data_base64':base64.b64encode(b'original-image-bytes').decode()}]}},policy.data['inference'])
        assert result['result']['scores']==[1]
        assert {m for m,_ in api.calls}=={'input.begin','input.chunk','input.commit','infer.submit','job.release','input.release'}
        submitted=next(p['request'] for m,p in api.calls if m=='infer.submit')
        assert submitted['input']['parts'][0]['blob_id']=='b_'+'a'*32
        assert 'data_base64' not in submitted['input']['parts'][0]
    finally:with_files.close()


@pytest.mark.parametrize('path',['../../etc/passwd','/etc/passwd','.ssh/key'])
def test_media_uses_existing_file_policy(policy,path):
    settings(policy);files=Files(policy);api=API()
    try:
        with pytest.raises(Denied):Inference(policy,files).run(api,model(),{'model':'x','input':{'parts':[{'type':'image','file':{'root':'docs','path':path}}]}},policy.data['inference'])
        assert not api.calls
    finally:files.close()


def test_timeout_cancels_job_and_releases_uploaded_bytes(policy):
    settings(policy);files=Files(policy);api=API();api.fail=True
    try:
        from inference_client import Fault
        with pytest.raises(Fault):Inference(policy,files).run(api,model(),{'model':'x','input':{'parts':[{'type':'image','data_base64':'YWJj'}]}},policy.data['inference'])
        assert 'job.cancel' in [m for m,_ in api.calls] and 'input.release' in [m for m,_ in api.calls]
    finally:files.close()


def test_daemon_handles_and_options_cannot_be_injected(policy):
    settings(policy);files=Files(policy)
    try:
        for value in [{'parts':[{'type':'image','blob_id':'other-users-handle'}]},{'parts':[{'type':'image','file':{'root':'docs','path':'hello.txt'},'data_base64':'YWJj'}]}]:
            api=API()
            with pytest.raises(Denied):Inference(policy,files).run(api,model(),{'model':'x','input':value},policy.data['inference'])
            assert not api.calls
    finally:files.close()
