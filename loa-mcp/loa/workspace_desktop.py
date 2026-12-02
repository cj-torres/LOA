"""A small, declared-effect adapter for ordinary GNOME/Cinnamon preferences."""
import ast
import json
import os
from .core import Denied, run_fixed

SETTINGS={
 'org.gnome.desktop.interface':{'color-scheme','clock-format','enable-animations','gtk-theme','icon-theme','text-scaling-factor'},
 'org.cinnamon.desktop.interface':{'clock-use-24h','enable-animations','gtk-theme','icon-theme','text-scaling-factor'},
}

class Desktop:
 def __init__(self,store):self.store=store
 def command(self,*args):
  result=run_fixed(['/usr/bin/gsettings',*args],5,16000,allowed={'/usr/bin/gsettings'},env=os.environ.copy())
  if result['exit_code']!=0 or result['timeout']: raise Denied('DESKTOP_UNAVAILABLE','GSettings could not complete this operation in the current desktop session. '+result['stderr'][:500])
  return result['stdout'].strip()
 def call(self,operation='list',schema=None,key=None,value=None):
  available=set(self.command('list-schemas').splitlines())
  if operation=='list':
   entries=[]
   for name,keys in SETTINGS.items():
    if name not in available:continue
    installed=set(self.command('list-keys',name).splitlines())
    entries.extend({'schema':name,'key':k,'effect':'appearance_preference'} for k in sorted(keys & installed))
   return {'entries':entries,'available':bool(entries),'scope':'current user desktop','hint':'Get a listed key for value, type/range and writability. Other settings require a dedicated effect-aware adapter.'}
  if schema not in SETTINGS or key not in SETTINGS[schema]: raise Denied('USER_ACTION_REQUIRED','This adapter covers declared appearance preferences only. Access, execution and security settings require review through the desktop application.')
  if schema not in available: raise Denied('DESKTOP_UNAVAILABLE','This schema is not installed in the current desktop session.')
  old=self.command('get',schema,key);bounds=self.command('range',schema,key);writable=self.command('writable',schema,key)=='true'
  def decode(raw):
   if raw in ('true','false'):return raw=='true'
   try:return ast.literal_eval(raw)
   except (SyntaxError,ValueError):return raw
  current=decode(old)
  if operation=='get':return {'schema':schema,'key':key,'value':current,'gvariant':old,'range':bounds,'writable':writable,'effect':'appearance_preference','scope':'current user desktop','effective_value':current}
  if not writable: raise Denied('USER_ACTION_REQUIRED','This setting is locked by desktop policy; LOA will not elevate.')
  if operation=='set':
   if type(value) is not type(current):raise Denied('INVALID_VALUE','Match the current setting type and the declared range.')
   literal=json.dumps(value,ensure_ascii=False,allow_nan=False)
  elif operation=='reset': literal=None
  else:raise Denied('INVALID_ARGUMENT')
  self.store.capacity(8192)
  import uuid
  handle=str(uuid.uuid4());record={'schema':schema,'key':key,'before':old,'after':literal,'operation':operation}
  self.store.db.execute('INSERT INTO metadata VALUES(?,?)',('desktop:'+handle,json.dumps(record)));self.store.db.commit()
  if operation=='set':self.command('set',schema,key,literal)
  else:self.command('reset',schema,key)
  actual=self.command('get',schema,key)
  record['after']=actual
  self.store.db.execute('UPDATE metadata SET value=? WHERE key=?',(json.dumps(record),'desktop:'+handle));self.store.db.commit()
  return {'schema':schema,'key':key,'previous':current,'value':decode(actual),'verified':operation=='reset' or decode(actual)==value,
          'operation_id':handle,'scope':'current user desktop','undo':{'tool':'workspace_desktop_undo','arguments':{'operation_id':handle}}}
 def undo(self,operation_id):
  row=self.store.db.execute('SELECT value FROM metadata WHERE key=?',('desktop:'+operation_id,)).fetchone()
  if not row:raise Denied('OPERATION_NOT_FOUND')
  record=json.loads(row[0]);current=self.command('get',record['schema'],record['key'])
  if current==record['before']:return {'status':'restored','replayed':True}
  if current!=record['after']:raise Denied('EDIT_CONFLICT','Desktop value changed again; preserve the later value.',True)
  self.command('set',record['schema'],record['key'],record['before'])
  return {'status':'restored','verified':self.command('get',record['schema'],record['key'])==record['before']}
