"""Shared local results, bounded subprocesses, identity and durable operation records."""

import contextlib
import contextvars
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid

CANCEL = contextvars.ContextVar("loa_cancel", default=None)

TERMINAL = {"succeeded", "partial", "failed", "cancelled", "interrupted", "unknown"}


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def canonical(v):
    return json.dumps(
        v, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(v):
    return hashlib.sha256(canonical(v).encode()).hexdigest()


def timestamp(t):
    return (
        dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat().replace("+00:00", "Z")
    )


def result(data=None, status="ok", summary="Completed.", **extra):
    return dict(
        status=status, summary=summary, data=data or {}, observed_at=now(), **extra
    )


class Failure(Exception):
    def __init__(
        self, code, message, status="failed", retry=False, data=None, handoff=None
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry = retry
        self.data = data or {}
        self.handoff = handoff

    def reply(self):
        extra = {
            "error": dict(code=self.code, message=self.message, retry_safe=self.retry)
        }
        if self.handoff:
            extra["handoff"] = self.handoff
        return result(self.data, self.status, self.message, **extra)


def unavailable(message, code="backend_unavailable"):
    raise Failure(code, message, "unavailable")


def conflict(message):
    raise Failure("revision_conflict", message, "conflict")


def handoff(target, effect, reason, action, inspect=()):
    raise Failure(
        "user_action_required",
        reason,
        "needs_input",
        handoff=dict(
            target=target,
            intended_effect=effect,
            blocker=reason,
            user_action=action,
            available_inspection_tools=list(inspect),
        ),
    )


def revision(path):
    p = Path(path)
    if not p.exists():
        return None
    if p.is_file():
        h = hashlib.sha256()
        with p.open("rb") as f:
            for b in iter(lambda: f.read(1024 * 1024), b""):
                if CANCEL.get():
                    CANCEL.get()()
                h.update(b)
        return h.hexdigest()
    st = p.stat()
    return digest([st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size])


def atomic(path, value):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=".loa-write-", dir=p.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(value if isinstance(value, bytes) else value.encode())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        d = os.open(p.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def process_identity(pid):
    try:
        text = Path(f"/proc/{int(pid)}/stat").read_text()
        tail = text[text.rfind(")") + 2 :].split()
        if tail[0] in ("Z", "X"):
            return None
        return {
            "pid": int(pid),
            "start_time": tail[19],
            "uid": Path(f"/proc/{int(pid)}").stat().st_uid,
        }
    except (OSError, ValueError, IndexError):
        return None


def redact(text):
    return re.sub(
        r"(?i)((?:password|token|secret|api[_-]?key|authorization)\s*[=:]\s*)[^\s,;]+",
        r"\1[REDACTED]",
        text,
    )


def run(argv, timeout=2, cap=24000, check=True, input_text=None):
    """Only typed adapters supply argv. No shell or interactive elevation."""
    if not argv or any(not isinstance(x, str) or "\0" in x for x in argv):
        raise Failure("invalid_arguments", "Invalid argument vector.")
    binary = shutil.which(argv[0])
    if not binary:
        unavailable(f"{argv[0]} is not installed.", "backend_missing")
    args = [binary, *argv[1:]]
    if shutil.which("setpriv"):
        args = ["/usr/bin/setpriv", "--no-new-privs", "--", *args]
    with tempfile.TemporaryFile() as inp, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        if input_text is not None:
            inp.write(input_text.encode())
            inp.seek(0)
        proc = subprocess.Popen(
            args,
            stdin=inp if input_text is not None else subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            env={**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"},
            start_new_session=True,
        )
        timed = False
        failure = None
        deadline = time.monotonic() + timeout
        try:
            while proc.poll() is None:
                if CANCEL.get():
                    CANCEL.get()()
                if time.monotonic() >= deadline:
                    timed = True
                    break
                if os.fstat(out.fileno()).st_size + os.fstat(
                    err.fileno()
                ).st_size > max(cap * 2, 8 * 1024 * 1024):
                    failure = Failure(
                        "backend_output_limit",
                        "Backend output exceeded the bounded spool; completed effects may remain.",
                    )
                    break
                time.sleep(0.025)
        except BaseException as e:
            failure = e
        if proc.poll() is None:
            import signal

            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        out.seek(0)
        err.seek(0)
        raw = out.read(cap + 1)
        error = err.read(min(cap, 4000) + 1)
    if failure:
        raise failure
    data = {
        "stdout": raw[:cap].decode(errors="replace"),
        "stderr": redact(error[:4000].decode(errors="replace")),
        "exit_code": proc.returncode,
        "truncated": len(raw) > cap,
        "timeout": timed,
    }
    if check and (timed or proc.returncode):
        raise Failure(
            "backend_timeout" if timed else "backend_error",
            data["stderr"]
            or (
                "Backend timed out."
                if timed
                else f"{argv[0]} exited {proc.returncode}."
            ),
            "unavailable" if timed else "failed",
            data=data,
        )
    return data


def strict_keys(value, allowed, required=()):
    if (
        not isinstance(value, dict)
        or set(value) - set(allowed)
        or set(required) - set(value)
    ):
        raise Failure(
            "invalid_arguments",
            "Unsupported or missing fields; inspect the advertised action schema.",
        )


def check_revision(expected, actual):
    if expected is not None and expected != actual:
        conflict(
            "The target changed since it was inspected; read its current revision."
        )


class State:
    def __init__(self, path):
        self.path = Path(path)
        self.temporary = None
        self.durable = True
        self.lock = threading.RLock()
        self.references = {}
        try:
            self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.db = sqlite3.connect(
                self.path / "family.sqlite", timeout=10, check_same_thread=False
            )
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
        except (OSError, sqlite3.Error):
            if hasattr(self, "db"):
                self.db.close()
            self.temporary = tempfile.TemporaryDirectory(prefix="loa-observations-")
            self.path = Path(self.temporary.name)
            self.durable = False
            self.db = sqlite3.connect(
                self.path / "family.sqlite", check_same_thread=False
            )
        self.db.executescript(
            """CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY,owner TEXT,tool TEXT,args TEXT,key TEXT,hash TEXT,state TEXT,pid TEXT,result TEXT,meta TEXT,created REAL,updated REAL,UNIQUE(owner,key));
        CREATE TABLE IF NOT EXISTS usage(tool TEXT,status TEXT,duration REAL,created REAL);
        """
        )
        self.db.commit()

    def put(self, key, value):
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO kv VALUES(?,?)", (key, canonical(value))
            )
            self.db.commit()

    def get(self, key, default=None):
        if key in self.references:
            return self.references[key]
        with self.lock:
            r = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def reference(self, kind, identity, data):
        ident = kind + ":" + digest(identity)[:24]
        with self.lock:
            self.references["ref:" + ident] = {
                "identity": identity,
                "data": data,
                "observed_at": now(),
            }
        return ident

    def flush_references(self):
        with self.lock:
            if self.references:
                self.db.executemany(
                    "INSERT OR REPLACE INTO kv VALUES(?,?)",
                    [(k, canonical(v)) for k, v in self.references.items()],
                )
                self.db.commit()
                self.references.clear()

    def resolve(self, ident, kind=None):
        if kind and not ident.startswith(kind + ":"):
            raise Failure("invalid_reference", "Reference has the wrong owner/type.")
        item = self.get("ref:" + ident)
        if item is None:
            raise Failure("reference_expired", "Discover the target again.", "conflict")
        return item

    def plan(self, owner, data):
        ident = str(uuid.uuid4())
        rev = digest(data)
        self.put(
            "plan:" + ident,
            {
                "owner": owner,
                "revision": rev,
                "data": data,
                "expires": time.time() + 3600,
            },
        )
        return dict(plan_id=ident, revision=rev, **data)

    def get_plan(self, ident, owner, expected=None):
        p = self.get("plan:" + ident)
        if not p or p["owner"] != owner:
            raise Failure(
                "plan_not_found", "Read or create a plan for this module.", "conflict"
            )
        if p["expires"] < time.time():
            conflict("The plan expired; inspect the target and create a new plan.")
        check_revision(expected, p["revision"])
        return p["data"]

    def create_operation(self, owner, tool, args):
        key = args.get("idempotency_key") or str(uuid.uuid4())
        hash_ = digest(args)
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            r = self.db.execute(
                "SELECT id,tool,hash FROM operations WHERE owner=? AND key=?", (owner, key)
            ).fetchone()
            if r:
                self.db.commit()
                if r[1:] != (tool, hash_):
                    conflict("This idempotency key belongs to a different tool or arguments.")
                return r[0], False
            ident = str(uuid.uuid4())
            t = time.time()
            self.db.execute(
                "INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ident,
                    owner,
                    tool,
                    canonical(args),
                    key,
                    hash_,
                    "queued",
                    None,
                    None,
                    "{}",
                    t,
                    t,
                ),
            )
            self.db.commit()
            return ident, True

    def operation(self, ident, owner=None):
        with self.lock:
            r = self.db.execute(
                "SELECT * FROM operations WHERE id=?", (ident,)
            ).fetchone()
        if not r or (owner and r[1] != owner):
            raise Failure(
                "operation_not_found",
                "Operation does not belong to this module.",
                "conflict",
            )
        cols = [
            "id",
            "owner",
            "tool",
            "args",
            "key",
            "hash",
            "state",
            "pid",
            "result",
            "meta",
            "created",
            "updated",
        ]
        d = dict(zip(cols, r))
        for k in ("args", "pid", "result", "meta"):
            d[k] = json.loads(d[k]) if d[k] else None
        return d

    def update_operation(self, ident, **changes):
        allowed = {"state", "pid", "result", "meta"}
        if set(changes) - allowed:
            raise ValueError("Invalid operation field")
        vals = {k: canonical(v) if k != "state" else v for k, v in changes.items()}
        with self.lock:
            self.db.execute(
                "UPDATE operations SET "
                + ",".join(k + "=?" for k in vals)
                + ",updated=? WHERE id=?",
                (*vals.values(), time.time(), ident),
            )
            self.db.commit()

    def claim_operation(self, ident):
        with self.lock:
            cur = self.db.execute(
                "UPDATE operations SET state='running',pid=?,updated=? WHERE id=? AND state IN ('queued','cancelling') AND pid IS NULL",
                (canonical(process_identity(os.getpid())), time.time(), ident),
            )
            self.db.commit()
            return cur.rowcount == 1

    def record(self, tool, status, duration):
        try:
            if self.get("preferences", {}).get("usage_enabled", True):
                with self.lock:
                    self.db.execute(
                        "INSERT INTO usage VALUES(?,?,?,?)",
                        (tool, status, duration, time.time()),
                    )
                    self.db.execute(
                        "DELETE FROM usage WHERE rowid NOT IN(SELECT rowid FROM usage ORDER BY rowid DESC LIMIT 10000)"
                    )
                    self.db.commit()
        except (OSError, sqlite3.Error):
            pass

    def close(self):
        self.flush_references()
        self.db.close()
        if self.temporary:
            self.temporary.cleanup()
