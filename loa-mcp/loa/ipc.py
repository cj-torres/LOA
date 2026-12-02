import json
import os
import socket
import struct
import uuid
from .core import Denied, canonical, validate, obj, string, enum, integer
from .broker import Broker, REQUESTS

MAX_MESSAGE=131072

def rpc(path, message):
    raw=(canonical(message)+'\n').encode()
    if len(raw)>MAX_MESSAGE: raise Denied('REQUEST_TOO_LARGE')
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            sock.settimeout(30); sock.connect(path); sock.sendall(raw)
            with sock.makefile('rb') as f: answer=f.readline(MAX_MESSAGE+1)
        if len(answer)>MAX_MESSAGE: raise Denied('IPC_RESPONSE_TOO_LARGE')
        data=json.loads(answer)
        if not data.get('ok'): raise Denied(data.get('code','CONTROL_UNAVAILABLE'),data.get('hint','Operator must restore the control service.'),data.get('retry',False))
        return data['data']
    except (OSError,ValueError): raise Denied('CONTROL_UNAVAILABLE','Operator must restore the audit/approval service.')

AUDIT=obj({'method':enum('audit'),'tool':string(80),'event_id':string(36,r'^[a-f0-9-]{36}$'),'arguments_hash':string(64,r'^[0-9a-f]{64}$'),'phase':enum('started','finished'),'session':string(36,r'^[a-f0-9-]{36}$'),'result':{'anyOf':[{'type':'null'},obj({'ok':{'type':'boolean'},'code':{'anyOf':[{'type':'null'},string(80,r'^[A-Z_]+$')]},'duration_ms':integer(0,60000),'truncated':{'type':'boolean'}})]}},['method','tool','event_id','arguments_hash','phase','session'])

def serve_control(policy,state,socket_path,allowed_uid):
    broker=Broker(policy,state)
    for row in broker.db.execute("SELECT id FROM operations WHERE state='EXECUTING'").fetchall():
        broker.transition(row['id'],'UNKNOWN',{'reason':'control service restarted; operator reconciliation required'})
    if os.path.exists(socket_path): os.unlink(socket_path)
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
        listener.bind(socket_path); os.chmod(socket_path,0o660); listener.listen(8)
        while True:
            conn,_=listener.accept()
            with conn:
                conn.settimeout(3)
                pid,uid,gid=struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                try:
                    if uid not in (allowed_uid,0): raise Denied('IDENTITY_DENIED')
                    caller=f'uid-{uid}'
                    with conn.makefile('rb') as stream:
                        raw=stream.readline(MAX_MESSAGE+1)
                    if not raw.endswith(b'\n') or len(raw)>MAX_MESSAGE: raise Denied('REQUEST_TOO_LARGE')
                    msg=json.loads(raw); method=msg.get('method')
                    policy.fresh()
                    if method=='audit':
                        validate(msg,AUDIT)
                        if msg['tool'] not in policy.data['tools'] and msg['phase']!='started':
                            # Denials of unknown tool names must also be auditable.
                            pass
                        broker.audit(caller,msg['tool'],msg['event_id'],msg['arguments_hash'],msg['phase'],{'session':msg['session'],'outcome':msg.get('result')})
                        data={'acknowledged':True}
                    elif method=='request':
                        validate(msg,obj({'method':enum('request'),'tool':string(80),'arguments':{'type':'object'},'session':string(36,r'^[a-f0-9-]{36}$')}))
                        if msg['tool'] not in policy.data['tools']: raise Denied('TOOL_DENIED')
                        data=broker.request(caller,msg['tool'],msg['arguments'],msg['session'])
                    elif method=='status':
                        validate(msg,obj({'method':enum('status'),'operation_id':string(36)}))
                        data=broker.status(caller,msg['operation_id'])
                    else: raise Denied('UNKNOWN_METHOD')
                    response={'ok':True,'data':data}
                except Denied as e: response={'ok':False,'code':e.code,'hint':e.hint,'retry':e.retry}
                except Exception: response={'ok':False,'code':'CONTROL_FAILURE','hint':'Operator must inspect the control service.'}
                try: conn.sendall((canonical(response)+'\n').encode())
                except OSError: pass
