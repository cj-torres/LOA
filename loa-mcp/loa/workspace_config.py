"""Comment-preserving configuration edits with secret-safe replies and undo.

JSON is edited by source spans. INI and single-line TOML values are edited in
place, then reparsed. Unsupported syntax returns a precise error before writing.
"""
import configparser
import json
import re
import tomllib
from pathlib import Path
from .core import Denied
from .workspace_files import sha

MASK = '[REDACTED]'
SECRET = re.compile(r'(password|passwd|secret|token|api.?key|private.?key|credential|authorization)', re.I)
EFFECT = re.compile(r'(command|exec|shell|startup|autostart|hook|remote|listen|bind|expose|sharing|permission|security|sandbox|trust|auth|proxy|certificate|tls|ssl|plugin|extension|include|import)', re.I)
PREFERENCES = {'search_case_sensitive': True, 'result_limit': 50, 'context_lines': 2, 'job_wait_ms': 800}

def mask(value):
    if isinstance(value, dict): return {k: MASK if SECRET.search(k) else mask(v) for k,v in value.items()}
    if isinstance(value, list): return [mask(x) for x in value]
    return value

def spans(text):
    """Map JSON object-key tuples to exact value spans, including nested objects."""
    decoder = json.JSONDecoder(); found = {}
    def ws(i):
        while i < len(text) and text[i].isspace(): i += 1
        return i
    def value(i, prefix):
        i = ws(i); start = i
        if text[i] == '{':
            i = ws(i+1)
            while text[i] != '}':
                key, i = decoder.raw_decode(text,i); i = ws(i)
                if text[i] != ':': raise ValueError()
                i = value(i+1, prefix+(key,)); i = ws(i)
                if text[i] == ',': i = ws(i+1)
                else: break
            i += 1
        else: _, i = decoder.raw_decode(text,i)
        found[prefix] = (start,i)
        return i
    value(0,())
    return found

class Config:
    def __init__(self, policy, files, store):
        self.policy, self.files, self.store = policy, files, store

    def prefs(self):
        row = self.store.db.execute("SELECT value FROM metadata WHERE key='preferences'").fetchone()
        return {**PREFERENCES, **(json.loads(row[0]) if row else {})}

    def preferences(self, key=None, value=None, reset=False):
        current = self.prefs()
        if key is None: return {'values':current, 'scope':'LOA user state', 'restart_required':False}
        if key not in PREFERENCES: raise Denied('UNKNOWN_PREFERENCE', 'Use the keys returned by workspace_preferences; roots and access grants belong to host configuration.')
        previous = current[key]
        if reset: value = PREFERENCES[key]
        elif value is None: return {'key':key, 'value':previous, 'default':PREFERENCES[key]}
        if type(value) is not type(PREFERENCES[key]): raise Denied('INVALID_VALUE', 'Match the type of the current preference.')
        bounds = {'result_limit':(1,100), 'context_lines':(0,5), 'job_wait_ms':(0,2000)}
        if key in bounds and not bounds[key][0] <= value <= bounds[key][1]: raise Denied('INVALID_VALUE', 'Value is outside '+str(bounds[key]))
        current[key] = value
        self.store.db.execute("INSERT OR REPLACE INTO metadata VALUES('preferences',?)",(json.dumps(current),)); self.store.db.commit()
        return {'key':key, 'previous':previous, 'value':value, 'verified':self.prefs()[key]==value,
                'undo':{'tool':'workspace_preferences','arguments':{'key':key,'value':previous}}, 'restart_required':False}

    def load(self, root, path):
        raw, _ = self.files.blob(root,path); text = raw.decode('utf-8'); suffix = Path(path).suffix.lower()
        try:
            if suffix == '.json': data = json.loads(text); kind = 'json'
            elif suffix == '.toml': data = tomllib.loads(text); kind = 'toml'
            elif suffix in ('.ini','.cfg','.conf'):
                parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=('#',';')); parser.optionxform = str
                parser.read_string(text); data = {section:dict(parser[section]) for section in parser.sections()}; kind = 'ini'
            else: raise Denied('FORMAT_UNSUPPORTED', 'Use JSON, INI or TOML. JSONC/YAML and multiline TOML rewrites are deliberately unsupported; use selective edits after reviewing syntax.')
            if not isinstance(data, dict): raise Denied('FORMAT_UNSUPPORTED', 'Configuration must have an object/table at its root.')
        except (ValueError, configparser.Error) as exc: raise Denied('CONFIG_INVALID', 'Configuration cannot be parsed as '+suffix+'; no file was changed.') from exc
        return raw,text,data,kind

    def discover(self, root):
        entries, excluded = self.files.inventory(root, depth=5)
        candidates = [dict(root=root,path=e['path'],format=Path(e['path']).suffix[1:]) for e in entries
                      if e['type']=='file' and Path(e['path']).suffix.lower() in ('.json','.ini','.toml','.cfg','.conf')]
        key = self.store.save({'entries':candidates, 'complete':self.files.scan_complete and not excluded,
                              'excluded':excluded, 'hint':'Choose a path, then config_get. Discovery reads names only; settings are not executed.'})
        return self.store.page(key)

    def get(self, root, path, key=None):
        raw,text,data,kind = self.load(root,path)
        parts = tuple(key or [])
        value = data
        for part in parts:
            if not isinstance(value,dict) or part not in value: raise Denied('SETTING_NOT_FOUND', 'Use config_get without key to discover existing values.')
            value = value[part]
        protected = any(SECRET.search(p) for p in parts)
        effect = 'credentials' if protected else ('security_or_execution' if any(EFFECT.search(p) for p in parts) else 'application_preference')
        return {'root':root,'path':path,'format':kind,'key':list(parts), 'value':MASK if protected else mask(value),
                'type':type(value).__name__, 'sha256':sha(raw), 'effect':effect,
                'effective_value':'file value; application runtime may require reload', 'scope':'persistent file',
                'constraints':'Existing scalar type preserved. Unknown security/execution settings require host review.'}

    def set(self, root, path, key, value=None, expected_sha256=None, reset=False, dry_run=False):
        if not key: raise Denied('INVALID_ARGUMENT', 'Specify the key as an array of exact object/table names.')
        if any(SECRET.search(k) or EFFECT.search(k) for k in key):
            raise Denied('USER_ACTION_REQUIRED', 'This setting can affect credentials, access or execution. Review '+path+' key '+'.'.join(key)+' through the application or trusted host controls. LOA will not change it through the routine preference adapter.')
        if MASK in json.dumps(value): raise Denied('MASKED_VALUE_DENIED', 'Redacted placeholders are never saved.')
        raw,text,data,kind = self.load(root,path)
        if expected_sha256 is not None and sha(raw) != expected_sha256: raise Denied('EDIT_CONFLICT', 'Read the current setting before changing it.', True)
        parent = data
        for part in key[:-1]:
            if part not in parent or not isinstance(parent[part],dict): raise Denied('SETTING_NOT_FOUND')
            parent = parent[part]
        name=key[-1]
        if name not in parent: raise Denied('SETTING_NOT_FOUND', 'This adapter updates existing keys. Create new settings using a reviewed selective file edit.')
        old=parent[name]
        if isinstance(old,(dict,list)) or isinstance(value,(dict,list)): raise Denied('SCALAR_REQUIRED', 'Use individual leaf settings to preserve unrelated values and secrets.')
        if not reset and old is not None and type(value) is not type(old): raise Denied('INVALID_VALUE', 'Preserve the existing setting type: '+type(old).__name__)
        if kind == 'json':
            positions = spans(text); start,end=positions[tuple(key)]
            if reset:
                # Remove the complete key/value entry and one adjacent comma.
                pstart,pend=positions[tuple(key[:-1])]
                scan=pstart+1; decoder=json.JSONDecoder()
                while scan < start:
                    while text[scan].isspace() or text[scan]==',': scan+=1
                    k,at=decoder.raw_decode(text,scan)
                    if k==name: break
                    scan=positions[tuple(key[:-1])+ (k,)][1]
                after=end
                while text[after].isspace(): after+=1
                if text[after]==',': end=after+1; start=scan
                else:
                    start=scan; previous=scan-1
                    while previous>pstart and text[previous].isspace(): previous-=1
                    if text[previous]==',': start=previous
                replacement=''
            else: replacement=json.dumps(value,ensure_ascii=False,allow_nan=False)
            changed=text[:start]+replacement+text[end:]
            json.loads(changed)
        else:
            # Only one-line values are safe for this small round-trip adapter.
            lines=text.splitlines(keepends=True); section=(); matches=[]
            for index,line in enumerate(lines):
                stripped=line.strip()
                if stripped.startswith('[') and stripped.endswith(']'):
                    section=tuple(x.strip().strip('"') for x in stripped[1:-1].split('.')) if kind=='toml' else (stripped[1:-1],)
                match=re.match(r'^(\s*([^=:#]+?)\s*[=:]\s*)(.*?)(\r?\n)?$',line)
                if match and section==tuple(key[:-1]) and match[2].strip().strip('"')==name: matches.append((index,match))
            if len(matches)!=1: raise Denied('ROUNDTRIP_UNSUPPORTED', 'Cannot identify one unambiguous single-line setting; no file was changed.')
            index,m=matches[0]; old_source=m[3]
            if kind=='toml':
                try: parsed=tomllib.loads('value = '+old_source)['value']
                except ValueError: raise Denied('ROUNDTRIP_UNSUPPORTED', 'Multiline or complex TOML value; use selective edits.')
                if parsed != old: raise Denied('ROUNDTRIP_UNSUPPORTED')
                replacement=json.dumps(value,ensure_ascii=False) if not reset else ''
                # Find a TOML comment outside quoted strings by testing the value prefix.
                comment=''
                for pos,char in enumerate(old_source):
                    if char=='#':
                        try:
                            if tomllib.loads('value = '+old_source[:pos])['value']==old: comment=' '+old_source[pos:]; break
                        except ValueError: pass
            else:
                replacement=str(value) if not reset else ''; comment=''
                if '\n' in replacement or '\r' in replacement: raise Denied('INVALID_VALUE', 'INI values must fit on one line.')
                cm=re.search(r'\s+[;#]',old_source)
                if cm: comment=old_source[cm.start():]
            lines[index]='' if reset else m[1]+replacement+comment+(m[4] or '')
            changed=''.join(lines)
            if kind=='toml': tomllib.loads(changed)
            else:
                parser=configparser.ConfigParser(interpolation=None); parser.read_string(changed)
        if kind=='json': candidate=json.loads(changed)
        elif kind=='toml': candidate=tomllib.loads(changed)
        else:
            parser=configparser.ConfigParser(interpolation=None,inline_comment_prefixes=('#',';'));parser.optionxform=str;parser.read_string(changed)
            candidate={section:dict(parser[section]) for section in parser.sections()}
        for part in key[:-1]: candidate=candidate[part]
        if (name in candidate if reset else candidate.get(name)!=value):
            raise Denied('ROUNDTRIP_UNSUPPORTED','The requested value cannot be represented faithfully by this adapter; no file was changed.')
        result=self.files.patch(root,[{'path':path,'content':changed,'expected_sha256':sha(raw)}],dry_run=dry_run,include_diff=False)
        if not dry_run:
            _,_,verified,_=self.load(root,path)
            for part in key[:-1]: verified=verified[part]
            if (name in verified if reset else verified.get(name)!=value): raise Denied('VERIFY_FAILED','Saved file did not match the requested value. Inspect transaction '+result['transaction_id']+' before retrying.')
        return {k:v for k,v in result.items() if k!='diff'} | {'key':key,'previous':old,'value':value if not reset else None,
                'reset':reset,'verified':not dry_run,'scope':'persistent file','reload':'Application-dependent; file state verified only.',
                'undo':{'tool':'workspace_undo','arguments':{'transaction_id':result.get('transaction_id')}} if not dry_run else None}
