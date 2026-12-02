"""Durable exact-plan broker. No approval or execution MCP tool exists."""
import difflib
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import stat
import time
import uuid
from pathlib import Path
from .core import Denied, canonical, digest, validate, obj, string, UNIT, PACKAGE, enum, COMMANDS, run_fixed
from .files import beneath

BASE = {'reason':string(1000),'idempotency_key':string(128,r'^[A-Za-z0-9_.:-]+$')}
REQUESTS = {
'request_service_action':obj({**BASE,'unit':UNIT,'action':enum('start','stop','restart','reload','enable','disable')}),
'request_file_edit':obj({**BASE,'path':string(4096),'content':{'type':'string','maxLength':32768},'format':enum('text','json','toml')}),
'request_quarantine':obj({**BASE,'path':string(4096)}),
'request_restore':obj({**BASE,'operation_id':string(36,r'^[a-f0-9-]{36}$')}),
'request_package_install':obj({**BASE,'package':PACKAGE}),
}
TRANSITIONS={'PENDING_APPROVAL':{'APPROVED','DENIED','EXPIRED','CANCELLED'},'APPROVED':{'EXECUTING','DENIED','EXPIRED','CANCELLED'},'EXECUTING':{'SUCCEEDED','FAILED','UNKNOWN','RECOVERY_AVAILABLE'},'UNKNOWN':{'SUCCEEDED','FAILED','RECOVERY_AVAILABLE'},'FAILED':{'RECOVERY_AVAILABLE'}}
TERMINAL={'SUCCEEDED','FAILED','DENIED','EXPIRED','CANCELLED','RECOVERY_AVAILABLE'}

class Broker:
    def __init__(self, policy, state):
        if policy.data['profile']=='production' and os.geteuid()!=0: raise Denied('PRIVILEGED_BROKER_REQUIRED')
        self.policy=policy; self.directory=Path(state)
        self.directory.mkdir(mode=0o700,parents=True,exist_ok=True)
        if policy.data['profile']=='production':
            if self.directory.resolve()!=self.directory.absolute(): raise Denied('UNPROTECTED_STATE')
            for path in [self.directory,*self.directory.parents]:
                st=path.stat()
                if st.st_uid!=0 or st.st_mode&0o022: raise Denied('UNPROTECTED_STATE')
            if self.directory.stat().st_mode&0o077: raise Denied('UNPROTECTED_STATE')
            dbpath=self.directory/'state.sqlite'
            if dbpath.is_symlink(): raise Denied('UNPROTECTED_STATE')
        self.db=sqlite3.connect(self.directory/'state.sqlite',timeout=3,isolation_level=None)
        self.db.row_factory=sqlite3.Row
        self.db.executescript('''PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY, caller TEXT NOT NULL, ikey TEXT NOT NULL, request_hash TEXT NOT NULL, plan TEXT NOT NULL, hash TEXT NOT NULL, state TEXT NOT NULL, result TEXT, signature TEXT, UNIQUE(caller,ikey));
        CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, at REAL NOT NULL, correlation TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, previous TEXT NOT NULL, hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS calls(at REAL NOT NULL, caller TEXT NOT NULL, tool TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS calls_time ON calls(at);''')
        self.key_path=self.directory/'signing.key'
        if not self.key_path.exists():
            fd=os.open(self.key_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'wb') as f: f.write(secrets.token_bytes(32)); f.flush(); os.fsync(f.fileno())
        if self.policy.data['profile']=='production':
            st=self.key_path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid!=0 or st.st_mode&0o077: raise Denied('UNPROTECTED_SIGNING_KEY')
        self.key=self.key_path.read_bytes()
        if len(self.key)!=32: raise Denied('INVALID_SIGNING_KEY')

    def close(self): self.db.close()
    def begin(self): self.db.execute('BEGIN IMMEDIATE')
    def rollback(self): self.db.execute('ROLLBACK')
    def commit(self): self.db.execute('COMMIT')
    def event(self, correlation, kind, payload):
        size=sum(p.stat().st_size for p in self.directory.glob('state.sqlite*'))
        if size > self.policy.limits['audit_max_bytes']: raise Denied('AUDIT_FULL','Operator must archive audit storage before more operations.')
        previous=self.db.execute('SELECT hash FROM events ORDER BY seq DESC LIMIT 1').fetchone()
        previous=previous[0] if previous else '0'*64
        now=time.time(); body=canonical(payload)
        hashed=digest([now,correlation,kind,body,previous])
        self.db.execute('INSERT INTO events(at,correlation,kind,payload,previous,hash) VALUES(?,?,?,?,?,?)',(now,correlation,kind,body,previous,hashed))
        return hashed

    def audit(self, caller, tool, event_id, arguments_hash, phase, result=None):
        self.begin()
        try:
            if phase=='started':
                now=time.time()
                self.db.execute('DELETE FROM calls WHERE at<?',(now-60,))
                total=self.db.execute('SELECT count(*) FROM calls WHERE caller=?',(caller,)).fetchone()[0]
                count=self.db.execute('SELECT count(*) FROM calls WHERE caller=? AND tool=?',(caller,tool)).fetchone()[0]
                if total>=self.policy.limits['calls_per_minute'] or count>=self.policy.limits['per_tool_per_minute']:
                    self.event(event_id,'RATE_LIMITED',{'caller':caller,'tool':tool}); self.commit()
                    raise Denied('RATE_LIMITED','Wait one minute.',True)
                self.db.execute('INSERT INTO calls VALUES(?,?,?)',(now,caller,tool))
            self.event(event_id,phase,{'caller':caller,'tool':tool,'arguments_hash':arguments_hash,'policy':self.policy.hash,'result':result,'version':'0.1.0'})
            self.commit()
        except BaseException:
            if self.db.in_transaction: self.rollback()
            raise

    def safe_parent(self,path,allowed):
        if path not in allowed or path.startswith('//') or not os.path.isabs(path) or os.path.normpath(path)!=path: raise Denied('PATH_DENIED')
        protected=('/etc/loa','/opt/loa','/var/lib/loa','/etc/sudoers','/etc/sudoers.d','/etc/passwd','/etc/shadow','/etc/group','/etc/gshadow','/etc/security','/etc/polkit-1','/usr/share/polkit-1','/etc/ufw','/etc/iptables','/etc/nftables.conf','/etc/fstab','/etc/crypttab','/etc/default/grub','/etc/modprobe.d','/etc/modules-load.d','/usr/lib/modules','/lib/modules','/etc/pam.d','/etc/ssh','/etc/apt','/boot','/proc','/sys','/dev')
        if '/systemd/' in path and any(part.startswith('loa-') for part in Path(path).parts): raise Denied('PROTECTED_PATH')
        if any(path==p or path.startswith(p+'/') for p in protected): raise Denied('PROTECTED_PATH')
        root=os.open('/',os.O_PATH|os.O_DIRECTORY)
        try:
            # Mount transitions to the selected parent are allowed, but symlinks are not.
            parent=os.path.dirname(path)
            fd=root
            for part in parent.strip('/').split('/'):
                if not part: continue
                new=os.open(part,os.O_PATH|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
                if fd!=root: os.close(fd)
                fd=new
            if fd==root: raise Denied('ROOT_TARGET_DENIED')
            st=os.fstat(fd)
            if self.policy.data['profile']=='production' and (st.st_uid!=0 or st.st_mode&0o022):
                os.close(fd); raise Denied('UNPROTECTED_PARENT')
            return fd,os.path.basename(path)
        finally: os.close(root)

    def snapshot(self,path,allowed):
        parent,name=self.safe_parent(path,allowed)
        try:
            fd=beneath(parent,name,os.O_RDONLY)
            try:
                st=os.fstat(fd)
                if (self.policy.data['profile']=='production' and (st.st_uid!=0 or st.st_mode&0o022)) or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_size>1048576 or st.st_mode&0o7000: raise Denied('UNSAFE_FILE')
                if os.listxattr(fd): raise Denied('UNSUPPORTED_FILE_METADATA','This backend refuses files with extended attributes or ACLs.')
                raw=os.read(fd,1048577)
                return {'inode':st.st_ino,'device':st.st_dev,'mode':stat.S_IMODE(st.st_mode),'uid':st.st_uid,'gid':st.st_gid,'size':len(raw),'mtime_ns':st.st_mtime_ns,'sha256':hashlib.sha256(raw).hexdigest()},raw
            finally: os.close(fd)
        finally: os.close(parent)

    def service_state(self,unit):
        result=run_fixed([COMMANDS['systemctl'],'show',unit,'--property=Id,ActiveState,SubState,UnitFileState,MainPID,InvocationID,ActiveEnterTimestampMonotonic,NeedDaemonReload','--no-pager'])
        if result['exit_code'] or result['timeout']: raise Denied('SERVICE_UNAVAILABLE')
        props=dict(line.split('=',1) for line in result['stdout'].splitlines() if '=' in line)
        if props.get('Id')!=unit: raise Denied('UNIT_ALIAS_DENIED')
        return props

    def validate_content(self,content,format):
        try:
            if format=='json': json.loads(content)
            elif format=='toml':
                import tomllib
                tomllib.loads(content)
            elif format!='text': raise ValueError()
        except (ValueError,TypeError): raise Denied('CONTENT_INVALID','Fix the replacement content before requesting approval.')

    def request(self,caller,tool,args,session='internal-test'):
        if tool not in REQUESTS: raise Denied('UNKNOWN_TOOL')
        validate(args,REQUESTS[tool]); self.policy.fresh()
        request_hash=digest([tool,args])
        existing=self.db.execute('SELECT * FROM operations WHERE caller=? AND ikey=?',(caller,args['idempotency_key'])).fetchone()
        if existing:
            if existing['request_hash']!=request_hash: raise Denied('IDEMPOTENCY_CONFLICT')
            return self.status(caller,existing['id'])
        operation=str(uuid.uuid4()); kind=tool.removeprefix('request_')
        plan={'id':operation,'caller':caller,'session':session,'policy_hash':self.policy.hash,'kind':kind,'arguments':{k:v for k,v in args.items() if k!='idempotency_key'},'created_at':time.time(),'expires_at':time.time()+self.policy.limits['approval_seconds'],'nonce':secrets.token_hex(32),'risk_tier':3,'interrupts_appliance':False}
        if kind=='service_action':
            if args['unit'] not in self.policy.data['service_actions'] or args['action'] not in self.policy.data['service_actions'][args['unit']]: raise Denied('UNIT_ACTION_DENIED')
            if args['unit'].startswith(('loa-','systemd-','dbus.','polkit.')): raise Denied('PROTECTED_UNIT')
            plan['preconditions']=self.service_state(args['unit'])
            plan['side_effects']=f"{args['action']} {args['unit']}; clients may disconnect."
            plan['recovery']='Inspect the terminal unit state; request a new separately approved action.'
        elif kind in ('file_edit','quarantine'):
            allow=self.policy.data['edit_files' if kind=='file_edit' else 'quarantine_files']
            snapshot,raw=self.snapshot(args['path'],allow)
            plan['preconditions']=snapshot
            # Recovery data resides on the target filesystem, in a protected adjacent directory.
            artifact=str(Path(args['path']).parent/'.loa-recovery'/operation)
            plan['recovery_path']=artifact
            plan['recovery']='Request restore for this operation; restoration also requires approval.'
            if kind=='file_edit':
                self.validate_content(args['content'],args['format'])
                diff=''.join(difflib.unified_diff(raw.decode('utf-8').splitlines(True),args['content'].splitlines(True),fromfile=args['path'],tofile=args['path']))
                if len(diff)>65536: raise Denied('DIFF_TOO_LARGE')
                plan['diff']=diff; plan['post_hash']=hashlib.sha256(args['content'].encode()).hexdigest()
                plan['side_effects']='Atomically replace this exact file; preserve owner and mode; no automatic service reload.'
            else: plan['side_effects']='Move this exact file to '+artifact
        elif kind=='restore':
            row=self.db.execute('SELECT * FROM operations WHERE id=?',(args['operation_id'],)).fetchone()
            if not row or row['state'] not in ('SUCCEEDED','RECOVERY_AVAILABLE'): raise Denied('RECOVERY_UNAVAILABLE')
            old=json.loads(row['plan'])
            if old['kind'] not in ('file_edit','quarantine'): raise Denied('RECOVERY_UNAVAILABLE')
            path=old['arguments']['path']; allow=self.policy.data['edit_files']+self.policy.data['quarantine_files']
            if path not in allow: raise Denied('PATH_DENIED')
            artifact=old['recovery_path']
            art,_=self.snapshot(artifact,[artifact])
            if art['sha256']!=old['preconditions']['sha256']: raise Denied('RECOVERY_CHANGED')
            plan['target']=path; plan['artifact']=artifact; plan['artifact_state']=art
            try: plan['preconditions']=self.snapshot(path,allow)[0]
            except Denied:
                if os.path.lexists(path): raise
                plan['preconditions']=None
            plan['side_effects']='Restore original bytes; any current target will be backed up first.'
            plan['recovery_path']=str(Path(path).parent/'.loa-recovery'/operation)
            plan['restore_metadata']=old['preconditions']
            plan['recovery']='Operator can recover the displaced target from '+plan['recovery_path']
        elif kind=='package_install':
            if args['package'] not in self.policy.data['packages'] or args['package'] in self.policy.data['protected_packages']: raise Denied('PACKAGE_DENIED')
            from .packages import resolve
            _,plan['transaction']=resolve(self.policy,args['package'])
            plan['preconditions']=plan['transaction']
            plan['side_effects']='Install the exact authenticated repository transaction; package maintainer scripts run as root and may restart services.'
            plan['recovery']='APT is not atomic. After interruption inspect dpkg state; recovery is operator-managed.'
        self.begin()
        try:
            self.db.execute('INSERT INTO operations(id,caller,ikey,request_hash,plan,hash,state) VALUES(?,?,?,?,?,?,?)',(operation,caller,args['idempotency_key'],request_hash,canonical(plan),digest(plan),'PENDING_APPROVAL'))
            self.event(operation,'PENDING_APPROVAL',{'caller':caller,'plan_hash':digest(plan),'kind':kind})
            self.commit()
        except BaseException:
            self.rollback(); raise
        return self.status(caller,operation)

    def status(self,caller,operation):
        row=self.db.execute('SELECT * FROM operations WHERE id=? AND caller=?',(operation,caller)).fetchone()
        if not row: raise Denied('OPERATION_NOT_FOUND')
        plan=json.loads(row['plan'])
        if row['state'] in ('PENDING_APPROVAL','APPROVED') and (time.time()>plan['expires_at'] or plan['policy_hash']!=self.policy.hash):
            self.transition(operation,'EXPIRED' if time.time()>plan['expires_at'] else 'DENIED',{'reason':'expired or policy changed'})
            row=self.db.execute('SELECT * FROM operations WHERE id=?',(operation,)).fetchone()
        # Do not return full replacement contents, old private content or signatures through status.
        view={k:v for k,v in plan.items() if k not in ('arguments','diff','nonce')}
        view['arguments']={k:v for k,v in plan['arguments'].items() if k!='content'}
        return {'operation_id':operation,'state':row['state'],'plan_hash':row['hash'],'plan':view,'result':json.loads(row['result']) if row['result'] else None,'approval':'Operator must review the full plan out of band.'}

    def transition(self,operation,state,result=None):
        self.begin()
        try:
            current=self.db.execute('SELECT state FROM operations WHERE id=?',(operation,)).fetchone()
            if not current or state not in TRANSITIONS.get(current['state'],set()): raise Denied('INVALID_STATE_TRANSITION')
            self.db.execute('UPDATE operations SET state=?,result=? WHERE id=?',(state,canonical(result),operation))
            self.event(operation,state,{'result':result}); self.commit()
        except BaseException: self.rollback(); raise

    def approve(self,operation,expected_hash,operator):
        self.policy.fresh(); self.begin()
        try:
            row=self.db.execute('SELECT * FROM operations WHERE id=?',(operation,)).fetchone()
            if not row or row['state']!='PENDING_APPROVAL': raise Denied('NOT_PENDING')
            plan=json.loads(row['plan'])
            if digest(plan)!=row['hash'] or not hmac.compare_digest(expected_hash,row['hash']): raise Denied('PLAN_CHANGED')
            if time.time()>plan['expires_at']: raise Denied('APPROVAL_EXPIRED')
            if plan['policy_hash']!=self.policy.hash: raise Denied('POLICY_STALE')
            signature=hmac.new(self.key,canonical([row['hash'],plan['caller'],plan['policy_hash'],plan['expires_at'],plan['nonce']]).encode(),'sha256').hexdigest()
            self.db.execute("UPDATE operations SET state='APPROVED',signature=? WHERE id=?",(signature,operation))
            self.event(operation,'APPROVED',{'operator':operator,'hash':expected_hash}); self.commit()
        except BaseException: self.rollback(); raise

    def execute(self,operation):
        row=self.db.execute('SELECT plan FROM operations WHERE id=?',(operation,)).fetchone()
        if not row: raise Denied('NOT_APPROVED')
        plan=json.loads(row['plan']);a=plan['arguments'];kind=plan['kind']
        target='packages' if kind=='package_install' else a.get('unit',a.get('path',plan.get('target')))
        if kind in ('file_edit','quarantine','restore') and plan.get('preconditions'):
            identity=plan['preconditions']
            target=f"file:{identity['device']}:{identity['inode']}"
        if not isinstance(target,str): raise Denied('INVALID_PLAN')
        directory=self.directory/'locks';directory.mkdir(mode=0o700,exist_ok=True)
        fd=os.open(directory/digest(target),os.O_RDWR|os.O_CREAT|os.O_CLOEXEC|os.O_NOFOLLOW,0o600)
        try:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise Denied('TARGET_BUSY','Another approved operation owns this target. Inspect it before retrying.',True)
            return self._execute_locked(operation)
        finally:os.close(fd)

    def _execute_locked(self,operation):
        self.policy.fresh(); self.begin()
        try:
            row=self.db.execute('SELECT * FROM operations WHERE id=?',(operation,)).fetchone()
            if not row or row['state']!='APPROVED': raise Denied('NOT_APPROVED')
            plan=json.loads(row['plan'])
            sig=hmac.new(self.key,canonical([row['hash'],plan['caller'],plan['policy_hash'],plan['expires_at'],plan['nonce']]).encode(),'sha256').hexdigest()
            if digest(plan)!=row['hash'] or not hmac.compare_digest(sig,row['signature'] or ''): raise Denied('PLAN_CHANGED')
            if time.time()>plan['expires_at']: raise Denied('APPROVAL_EXPIRED')
            if plan['policy_hash']!=self.policy.hash: raise Denied('POLICY_STALE')
            self.db.execute("UPDATE operations SET state='EXECUTING',signature=NULL WHERE id=?",(operation,))
            self.event(operation,'EXECUTING',{'hash':row['hash']}); self.commit()
        except BaseException: self.rollback(); raise
        try:
            result=self.perform(plan)
            self.transition(operation,'UNKNOWN' if result.get('timeout') else 'SUCCEEDED',result)
        except (Denied,OSError,ValueError) as exc:
            self.transition(operation,'FAILED',{'code':exc.code if isinstance(exc,Denied) else 'EXECUTION_FAILED','recovery_path':plan.get('recovery_path')})
        except Exception:
            self.transition(operation,'UNKNOWN',{'code':'EXECUTION_INTERRUPTED','recovery_path':plan.get('recovery_path')})
        return self.status(plan['caller'],operation)

    def perform(self,plan):
        a=plan['arguments']; kind=plan['kind']
        validate({**a,'idempotency_key':'helper-revalidation'},REQUESTS['request_'+kind])
        if kind=='package_install':
            from .packages import execute
            return execute(self.policy,a['package'],plan['transaction'])
        if kind=='service_action':
            if a['action'] not in self.policy.data['service_actions'].get(a['unit'],[]) or a['unit'].startswith(('loa-','systemd-','dbus.','polkit.')): raise Denied('UNIT_ACTION_DENIED')
            if self.service_state(a['unit'])!=plan['preconditions']: raise Denied('PRECONDITION_CHANGED')
            action=a['action']
            if action in ('enable','disable'):
                result=run_fixed([COMMANDS['systemctl'],'--no-ask-password',action,a['unit']],timeout=20)
                if result['exit_code'] and not result['timeout']: raise Denied('SERVICE_ACTION_FAILED')
                return {'timeout':result['timeout'],'post_state':self.service_state(a['unit']),'job_id':None,'job_type':'unit-file operation'}
            methods={'start':'StartUnit','stop':'StopUnit','restart':'RestartUnit','reload':'ReloadUnit'}
            result=run_fixed([COMMANDS['busctl'],'--system','--timeout=5','call','org.freedesktop.systemd1','/org/freedesktop/systemd1','org.freedesktop.systemd1.Manager',methods[action],'ss',a['unit'],'replace'],timeout=6)
            if result['timeout']: return {'timeout':True,'post_state':self.service_state(a['unit'])}
            if result['exit_code']: raise Denied('SERVICE_ACTION_FAILED')
            import re
            found=re.fullmatch(r'o \"(/org/freedesktop/systemd1/job/[0-9]+)\"\s*',result['stdout'])
            if not found: raise Denied('JOB_ID_UNAVAILABLE')
            job=found.group(1);deadline=time.monotonic()+15
            while time.monotonic()<deadline:
                state=run_fixed([COMMANDS['busctl'],'--system','--timeout=2','get-property','org.freedesktop.systemd1',job,'org.freedesktop.systemd1.Job','State'],timeout=3)
                if state['exit_code'] and not state['timeout']:
                    post=self.service_state(a['unit'])
                    expected='inactive' if action=='stop' else 'active'
                    if post.get('ActiveState')!=expected: raise Denied('SERVICE_POSTCONDITION_FAILED')
                    return {'timeout':False,'job_id':job,'post_state':post,'terminal_result':'job removed; expected unit state verified'}
                time.sleep(.1)
            return {'timeout':True,'job_id':job,'post_state':self.service_state(a['unit'])}

        allow=self.policy.data['edit_files'] if kind=='file_edit' else self.policy.data['quarantine_files']
        path=a.get('path')
        if kind=='restore':
            path=plan['target']; allow=self.policy.data['edit_files']+self.policy.data['quarantine_files']
        try: current,raw=self.snapshot(path,allow)
        except Denied:
            if kind!='restore' or plan['preconditions'] is not None or os.path.lexists(path): raise
            current=None; raw=b''
        if current!=plan['preconditions']: raise Denied('PRECONDITION_CHANGED')
        parent,name=self.safe_parent(path,allow)
        try:
            try: os.mkdir('.loa-recovery',0o700,dir_fd=parent)
            except FileExistsError: pass
            recovery=os.open('.loa-recovery',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent)
            try:
                st=os.fstat(recovery)
                if st.st_uid!=os.geteuid() or stat.S_IMODE(st.st_mode)!=0o700: raise Denied('UNSAFE_RECOVERY_DIRECTORY')
                syncfd=os.open('.',os.O_RDONLY|os.O_DIRECTORY,dir_fd=parent)
                try: os.fsync(syncfd)
                finally: os.close(syncfd)
                if kind=='quarantine':
                    os.rename(name,plan['id'],src_dir_fd=parent,dst_dir_fd=recovery)
                    os.fsync(recovery)
                    syncfd=os.open('.',os.O_RDONLY|os.O_DIRECTORY,dir_fd=parent)
                    try: os.fsync(syncfd)
                    finally: os.close(syncfd)
                    return {'recovery_path':plan['recovery_path'],'post_state':'quarantined'}
                if kind=='file_edit':
                    self.validate_content(a['content'],a['format']); replacement=a['content'].encode(); metadata=current
                elif kind=='restore':
                    art,replacement=self.snapshot(plan['artifact'],[plan['artifact']])
                    if art!=plan['artifact_state']: raise Denied('RECOVERY_CHANGED')
                    metadata=plan['restore_metadata']
                else: raise Denied('UNKNOWN_ACTION')
                if current is not None:
                    backup=os.open(plan['id'],os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=recovery)
                    with os.fdopen(backup,'wb') as f: f.write(raw); f.flush(); os.fsync(f.fileno())
                    os.fsync(recovery)
                temp='.loa-'+secrets.token_hex(16)
                fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=parent)
                try:
                    with os.fdopen(fd,'wb') as f:
                        f.write(replacement); f.flush()
                        if os.geteuid()==0: os.fchown(f.fileno(),metadata['uid'],metadata['gid'])
                        os.fchmod(f.fileno(),metadata['mode']); os.fsync(f.fileno())
                    # Root-owned non-writable parent is mandatory in production, closing unprivileged rename races.
                    os.replace(temp,name,src_dir_fd=parent,dst_dir_fd=parent)
                    syncfd=os.open('.',os.O_RDONLY|os.O_DIRECTORY,dir_fd=parent)
                    try: os.fsync(syncfd)
                    finally: os.close(syncfd)
                finally:
                    try: os.unlink(temp,dir_fd=parent)
                    except FileNotFoundError: pass
                return {'recovery_path':plan['recovery_path'],'post_hash':hashlib.sha256(replacement).hexdigest()}
            finally: os.close(recovery)
        finally: os.close(parent)
