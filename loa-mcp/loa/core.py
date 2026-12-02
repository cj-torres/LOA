"""Shared strict validation, redaction, bounded execution and policy."""
import hashlib
import json
import os
import re
import selectors
import signal
import subprocess
import time
from pathlib import Path
from jsonschema import Draft202012Validator

VERSION = "0.3.0"
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "SYSTEMD_PAGER": "cat", "SYSTEMD_COLORS": "0", "PYTHONDONTWRITEBYTECODE": "1"}

class Denied(Exception):
    def __init__(self, code="POLICY_DENIED", hint="Ask the operator to review the configured scope.", retry=False):
        self.code, self.hint, self.retry = code, hint, retry
        super().__init__(code)

def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)

def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()

def obj(properties=None, required=None):
    return {"type": "object", "properties": properties or {}, "required": list(properties or {}) if required is None else required, "additionalProperties": False}

def string(limit=256, pattern=None):
    x = {"type": "string", "minLength": 1, "maxLength": limit}
    if pattern: x["pattern"] = pattern
    return x

def integer(low, high):
    return {"type": "integer", "minimum": low, "maximum": high}

def enum(*values): return {"type": "string", "enum": list(values)}
def array(items, limit=100): return {"type": "array", "items": items, "maxItems": limit, "uniqueItems": True}

def validate(value, schema):
    if not Draft202012Validator(schema).is_valid(value):
        raise Denied("INVALID_ARGUMENT", "Use only the documented fields, types, bounds, and identifiers.")

UNIT = string(128, r"^[A-Za-z0-9_][A-Za-z0-9_.@:-]*\.(service|timer|socket)$")
PACKAGE = string(128, r"^[a-z0-9][a-z0-9+.-]+$")
IDENT = string(80, r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
REL = string(1024)
FILE_REF = obj({"root": IDENT, "path": REL})

POLICY_SCHEMA = obj({
    "revision": integer(1, 2147483647),
    "profile": enum("observation", "production", "test"),
    "identity": IDENT,
    "tools": array(IDENT, 80),
    "roots": {"type": "object", "propertyNames": IDENT, "maxProperties": 32, "additionalProperties": string(4096)},
    "exclusions": array(string(256), 100),
    "service_read": array(UNIT, 200),
    "service_actions": {"type": "object", "propertyNames": UNIT, "maxProperties": 100, "additionalProperties": array(enum("start", "stop", "restart", "reload", "enable", "disable"), 6)},
    "edit_files": array(string(4096), 100),
    "quarantine_files": array(string(4096), 100),
    "packages": array(PACKAGE, 100),
    "protected_packages": array(PACKAGE, 200),
    "disk_devices": array(string(128, r"^/dev/(sd[a-z]+|nvme[0-9]+n[0-9]+)$"), 20),
    "limits": obj({"output_bytes": integer(4096, 131072), "file_bytes": integer(1024, 1048576), "timeout_seconds": integer(1, 30), "calls_per_minute": integer(1, 1000), "per_tool_per_minute": integer(1, 200), "approval_seconds": integer(30, 900), "audit_max_bytes": integer(65536, 1073741824)}),
    "vector": obj({"enabled": {"type": "boolean"}, "url": enum("http://127.0.0.1:6333"), "mount": string(4096), "uuid": string(80), "collections": array(IDENT, 10), "model_path": string(4096), "model_revision": string(128), "readonly_key_file": string(4096)}),
})

# Optional for older policies; only the public daemon endpoint is configurable.
POLICY_SCHEMA['properties']['inference']=obj({'enabled':{'type':'boolean'},'socket_path':string(4096,r'^/.*inference\.sock$'),'timeout_seconds':integer(1,600),'input_bytes':integer(1024,67108864)})

class Policy:
    def __init__(self, path):
        self.path = Path(path)
        raw = self.path.read_bytes()
        if len(raw) > 131072: raise Denied("INVALID_POLICY")
        try: self.data = json.loads(raw)
        except (ValueError, UnicodeError): raise Denied("INVALID_POLICY")
        validate(self.data, POLICY_SCHEMA)
        self.hash = digest(self.data)
        if self.data["profile"] == "production":
            for p in [self.path, *self.path.parents]:
                st = p.stat()
                if st.st_uid != 0 or st.st_mode & 0o022:
                    raise Denied("UNPROTECTED_POLICY")
        for root in self.data["roots"].values():
            if not os.path.isabs(root) or os.path.realpath(root) != root or not os.path.isdir(root):
                raise Denied("INVALID_ROOT")
        if self.data["profile"] == "observation" and any(self.data[k] for k in ("service_actions", "edit_files", "quarantine_files", "packages")):
            raise Denied("OBSERVATION_MUST_NOT_MUTATE")
        self.limits = self.data["limits"]

    def fresh(self):
        if Policy(self.path).hash != self.hash: raise Denied("POLICY_STALE", "Reconnect after the operator's policy change.")

SECRET = re.compile(r"(?im)(?:bearer\s+\S+|(?:api[_-]?key|token|password|secret|authorization)\s*[:=]\s*(?:Bearer\s+)?[^\s,;]+|(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]{8,})")
PEM = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.S)

def redact(text):
    return SECRET.sub("[REDACTED]", PEM.sub("[REDACTED PRIVATE KEY]", text))

COMMANDS = {name: next((p for p in ["/usr/bin/"+name, "/usr/sbin/"+name, "/bin/"+name] if os.path.isfile(p)), None) for name in ["ps", "df", "lsblk", "systemctl", "journalctl", "ip", "ss", "resolvectl", "dpkg-query", "lscpu", "lspci", "lsusb", "smartctl", "apt-get", "apt-cache", "busctl"]}

def run_fixed(argv, timeout=5, cap=65536, *, allowed=None, env=None):
    """Private executor: called only by fixed server operations, never exposed as a tool."""
    if not argv or argv[0] not in (COMMANDS.values() if allowed is None else allowed) or argv[0] is None:
        raise Denied("UNAVAILABLE", "Required host utility is not installed.")
    start = time.monotonic()
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False, env=ENV if env is None else env, start_new_session=True, close_fds=True)
    streams, data = selectors.DefaultSelector(), {"stdout": bytearray(), "stderr": bytearray()}
    for name in data: streams.register(getattr(proc, name), selectors.EVENT_READ, name)
    truncated = timed_out = False
    try:
        while streams.get_map():
            if time.monotonic() - start > timeout:
                timed_out = True; break
            for key, _ in streams.select(0.05):
                block = os.read(key.fileobj.fileno(), 8192)
                if not block:
                    streams.unregister(key.fileobj); continue
                left = cap - sum(map(len, data.values()))
                data[key.data].extend(block[:max(left, 0)])
                if len(block) > left: truncated = True; break
            if truncated: break
    finally:
        if proc.poll() is None and not (timed_out or truncated):
            try: proc.wait(timeout=max(0.01,timeout-(time.monotonic()-start)))
            except subprocess.TimeoutExpired: timed_out=True
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(); streams.close()
        proc.stdout.close(); proc.stderr.close()
    return {**{k: redact(v.decode("utf-8", "replace")) for k, v in data.items()}, "exit_code": proc.returncode, "truncated": truncated, "timeout": timed_out, "duration_ms": round((time.monotonic()-start)*1000)}
