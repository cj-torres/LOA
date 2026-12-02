"""Recoverable file transfer, local diagnostics and user-service workflows."""
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import uuid
from types import SimpleNamespace
from .core import Denied, canonical, run_fixed as _run_fixed

def run_fixed(argv, timeout, cap):
    return _run_fixed(argv,timeout,cap,allowed={"/usr/bin/systemctl","/usr/bin/journalctl"},
                      env={**os.environ,"SYSTEMD_PAGER":"cat","SYSTEMD_COLORS":"0"})
from .diagnostics import Diagnostics

class Operations:
    def __init__(self, policy, files, store):
        self.policy,self.files,self.store=policy,files,store
        store.db.execute('CREATE TABLE IF NOT EXISTS transfers(id TEXT PRIMARY KEY,payload TEXT,status TEXT)')
        store.db.commit()

    def revision(self, root, path):
        with self.files.opened(root,path) as (fd,st):
            if not __import__('stat').S_ISREG(st.st_mode): raise Denied('FILE_REQUIRED','Choose one regular file; bulk directory removal is not provided.')
            hasher=hashlib.sha256()
            while block:=os.read(fd,1048576): hasher.update(block)
            after=os.fstat(fd)
            if (st.st_size,st.st_mtime_ns,st.st_ctime_ns)!=(after.st_size,after.st_mtime_ns,after.st_ctime_ns): raise Denied('EDIT_CONFLICT')
        return hasher.hexdigest()

    @staticmethod
    def rename(source,destination):
        # Linux renameat2 avoids clobbering a destination created concurrently.
        libc=ctypes.CDLL(None,use_errno=True)
        if libc.renameat2(-100,os.fsencode(source),-100,os.fsencode(destination),1)!=0:
            error=ctypes.get_errno()
            if error==17: raise Denied('DESTINATION_EXISTS','Choose a new destination; existing data is preserved.')
            if error==18: raise Denied('CROSS_DEVICE_MOVE','Recoverable rename requires the same filesystem. Use a copy workflow for transfers between volumes.')
            raise OSError(error,os.strerror(error))
        for parent in {source.parent,destination.parent}:
            fd=os.open(parent,os.O_DIRECTORY); os.fsync(fd); os.close(fd)

    def transfer(self, root, path, expected_sha256, destination=None, trash=False):
        source=self.policy.target(root,path,write=True)
        if destination is None and not trash: raise Denied('INVALID_ARGUMENT','Provide destination or trash=true.')
        if destination is not None and trash: raise Denied('INVALID_ARGUMENT','Choose move or trash.')
        key=str(uuid.uuid4())
        target=(source.parent/'.loa-trash'/key/source.name) if trash else self.policy.target(root,destination,write=True)
        self.policy.target(root,str(target),write=True)
        fcntl.flock(self.files.lock,fcntl.LOCK_EX)
        try:
            if self.revision(root,str(source))!=expected_sha256: raise Denied('EDIT_CONFLICT','Read the current file revision before moving.',True)
            if target.exists(): raise Denied('DESTINATION_EXISTS')
            self.store.capacity(8192)
            plan={'root':root,'source':str(source),'destination':str(target),'sha256':expected_sha256,'kind':'trash' if trash else 'move'}
            self.store.db.execute('INSERT INTO transfers VALUES(?,?,?)',(key,canonical(plan),'prepared')); self.store.db.commit()
            if trash: target.parent.mkdir(mode=0o700,parents=True)
            self.rename(source,target)
            self.store.db.execute("UPDATE transfers SET status='committed' WHERE id=?",(key,));self.store.db.commit()
            return {'operation_id':key,'status':'committed',**plan,'undo':{'tool':'workspace_restore','arguments':{'operation_id':key}}}
        finally: fcntl.flock(self.files.lock,fcntl.LOCK_UN)

    def restore(self, operation_id):
        row=self.store.db.execute('SELECT payload,status FROM transfers WHERE id=?',(operation_id,)).fetchone()
        if not row: raise Denied('OPERATION_NOT_FOUND')
        plan=json.loads(row[0]);root=plan['root']
        source=self.policy.target(root,plan['source'],write=True);target=self.policy.target(root,plan['destination'],write=True)
        fcntl.flock(self.files.lock,fcntl.LOCK_EX)
        try:
            if row[1]=='restored': return {'operation_id':operation_id,'status':'restored','replayed':True}
            if source.exists():
                if not target.exists() and self.revision(root,str(source))==plan['sha256']:
                    self.store.db.execute("UPDATE transfers SET status='restored' WHERE id=?",(operation_id,));self.store.db.commit()
                    return {'operation_id':operation_id,'status':'restored','replayed':True}
                raise Denied('EDIT_CONFLICT','Original path is occupied; preserve it and choose a different destination.',True)
            if self.revision(root,str(target))!=plan['sha256']: raise Denied('EDIT_CONFLICT','The moved file changed; restore will not overwrite subsequent work.',True)
            self.rename(target,source)
            self.store.db.execute("UPDATE transfers SET status='restored' WHERE id=?",(operation_id,));self.store.db.commit()
            return {'operation_id':operation_id,'status':'restored','path':str(source)}
        finally: fcntl.flock(self.files.lock,fcntl.LOCK_UN)

    def history(self):
        return {'operations':[{'operation_id':r[0],'status':r[1],**json.loads(r[2])} for r in self.store.db.execute('SELECT id,status,payload FROM transfers ORDER BY rowid DESC LIMIT 100')]}

    def diagnostics(self, operation='system_summary', name=None, limit=50):
        adapter=Diagnostics(SimpleNamespace(limits={'timeout_seconds':10,'output_bytes':24000}))
        return adapter.call(operation, {**({'name':name} if name else {}),'limit':limit})

    def service(self, operation='list', unit=None, scope='user', lines=50):
        mutations={'start','stop','restart','reload'}
        if operation in mutations and scope!='user': raise Denied('USER_ACTION_REQUIRED','System service changes belong to the user. Review the target unit and perform administrative changes through the host service manager.')
        if operation!='list' and (not unit or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@:-]*\.(service|timer|socket)',unit)):
            raise Denied('INVALID_ARGUMENT','Choose a concrete .service, .timer or .socket unit.')
        args=['--user'] if scope=='user' else []
        if operation=='list': result=run_fixed(['/usr/bin/systemctl',*args,'--no-pager','--plain','--no-legend','list-units','--all','--type=service'],10,20000)
        elif operation=='logs': result=run_fixed(['/usr/bin/journalctl',*args,'--no-pager','--output=json','--unit='+unit,'--lines='+str(lines)],10,20000)
        elif operation=='status': result=run_fixed(['/usr/bin/systemctl',*args,'--no-pager','show',unit,'--property=Id,LoadState,ActiveState,SubState,MainPID,ExecMainStatus,CanReload,UnitFileState'],10,12000)
        elif operation in mutations:
            result=run_fixed(['/usr/bin/systemctl','--user','--no-ask-password',operation,unit],15,12000)
            result['verified_status']=self.service('status',unit,'user')
        else: raise Denied('USER_ACTION_REQUIRED','Persistent enable/disable and service definitions change startup behavior; use trusted host controls.')
        return {'scope':scope,'unit':unit,'operation':operation,**result}
