"""Ordinary-account Wine environments, with explicit ownership and durable execution.

Wine is native-code execution with the user's file/network access, not a sandbox.
Observations parse files/procfs; they never start Wine or initialize ~/.wine.
"""

import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import time
import uuid

from .common import (Failure, atomic, check_revision, conflict, digest, now,
                     process_identity, redact, result, revision, unavailable)
from .wine_contracts import CONFIG

DEFAULTS = {"renderer": "default", "debug": "-all", "dll_overrides": {},
            "environment": {}, "desktop": None}
SESSION_KEYS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR",
                "DBUS_SESSION_BUS_ADDRESS", "XDG_SESSION_TYPE")


def rename_no_replace(source, destination):
    from ..workspace_operations import Operations
    from ..core import Denied
    try:
        Operations.rename(source, destination)
    except Denied as e:
        raise Failure(e.code, e.hint or e.code, "conflict") from e


def identity(path):
    st = Path(path).stat()
    return {"path": str(Path(path).resolve()), "device": st.st_dev,
            "inode": st.st_ino, "uid": st.st_uid}


def session_environment():
    """Recover only session routing values, never copy another process's secrets."""
    current = {k: os.environ[k] for k in SESSION_KEYS if os.environ.get(k)}
    if current.get("DISPLAY") or current.get("WAYLAND_DISPLAY"):
        return current, "inherited", []
    sessions = {}
    for path in Path("/proc").glob("[0-9]*"):
        try:
            if path.stat().st_uid != os.getuid():
                continue
            if (path / "comm").read_text().strip() not in {
                "cinnamon", "gnome-shell", "plasmashell", "xfce4-session", "sway", "weston"
            }:
                continue
            env = dict(x.split("=", 1) for x in (path / "environ").read_bytes().decode(errors="replace").split("\0") if "=" in x)
            safe = {k: env[k] for k in SESSION_KEYS if env.get(k)}
            if safe.get("DISPLAY") or safe.get("WAYLAND_DISPLAY"):
                sessions[digest(safe)] = safe
        except OSError:
            continue
    if len(sessions) == 1:
        return next(iter(sessions.values())), "current-user desktop process", []
    return current, "unavailable", ["No unique desktop session. Launch a client from the intended session for GUI work."]


def registry_sections(path):
    """Read the Wine REGEDIT4 persistence format, retaining unknown encodings."""
    if not path.exists():
        return {}
    if path.stat().st_size > 32 * 1024 * 1024:
        unavailable("Registry exceeds the 32 MiB inspection bound.")
    sections, current = {}, None
    lines = iter(path.read_text(errors="replace").splitlines())
    for line in lines:
        while line.endswith("\\"):
            try:
                line = line[:-1] + next(lines).lstrip()
            except StopIteration:
                raise Failure("registry_incomplete", "Registry ends inside a continued value; wait for a complete file before reading it.")
        if line.startswith("[") and "]" in line:
            current = line[1:line.rfind("]")].replace("\\\\", "\\")
            sections.setdefault(current, {})
        elif current is not None and (line.startswith('"') or line.startswith("@=")):
            m = re.match(r'^("(?:[^"\\]|\\.)*"|@)=(.*)$', line)
            if not m:
                continue
            name, raw = m.groups()
            try:
                name = "" if name == "@" else json.loads(name)
                value = json.loads(raw) if raw.startswith('"') else int(raw[6:], 16) if raw.startswith("dword:") else raw
            except (ValueError, TypeError):
                value = raw
            sections[current][name] = {"value": value, "encoding": "REG_SZ" if raw.startswith('"') else "REG_DWORD" if raw.startswith("dword:") else "raw", "raw": raw}
    return sections


class Wine:
    def __init__(self, app):
        self.app, self.state = app, app.state
        self.settings = app.settings.get("wine", {})
        data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
        self.root = Path(self.settings.get("prefix_root", data / "loa-wine/prefixes")).expanduser().resolve()
        self.data_home = data

    def call(self, verb, a):
        return getattr(self, "do_" + verb)(a)

    def do_history(self, a):
        if a.get("cursor"):
            return self.app.page(a["cursor"], a.get("limit", 50), "wine")
        with self.state.lock:
            rows = self.state.db.execute("SELECT id,tool,state,created,updated,meta FROM operations WHERE owner='wine' ORDER BY created DESC LIMIT 500").fetchall()
            recoveries = self.state.db.execute("SELECT key,value FROM kv WHERE key LIKE 'wine:recovery:%'").fetchall()
        entries = [{"operation_id": ident, "tool": tool, "state": state, "created": created, "updated": updated,
                    "progress": {k: v for k, v in json.loads(meta).items() if k in {"phase", "prefix_id", "created_path", "retained_partial"}}}
                   for ident, tool, state, created, updated, meta in rows]
        for key, raw in recoveries:
            record = json.loads(raw)
            entries.append({"recovery_id": key.removeprefix("wine:recovery:"), "phase": record["phase"],
                            "original_path": record["original"], "retained_path": record["retained"]})
        return self.app.paginate("wine", {"entries": entries, "coverage": "Latest 500 operations and retained prefix recoveries; no raw arguments."}, a.get("limit", 50))

    def path(self, ref, write=False):
        return self.app.policy.target(ref["location"], ref["path"], write=write)

    def records(self, kind):
        with self.state.lock:
            rows = self.state.db.execute("SELECT value FROM kv WHERE key LIKE ?", ("wine:" + kind + ":%",)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def runner_record(self, executable, server, name, registered=False):
        executable, server = Path(executable).absolute(), Path(server).absolute()
        for p in (executable, server):
            if not p.is_file() or not os.access(p, os.X_OK):
                unavailable("Wine and its matching wineserver must both be executable files.")
        sig = {"executable": identity(executable), "server": identity(server),
               "executable_revision": revision(executable), "server_revision": revision(server)}
        rid = "wine-runner:" + digest([str(executable), str(server)])[:24]
        return {"runner_id": rid, "executable": str(executable), "wineserver": str(server),
                "name": name, "identity": sig, "revision": digest(sig), "registered": registered}

    def runners(self):
        entries = {r["runner_id"]: r for r in self.records("runner")}
        candidates = []
        for name in ("wine", "wine64", "wine-stable", "wine-devel", "wine-staging"):
            path = shutil.which(name)
            if path:
                server = Path(path).parent / "wineserver"
                if not server.exists():
                    server = Path(shutil.which("wineserver") or "/nonexistent")
                candidates.append((Path(path), server, name))
        h = Path.home()
        for root in [h / ".var/app/com.usebottles.bottles/data/bottles/runners",
                     self.data_home / "bottles/runners", self.data_home / "lutris/runners/wine"]:
            if root.is_dir():
                for p in sorted(root.glob("*/bin/wine"))[:64]:
                    candidates.append((p, p.parent / "wineserver", p.parent.parent.name))
        for exe, server, name in candidates:
            try:
                r = self.runner_record(exe, server, name)
                entries.setdefault(r["runner_id"], r)
            except (Failure, OSError):
                continue
        return list(entries.values())

    def runner(self, rid):
        record = self.state.get("wine:runner:" + rid)
        if not record:
            for r in self.runners():
                if r["runner_id"] == rid:
                    record = r
                    break
        if not record:
            conflict("Runner is unknown; discover runners first.")
        fresh = self.runner_record(record["executable"], record["wineserver"], record["name"], record.get("registered", False))
        check_revision(record["revision"], fresh["revision"])
        return fresh

    def do_runners(self, a):
        if a.get("cursor"):
            return self.app.page(a["cursor"], a.get("limit", 50), "wine")
        entries = []
        for r in self.runners():
            try:
                probe = subprocess.run([r["executable"], "--version"], stdin=subprocess.DEVNULL,
                    capture_output=True, timeout=3, env={k: v for k, v in os.environ.items() if not k.startswith("WINE")})
                r["version"] = probe.stdout.decode(errors="replace").strip()[:200]
                r["probe_exit_code"] = probe.returncode
            except (OSError, subprocess.TimeoutExpired) as e:
                r["probe_error"] = type(e).__name__
            self.state.reference("wine-runner", r["runner_id"], r)
            entries.append(r)
        return self.app.paginate("wine", {"entries": entries, "proton": "Steam/Proton wrappers are manager-owned; select a native Wine runner for managed clones."}, a.get("limit", 50))

    def do_runner_register(self, a):
        r = self.runner_record(self.path(a["executable"]), self.path(a["wineserver"]), a["name"], True)
        self.state.put("wine:runner:" + r["runner_id"], r)
        return result(r)

    def owner(self, path):
        parts = set(path.parts)
        if "compatdata" in parts:
            return "steam"
        if (path / "bottle.yml").exists() or "bottles" in parts:
            return "bottles"
        if "lutris" in parts:
            return "lutris"
        # Lutris prefixes can be anywhere: check declarative game configs only.
        for p in (Path.home() / ".config/lutris/games").glob("*.yml"):
            if p.stat().st_size <= 1024 * 1024:
                try:
                    import yaml
                    cfg = yaml.safe_load(p.read_text()) or {}
                    target = (cfg.get("game") or {}).get("prefix")
                    if target and Path(target).expanduser().resolve() == path:
                        return "lutris"
                except (OSError, ValueError, TypeError):
                    continue
        return "wine"

    def prefix_record(self, path, managed=False, runner_id=None, config=None):
        p = Path(path).resolve(strict=True)
        if p.stat().st_uid != os.getuid() or not (p / "system.reg").is_file() or not (p / "drive_c").is_dir():
            raise Failure("invalid_prefix", "Select an existing current-user Wine prefix with system.reg and drive_c.")
        ident = identity(p)
        pid = "wine-prefix:" + digest(ident)[:24]
        return {"prefix_id": pid, "path": str(p), "identity": ident,
                "managed": managed, "manager": "loa-wine" if managed else self.owner(p),
                "runner_id": runner_id, "config": config or dict(DEFAULTS), "name": p.name}

    def prefix(self, pid, write=False):
        r = self.state.get("wine:prefix:" + pid)
        if not r:
            r = self.state.resolve(pid, "wine-prefix")["data"]
        if r.get("removed"):
            conflict("Prefix was removed; use its recovery handle.")
        if identity(r["path"]) != r["identity"]:
            conflict("Prefix directory identity changed; rediscover it.")
        if write and not r["managed"]:
            raise Failure("prefix_not_managed", "Adopt a stopped ordinary prefix, or clone this manager-owned prefix into LOA before changing it.", "needs_input")
        return r

    def save_prefix(self, r):
        self.state.put("wine:prefix:" + r["prefix_id"], r)

    def prefix_revision(self, r):
        p = Path(r["path"])
        return digest({"identity": identity(p), "config": r["config"], "runner": r["runner_id"],
                       "registry": {n: revision(p / n) for n in ("system.reg", "user.reg", "userdef.reg")},
                       "drives": self.drive_records(p)})

    def do_prefixes(self, a):
        if a.get("cursor"):
            return self.app.page(a["cursor"], a.get("limit", 50), "wine")
        records = {r["path"]: r for r in self.records("prefix") if not r.get("removed")}
        h = Path.home()
        candidates = [h / ".wine"]
        patterns = [(self.root, "*/system.reg"), (self.data_home / "wineprefixes", "*/system.reg"),
                    (self.data_home / "bottles/bottles", "*/system.reg"),
                    (h / ".var/app/com.usebottles.bottles/data/bottles/bottles", "*/system.reg"),
                    (self.data_home / "Steam/steamapps/compatdata", "*/pfx/system.reg"),
                    (self.data_home / "lutris/prefixes", "*/system.reg")]
        for base, pattern in patterns:
            candidates.extend(p.parent for p in sorted(base.glob(pattern))[:256])
        candidates.extend(Path(p).expanduser() for p in self.settings.get("discovery_paths", []))
        skipped = []
        for p in candidates:
            if not p.exists() or str(p.resolve()) in records:
                continue
            try:
                r = self.prefix_record(p)
                records[r["path"]] = r
            except (Failure, OSError) as e:
                skipped.append({"path": str(p), "reason": str(e)[:200]})
        entries = []
        for r in records.values():
            if not Path(r["path"]).exists() or identity(r["path"]) != r["identity"]:
                skipped.append({"path": r["path"], "reason": "missing"})
                continue
            self.state.references["ref:" + r["prefix_id"]] = {"identity": r["identity"], "data": r, "observed_at": now()}
            entries.append({k: r[k] for k in ("prefix_id", "path", "name", "managed", "manager", "runner_id")})
        return self.app.paginate("wine", {"entries": entries, "skipped": skipped,
            "coverage": "Conventional locations and configured discovery_paths; bounded to 256 prefixes per location. No whole-home recursive scan."}, a.get("limit", 50))

    def process_records(self, r):
        entries, gaps = [], 0
        for p in Path("/proc").glob("[0-9]*"):
            name = ""
            try:
                ident = process_identity(int(p.name))
                if not ident or ident["uid"] != os.getuid() or int(p.name) == os.getpid():
                    continue
                name = (p / "comm").read_text().strip()
                env = (p / "environ").read_bytes().split(b"\0")
                prefix = next((x[len(b"WINEPREFIX="):].decode(errors="replace") for x in env if x.startswith(b"WINEPREFIX=")), None)
                if prefix is None and Path(r["path"]) == Path.home() / ".wine" and (name.startswith("wine") or name.endswith(".exe")):
                    gaps += 1
                    continue
                if prefix is None or Path(prefix).resolve() != Path(r["path"]):
                    continue
                item = {"identity": ident, "name": name}
                iid = self.state.reference("wine-process", {"prefix_id": r["prefix_id"], **ident}, item)
                entries.append({"instance_id": iid, **item})
            except PermissionError:
                # Sandboxed unrelated desktop apps commonly protect /proc/environ.
                # Only potentially Wine-owned processes obstruct an idle-prefix claim.
                if not name or name.startswith("wine") or name.endswith(".exe"):
                    gaps += 1
            except (OSError, ValueError):
                continue
        return sorted(entries, key=lambda x: x["identity"]["pid"]), gaps

    def idle(self, r):
        processes, gaps = self.process_records(r)
        if processes or gaps:
            raise Failure("prefix_busy", "Stop the selected prefix before this operation. Process visibility gaps are not proof of idleness.", "conflict", data={"entries": processes, "inspection_gaps": gaps})

    @contextlib.contextmanager
    def lock(self, r, shared=False):
        path = self.state.path / "wine-locks" / (digest(r["path"]) + ".lock")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        with path.open("a") as f:
            try:
                fcntl.flock(f, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            except BlockingIOError:
                conflict("Another LOA operation owns this prefix; inspect it before retrying.")
            yield

    def do_prefix_inspect(self, a):
        r = self.prefix(a["prefix_id"])
        p = Path(r["path"])
        header = (p / "system.reg").read_text(errors="replace")[:1024] if (p / "system.reg").exists() else ""
        processes, gaps = self.process_records(r)
        return result({**r, "revision": self.prefix_revision(r), "architecture": "win64" if "#arch=win64" in header else "win32" if "#arch=win32" in header else "unknown",
            "entries": processes, "inspection_gaps": gaps,
            "authority": "Wine programs execute with ordinary-account filesystem and network authority; a prefix is not a sandbox."})

    def destination(self, name):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        p = self.root / name
        if p.exists() or p.is_symlink():
            conflict("The target prefix name already exists; select another name.")
        return p

    def environment(self, r):
        runner = self.runner(r["runner_id"])
        # Drop inherited execution/config overrides so the selected runner/prefix is authoritative.
        env = {k: v for k, v in os.environ.items() if not k.startswith(("WINE", "QSG_", "QT_", "DXVK_")) and k not in ("LD_PRELOAD", "LD_LIBRARY_PATH")}
        session, _, _ = session_environment()
        env.update(session)
        env.update(WINEPREFIX=r["path"], WINE=runner["executable"], WINESERVER=runner["wineserver"],
                   WINEDEBUG=r["config"].get("debug", "-all"), WINEDLLOVERRIDES="winemenubuilder.exe=d",
                   PATH=str(Path(runner["executable"]).parent) + os.pathsep + env.get("PATH", "/usr/bin:/bin"))
        cfg = r["config"]
        if cfg.get("renderer") == "software":
            env["QT_QUICK_BACKEND"] = "software"
        elif cfg.get("renderer", "default") != "default":
            env["QSG_RHI_BACKEND"] = cfg["renderer"]
        overrides = cfg.get("dll_overrides", {})
        env["WINEDLLOVERRIDES"] += "".join(";" + k + "=" + ("" if v == "disabled" else v) for k, v in overrides.items())
        env.update(cfg.get("environment", {}))
        return runner, env

    def execute(self, r, argv, timeout=600, exclusive=False):
        runner, env = self.environment(r)
        ident = self.app.operation_id
        if not ident:
            raise Failure("worker_required", "Execution must use its durable operation worker.")
        logs = self.state.path / "wine-logs"
        logs.mkdir(mode=0o700, exist_ok=True)
        log = logs / (ident + ".log")
        args = [str(x) for x in argv]
        if any("\0" in x for x in args):
            raise Failure("invalid_arguments", "NUL is not a valid argument.")
        if shutil.which("setpriv"):
            args = [shutil.which("setpriv"), "--no-new-privs", "--", *args]
        self.app.progress("executing", prefix_id=r["prefix_id"], log_path=str(log), runner_id=runner["runner_id"], runner_revision=runner["revision"])
        with log.open("ab", buffering=0) as out:
            proc = subprocess.Popen(args, env=env, cwd=r["path"], stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=out, start_new_session=True)
            self.app.progress("running", child=process_identity(proc.pid))
            deadline = time.monotonic() + timeout
            failure = None
            try:
                while proc.poll() is None:
                    self.app.check_cancel()
                    if time.monotonic() >= deadline:
                        raise Failure("wine_timeout", "Wine operation timed out; completed writes may remain.", data={"effects_may_remain": True})
                    if log.stat().st_size > 8 * 1024 * 1024:
                        raise Failure("wine_log_limit", "Wine exceeded the 8 MiB log bound; inspect retained output and prefix state.", data={"effects_may_remain": True})
                    time.sleep(0.1)
            except BaseException as e:
                failure = e
            if failure:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                if isinstance(failure, Failure):
                    failure.data.update(prefix_id=r["prefix_id"], log_operation_id=ident,
                                        effects_may_remain=True, detached_children_may_remain=True)
                raise failure
        return {"exit_code": proc.returncode, "prefix_id": r["prefix_id"], "log_operation_id": ident,
                "runner_id": runner["runner_id"], "runner_revision": runner["revision"],
                "verification_level": "process_exit_only; inspect UI/application state separately"}

    def execute_wine(self, r, args, timeout=600, exclusive=False):
        return self.execute(r, [self.runner(r["runner_id"])["executable"], *args], timeout, exclusive)

    def do_prefix_create(self, a):
        runner = self.runner(a["runner_id"])
        p = self.destination(a["name"])
        draft = {"path": str(p), "prefix_id": "creating:" + a["name"], "runner_id": runner["runner_id"], "config": dict(DEFAULTS)}
        with self.lock(draft):
            if p.exists():
                conflict("Prefix destination was created concurrently.")
            p.mkdir(mode=0o700)
            ident = identity(p)
            draft.update(prefix_id="wine-prefix:" + digest(ident)[:24], identity=ident,
                         name=p.name, managed=True, manager="loa-wine", initialization_state="initializing")
            self.save_prefix(draft)
            self.app.progress("initializing", created_path=str(p))
            # WINEARCH is creation-only; never change an existing prefix's architecture.
            draft["config"]["environment"] = {"WINEARCH": a.get("architecture", "win64")}
            data = self.execute_wine(draft, ["wineboot", "--init"], 300, True)
            if data["exit_code"]:
                raise Failure("wineboot_failed", "Wine prefix initialization failed; partial prefix retained for inspection.", data={**data, "path": str(p)})
            # wineboot can return before the wineserver's first registry flush.
            deadline = time.monotonic() + 30
            while not all((p / n).is_file() for n in ("system.reg", "user.reg")):
                self.app.check_cancel()
                if time.monotonic() >= deadline:
                    raise Failure("prefix_not_ready", "Wineboot exited but registry files are not yet persisted; inspect the retained prefix before retrying.", data={**data, "path": str(p)})
                time.sleep(.1)
            r = self.prefix_record(p, True, runner["runner_id"])
            r["initialization_state"] = "ready"
            self.save_prefix(r)
            return result({**data, **r, "revision": self.prefix_revision(r), "verified": True})

    def do_prefix_adopt(self, a):
        p = self.path(a["target"], write=True)
        r = self.prefix_record(p)
        if r["manager"] != "wine":
            raise Failure("manager_owned", "Clone this prefix; configuration remains owned by " + r["manager"] + ".", "needs_input")
        self.runner(a["runner_id"])
        with self.lock(r):
            self.idle(r)
            existing = self.state.get("wine:prefix:" + r["prefix_id"])
            if existing and existing.get("managed"):
                if existing["runner_id"] != a["runner_id"]:
                    conflict("Already managed with a different runner; use config_set with its current revision.")
                return result({**existing, "revision": self.prefix_revision(existing), "already_managed": True})
            r.update(managed=True, manager="loa-wine", runner_id=a["runner_id"])
            self.save_prefix(r)
        return result({**r, "revision": self.prefix_revision(r)})

    def tree_manifest(self, root):
        records = {}
        for base, dirs, files in os.walk(root, followlinks=False):
            self.app.check_cancel()
            for name in [*dirs, *files]:
                p = Path(base) / name
                st = p.lstat()
                key = str(p.relative_to(root))
                if p.is_symlink():
                    records[key] = ["link", os.readlink(p)]
                elif stat.S_ISREG(st.st_mode):
                    records[key] = ["file", st.st_size, revision(p), stat.S_IMODE(st.st_mode)]
                elif stat.S_ISDIR(st.st_mode):
                    records[key] = ["directory", stat.S_IMODE(st.st_mode)]
                else:
                    raise Failure("special_file", "Prefix contains sockets/devices; stop Wine and inspect before cloning.")
                if len(records) > 250000:
                    unavailable("Prefix exceeds the 250,000-entry clone bound.")
        return records

    def do_prefix_clone(self, a):
        source = self.prefix(a["prefix_id"])
        self.runner(a["runner_id"])
        dest = self.destination(a["name"])
        with self.lock(source), self.lock({"path": str(dest)}):
            self.idle(source)
            before = self.tree_manifest(Path(source["path"]))
            temp = dest.with_name(".loa-clone-" + uuid.uuid4().hex)
            self.app.progress("copying", source=source["path"], retained_partial=str(temp))
            def copy(src, dst):
                self.app.check_cancel()
                return shutil.copy2(src, dst, follow_symlinks=False)
            shutil.copytree(source["path"], temp, symlinks=True, copy_function=copy)
            self.idle(source)
            if before != self.tree_manifest(Path(source["path"])) or before != self.tree_manifest(temp):
                conflict("Prefix changed during copy; partial clone retained, destination not published.")
            # Rebase links into the source prefix; external host mappings remain references.
            for rel, item in before.items():
                if item[0] == "link" and os.path.isabs(item[1]):
                    target = Path(item[1])
                    if target.is_relative_to(source["path"]):
                        link = temp / rel
                        link.unlink()
                        link.symlink_to(dest / target.relative_to(source["path"]))
            if dest.exists() or dest.is_symlink():
                conflict("Clone destination appeared concurrently; partial copy retained.")
            rename_no_replace(temp, dest)
            r = self.prefix_record(dest, True, a["runner_id"], source["config"])
            self.save_prefix(r)
        return result({**r, "revision": self.prefix_revision(r), "verified": True,
                       "external_links": "Preserved references, not copied host data. Clone is not an isolated backup of external files."})

    def do_prefix_remove(self, a):
        r = self.prefix(a["prefix_id"], True)
        with self.lock(r):
            self.idle(r)
            check_revision(a["expected_revision"], self.prefix_revision(r))
            p = Path(r["path"])
            recovery = str(uuid.uuid4())
            retained = p.with_name(".loa-wine-removed-" + recovery)
            record = {"prefix": r, "retained": str(retained), "original": str(p), "phase": "prepared"}
            self.state.put("wine:recovery:" + recovery, record)
            rename_no_replace(p, retained)
            record["phase"] = "removed"
            self.state.put("wine:recovery:" + recovery, record)
            self.save_prefix({**r, "removed": True, "recovery_id": recovery})
        return result({"recovery_id": recovery, "retained_path": str(retained), "original_path": str(p), "external_data_removed": False})

    def do_prefix_restore(self, a):
        rec = self.state.get("wine:recovery:" + a["recovery_id"])
        if not rec:
            conflict("Recovery record is unknown.")
        r = rec["prefix"]
        with self.lock(r):
            old, held = Path(rec["original"]), Path(rec["retained"])
            if rec.get("phase") == "restored" and old.exists() and identity(old) == r["identity"]:
                return result({"prefix_id": r["prefix_id"], "restored": True, "replayed": True})
            if old.exists() or old.is_symlink() or not held.exists():
                conflict("Original path is occupied or retained prefix is unavailable; no overwrite performed.")
            if (identity(held) | {"path": r["path"]}) != r["identity"]:
                conflict("Retained prefix identity changed.")
            self.idle({**r, "path": str(held)})
            rename_no_replace(held, old)
            self.save_prefix(r)
            rec["phase"] = "restored"
            self.state.put("wine:recovery:" + a["recovery_id"], rec)
        return result({"prefix_id": r["prefix_id"], "restored": True})

    def do_config_get(self, a):
        r = self.prefix(a["prefix_id"])
        return result({"values": {**r["config"], "runner_id": r["runner_id"]}, "change_schema": CONFIG,
                       "revision": self.prefix_revision(r), "scope": "LOA launches/shortcuts only; registry settings are separate", "managed": r["managed"]})

    def do_config_set(self, a):
        r = self.prefix(a["prefix_id"], True)
        with self.lock(r):
            r = self.prefix(a["prefix_id"], True)
            check_revision(a["expected_revision"], self.prefix_revision(r))
            old = {**r["config"], "runner_id": r["runner_id"]}
            changes = dict(a["changes"])
            if "runner_id" in changes:
                self.idle(r)
                self.runner(changes["runner_id"])
                r["runner_id"] = changes.pop("runner_id")
            r["config"] = {**r["config"], **changes}
            self.save_prefix(r)
        return result({"values": {**r["config"], "runner_id": r["runner_id"]}, "previous": old,
                       "revision": self.prefix_revision(r), "effective_on": "next LOA launch; regenerate existing shortcuts", "verified": True})

    def reg_target(self, r, key):
        if "\0" in key or "\n" in key or "\r" in key:
            raise Failure("invalid_registry_key", "Registry key contains control characters.")
        parts = key.replace("/", "\\").split("\\", 1)
        hive = {"HKCU": "user.reg", "HKEY_CURRENT_USER": "user.reg", "HKLM": "system.reg", "HKEY_LOCAL_MACHINE": "system.reg"}.get(parts[0].upper())
        if not hive or len(parts) != 2 or not parts[1]:
            raise Failure("invalid_registry_key", "Use an explicit HKCU or HKLM subkey.")
        return Path(r["path"]) / hive, parts[1]

    def do_registry_get(self, a):
        if a.get("cursor"):
            return self.app.page(a["cursor"], a.get("limit", 50), "wine")
        r = self.prefix(a["prefix_id"])
        path, subkey = self.reg_target(r, a["key"])
        sections = registry_sections(path)
        values = next((v for k, v in sections.items() if k.lower() == subkey.lower()), {})
        entries = []
        for name, value in values.items():
            hidden = bool(re.search(r"password|token|secret|credential|api.?key", a["key"] + "\\" + name, re.I))
            entries.append({"name": name, **({"value": "[REDACTED]", "encoding": value["encoding"]} if hidden else value)})
        return self.app.paginate("wine", {"entries": entries, "key": a["key"], "revision": revision(path),
            "freshness": "Persisted registry file; a running wineserver may have unflushed changes."}, a.get("limit", 50))

    def do_registry_set(self, a):
        r = self.prefix(a["prefix_id"], True)
        path, _ = self.reg_target(r, a["key"])
        value, kind = a["value"], a.get("type", "REG_SZ")
        if any(c in a["name"] for c in "\0\r\n") or value == "[REDACTED]":
            raise Failure("invalid_registry_value", "Invalid name or redaction placeholder.")
        if value is not None:
            if kind == "REG_DWORD" and (isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xffffffff):
                raise Failure("invalid_registry_value", "DWORD must be an unsigned 32-bit integer.")
            if kind != "REG_DWORD" and (not isinstance(value, str) or "\0" in value or len(value) > 16384):
                raise Failure("invalid_registry_value", "Use a string up to 16 KiB without NUL.")
            if kind == "REG_BINARY" and not re.fullmatch(r"(?:[0-9a-fA-F]{2})*", value):
                raise Failure("invalid_registry_value", "Binary data must be an even-length hex string.")
        with self.lock(r):
            self.idle(r)
            check_revision(a["expected_revision"], revision(path))
            nameargs = ["/v", a["name"]] if a["name"] else ["/ve"]
            command = ["reg", "delete" if value is None else "add", a["key"], *nameargs, "/f"]
            if value is not None:
                command += ["/t", kind, "/d", str(value)]
            receipt = self.execute_wine(r, command, 120, True)
            if receipt["exit_code"]:
                raise Failure("registry_write_failed", "reg.exe did not complete successfully; inspect operation logs.", data=receipt)
            probe = self.execute_wine(r, ["reg", "query", a["key"], *nameargs], 120, True)
        expected_exit = probe["exit_code"] != 0 if value is None else probe["exit_code"] == 0
        return result({**receipt, "readback_exit_code": probe["exit_code"], "verified": expected_exit,
                       "verification_level": "reg.exe command success and value presence/absence; logs contain readback", "registry_revision": revision(path)}, "ok" if expected_exit else "partial")

    def drive_records(self, p):
        return [{"letter": x.name[0], "target": os.readlink(x), "exists": x.exists()}
                for x in sorted((p / "dosdevices").glob("?:")) if x.is_symlink()]

    def do_drives(self, a):
        r = self.prefix(a["prefix_id"])
        entries = self.drive_records(Path(r["path"]))
        return result({"entries": entries, "revision": digest(entries)})

    def do_drive_set(self, a):
        r = self.prefix(a["prefix_id"], True)
        p = Path(r["path"]) / "dosdevices"
        with self.lock(r):
            self.idle(r)
            before = self.drive_records(Path(r["path"]))
            check_revision(a["expected_revision"], digest(before))
            dest = p / (a["letter"].lower() + ":")
            if dest.exists() and not dest.is_symlink():
                conflict("The selected drive entry is not a symlink.")
            previous = os.readlink(dest) if dest.is_symlink() else None
            target = self.path(a["target"]) if a["target"] else None
            if target is not None and not target.is_dir():
                raise Failure("invalid_drive", "Drive mappings require an existing directory.")
            if target is None:
                dest.unlink(missing_ok=True)
            else:
                tmp = p / (".loa-drive-" + uuid.uuid4().hex)
                tmp.symlink_to(target)
                os.replace(tmp, dest)
            after = self.drive_records(Path(r["path"]))
        return result({"entries": after, "previous_target": previous, "revision": digest(after), "verified": True})

    def program_records(self, r):
        entries = []
        for hive in ("user.reg", "system.reg"):
            for key, values in registry_sections(Path(r["path"]) / hive).items():
                if "\\uninstall\\" not in key.lower():
                    continue
                fields = {k: v["value"] for k, v in values.items() if k in {"DisplayName", "DisplayVersion", "Publisher", "InstallLocation", "UninstallString", "QuietUninstallString"}}
                if fields:
                    entries.append({"key": key, "hive": hive, **fields})
        return entries

    def do_programs(self, a):
        if a.get("cursor"):
            return self.app.page(a["cursor"], a.get("limit", 50), "wine")
        r = self.prefix(a["prefix_id"])
        return self.app.paginate("wine", {"entries": self.program_records(r),
            "coverage": "Persisted uninstall registry in both Windows views; portable programs may not register. Uninstall strings are data, never shell commands."}, a.get("limit", 50))

    def do_install_plan(self, a):
        r = self.prefix(a["prefix_id"], True)
        runner = self.runner(r["runner_id"])
        path = self.path(a["installer"])
        if not path.is_file() or path.suffix.lower() not in (".exe", ".msi"):
            raise Failure("invalid_installer", "Select a local EXE or MSI installer.")
        with path.open("rb") as f:
            magic = f.read(8)
        if not (magic.startswith(b"MZ") or magic == bytes.fromhex("d0cf11e0a1b11ae1")):
            raise Failure("invalid_installer", "Installer header is not PE/compound MSI.")
        if a["kind"] == "msi" and path.suffix.lower() != ".msi":
            raise Failure("invalid_installer", "MSI mode requires a .msi file.")
        args = a.get("arguments", [])
        command = ["msiexec", "/i", str(path)] if a["kind"] == "msi" else [str(path)]
        data = {"prefix_id": r["prefix_id"], "prefix_revision": self.prefix_revision(r),
                "runner_id": runner["runner_id"], "runner_revision": runner["revision"],
                "installer": a["installer"], "installer_revision": revision(path), "kind": a["kind"],
                "argv": command + args, "timeout_seconds": a.get("timeout_seconds", 3600),
                "effects": "Runs installer code with ordinary-account file/network access. No license switches added; interactive prompts may require user action."}
        return result(self.state.plan("wine", data))

    def do_install_apply(self, a):
        plan = self.state.get_plan(a["plan_id"], "wine", a["expected_revision"])
        r = self.prefix(plan["prefix_id"], True)
        with self.lock(r):
            self.idle(r)
            check_revision(plan["prefix_revision"], self.prefix_revision(r))
            check_revision(plan["runner_revision"], self.runner(r["runner_id"])["revision"])
            check_revision(plan["installer_revision"], revision(self.path(plan["installer"])))
            # Freeze plan consumption before dispatch, even with a different operation key.
            with self.state.lock:
                cursor = self.state.db.execute("INSERT OR IGNORE INTO kv VALUES(?,?)", ("wine:consumed-plan:" + a["plan_id"], json.dumps(self.app.operation_id)))
                self.state.db.commit()
            if not cursor.rowcount:
                conflict("This install plan has already been dispatched; inspect its original operation.")
            before = self.program_records(r)
            data = self.execute_wine(r, plan["argv"], plan["timeout_seconds"], True)
            after = self.program_records(r)
        return result({**data, "programs_before": before, "programs_after": after,
                       "reboot_requested": data["exit_code"] in (1641, 3010)}, "ok" if data["exit_code"] == 0 else "partial",
                      "Installer exited; verify application startup separately.")

    def executable(self, r, target):
        if target.lower().startswith("c:\\"):
            target = "drive_c/" + target[3:].replace("\\", "/")
        p = (Path(r["path"]) / target).resolve(strict=True)
        if not p.is_relative_to(Path(r["path"])) or not p.is_file() or p.suffix.lower() != ".exe":
            raise Failure("invalid_executable", "Select an .exe inside this prefix; external drive mappings are not executable selections.")
        return p

    def launch_args(self, r, executable, arguments):
        args = [str(self.executable(r, executable)), *arguments]
        if r["config"].get("desktop"):
            args = ["explorer", "/desktop=loa," + r["config"]["desktop"], *args]
        return args

    def do_launch(self, a):
        r = self.prefix(a["prefix_id"], True)
        # Shared for app lifetimes: multiple apps may run; installers/config writers wait.
        with self.lock(r, shared=True):
            data = self.execute_wine(r, self.launch_args(r, a["executable"], a.get("arguments", [])), a.get("timeout_seconds", 86400))
        return result(data, "ok" if data["exit_code"] == 0 else "partial")

    def do_utility(self, a):
        r = self.prefix(a["prefix_id"], True)
        with self.lock(r):
            self.idle(r)
            args = [a["utility"], *a.get("arguments", [])]
            if a["utility"] == "wineboot" and not a.get("arguments"):
                args += ["--update"]
            data = self.execute_wine(r, args, a.get("timeout_seconds", 3600), True)
        return result(data, "ok" if data["exit_code"] == 0 else "partial")

    def do_winetricks(self, a):
        r = self.prefix(a["prefix_id"], True)
        binary = shutil.which("winetricks")
        if not binary:
            unavailable("Winetricks is not installed; use the host package manager explicitly.")
        verbs = a.get("verbs", [])
        if a["action"] == "run" and not verbs:
            raise Failure("invalid_verbs", "Select at least one explicit Winetricks verb.")
        if a["action"] != "run" and verbs:
            raise Failure("invalid_verbs", "Verb execution requires action=run.")
        args = [binary, *(verbs if a["action"] == "run" else ["list-all" if a["action"] == "list" else "list-installed"])]
        with self.lock(r):
            self.idle(r)
            data = self.execute(r, args, a.get("timeout_seconds", 3600), True)
        return result(data, "ok" if data["exit_code"] == 0 else "partial")

    def do_processes(self, a):
        if a.get("cursor"):
            return self.app.page(a["cursor"], a.get("limit", 50), "wine")
        entries, gaps = self.process_records(self.prefix(a["prefix_id"]))
        return self.app.paginate("wine", {"entries": entries, "revision": digest(entries), "inspection_gaps": gaps,
            "coverage": "Current-user /proc WINEPREFIX matches; no broad process-name matching."}, a.get("limit", 50))

    def do_stop(self, a):
        r = self.prefix(a["prefix_id"], True)
        entries, gaps = self.process_records(r)
        check_revision(a["expected_revision"], digest(entries))
        if gaps:
            conflict("Process inspection is incomplete; cannot validate stop scope.")
        if a["mode"] == "prefix":
            runner, env = self.environment(r)
            p = subprocess.run([runner["wineserver"], "-k"], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
            remaining, _ = self.process_records(r)
            if p.returncode and remaining:
                raise Failure("wine_stop_failed", redact(p.stderr.decode(errors="replace"))[:1000])
        else:
            item = next((e for e in entries if e["instance_id"] == a.get("instance_id")), None)
            if not item or process_identity(item["identity"]["pid"]) != item["identity"]:
                conflict("Selected process identity is no longer active in this prefix.")
            os.kill(item["identity"]["pid"], signal.SIGKILL if a["mode"] == "kill" else signal.SIGTERM)
        return result({"signal_sent": True, "scope": a["mode"], "unsaved_work": "unknown; inspect processes for completion"})

    def do_shortcut_create(self, a):
        r = self.prefix(a["prefix_id"], True)
        with self.lock(r):
            args = self.launch_args(r, a["executable"], a.get("arguments", []))
            runner, env = self.environment(r)
            sid = digest([r["prefix_id"], a["name"]])[:24]
            folder = self.data_home / "loa-wine/launchers"
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            wrapper = folder / (sid + ".sh")
            target = self.data_home / "applications" / ("loa-wine-" + sid + ".desktop")
            if target.exists() and not a.get("expected_revision"):
                conflict("Shortcut exists; supply its current revision to replace it.")
            check_revision(a.get("expected_revision"), revision(target))
            selected = {k: v for k, v in env.items() if k.startswith(("WINE", "QT_", "QSG_", "DXVK_")) or k in r["config"].get("environment", {})}
            lines = ["#!/bin/sh", "# Generated by loa-wine. Regenerate after changing prefix launch settings.",
                     "unset WINEARCH WINELOADER QT_QUICK_BACKEND QSG_RHI_BACKEND LD_PRELOAD LD_LIBRARY_PATH",
                     "export PATH=" + shlex.quote(str(Path(runner["executable"]).parent)) + ':"$PATH"']
            lines += ["export " + k + "=" + shlex.quote(v) for k, v in selected.items()]
            lines += ["cd " + shlex.quote(r["path"]) + " || exit 1", "exec " + shlex.join([runner["executable"], *args]) + ' "$@"']
            atomic(wrapper, "\n".join(lines) + "\n")
            wrapper.chmod(0o700)
            # Desktop Exec has its own quoting rules, including literal percent signs.
            escaped = str(wrapper).replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`").replace("%", "%%")
            content = "[Desktop Entry]\nType=Application\nName=" + a["name"].replace("\\", "\\\\") + '\nExec="' + escaped + '"\nTerminal=false\nIcon=application-x-executable\nCategories=Office;Utility;\nX-LOA-Wine-Prefix=' + r["prefix_id"] + "\n"
            atomic(target, content)
            record = {"shortcut_id": sid, "path": str(target), "wrapper": str(wrapper), "revision": revision(target), "wrapper_revision": revision(wrapper), "prefix_id": r["prefix_id"], "config_revision": self.prefix_revision(r)}
            self.state.put("wine:shortcut:" + sid, record)
        return result(record)

    def do_shortcut_remove(self, a):
        r = self.state.get("wine:shortcut:" + a["shortcut_id"])
        if not r:
            conflict("Only LOA-created shortcut handles can be removed here.")
        p, wrapper = Path(r["path"]), Path(r["wrapper"])
        check_revision(a["expected_revision"], revision(p))
        check_revision(r["revision"], revision(p))
        check_revision(r["wrapper_revision"], revision(wrapper))
        self.state.put("wine:shortcut-recovery:" + a["shortcut_id"], {**r, "desktop_content": p.read_text(), "wrapper_content": wrapper.read_text()})
        p.unlink()
        wrapper.unlink()
        return result({"removed": True, "shortcut_id": a["shortcut_id"], "recovery": "Regenerate with shortcut_create; previous contents retained in private state."})

    def do_logs(self, a):
        op = self.state.operation(a["operation_id"], "wine")
        p = self.state.path / "wine-logs" / (op["id"] + ".log")
        offset, limit = a.get("offset", 0), a.get("limit", 4000)
        if not p.exists():
            return result({"text": "", "offset": offset, "next_offset": offset if op["state"] not in {"succeeded", "failed", "partial", "cancelled", "unknown"} else None, "state": op["state"]})
        with p.open("rb") as f:
            f.seek(offset)
            raw = f.read(limit)
        end = offset + len(raw)
        return result({"text": redact(raw.decode(errors="replace")), "offset": offset,
                       "next_offset": end if end < p.stat().st_size or op["state"] in {"queued", "running", "cancelling"} else None,
                       "offset_unit": "bytes", "state": op["state"], "total_bytes": p.stat().st_size,
                       "decoding": "UTF-8 replacement at byte boundaries; private log preserves original bytes"})

    def do_diagnose(self, a):
        r = self.prefix(a["prefix_id"])
        session, source, warnings = session_environment()
        processes, gaps = self.process_records(r)
        findings = [{"area": "session", "source": source, "values": session, "warnings": warnings},
                    {"area": "prefix", "managed": r["managed"], "manager": r["manager"], "process_count": len(processes), "inspection_gaps": gaps}]
        if r["runner_id"]:
            try:
                runner = self.runner(r["runner_id"])
                probe = subprocess.run([runner["executable"], "--version"], capture_output=True, timeout=3)
                findings.append({"area": "runner", "version": probe.stdout.decode(errors="replace")[:300], "exit_code": probe.returncode})
            except (Failure, OSError, subprocess.TimeoutExpired) as e:
                findings.append({"area": "runner", "error": str(e)[:500]})
        if a.get("operation_id"):
            op = self.state.operation(a["operation_id"], "wine")
            if op["meta"].get("prefix_id") != r["prefix_id"]:
                conflict("Operation does not belong to this prefix.")
            log = self.state.path / "wine-logs" / (op["id"] + ".log")
            if log.exists():
                with log.open("rb") as f:
                    f.seek(max(0, log.stat().st_size - 32000))
                    text = f.read().decode(errors="replace")
                for pattern, advice in [(r"could not load|not found|import_dll", "Inspect missing DLL/runtime dependencies; select explicit Winetricks verbs or local installers."),
                                        (r"QSG|QRhi|Direct3D|OpenGL|vulkan", "For a blank Qt window, try config_set renderer=opengl and inspect the rendered UI."),
                                        (r"schannel|gnutls|TLS", "TLS warnings need a real connection test; do not disable certificate verification."),
                                        (r"nodrv_CreateWindow|display", "Inspect session routing and X11/Wayland runner support.")]:
                    if re.search(pattern, text, re.I):
                        findings.append({"area": "log-pattern", "pattern": pattern, "recommendation": advice, "confidence": "heuristic; not a diagnosis of success/failure"})
        return result({"findings": findings, "repairs_performed": False, "config": r["config"]})
