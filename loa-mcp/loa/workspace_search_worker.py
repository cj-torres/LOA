"""Fixed cancellable search worker. Receives structured JSON, never executable text."""
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from loa.workspace_server import Workspace
app=Workspace(sys.argv[1])
try:
 result=app.call('workspace_search',json.loads(sys.argv[2]))
 if result['ok']: print(json.dumps({'result_id':result['data']['result_id']}))
 else: print(json.dumps({'error':result['error']}))
finally:app.close()
