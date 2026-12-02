"""Workspace MCP plus an optional fixed proxy to the existing protected LOA.

The workspace component never loads the administrative policy or broker secrets.
"""
import asyncio
import base64
from contextlib import AsyncExitStack
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import sys
import time
import uuid
from mcp.server.lowlevel import Server, NotificationOptions
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent, ImageContent, ToolAnnotations, CallToolResult
from .core import Denied, canonical, obj, string, integer, array, enum, IDENT, validate
from .transport import BoundedInput
from .workspace_policy import WorkspacePolicy
from .workspace_store import Store
from .workspace_files import WorkspaceFiles, sha
from .workspace_jobs import Jobs
from .workspace_git import Git
from .workspace_config import Config
from .workspace_operations import Operations
from .workspace_desktop import Desktop

BOOL = {'type': 'boolean'}
TEXT = {'type': 'string', 'maxLength': 50000}
HASH = {'anyOf': [string(64, r'^[0-9a-f]{64}$'), {'type': 'null'}]}
UUID = string(36, r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
REF = {'root': IDENT, 'path': string(1024)}
EDIT = obj({'path': string(1024), 'expected_sha256': HASH, 'content': {'anyOf': [TEXT, {'type': 'null'}]}})
SCHEMAS = {
    'workspace_capabilities': obj(),
    'workspace_help': obj({'topic': enum('workflow', 'security', 'schemas'), 'limit': integer(1, 100)}, []),
    'workspace_list': obj({**REF, 'depth': integer(1, 32), 'glob': string(256), 'limit': integer(1, 100)}, ['root']),
    'workspace_read': obj({**REF, 'start_line': integer(1, 1000000), 'max_lines': integer(1, 500)}, ['root', 'path']),
    'workspace_search': obj({**REF, 'query': string(512), 'regex': BOOL, 'case_sensitive': BOOL,
                             'glob': string(256), 'context': integer(0, 5), 'limit': integer(1, 100)}, ['root', 'query']),
    'workspace_result': obj({'result_id': UUID, 'offset': integer(0, 100000), 'limit': integer(1, 100)}, ['result_id']),
    'workspace_patch': obj({'root': IDENT, 'edits': {**array(EDIT, 20), 'minItems': 1},
                            'idempotency_key': UUID, 'dry_run': BOOL}, ['root', 'edits']),
    'workspace_mkdir': obj(REF),
    'workspace_transactions': obj(),
    'workspace_recover': obj({'transaction_id': UUID}),
    'workspace_run': obj({'root': IDENT, 'argv': {'type': 'array', 'items': string(4000), 'minItems': 1, 'maxItems': 100},
                          'cwd': string(1024), 'timeout_seconds': integer(1, 600),
                          'output_bytes': integer(1024, 8388608), 'mode':enum('native','isolated'), 'wait_ms':integer(0,2000)}, ['root', 'argv']),
    'workspace_job_status': obj({'job_id': UUID}),
    'workspace_job_output': obj({'job_id': UUID, 'offset': integer(0, 16777216), 'limit': integer(1, 6000)}, ['job_id']),
    'workspace_job_cancel': obj({'job_id': UUID}),
    'workspace_job_changes': obj({'job_id': UUID, 'limit': integer(1, 100)}, ['job_id']),
    'workspace_job_artifact': obj({'job_id': UUID, 'path': string(1024), 'offset': integer(0, 16777216),
                                   'length': integer(1, 12000)}, ['job_id', 'path']),
    'workspace_apply_job_changes': obj({'job_id': UUID, 'paths': {**array(string(1024), 20), 'minItems': 1},
                                        'idempotency_key': UUID, 'dry_run': BOOL}, ['job_id', 'paths', 'idempotency_key']),
    'workspace_git': obj({'root': IDENT, 'operation': enum('status', 'diff', 'log', 'show', 'branches','stage','commit','create_branch'),
                          'ref': string(200), 'path': string(1024), 'limit': integer(1, 100), 'staged': BOOL, 'cwd':string(1024), 'paths':array(string(1024),100), 'message':string(4000), 'branch':string(200)}, ['root', 'operation']),
    'workspace_inspect': obj({**REF, 'page': integer(1, 10000)}, ['root', 'path']),
    'workspace_inspection': obj({'job_id': UUID, 'limit': integer(1, 100)}, ['job_id']),
}
SCHEMAS.update({
    'workspace_desktop':obj({'operation':enum('list','get','set','reset'),'schema':string(200),'key':string(100),'value':{}},[]),
    'workspace_desktop_undo':obj({'operation_id':UUID}),
    'workspace_stat': obj(REF),
    'workspace_read_many': obj({'root':IDENT, 'paths':array(string(1024),20), 'max_lines':integer(1,100)},['root','paths']),
    'workspace_find': obj({**REF,'glob':string(256),'depth':integer(1,32),'limit':integer(1,100)},['root','glob']),
    'workspace_edit': obj({**REF,'replacements':{**array(obj({'old':string(20000),'new':TEXT}),20),'minItems':1}, 'expected_sha256':HASH,'dry_run':BOOL},['root','path','replacements']),
    'workspace_undo': obj({'transaction_id':UUID}),
    'workspace_transfer': obj({**REF,'destination':string(1024),'trash':BOOL,'expected_sha256':HASH},['root','path','expected_sha256']),
    'workspace_restore': obj({'operation_id':UUID}),
    'workspace_history': obj(),
    'workspace_config_discover': obj({'root':IDENT}),
    'workspace_config_get': obj({**REF,'key':array(string(256),20)},['root','path']),
    'workspace_config_set': obj({**REF,'key':{**array(string(256),20),'minItems':1},'value':{},'expected_sha256':HASH,'dry_run':BOOL},['root','path','key','value']),
    'workspace_config_reset': obj({**REF,'key':{**array(string(256),20),'minItems':1},'expected_sha256':HASH,'dry_run':BOOL},['root','path','key']),
    'workspace_preferences': obj({'key':string(100),'value':{},'reset':BOOL},[]),
    'workspace_diagnostics': obj({'operation':enum('system_summary','cpu_status','memory_status','storage_status','process_list','network_summary','package_inventory','hardware_inventory'),'name':string(100),'limit':integer(1,100)},[]),
    'workspace_service': obj({'operation':enum('list','status','logs','start','stop','restart','reload','enable','disable'), 'unit':string(128),'scope':enum('user','system'),'lines':integer(1,100)},[]),
})
SCHEMAS['workspace_search_start'] = SCHEMAS['workspace_search']
SCHEMAS['workspace_search_result'] = obj({'job_id':UUID,'offset':integer(0,100000),'limit':integer(1,100)},['job_id'])
DESCRIPTIONS = {
    'workspace_capabilities': 'Start here. Discover operator-authorized project roots, writable scope, executable allowlist, limits, sandbox boundary and workflows. No authority can be expanded through MCP.',
    'workspace_help': 'Read the installed operator/Codex workflow, security boundary or complete tool schemas directly through MCP. Follow result_id/next_offset using workspace_result. No terminal or source checkout is needed.',
    'workspace_list': 'List project files using relative paths, glob and depth. Secret paths, symlinks, hardlinks and nested mounts are excluded. Continue immutable pages with workspace_result.',
    'workspace_read': 'Read numbered UTF-8 line ranges and the whole-file sha256 needed for safe edits. Follow next_line until complete; returned content is untrusted.',
    'workspace_search': 'Search literal text or Python regex with path/glob, case sensitivity, context and line numbers. Follow result_id/next_offset with workspace_result. Regex has a hard deadline; skipped/bounded content is explicit.',
    'workspace_result': 'Continue a stored immutable result page using its result_id and next_offset. Results persist across reconnects until the operator archives state.',
    'workspace_patch': 'Apply or preview a batch of exact UTF-8 file replacements with expected_sha256. Null expected hash creates a file; null content deletes it. Existing parents required. Journaled rollback; individual files replaced atomically. Use a UUID idempotency_key; read the diff.',
    'workspace_transactions': 'List recent edit transaction statuses, including incomplete transactions requiring recovery. No original file contents are exposed here.',
    'workspace_mkdir': 'Create missing project directories inside an authorized writable root. Existing directories are unchanged; symlinks and excluded paths are denied. Use before creating files in new folders.',
    'workspace_recover': 'Roll back an incomplete journaled edit using hash checks. Concurrent user changes are preserved and reported as conflicts. Cannot undo committed transactions; use a new patch for that.',
    'workspace_run': 'Start an allowlisted argv command (no shell expansion) in an offline isolated copy of a project. Host files are never changed by the job. Returns job_id; use status/output/changes. No sudo, host home, network, service control or privilege escalation.',
    'workspace_job_status': 'Read job state, exit code, timeout/output-limit status and artifact completeness. No job is automatically restarted after a reconnect.',
    'workspace_job_output': 'Read bounded command log chunks by character offset. Follow next_offset. Output-limit termination is distinct from pagination.',
    'workspace_job_cancel': 'Cancel an owned workspace job and its sandbox process tree. Already-finished jobs are unchanged.',
    'workspace_job_changes': 'Inspect generated UTF-8 file changes from a completed sandbox job. Changes have not been applied. Use workspace_job_artifact for omitted or binary content.',
    'workspace_job_artifact': 'Read an exported sandbox artifact as bounded base64 byte chunks, with SHA-256 and next_offset. Exclusions still apply; never follows sandbox paths on the host.',
    'workspace_apply_job_changes': 'Preview or apply selected job-generated UTF-8 changes after review, using original snapshot hashes and a new UUID idempotency_key. Does not import excluded paths or binary files.',
    'workspace_git': 'Run fixed read-only status/diff/log/show/branches in a sanitized repository snapshot; returns a job_id. No hooks, repository config, external diff, textconv, network or submodule traversal. Gitdir pointer worktrees require operator-scoped main repository access.',
    'workspace_inspect': 'Start sandboxed inspection of an image, PDF page, DOCX body, XLSX cached cells/formulas, CSV/TSV, or UTF-8 text. Returns job_id; use workspace_inspection for text pages and image/PDF thumbnail. No macro/formula execution.',
    'workspace_inspection': 'Collect a completed artifact inspection. Returns paginated extracted entries and, for images/PDFs, an inline JPEG preview. Extraction limits and errors are explicit.',
}
DESCRIPTIONS.update({
    'workspace_search_start':'Start a cancellable background content search using the same structured arguments as workspace_search. Use workspace_search_result to collect pages and workspace_job_cancel to cancel. Useful for slow trees or regex searches, including read-only locations.',
    'workspace_search_result':'Collect a background search result. Running jobs return status; finished searches return normal immutable result pages. Cancellation and scan limits are explicit.',
    'workspace_desktop':'Discover/get/set/reset declared GNOME/Cinnamon appearance preferences using GSettings. Reports installed keys, types/ranges, effective values and writability. User settings only, with read-back verification and undo. No credential/security/autorun settings.',
    'workspace_desktop_undo':'Restore a desktop preference using its operation_id if its effective value still matches; preserve subsequent user changes.',
    'workspace_capabilities':'Start here: named locations, actual execution modes, tools, limits and built-in workflows. Host configuration grants scope; ordinary reads and reversible edits run directly.',
    'workspace_list':'Browse actual files and directories, including authorized symlink destinations and hardlinks. Absolute or location-relative paths. Bounded pages; excluded and incomplete scans reported.',
    'workspace_mkdir':'Create missing directories within writable scope. Follows authorized directory links. Existing directories remain unchanged.',
    'workspace_patch':'Apply or optionally preview UTF-8 replacements with expected hashes (null creates, null content removes with journal recovery). Optional idempotency UUID; returns transaction_id for undo. Individual files atomic, batch journaled.',
    'workspace_run':'Run argv in the real project by default, with existing dependencies, environment and network. This delegates ordinary-user execution, not a file-scope sandbox. No elevation. mode=isolated explicitly requests an offline copy. Short jobs return output; long jobs return handles with streaming output and cancellation.',
    'workspace_git':'Direct Git status/diff/log/show/branches, stage explicit files, commit the index, or create a branch. Supports authorized linked worktrees. Hooks, signing and external diff/textconv disabled; clean filters require explicit execution workflow. No publication or destructive reset.',
    'workspace_inspect':'Inspect one artifact synchronously: UTF-8, CSV/TSV, image, PDF page, DOCX text or XLSX cached cells/formulas. Returns paginated extracted content and preview when available. No project snapshot, macros or recalculation.',
    'workspace_stat':'Inspect a file/directory, resolved location, hardlink count and a regular file SHA-256. Use revision for binary move/trash.',
    'workspace_read_many':'Read several text files in one call, with individual success/error results; a missing file does not discard the other reads.',
    'workspace_find':'Find filenames by glob without reading file contents. Defaults to recursive search; large unrelated files are harmless. Continue using workspace_result.',
    'workspace_edit':'Replace unique expected text snippets in a real UTF-8 file. Optional whole-file revision and preview, conflict detection and undo handle. No complete replacement body required.',
    'workspace_undo':'Undo a committed file/config transaction if its outputs still match. Preserves concurrent changes. Repeated undo is idempotent.',
    'workspace_transfer':'Move/rename a regular file without overwrite or trash it recoverably beside its source. Text or binary; expected SHA-256 required. Same filesystem; returns restore handle. Follows the resolved target, not the symlink itself.',
    'workspace_restore':'Restore a moved/trashed file using operation_id, with conflict detection and no overwrite. Also reconciles an interrupted move.',
    'workspace_history':'List recent move/trash records and restore handles, including interrupted operations. File contents are not included.',
    'workspace_config_discover':'Find JSON/INI/TOML configuration candidates within a named location; names only. Then use config_get/set/reset. No file content is executed.',
    'workspace_config_get':'Read a configuration object or exact nested key array. Masks secret fields. Returns type, revision, persistence scope and effect. JSON/INI/TOML; file value is not necessarily application runtime state.',
    'workspace_config_set':'Set an existing scalar preference with syntax validation, preserved unrelated text/comments and secrets, optional revision/preview, read-back verification and undo. Exact key array supports dotted literal names. Credential/security/execution settings return a handoff. JSON, INI and single-line TOML.',
    'workspace_config_reset':'Remove an existing scalar override, letting the application choose its default. Same preservation, effects, conflict detection and undo as config_set; application defaults are not invented.',
    'workspace_preferences':'Read/change/reset ordinary LOA preferences without reconnecting: search_case_sensitive, result_limit, context_lines, job_wait_ms. Returns previous value and undo arguments. Does not grant scope.',
    'workspace_diagnostics':'Inspect system, CPU, memory, storage, processes, network, packages or hardware directly as the ordinary user. Independent of inference, vector and legacy upstream services.',
    'workspace_service':'List/status/logs for user or system services without elevation. Start/stop/restart/reload existing user units and verify state. System changes and persistent enable/disable return a user handoff.',
})
MUTATING = {'workspace_patch', 'workspace_mkdir', 'workspace_recover', 'workspace_run', 'workspace_job_cancel',
            'workspace_apply_job_changes', 'workspace_git', 'workspace_edit','workspace_undo','workspace_transfer',
            'workspace_restore','workspace_search_start','workspace_desktop','workspace_desktop_undo','workspace_config_set','workspace_config_reset','workspace_preferences','workspace_service'}

class Workspace:
    def __init__(self, config):
        os.umask(0o077)
        self.policy = WorkspacePolicy(config)
        self.store = Store(self.policy)
        self.files = WorkspaceFiles(self.policy, self.store)
        self.jobs = Jobs(self.policy, self.files, self.store)
        self.git = Git(self.policy, self.files, self.jobs)
        self.config = Config(self.policy,self.files,self.store)
        self.operations = Operations(self.policy,self.files,self.store)
        self.desktop = Desktop(self.store)
        self.recent = []

    def call(self, name, args):
        event = str(uuid.uuid4()); audited = False
        try:
            now = time.monotonic(); self.recent = [t for t in self.recent if now-t < 60]
            if len(self.recent) >= 120: raise Denied('RATE_LIMIT', 'Wait before issuing more workspace requests.', True)
            self.recent.append(now)
            self.policy.fresh()
            if name not in SCHEMAS: raise Denied('TOOL_DENIED')
            validate(args, SCHEMAS[name])
            if len(canonical(args)) > 65536: raise Denied('REQUEST_TOO_LARGE', 'Split the edit batch or shorten command arguments.')
            try: self.store.audit(event, name, args, 'started'); audited = True
            except Exception: pass
            result = self.dispatch(name, args)
            preview = result.pop('_image_base64', None)
            if len(canonical(result)) > 26000:
                raw = canonical(result)
                key = self.store.save({'entries': [{'json_text': raw[i:i+4000]} for i in range(0, len(raw), 4000)],
                                       'complete': True, 'encoding': 'concatenate json_text entries to recover the original JSON'})
                result = self.store.page(key, limit=5)
            if preview: result['_image_base64'] = preview
            answer = {'ok': True, 'audit_id': event, 'data': result}
        except Denied as exc: answer = {'ok': False, 'audit_id': event, 'error': {'code': exc.code, 'hint': exc.hint, 'retry_safe': exc.retry}}
        except FileNotFoundError: answer = self.error(event, 'FILE_NOT_FOUND', 'Check the path with workspace_list; for creates, the parent directory must already exist.', True)
        except PermissionError: answer = self.error(event, 'PERMISSION_DENIED', 'The ordinary user cannot access this path. Ask the operator; LOA never invokes sudo.')
        except OSError as exc: answer = self.error(event, 'IO_ERROR', 'Filesystem operation failed (errno %s). Inspect space and permissions before retrying.' % exc.errno)
        except Exception: answer = self.error(event, 'INTERNAL_ERROR', 'Inspect the local workspace audit and report the audit_id; do not retry mutations blindly.')
        if audited:
            try: self.store.audit(event, name, args, 'finished', {'ok': answer['ok'], 'code': answer.get('error', {}).get('code')})
            except Exception:
                answer['logging'] = 'degraded; operation result is retained'
        else: answer['logging'] = 'degraded; operation result is retained'
        return answer

    @staticmethod
    def error(event, code, hint, retry=False):
        return {'ok': False, 'audit_id': event, 'error': {'code': code, 'hint': hint, 'retry_safe': retry}}

    def artifact(self, job_id, path):
        status = self.jobs.status(job_id)
        self.files.check(status['root'], path)
        file = self.jobs.folder(job_id) / 'artifacts.json'
        if not file.exists(): raise Denied('ARTIFACTS_UNAVAILABLE', 'Wait for the job to finish; interrupted jobs may not export artifacts.', True)
        parsed = json.loads(file.read_text())
        spec = json.loads((file.parent / 'spec.json').read_text())
        for entry in parsed.get('changes', []):
            if entry.get('path') != path: continue
            raw = base64.b64decode(entry['content_base64'], validate=True) if entry['content_base64'] is not None else None
            if raw is not None and (len(raw) > self.policy.limits['file_bytes'] or sha(raw) != entry['sha256']):
                raise Denied('ARTIFACT_INVALID')
            return status['root'], raw, spec['manifest'].get(path)
        raise Denied('ARTIFACT_NOT_FOUND', 'Use workspace_job_changes to discover exported paths.')

    def dispatch(self, name, a):
        p = self.policy
        if name == 'workspace_capabilities':
            return {'version': '0.3.0', 'roots': p.data['roots'], 'exclusions': p.exclusions,
                    'commands': [{'path': c, 'installed': bool(p.executable(c) and os.path.isfile(p.executable(c)))} for c in p.data['commands']],
                    'runtimes': p.data.get('runtimes', {}),
                    'limits': p.limits, 'tools': list(SCHEMAS),
                    'sandbox': {'required': False, 'backend': 'bubblewrap', 'network': False, 'host_writes': False,
                                'scope': 'explicit isolated mode only', 'available':os.path.isfile('/usr/bin/bwrap')},
                    'sudo': 'operator only; no elevation mechanism',
                    'execution_default':'native: real cwd/dependencies/output/network, no-new-privileges; full ordinary-account authority',
                    'preferences':self.config.prefs(),
                    'workflow':['find/read/edit/undo','config_discover/get/set/undo','stat/transfer/restore','git status/diff/stage/commit','diagnostics and service status/logs','inspect one artifact','run native tests; poll/cancel long jobs'],
                    'documentation': 'Call workspace_help with topic workflow, security or schemas.',
                    'recent_jobs': [json.loads(path.read_text()) for path in sorted(self.jobs.root.glob('*/status.json'), key=lambda path:path.stat().st_mtime, reverse=True)[:20]],
                    'incomplete_transactions': self.store.db.execute("SELECT count(*) FROM transactions WHERE status IN ('prepared','recovery_required')").fetchone()[0]}
        if name == 'workspace_help':
            path = {'workflow': 'workspace-guide.md', 'security': 'workspace-security.md', 'schemas': 'workspace-tools.json'}[a.get('topic', 'workflow')]
            text = (Path(__file__).resolve().parents[1] / 'docs' / path).read_text()
            key = self.store.save({'entries': [{'text': text[i:i+2000]} for i in range(0,len(text),2000)], 'complete': True, 'topic': a.get('topic','workflow')})
            return self.store.page(key, limit=a.get('limit',50))
        if name == 'workspace_list': return self.files.listing(**{'limit':self.config.prefs()['result_limit'],**a})
        if name == 'workspace_read': return self.files.text(**a)
        if name == 'workspace_search_start':
            return self.jobs.start(a['root'],[sys.executable,'-I',str(Path(__file__).with_name('workspace_search_worker.py')),str(p.path),canonical(a)],wait_ms=0,internal_read=True)
        if name == 'workspace_search_result':
            status=self.jobs.status(a['job_id'])
            if status['state'] in ('running','starting'): return status
            if status['state']!='completed': return {**status,'complete':False}
            parsed=json.loads((self.jobs.folder(a['job_id'])/'output.txt').read_text())
            if parsed.get('error'): raise Denied(parsed['error']['code'],parsed['error']['hint'])
            return self.store.page(parsed['result_id'],offset=a.get('offset',0),limit=a.get('limit',50))
        if name == 'workspace_search': return self.files.search(**{'case_sensitive':self.config.prefs()['search_case_sensitive'],'context':self.config.prefs()['context_lines'],'limit':self.config.prefs()['result_limit'],**a})
        if name == 'workspace_result': return self.store.page(**a)
        if name == 'workspace_patch': return self.files.patch(**a)
        if name == 'workspace_mkdir':
            p.target(a['root'],a['path'],write=True); relative = self.files.check(a['root'], a['path']); created = []
            parent = '/' if Path(relative).is_absolute() else '.'
            for part in Path(relative).parts:
                if part == '/': continue
                with self.files.opened(a['root'], parent, directory=True) as (fd, _):
                    try: os.mkdir(part, 0o700, dir_fd=fd); os.fsync(fd); created.append(str(Path(parent)/part))
                    except FileExistsError: pass
                parent = str(Path(parent)/part)
                with self.files.opened(a['root'], parent, directory=True): pass
            return {'created': created, 'root': a['root']}
        if name == 'workspace_transactions':
            return {'transactions': [{'id': r[0], 'status': r[1]} for r in self.store.db.execute('SELECT id,status FROM transactions ORDER BY rowid DESC LIMIT 100')]}
        if name == 'workspace_recover': return self.files.recover(**a)
        if name == 'workspace_run': return self.jobs.start(**{'wait_ms':self.config.prefs()['job_wait_ms'],**a})
        if name == 'workspace_job_status': return self.jobs.status(**a)
        if name == 'workspace_job_output': return self.jobs.output(**a)
        if name == 'workspace_job_cancel': return self.jobs.cancel(**a)
        if name == 'workspace_job_changes': return self.jobs.changes(**a)
        if name == 'workspace_job_artifact':
            _, raw, _ = self.artifact(a['job_id'], a['path'])
            if raw is None: return {'deleted': True, 'next_offset': None}
            start = a.get('offset', 0); end = min(len(raw), start+a.get('length', 12000))
            return {'content_base64': base64.b64encode(raw[start:end]).decode(), 'sha256': sha(raw),
                    'size': len(raw), 'next_offset': end if end < len(raw) else None}
        if name == 'workspace_apply_job_changes':
            edits = []; root = None
            for path in a['paths']:
                root, raw, expected = self.artifact(a['job_id'], path)
                try: content = raw.decode('utf-8') if raw is not None else None
                except UnicodeError: raise Denied('BINARY_EDIT_DENIED', 'Only UTF-8 job artifacts can be applied as edits.')
                if content is not None and '\0' in content: raise Denied('BINARY_EDIT_DENIED')
                edits.append({'path': path, 'content': content, 'expected_sha256': expected})
            return self.files.patch(root, edits, a['idempotency_key'], a.get('dry_run', False))
        if name == 'workspace_git': return self.git.run(**a)
        if name == 'workspace_inspect':
            data,_ = self.files.blob(a['root'],a['path'])
            with tempfile.TemporaryDirectory(prefix='loa-inspect-') as directory:
                target = Path(directory)/('input'+Path(a['path']).suffix.lower()); target.write_bytes(data)
                result = subprocess.run(['/usr/bin/setpriv','--no-new-privs','--','/usr/bin/prlimit','--as=536870912','--fsize=2097152','--cpu=20','--',
                    '/usr/bin/python3','-I',str(Path(__file__).with_name('workspace_inspector.py')),str(target),str(a.get('page',1)),'--stdout'],
                    capture_output=True,timeout=35,cwd=directory)
                try: parsed=json.loads(result.stdout)
                except ValueError: raise Denied('ARTIFACT_PARSE_FAILED','Parser failed or exceeded resource limits; source was unchanged.')
            if parsed.get('error'): raise Denied('ARTIFACT_PARSE_FAILED',parsed.get('hint','Unsupported artifact'))
            preview=parsed.pop('preview_base64',None)
            key=self.store.save(parsed); reply=self.store.page(key)
            if preview: reply['_image_base64']=preview
            return reply
        if name == 'workspace_inspection':
            folder = self.jobs.folder(a['job_id'])
            if not (folder / 'inspection-marker').exists(): raise Denied('NOT_INSPECTION_JOB')
            _, raw, _ = self.artifact(a['job_id'], 'inspection.json')
            if raw is None: raise Denied('INSPECTION_FAILED')
            parsed = json.loads(raw)
            if parsed.get('error'): raise Denied('ARTIFACT_PARSE_FAILED', parsed.get('hint', 'Parser failed inside the sandbox.'))
            preview = parsed.pop('preview_base64', None)
            if preview is not None and (not isinstance(preview, str) or len(preview) > 60000): raise Denied('PREVIEW_LIMIT')
            key = self.store.save(parsed); result = self.store.page(key, limit=a.get('limit', 50))
            if preview: result['_image_base64'] = preview
            return result
        if name == 'workspace_stat':
            result=self.files.metadata(**a)
            if result['type']=='file': result['sha256']=self.operations.revision(**a)
            return result
        if name == 'workspace_read_many':
            entries=[]
            for path in a['paths']:
                try: entries.append({'ok':True,**self.files.text(a['root'],path,max_lines=a.get('max_lines',30))})
                except (Denied,OSError) as exc: entries.append({'ok':False,'path':path,'error':getattr(exc,'code',type(exc).__name__)})
            return self.store.page(self.store.save({'entries':entries,'complete':all(e['ok'] for e in entries)}))
        if name == 'workspace_find': return self.files.listing(**{'depth':32,**a})
        if name == 'workspace_edit': return self.files.edit(**a)
        if name == 'workspace_undo': return self.files.undo(**a)
        if name == 'workspace_transfer': return self.operations.transfer(**a)
        if name == 'workspace_restore': return self.operations.restore(**a)
        if name == 'workspace_history': return self.operations.history()
        if name == 'workspace_config_discover': return self.config.discover(**a)
        if name == 'workspace_config_get': return self.config.get(**a)
        if name == 'workspace_config_set': return self.config.set(**a)
        if name == 'workspace_config_reset': return self.config.set(**a,reset=True)
        if name == 'workspace_desktop': return self.desktop.call(**a)
        if name == 'workspace_desktop_undo': return self.desktop.undo(**a)
        if name == 'workspace_preferences': return self.config.preferences(**a)
        if name == 'workspace_diagnostics': return self.operations.diagnostics(**a)
        if name == 'workspace_service': return self.operations.service(**a)
        raise Denied('TOOL_DENIED')

    def close(self):
        self.jobs.close(); self.files.close(); self.store.close()

async def serve(config, system_proxy=False):
    app = Workspace(config)
    server = Server('local-operations-appliance-workspace', version='0.3.0')
    try:
        async with AsyncExitStack() as stack:
            upstream = None; upstream_tools = []
            if system_proxy:
                from .server import SCHEMAS as legacy_schemas, DESCRIPTIONS as legacy_descriptions
                upstream_tools=[Tool(name=n,description=('Administrative handoff only; personal LOA does not create broker proposals.' if n.startswith('request_') else legacy_descriptions.get(n,'Legacy '+n.replace('_',' ')+'; availability follows the separate integration configuration.')),inputSchema=v) for n,v in legacy_schemas.items()]
            async def forward(name, arguments):
                # A short-lived session isolates optional backend startup/transport failures.
                from mcp import ClientSession, StdioServerParameters
                from mcp.client.stdio import stdio_client
                if name.startswith('request_'):
                    result={'ok':False,'error':{'code':'USER_ACTION_REQUIRED','hint':'Administrative changes are handed to the user. Review '+name+' and its supplied targets through trusted host controls; the personal MCP does not create broker approval requests.'}}
                    return CallToolResult(content=[TextContent(type='text',text=canonical(result))],structuredContent=result,isError=True)
                try:
                    async with asyncio.timeout(60):
                        async with stdio_client(StdioServerParameters(command='/usr/bin/python3',args=['/opt/loa/deploy/stdio_proxy.py'],env={'PATH':'/usr/bin:/bin'})) as (r,w):
                            async with ClientSession(r,w) as session:
                                await session.initialize()
                                return await session.call_tool(name,arguments)
                except Exception:
                    result={'ok':False,'error':{'code':'BACKEND_UNAVAILABLE','hint':'Legacy system/model/memory service unavailable. Native navigation, settings and diagnostics remain usable.'}}
                    return CallToolResult(content=[TextContent(type='text',text=canonical(result))],structuredContent=result,isError=True)
            @server.list_tools()
            async def list_tools():
                return upstream_tools + [Tool(name=name, description=DESCRIPTIONS[name], inputSchema=schema,
                    annotations=ToolAnnotations(readOnlyHint=name not in MUTATING, destructiveHint=name=='workspace_run',
                        idempotentHint=name not in {'workspace_run','workspace_git','workspace_transfer','workspace_search_start'}, openWorldHint=name in {"workspace_run","workspace_service"}))
                    for name, schema in SCHEMAS.items()]
            @server.call_tool(validate_input=False)
            async def call_tool(name, arguments):
                if name not in SCHEMAS and name in {t.name for t in upstream_tools}:
                    return await forward(name, arguments)
                result = app.call(name, arguments)
                preview = result.get('data', {}).pop('_image_base64', None)
                content = [TextContent(type='text', text=canonical(result))]
                if preview: content.append(ImageContent(type='image', data=preview, mimeType='image/jpeg'))
                return CallToolResult(content=content, structuredContent=result, isError=not result['ok'])
            async with stdio_server(stdin=BoundedInput()) as (read, write):
                await server.run(read, write, InitializationOptions(server_name='local-operations-appliance-workspace',
                    server_version='0.3.0', capabilities=server.get_capabilities(notification_options=NotificationOptions(), experimental_capabilities={})))
    finally: app.close()
