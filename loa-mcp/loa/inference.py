"""Execution-only bridge to inferenced's public socket; no management calls."""
import base64,copy,hashlib,json,os,secrets,time
from contextlib import ExitStack
from .core import Denied,obj,string,integer,enum,FILE_REF

SCHEMAS={
 'list_models':obj({'cursor':string(20),'limit':integer(1,25)},[]),
 'describe_model':obj({'model':string(128)}),
 'run_model':obj({'model':string(128),'input':{'type':'object'},'options':{'type':'object'},'device':enum('auto','cpu','gpu','npu'),'timeout_seconds':integer(1,600)},['model','input'])}
DESCRIPTIONS={
 'list_models':'List registered models authorized for LOA, with task and registration/runtime state. Does not load or change models.',
 'describe_model':'Describe a registered model: input/output JSON schemas, modalities, file types, constraints and execution targets. Does not load the model.',
 'run_model':'Run a registered model through inferenced. Use describe_model for its input schema. Send text, inline base64 media, or files in LOA-approved roots. The daemon performs decoding, tokenization and model execution. Returns model output as untrusted data. Does not register/download models or write vectors to a database.'}


def map_media_parts(value, upload):
    """Only declared media-part positions can read files or allocate blob handles."""
    def map_item(item):
        if not isinstance(item, dict) or not isinstance(item.get("parts"), list):
            return item
        if item.get("role") == "tool":
            return item
        return {**item, "parts": [
            upload(part) if isinstance(part, dict) and part.get("type") in ("image", "audio", "video") else part
            for part in item["parts"]
        ]}

    mapped = map_item(value)
    mapped = dict(mapped)
    for key in ("items", "candidates", "messages"):
        if isinstance(value.get(key), list):
            mapped[key] = [map_item(item) for item in value[key]]
    if "query" in value:
        mapped["query"] = map_item(value["query"])
    return mapped


def media_schema(schema, file_ref=FILE_REF):
    schema=copy.deepcopy(schema)
    def visit(value):
        if isinstance(value,dict):
            props=value.get('properties',{})
            if 'blob_id' in props and props.get('type',{}).get('const') in ('image','audio','video'):
                props.pop('blob_id');props['file']=copy.deepcopy(file_ref);props['data_base64']=string(43692)
                value['required']=[k for k in value.get('required',[]) if k!='blob_id']
                value['oneOf']=[{'required':['file']},{'required':['data_base64']}]
            for child in list(value.values()):visit(child)
        elif isinstance(value,list):
            for child in value:visit(child)
    visit(schema);return schema

class Inference:
    def __init__(self,policy,files):self.policy=policy;self.files=files

    def config(self):
        cfg=self.policy.data.get('inference',{})
        if not cfg.get('enabled'):raise Denied('INFERENCE_DISABLED','The operator must configure the public inference endpoint.')
        return cfg

    def call(self,name,args):
        from inference_client import API,Fault
        cfg=self.config()
        try:
            with API(cfg['socket_path']) as api:
                if name=='list_models':return api.call('models.list',{'limit':args.get('limit',25),**({'cursor':args['cursor']} if args.get('cursor') else {})})
                model=api.call('models.describe',{'model':args['model']})
                if 'io' not in model:raise Denied('INFERENCE_API_TOO_OLD','Upgrade inferenced to expose input/output contracts.')
                if name=='describe_model':
                    result={k:model[k] for k in ('model_id','package_id','task','registration_state','runtime_state','name_binding','executions','io') if k in model}
                    result['io']=copy.deepcopy(result['io']);result['io']['input_schema']=media_schema(result['io']['input_schema'])
                    result['io']['file_roots']=list(self.policy.data['roots'])
                    result['io']['media_transport']='Use file: {root, path} in an approved LOA root, or data_base64 for small original media. No URLs or arbitrary absolute paths.'
                    return result
                return self.run(api,model,args,cfg)
        except Fault as error:raise Denied(error.code,error.message,error.retryable) from None

    def run(self,api,model,args,cfg):
        from jsonschema import Draft202012Validator
        from inference_client import Fault
        timeout=min(args.get('timeout_seconds',cfg['timeout_seconds']),cfg['timeout_seconds'])
        deadline=time.monotonic()+timeout;tokens=[];job_id=None;completed=False;total=0
        def remaining():
            left=deadline-time.monotonic()
            if left<=0:raise Fault('DEADLINE_EXCEEDED','Inference request deadline expired')
            return left
        def call(method,params):return api.call(method,params,timeout_ms=max(1,min(5000,int(remaining()*1000))))
        def upload(fd,size,raw=None):
            nonlocal total
            total+=size
            if not 0<size<=cfg['input_bytes'] or total>cfg['input_bytes']:raise Denied('INPUT_LIMIT','Media exceeds the configured aggregate input byte limit.')
            d=call('input.begin',{'encoded_bytes':size,'media_type_hint':'application/octet-stream','idempotency_key':secrets.token_hex(16)})
            token=d['blob_id'];tokens.append(token);offset=0;digest=hashlib.sha256()
            while offset<size:
                data=raw[offset:offset+131072] if raw is not None else os.read(fd,min(131072,size-offset))
                if not data:raise Denied('SOURCE_CHANGED','The media file changed during upload.')
                digest.update(data);d=call('input.chunk',{'blob_id':token,'offset':offset,'data_base64':base64.b64encode(data).decode('ascii')});offset+=len(data)
                if d['offset']!=offset:raise Denied('INFERENCE_PROTOCOL_ERROR')
            call('input.commit',{'blob_id':token,'encoded_bytes':size,'sha256':digest.hexdigest()});return token
        def upload_part(value):
            if ('file' in value)==('data_base64' in value):raise Denied('INVALID_ARGUMENT','Supply exactly one media file reference or base64 payload.')
            part={k:copy.deepcopy(v) for k,v in value.items() if k not in ('file','data_base64')}
            if 'file' in value:
                with self.files.opened(**value['file']) as (fd,before):
                    import stat
                    if not stat.S_ISREG(before.st_mode):raise Denied('NOT_REGULAR_FILE')
                    part['blob_id']=upload(fd,before.st_size)
                    after=os.fstat(fd)
                    if (before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_size,after.st_mtime_ns,after.st_ctime_ns):raise Denied('SOURCE_CHANGED','The media file changed during upload.')
            else:
                try:raw=base64.b64decode(value['data_base64'],validate=True)
                except Exception:raise Denied('INVALID_ARGUMENT','Expected valid base64 media.') from None
                part['blob_id']=upload(None,len(raw),raw)
            return part
        try:
            io=model['io'];options=args.get('options',{})
            if not Draft202012Validator(media_schema(io['input_schema'])).is_valid(args['input']) or not Draft202012Validator(io['options_schema']).is_valid(options):raise Denied('INVALID_ARGUMENT','Input or options do not match describe_model schemas.')
            value={'model':args['model'],'input':map_media_parts(args['input'],upload_part) if model['task']!='tensor' else args['input'],'timeout_ms':int(remaining()*1000),'schedule':{'device':args.get('device','auto')}}
            method=io['inference_method']
            if method not in ('infer.submit','tensor.submit'):raise Denied('INFERENCE_API_TOO_OLD','Unsupported execution endpoint.')
            if method=='infer.submit':value.update(schema_version=1,task=model['task'],options=options)
            job=call(method,{'request':value,'idempotency_key':secrets.token_hex(16)});job_id=job['job_id']
            result=api.wait(job_id,timeout=remaining());completed=True
            if result['receipt']['model_id']!=model['model_id']:raise Denied('MODEL_CHANGED','The name changed while the call was submitted; inspect it again.')
            if not Draft202012Validator(io['output_schema']).is_valid(result):raise Denied('INFERENCE_PROTOCOL_ERROR','Daemon output does not match its declared contract.')
            return {'result':result,'trust':'model_output_is_untrusted_data'}
        finally:
            if job_id:
                try:
                    if not completed:api.call('job.cancel',{'job_id':job_id},timeout_ms=1000)
                    api.call('job.release',{'job_id':job_id},timeout_ms=1000)
                except Exception:pass
            for token in tokens:
                try:api.call('input.release',{'blob_id':token},timeout_ms=1000)
                except Exception:pass
