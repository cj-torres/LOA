"""User Flatpak packages, desktop applications, source management and settings."""

import configparser
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import time
from .common import *


class Apps:
    def __init__(self, app):
        self.app = app
        self.state = app.state

    def desktop_entries(self):
        data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
        roots = [
            data_home / "applications",
            data_home / "flatpak/exports/share/applications",
            *(
                Path(p) / "applications"
                for p in os.environ.get(
                    "XDG_DATA_DIRS",
                    "/usr/local/share:/usr/share:/var/lib/flatpak/exports/share",
                ).split(":")
                if p
            ),
        ]
        entries = {}
        for root in roots:
            if not root.is_dir():
                continue
            for p in root.rglob("*.desktop"):
                key = str(p.relative_to(root)).replace("/", "-")
                if key in entries:
                    continue
                try:
                    cfg = configparser.ConfigParser(interpolation=None, strict=False)
                    cfg.read(p)
                    d = cfg["Desktop Entry"]
                    if d.get("Type", "Application") != "Application":
                        continue
                    entries[key] = {
                        "desktop_id": key,
                        "name": d.get("Name", key),
                        "path": str(p),
                        "executable": d.get("TryExec")
                        or (shlex.split(d.get("Exec", "")) or [""])[0],
                        "flatpak_id": d.get("X-Flatpak"),
                        "hidden": d.get("Hidden", "false") == "true",
                        "no_display": d.get("NoDisplay", "false") == "true",
                        "scope": ("user" if p.is_relative_to(data_home) else "system"),
                    }
                except (OSError, configparser.Error, ValueError, KeyError):
                    continue
        return entries

    def installed(self):
        entries = []
        if shutil.which("flatpak"):
            for scope in ("user", "system"):
                out = run(
                    [
                        "flatpak",
                        "list",
                        "--" + scope,
                        "--app",
                        "--columns=application,ref,origin,version",
                    ],
                    check=False,
                    cap=100000,
                )
                if out["exit_code"]:
                    continue
                for line in out["stdout"].splitlines():
                    parts = line.split("\t")
                    if len(parts) < 2:
                        continue
                    app_id, ref = parts[:2]
                    origin = parts[2] if len(parts) > 2 else ""
                    version = parts[3] if len(parts) > 3 else ""
                    ident = {
                        "backend": "flatpak",
                        "scope": scope,
                        "application": app_id,
                        "ref": ref,
                    }
                    info = {
                        "identity": ident,
                        "name": app_id,
                        "origin": origin,
                        "version": version,
                    }
                    key = self.state.reference("app", ident, info)
                    entries.append({"app_id": key, **info})
        flats = {e["identity"]["application"] for e in entries}
        for desktop in self.desktop_entries().values():
            if desktop["flatpak_id"] in flats:
                continue
            ident = {
                "backend": "desktop",
                "scope": desktop["scope"],
                "desktop_id": desktop["desktop_id"],
                "path": desktop["path"],
            }
            key = self.state.reference("app", ident, desktop)
            entries.append({"app_id": key, "identity": ident, **desktop})
        return entries

    def resolve(self, app_id):
        if app_id.startswith("app:"):
            return self.state.resolve(app_id, "app")
        found = [
            e
            for e in self.installed()
            if e["identity"].get("application") == app_id
            or e["identity"].get("desktop_id") == app_id
        ]
        if len(found) != 1:
            raise Failure(
                "ambiguous_application",
                "Use the exact app_id from list/describe.",
                "conflict",
            )
        return self.state.resolve(found[0]["app_id"], "app")

    def processes(self):
        entries = []
        uid = os.getuid()
        for p in Path("/proc").iterdir():
            if not p.name.isdecimal():
                continue
            try:
                identity = process_identity(int(p.name))
                if not identity or identity["uid"] != uid:
                    continue
                status = {}
                for line in (p / "status").read_text().splitlines():
                    if ":" in line:
                        k, v = line.split(":", 1)
                        status[k] = v.strip()
                exe = os.readlink(p / "exe")
                name = status.get("Name", p.name)
                cgroup = (p / "cgroup").read_text().strip()
                item = {
                    "name": name,
                    "executable": exe,
                    "rss_bytes": int(status.get("VmRSS", "0 kB").split()[0]) * 1024,
                    "threads": int(status.get("Threads", 1)),
                    "cgroup": cgroup,
                    "managed_service": next(
                        (
                            x
                            for x in reversed(cgroup.split("/"))
                            if x.endswith(".service") and not x.startswith("user@")
                        ),
                        None,
                    ),
                }
                instance = self.state.reference("process", identity, item)
                entries.append({"instance_id": instance, "identity": identity, **item})
            except (OSError, ValueError):
                continue
        return sorted(entries, key=lambda x: x["rss_bytes"], reverse=True)

    def sources(self, backend="flatpak", scope="user"):
        if backend != "flatpak":
            unavailable(
                "Only the user Flatpak source adapter is installed.",
                "backend_unsupported",
            )
        out = run(
            ["flatpak", "remotes", "--" + scope, "--columns=name,url,options"],
            check=False,
        )
        if out["exit_code"]:
            unavailable(out["stderr"])
        entries = []
        for line in out["stdout"].splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            entries.append(
                {
                    "source_id": scope + ":" + parts[0],
                    "name": parts[0],
                    "url": parts[1] if len(parts) > 1 else None,
                    "options": parts[2] if len(parts) > 2 else "",
                    "scope": scope,
                    "backend": "flatpak",
                }
            )
        return entries

    def flat_info(self, identity):
        args = ["flatpak", "info", "--" + identity["scope"], identity["ref"]]
        info = run(args, check=False)
        if info["exit_code"]:
            return None
        commit = run([*args, "--show-commit"], check=False)["stdout"].strip()
        fullref = run([*args, "--show-ref"], check=False)["stdout"].strip()
        return {
            "commit": commit,
            "details": info["stdout"],
            "revision": digest(
                {"identity": {**identity, "ref": fullref}, "commit": commit}
            ),
        }

    def call(self, verb, a):
        if verb == "list":
            if a.get("cursor"):
                return self.app.page(a["cursor"], a.get("limit", 50), "apps")
            entries = self.processes() if a.get("running") else self.installed()
            if a.get("query"):
                entries = [
                    x
                    for x in entries
                    if a["query"].casefold() in canonical(x).casefold()
                ]
            return self.app.paginate("apps", {"entries": entries}, a.get("limit", 50))
        if verb == "describe":
            obj = self.resolve(a["app_id"])
            ident = obj["identity"]
            data = obj["data"]
            extra = {}
            if ident["backend"] == "flatpak":
                extra = self.flat_info(ident) or {"installed": False}
            configs = self.app.settings.get("applications", {}).get(
                ident.get("application") or ident.get("desktop_id"), {}
            )
            return result(
                {
                    "app_id": a["app_id"],
                    "identity": ident,
                    "application": data,
                    "configuration": configs,
                    "startup": self.startup_observation(ident),
                    "running": [
                        p
                        for p in self.processes()
                        if p["executable"] == data.get("executable")
                    ],
                    **extra,
                }
            )
        if verb == "search":
            if a.get("backend", "flatpak") != "flatpak":
                unavailable(
                    "Search is supported through configured Flatpak sources.",
                    "backend_unsupported",
                )
            out = run(
                [
                    "flatpak",
                    "search",
                    "--columns=application,name,version,branch,remotes",
                    "--",
                    a["query"],
                ],
                timeout=30,
                cap=200000,
            )
            entries = []
            for line in out["stdout"].splitlines():
                p = line.split("\t")
                if len(p) >= 5:
                    entries.append(
                        dict(
                            application=p[0],
                            name=p[1],
                            version=p[2],
                            branch=p[3],
                            sources=p[4].split(","),
                        )
                    )
            return self.app.paginate(
                "apps",
                {"entries": entries, "available_sources": self.sources()},
                a.get("limit", 50),
            )
        if verb == "sources":
            return result(
                {
                    "entries": self.sources(
                        a.get("backend", "flatpak"), a.get("scope", "user")
                    )
                }
            )
        if verb == "source_set":
            return self.source_set(a)
        if verb == "package_plan":
            return self.package_plan(a)
        if verb == "package_apply":
            return self.package_apply(a)
        if verb == "launch":
            if a.get("lifetime", "persistent") != "persistent":
                unavailable(
                    "Desktop launchers may reuse an existing process and cannot promise session-owned lifetime. Select persistent explicitly.",
                    "session_launch_unsupported",
                )
            obj = self.resolve(a["app_id"])
            i = obj["identity"]
            paths = [
                str(self.app.adapter("files").target(r)) for r in a.get("files", [])
            ]
            if i["backend"] == "flatpak":
                argv = ["flatpak", "run", "--" + i["scope"], i["application"], *paths]
            else:
                argv = ["gio", "launch", i["path"], *paths]
            executable = shutil.which(argv[0])
            if not executable:
                unavailable("Application launcher unavailable.")
            before = {p["instance_id"] for p in self.processes()}
            self.app.progress("launching")
            p = subprocess.Popen(
                ["/usr/bin/setpriv", "--no-new-privs", "--", executable, *argv[1:]],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            time.sleep(0.25)
            if p.poll() not in (None, 0):
                raise Failure(
                    "application_launch_failed",
                    "Launcher exited without accepting the application.",
                    data={"exit_code": p.returncode},
                )
            instances = [
                v
                for v in self.processes()
                if v["instance_id"] not in before
                and (
                    v["identity"]["pid"] == p.pid
                    or (i.get("application") and i["application"] in v["cgroup"])
                    or v["executable"] == obj["data"].get("executable")
                )
            ]
            return result(
                {
                    "launcher_pid": p.pid,
                    "launcher_exit_code": p.poll(),
                    "instances": instances,
                    "lifetime": "persistent",
                    "requested_lifetime": a.get("lifetime", "persistent"),
                    "readiness": "launcher_accepted; window readiness not guaranteed",
                    "idempotency": "launch request recorded; existing single-instance app may reuse a process",
                }
            )
        if verb == "close":
            obj = self.state.resolve(a["instance_id"], "process")
            i = obj["identity"]
            if process_identity(i["pid"]) != i:
                conflict("The process exited or its PID was reused.")
            if obj["data"].get("managed_service"):
                handoff(
                    obj["data"]["managed_service"],
                    "Stop the selected application service",
                    "This process belongs to a managed service.",
                    "Use loa_daemons_inspect and stop the exact unit with its impact understood.",
                    ["loa_daemons_inspect"],
                )
            os.kill(
                i["pid"], signal.SIGKILL if a.get("mode") == "force" else signal.SIGTERM
            )
            end = time.monotonic() + 1
            while process_identity(i["pid"]) == i and time.monotonic() < end:
                time.sleep(0.05)
            return result(
                {
                    "terminated": process_identity(i["pid"]) != i,
                    "signal": "SIGKILL" if a.get("mode") == "force" else "SIGTERM",
                    "unsaved_work": "unknown",
                },
                "ok" if process_identity(i["pid"]) != i else "partial",
            )
        if verb == "startup_set":
            return self.startup(a)
        if verb in ("config_get", "config_set"):
            obj = self.resolve(a["app_id"])
            i = obj["identity"]
            key = i.get("application") or i.get("desktop_id")
            cfg = self.app.settings.get("applications", {}).get(key)
            if not cfg:
                unavailable(
                    "No configuration adapter is registered for this app. Discover generic config files with loa_files_config_discover.",
                    "application_config_unknown",
                )
            if "target" not in cfg:
                raise Failure(
                    "adapter_config_invalid",
                    "Application adapter needs a named file target.",
                )
            args = {k: v for k, v in a.items() if k != "app_id"}
            args["target"] = cfg["target"]
            out = self.app.adapter("files").call(verb, args)
            out["data"].update(
                application=key,
                precedence=cfg.get(
                    "precedence", "selected user file; runtime precedence unknown"
                ),
                restart_required=cfg.get("restart_required", "unknown"),
            )
            return out
        if verb == "diagnose":
            obj = self.resolve(a["app_id"])
            data = self.call("describe", a)["data"]
            findings = []
            if obj["identity"]["backend"] == "flatpak":
                permissions = run(
                    [
                        "flatpak",
                        "info",
                        "--" + obj["identity"]["scope"],
                        "--show-permissions",
                        obj["identity"]["ref"],
                    ],
                    check=False,
                )
                data["permissions"] = permissions["stdout"]
                findings.append(
                    {
                        "evidence": "flatpak info",
                        "statement": (
                            "Package metadata is available."
                            if permissions["exit_code"] == 0
                            else "Package metadata could not be read."
                        ),
                    }
                )
            return result(
                {"evidence": data, "findings": findings, "repairs_performed": False}
            )
        raise Failure("unknown_tool", "Unknown application operation.")

    def package_plan(self, a):
        scope = a.get("scope", "user")
        action = a["action"]
        app_id = a["app_id"]
        if scope != "user":
            handoff(
                app_id,
                action + " system application",
                "System package changes require user administration.",
                "Use the system package manager to review this exact application.",
                ["loa_apps_describe"],
            )
        if app_id.startswith("app:"):
            obj = self.resolve(app_id)
            identity = obj["identity"]
            if identity["backend"] != "flatpak":
                handoff(
                    app_id,
                    action + " application",
                    "This installation is managed by another backend.",
                    "Use its recorded package manager; LOA will not substitute a different download.",
                    ["loa_apps_describe"],
                )
            if identity["scope"] != "user":
                handoff(
                    app_id,
                    action + " system application",
                    "Selected installation is system-scoped.",
                    "Use its system package manager.",
                )
        else:
            identity = {
                "backend": "flatpak",
                "scope": "user",
                "application": app_id,
                "ref": app_id,
            }
        installed = self.flat_info(identity)
        origin = a.get("source_id")
        if installed:
            identity["ref"] = run(
                ["flatpak", "info", "--user", "--show-ref", identity["ref"]]
            )["stdout"].strip()
        if not origin and installed:
            origin = run(
                ["flatpak", "info", "--user", "--show-origin", identity["ref"]]
            )["stdout"].strip()
        if origin and ":" in origin:
            declared, origin = origin.split(":", 1)
            if declared != "user":
                conflict("Select a configured user source for a user installation.")
        if not origin and action in ("install", "update", "repair"):
            raise Failure(
                "source_required",
                "Select an exact source_id from loa_apps_sources.",
                "needs_input",
            )
        remote = None
        if action in ("install", "update", "repair"):
            sources = {s["name"]: s for s in self.sources()}
            if origin not in sources:
                raise Failure(
                    "source_not_configured",
                    "Add the requested user source explicitly before installing.",
                    "needs_input",
                )
            remote = run(
                [
                    "flatpak",
                    "remote-info",
                    "--user",
                    "--show-commit",
                    origin,
                    identity["application"],
                ],
                timeout=30,
            )["stdout"].strip()
            ref = run(
                [
                    "flatpak",
                    "remote-info",
                    "--user",
                    "--show-ref",
                    origin,
                    identity["application"],
                ],
                timeout=30,
            )["stdout"].strip()
            identity["ref"] = ref
            if a.get("version") and a["version"] != remote:
                raise Failure(
                    "version_not_available",
                    "The requested immutable commit is not the configured source head; select a supported version explicitly.",
                    "conflict",
                )
        data = {
            "action": action,
            "identity": identity,
            "source": origin,
            "target_commit": remote,
            "installed": installed,
            "remove_data": a.get("remove_data", False),
            "runtime_effects": "Flatpak resolves shared runtime dependencies; installed runtime removal is not automatic.",
            "verification": "exact application ref and commit",
            "estimates": "Backend transfer/storage estimate unavailable before transaction",
        }
        if action in ("remove", "repair") and not installed:
            conflict("Application is not installed in user scope.")
        transaction = self.transaction(
            {
                "action": action,
                "ref": identity["ref"],
                "remote": origin,
                "commit": remote,
                "preview": True,
            }
        )
        if transaction.get("error"):
            raise Failure("package_planning_failed", transaction["error"])
        data["operations"] = transaction["operations"]
        data["estimates"] = {
            "download_bytes": sum(
                x["download_bytes"] for x in transaction["operations"]
            ),
            "installed_bytes": sum(
                x["installed_bytes"] for x in transaction["operations"]
            ),
        }
        data["runtime_effects"] = (
            "All app, runtime and related operations are listed and rechecked at the backend ready signal."
        )
        return result(self.state.plan("apps", data))

    def transaction(self, request):
        out = run(
            [
                "/usr/bin/python3",
                "-I",
                str(self.app.source / "deploy/flatpak_transaction.py"),
            ],
            input_text=canonical(request),
            timeout=3600,
            cap=512000,
        )
        return json.loads(out["stdout"])

    def package_apply(self, a):
        p = self.state.get_plan(a["plan_id"], "apps", a.get("expected_revision"))
        identity = p["identity"]
        current = self.flat_info(identity)
        if current != p["installed"]:
            conflict("The installed package changed after planning.")
        action = p["action"]
        self.app.progress(action)
        outcome = self.transaction(
            {
                "action": action,
                "ref": identity["ref"],
                "remote": p["source"],
                "commit": p["target_commit"],
                "operations": p["operations"],
            }
        )
        if outcome.get("conflict"):
            conflict(
                "Resolved package operations changed after planning; no transaction was applied."
            )
        if outcome.get("error"):
            raise Failure(
                "package_transaction_failed",
                outcome["error"],
                data={"transaction": outcome, "actual": self.flat_info(identity)},
            )
        retained_data = None
        if action == "remove" and p["remove_data"]:
            application = identity["application"]
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", application):
                raise Failure(
                    "application_identity", "Invalid package identity for data cleanup."
                )
            data_dir = Path.home() / ".var/app" / application
            if data_dir.exists() or data_dir.is_symlink():
                retained_data = data_dir.with_name(
                    ".loa-removed-data-" + application + "-" + str(uuid.uuid4())
                )
                self.app.workspace.operations.rename(data_dir, retained_data)
                self.state.put(
                    "app_data_undo:" + a["plan_id"],
                    {"original": str(data_dir), "retained": str(retained_data)},
                )
        actual = self.flat_info(identity)
        verified = (
            actual is None
            if action == "remove"
            else actual is not None and actual["commit"] == p["target_commit"]
        )
        if not verified:
            raise Failure(
                "package_verification_failed",
                "Package transaction did not reach the planned state; inspect before retrying.",
                data={"actual": actual, "transaction": outcome},
            )
        return result(
            {
                "identity": identity,
                "action": action,
                "installed": actual,
                "verified": True,
                "user_data_removed": p["remove_data"] and action == "remove",
                "recoverable_data_path": str(retained_data) if retained_data else None,
                "transaction": outcome,
            }
        )

    def reconcile(self, op):
        if op["tool"] != "loa_apps_package_apply":
            return None
        plan = self.state.get("plan:" + op["args"]["plan_id"])
        if not plan:
            return None
        p = plan["data"]
        actual = self.flat_info(p["identity"])
        verified = (
            actual is None
            if p["action"] == "remove"
            else actual and actual["commit"] == p["target_commit"]
        )
        if verified:
            return result(
                {
                    "identity": p["identity"],
                    "installed": actual,
                    "reconciled": True,
                    "transaction_repeated": False,
                    "data_cleanup": "Inspect retained state if separately requested.",
                },
                "partial",
                "Planned package state observed after interruption; package data effects require inspection.",
            )
        return None

    def source_set(self, a):
        if a["scope"] != "user":
            handoff(
                a["source"],
                "Change system software sources",
                "System source configuration requires administration.",
                "Use the system package manager.",
            )
        if a["backend"] != "flatpak":
            unavailable("This source adapter supports Flatpak only.")
        s = a["source"]
        strict_keys(s, ["name", "url"], ["name"])
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}", s["name"]):
            raise Failure("invalid_source_name", "Use a simple source name.")
        before = self.sources()
        check_revision(a.get("expected_revision"), digest(before))
        if a["action"] == "add":
            from urllib.parse import urlsplit, unquote

            uri = urlsplit(s.get("url", ""))
            if uri.scheme not in ("https", "file") or uri.username or uri.password:
                raise Failure(
                    "source_url",
                    "Use an HTTPS or local file repository descriptor with signature verification.",
                )
            if uri.scheme == "file":
                if uri.netloc:
                    raise Failure(
                        "source_url", "Local descriptors cannot name a remote host."
                    )
                descriptor = Path(unquote(uri.path))
                cfg = configparser.ConfigParser(interpolation=None)
                cfg.read(descriptor)
                if not cfg.get("Flatpak Repo", "GPGKey", fallback=""):
                    raise Failure(
                        "source_signature",
                        "A local repository descriptor must provide its signing key.",
                    )
            if any(x["name"] == s["name"] for x in before):
                conflict("A source with this name already exists.")
            run(
                ["flatpak", "remote-add", "--user", "--from", s["name"], s["url"]],
                timeout=60,
            )
        else:
            run(["flatpak", "remote-delete", "--user", s["name"]], timeout=30)
        after = self.sources()
        return result(
            {
                "sources": after,
                "revision": digest(after),
                "installed_apps_preserved": True,
                "update_effect": (
                    "Removed sources no longer supply updates."
                    if a["action"] == "remove"
                    else "Source available for explicit installs."
                ),
            }
        )

    def startup_observation(self, identity):
        desktop_id = (
            identity.get("desktop_id") or identity.get("application", "") + ".desktop"
        )
        config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        target = config_home / "autostart" / desktop_id
        selected = next(
            (
                p / "autostart" / desktop_id
                for p in [
                    config_home,
                    *(
                        Path(v)
                        for v in os.environ.get("XDG_CONFIG_DIRS", "/etc/xdg").split(
                            ":"
                        )
                        if v
                    ),
                ]
                if (p / "autostart" / desktop_id).is_file()
            ),
            None,
        )
        before = target.read_text() if target.exists() else None
        enabled = False
        if selected:
            parser = configparser.ConfigParser(interpolation=None)
            parser.read(selected)
            enabled = (
                parser.get("Desktop Entry", "Hidden", fallback="false").lower()
                != "true"
                and parser.get(
                    "Desktop Entry", "X-GNOME-Autostart-enabled", fallback="true"
                ).lower()
                != "false"
            )
        return {
            "path": str(target),
            "revision": digest(before),
            "enabled": enabled,
            "selected_override": str(selected) if selected else None,
            "verification_level": "desktop override; session-specific OnlyShowIn/NotShowIn conditions may still apply",
        }

    def startup(self, a):
        obj = self.resolve(a["app_id"])
        i = obj["identity"]
        entries = self.desktop_entries()
        desktop_id = i.get("desktop_id") or i["application"] + ".desktop"
        if desktop_id not in entries:
            unavailable("No desktop entry exists for this installation.")
        source = Path(entries[desktop_id]["path"])
        target = Path(self.startup_observation(i)["path"])
        before = target.read_text() if target.exists() else None
        check_revision(a.get("expected_revision"), digest(before))
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str
        parser.read_string(source.read_text())
        parser["Desktop Entry"]["Hidden"] = "false" if a["enabled"] else "true"
        if "X-GNOME-Autostart-enabled" in parser["Desktop Entry"]:
            parser["Desktop Entry"]["X-GNOME-Autostart-enabled"] = (
                "true" if a["enabled"] else "false"
            )
        import io

        text = io.StringIO()
        parser.write(text)
        record = {"target": str(target), "before": before, "after": text.getvalue()}
        self.state.put("autostart:" + a["app_id"], record)
        atomic(target, text.getvalue())
        return result(
            {
                "enabled": a["enabled"],
                "path": str(target),
                "revision": digest(text.getvalue()),
                "verified": target.read_text() == text.getvalue(),
                "launched_now": False,
                "scope": "user desktop autostart",
            }
        )
