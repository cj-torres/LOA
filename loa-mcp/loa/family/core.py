"""Independent host observations, capabilities, preferences and evidence-based diagnosis."""

import json
import os
from pathlib import Path
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, wait
from . import __version__
from .common import *
from .contracts import BACKEND_GROUPS
from .display_diagnostics import session_readiness, user_services_readiness
from .processes import cpu_ticks, process_snapshot

PREFS = {
    "result_limit": 50,
    "search_case_sensitive": True,
    "context_lines": 2,
    "operation_wait_ms": 1000,
    "usage_enabled": True,
}
BACKENDS = {
    "wine": [],
    "semantic": [],
    "web": ["getent"],
    "files": [],
    "search": ["rg"],
    "apps": ["flatpak", "gio"],
    "daemons": ["systemctl", "journalctl"],
    "inference": [],
    "storage": ["lsblk", "df", "udisksctl"],
    "desktop": ["gsettings", "pactl", "xrandr"],
    "network": ["nmcli", "ip"],
}


class Core:
    def __init__(self, app):
        self.app = app

    def host(self):
        mem = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                mem[key] = int(value.split()[0]) * 1024
        return {
            "cpu_count": os.cpu_count(),
            "load_average": list(os.getloadavg()),
            "cpu_cumulative_ticks": cpu_ticks(),
            "memory_bytes": mem,
            "uptime_seconds": float(Path("/proc/uptime").read_text().split()[0]),
            "session": {
                k: os.environ.get(k)
                for k in (
                    "XDG_CURRENT_DESKTOP",
                    "XDG_SESSION_TYPE",
                    "DISPLAY",
                    "WAYLAND_DISPLAY",
                )
            },
            "observed_at": now(),
        }

    def call(self, verb, a):
        if verb == "capabilities":
            modules = []
            sessions = {}
            if "desktop" in self.app.modules:
                desktop = session_readiness()
                sessions["desktop"] = desktop
                sessions["daemons"] = {key: desktop[key] for key in ("user_bus", "user_manager")}
            elif "daemons" in self.app.modules:
                sessions["daemons"] = user_services_readiness()
            for owner in sorted(self.app.modules):
                backends = [
                    {"name": b, "installed": bool(shutil.which(b))}
                    for b in BACKENDS.get(owner, [])
                ]
                modules.append(
                    {
                        "name": owner,
                        "version": __version__,
                        "tools": [
                            n
                            for n, t in self.app.catalog.items()
                            if t["owner"] == owner
                        ],
                        "backends": backends,
                        "availability": {
                            "adapter": "implemented",
                            "required_utilities_present": all(
                                b["installed"] for b in backends
                            ),
                            "runtime_readiness": "Use the owner inspection tool for the selected backend.",
                            **({"session": sessions[owner]} if owner in sessions else {}),
                        },
                        "backend_groups": BACKEND_GROUPS[owner],
                        "help_tool": "loa_core_help",
                        **(
                            {
                                "permission_policy": self.app.settings.get(
                                    "web", {}
                                ).get("read_policy", "public_reads"),
                                "permission_ui": "trusted MCP form; optional local desktop dialog",
                                "local_origins": self.app.settings.get("web", {}).get(
                                    "local_origins", []
                                ),
                                "network_authority": "public_reads allows anonymous public GET/HEAD including queries; approve_all requires permission for every request. Other methods, explicit headers and configured local origins require exact human approval. Fragments are removed; page text cannot grant permission.",
                            }
                            if owner == "web"
                            else {}
                        ),
                    }
                )
            return result(
                {
                    "version": __version__,
                    "modules": modules,
                    "locations": self.app.policy.data["roots"],
                    "deferred": [],
                    "excluded": ["projects", "backup", "memory"],
                    "privileged_operations": "user handoff; no elevation",
                    "operation_retention": "retained until explicit owner cleanup; no automatic replay after uncertainty",
                    "default_transport": "local STDIO",
                }
            )
        if verb == "snapshot":
            areas = a.get("areas", ["host", "storage", "apps"])
            data = {}
            errors = {}
            calls = {
                "host": lambda: result(self.host()),
                "cpu": lambda: result(self.host()),
                "memory": lambda: result(self.host()),
                "processes": process_snapshot,
                "storage": lambda: self.app.adapter("storage").call("volumes", {}),
                "apps": lambda: self.app.adapter("apps").call(
                    "list", {"running": True, "limit": 20}
                ),
                "network": lambda: self.app.adapter("network").call("snapshot", {}),
                "desktop": lambda: self.app.adapter("desktop").call(
                    "snapshot", {"areas": ["session", "audio"]}
                ),
            }
            pool = ThreadPoolExecutor(max_workers=min(6, max(1, len(areas))))
            futures = {
                pool.submit(calls[area]): area for area in areas if area in calls
            }
            errors.update(
                {area: "unsupported area" for area in areas if area not in calls}
            )
            done, pending = wait(futures, timeout=3)
            for future in done:
                area = futures[future]
                try:
                    data[area] = future.result()
                    if data[area]["status"] != "ok":
                        errors[area] = data[area]["summary"]
                except Exception as e:
                    errors[area] = getattr(e, "code", type(e).__name__)
            for future in pending:
                errors[futures[future]] = "probe deadline exceeded"
                future.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
            return result(
                {"areas": data, "unavailable": errors}, "partial" if errors else "ok"
            )
        if verb == "diagnose":
            problem = a["problem"]
            mapping = {
                "slow_machine": ["host", "apps", "storage"],
                "application_failure": ["apps"],
                "no_sound": ["desktop"],
                "no_network": ["network"],
                "drive_busy": ["storage", "apps"],
                "inference_unavailable": ["host"],
            }
            snapshot = self.call("snapshot", {"areas": mapping[problem]})
            if problem == "inference_unavailable":
                try:
                    snapshot["data"]["inference"] = self.app.adapter("inference").call(
                        "status", {}
                    )
                except Exception as e:
                    snapshot["data"]["inference_error"] = str(e)
            suggestions = {
                "slow_machine": "loa_apps_list",
                "application_failure": "loa_apps_diagnose",
                "no_sound": "loa_desktop_audio_get",
                "no_network": "loa_network_diagnose",
                "drive_busy": "loa_storage_health",
                "inference_unavailable": "loa_daemons_inspect",
            }
            return result(
                {
                    "problem": problem,
                    "evidence": snapshot["data"],
                    "findings": [
                        {
                            "confidence": "observation_only",
                            "statement": "Inspect the linked observations; one snapshot alone does not establish cause.",
                        }
                    ],
                    "next_tool": suggestions[problem],
                }
            )
        if verb in ("preferences_get", "preferences_set"):
            prefs = {**PREFS, **self.app.state.get("preferences", {})}
            rev = digest(prefs)
            if verb == "preferences_get":
                return result({"values": prefs, "revision": rev, "defaults": PREFS})
            if a["key"] not in PREFS:
                raise Failure(
                    "unknown_preference", "Choose a documented ordinary LOA preference."
                )
            check_revision(a.get("expected_revision"), rev)
            k = a["key"]
            v = a["value"]
            if type(v) is not type(PREFS[k]):
                raise Failure("preference_type", "Value has the wrong type.")
            bounds = {
                "result_limit": (1, 200),
                "context_lines": (0, 20),
                "operation_wait_ms": (0, 2000),
            }
            if k in bounds and not bounds[k][0] <= v <= bounds[k][1]:
                raise Failure(
                    "preference_range", "Value is outside the documented range."
                )
            old = prefs[k]
            prefs[k] = v
            self.app.state.put("preferences", prefs)
            return result(
                {
                    "previous": old,
                    "value": v,
                    "revision": digest(prefs),
                    "verified": True,
                    "undo": {
                        "tool": "loa_core_preferences_set",
                        "arguments": {
                            "key": k,
                            "value": old,
                            "expected_revision": digest(prefs),
                        },
                    },
                }
            )
        if verb == "usage":
            since = 0
            if a.get("since"):
                try:
                    since = dt.datetime.fromisoformat(
                        a["since"].replace("Z", "+00:00")
                    ).timestamp()
                except ValueError:
                    raise Failure("invalid_since", "Use an ISO timestamp.")
            with self.app.state.lock:
                rows = self.app.state.db.execute(
                    "SELECT tool,status,count(*),avg(duration) FROM usage WHERE created>=? GROUP BY tool,status",
                    (since,),
                ).fetchall()
            return result(
                {
                    "entries": [
                        {"tool": t, "status": s, "count": n, "mean_seconds": d}
                        for t, s, n, d in rows
                        if not a.get("module")
                        or t.startswith("loa_" + a["module"] + "_")
                    ],
                    "coverage": "metadata from this family deployment only; no terminal commands or raw arguments collected",
                }
            )
        if verb == "help":
            if a.get("topic", "").startswith("cursor:"):
                return self.app.page(a["topic"][7:], 10, "core")
            if a.get("topic", "").startswith("result:"):
                return self.app.operation_get("core", a["topic"])
            if a.get("topic") in self.app.catalog:
                return result({"tool": self.app.catalog[a["topic"]]})
            owner = a.get("module")
            tools = [
                {
                    "name": n,
                    "description": t["description"],
                    "input_schema": t["inputSchema"],
                    "effect": t["effect"],
                    "example": t["example"],
                    "backend_groups": t["backend_groups"],
                    "verification": t["verification"],
                    "recovery": t["recovery"],
                    "limits": t["limits"],
                }
                for n, t in self.app.catalog.items()
                if owner is None or t["owner"] == owner
            ]
            return self.app.paginate(
                "core",
                {
                    "entries": tools,
                    "workflow": "Discover target and revision, perform the typed action, inspect operation_get for long work. Pass one idempotency key per logical action. Configuration reads describe supported keys. System administration returns a user handoff.",
                    "examples": "See docs/family/guide.md in the installed release.",
                },
                10,
            )
        raise Failure("unknown_tool", "Unknown core operation.")
