"""User systemd lifecycle, distinct readiness, logs and durable maintenance."""

import json
import os
from pathlib import Path
import re
import shlex
import socket
import tempfile
import time
from .common import *

PROPERTIES = [
    "Id",
    "Names",
    "LoadState",
    "ActiveState",
    "SubState",
    "UnitFileState",
    "MainPID",
    "InvocationID",
    "ControlGroup",
    "Type",
    "CanReload",
    "NRestarts",
    "ExecMainCode",
    "ExecMainStatus",
    "Result",
    "FragmentPath",
    "Requires",
    "Wants",
    "After",
    "Before",
    "TriggeredBy",
    "Triggers",
    "BoundBy",
    "RequiresMountsFor",
]


class Daemons:
    def __init__(self, app):
        self.app = app
        self.state = app.state

    def command(self, scope, *args, **kw):
        return run(
            [
                "systemctl",
                *(["--user"] if scope == "user" else []),
                "--no-pager",
                "--no-ask-password",
                *args,
            ],
            **kw
        )

    def validate(self, daemon):
        unit = daemon["unit"]
        if (
            not re.fullmatch(
                r"[A-Za-z0-9_.:@\\-]+\.(service|socket|timer|target|path|scope)", unit
            )
            or ".." in unit
        ):
            raise Failure("invalid_unit", "Use an exact discovered systemd unit name.")
        return daemon["scope"], unit

    def inspect(self, daemon):
        scope, unit = self.validate(daemon)
        out = self.command(scope, "show", unit, "--property=" + ",".join(PROPERTIES))
        props = dict(
            line.split("=", 1) for line in out["stdout"].splitlines() if "=" in line
        )
        if props.get("LoadState") == "not-found":
            raise Failure(
                "unit_not_found",
                "The exact unit is not loaded or installed.",
                "conflict",
            )
        for k in ("MainPID", "NRestarts", "ExecMainCode", "ExecMainStatus"):
            try:
                props[k] = int(props.get(k, 0))
            except ValueError:
                pass
        generation = props.get("InvocationID") or digest(
            [props.get("Id"), props.get("MainPID"), props.get("ActiveState")]
        )
        check_revision(daemon.get("generation"), generation)
        ready = {
            "process_active": props.get("ActiveState") == "active",
            "protocol": "not_configured",
            "workload": "unknown",
        }
        if "inferenced" in props.get("Id", ""):
            try:
                r = self.app.adapter("inference").call("status", {})
                ready["protocol"] = (
                    "responsive" if r["status"] == "ok" else "unavailable"
                )
                ready["workload"] = "inspect requested model separately"
            except Exception as e:
                ready["protocol"] = "unavailable"
                ready["error"] = getattr(e, "code", type(e).__name__)
        return {
            "daemon": {
                "scope": scope,
                "unit": props.get("Id", unit),
                "generation": generation,
            },
            "properties": props,
            "readiness": ready,
            "capabilities": {
                "lifecycle": scope == "user",
                "reload": props.get("CanReload") == "yes",
                "drain": False,
                "drain_reason": "No global admission-fence API is registered for this daemon.",
                "system_mutation": "user_handoff",
            },
            "reactivation_units": props.get("TriggeredBy", "").split(),
        }

    def call(self, verb, a):
        if verb == "list":
            if a.get("cursor"):
                return self.app.page(a["cursor"], a.get("limit", 50), "daemons")
            scope = a.get("scope", "user")
            args = ["list-units", "--all", "--plain", "--no-legend", "--type=service"]
            if a.get("state"):
                if not re.fullmatch("[a-z,-]+", a["state"]):
                    raise Failure("invalid_state", "Use a systemd state filter.")
                args += ["--state=" + a["state"]]
            out = self.command(scope, *args, cap=200000)
            entries = []
            for line in out["stdout"].splitlines():
                parts = line.strip().lstrip("● ").split(None, 4)
                if len(parts) >= 4:
                    entries.append(
                        {
                            "daemon": {"scope": scope, "unit": parts[0]},
                            "load": parts[1],
                            "active": parts[2],
                            "substate": parts[3],
                            "description": parts[4] if len(parts) > 4 else "",
                        }
                    )
            return self.app.paginate(
                "daemons",
                {"entries": entries, "complete": not out["truncated"]},
                a.get("limit", 50),
            )
        if verb == "inspect":
            return result(self.inspect(a["daemon"]))
        if verb == "logs":
            return self.logs(a)
        if verb in ("start", "stop", "restart", "reload"):
            return self.lifecycle(verb, a)
        if verb == "startup_set":
            scope, unit = self.validate(a["daemon"])
            if scope != "user":
                self.admin(unit, "enable" if a["enabled"] else "disable")
            before = self.inspect(a["daemon"])
            check_revision(
                a.get("expected_revision"),
                digest(before["properties"].get("UnitFileState")),
            )
            self.command(
                scope, "enable" if a["enabled"] else "disable", unit, timeout=15
            )
            after = self.inspect({"scope": scope, "unit": unit})
            return result(
                {
                    "before": before["properties"]["UnitFileState"],
                    "after": after,
                    "runtime_action_performed": False,
                    "verified": (
                        after["properties"]["UnitFileState"]
                        in ("enabled", "enabled-runtime", "linked", "linked-runtime")
                    )
                    == a["enabled"],
                }
            )
        if verb in ("config_get", "config_set"):
            return self.configuration(verb, a)
        if verb == "unit_install":
            return self.install(a)
        if verb == "maintenance":
            return self.maintenance(a)
        raise Failure("unknown_tool", "Unknown daemon operation.")

    def admin(self, unit, effect):
        handoff(
            unit,
            effect + " system unit",
            "System service administration is outside ordinary-user LOA.",
            "Use the system service manager to review and apply this exact unit action.",
            ["loa_daemons_inspect", "loa_daemons_logs"],
        )

    def lifecycle(self, verb, a):
        scope, unit = self.validate(a["daemon"])
        if scope != "user":
            self.admin(unit, verb)
        before = self.inspect(a["daemon"])
        unit = before["daemon"]["unit"]
        check_revision(a.get("expected_generation"), before["daemon"]["generation"])
        if verb == "reload" and not before["capabilities"]["reload"]:
            unavailable(
                "This unit does not support reload. No restart was performed.",
                "reload_unsupported",
            )
        requires_drain = (
            self.app.settings.get("daemons", {})
            .get(unit, {})
            .get("requires_drain", "inferenced" in unit)
        )
        if (
            verb in ("stop", "restart")
            and a.get("mode", "graceful") == "graceful"
            and before["properties"]["ActiveState"] in ("active", "activating")
            and requires_drain
        ):
            # No fabricated global idle state or implicit force when a service has live work.
            handoff(
                unit,
                "Graceful " + verb,
                "No admission/drain adapter is available to protect active work.",
                "Coordinate a maintenance window or explicitly request immediate interruption of this unit.",
                ["loa_daemons_inspect"],
            )
        if (
            verb in ("stop", "restart")
            and a.get("mode") in ("immediate", "force")
            and unit not in a.get("interruption_scope", [])
        ):
            raise Failure(
                "interruption_scope",
                "Include the exact canonical unit in interruption_scope.",
                "needs_input",
            )
        group = before["properties"].get("ControlGroup")
        own_groups = [
            line.split(":", 2)[-1]
            for line in Path("/proc/self/cgroup").read_text().splitlines()
        ]
        if os.getpid() == before["properties"].get("MainPID") or (
            group and any(g == group or g.startswith(group + "/") for g in own_groups)
        ):
            handoff(
                unit,
                verb,
                "The worker shares this service control group and cannot supervise its own termination.",
                "Run this exact action through an independent user supervisor.",
            )
        self.app.check_cancel()
        self.app.progress("manager_action", before=before, action=verb)
        # Calling the exact action, never systemd's reload-or-restart convenience method.
        timeout = min(a.get("timeout_seconds", 30), 600)
        out = self.command(scope, verb, unit, timeout=timeout, check=False)
        after = self.inspect({"scope": scope, "unit": unit})
        self.app.progress("verifying", after=after)
        desired = (
            after["properties"]["ActiveState"] not in ("active", "activating")
            if verb == "stop"
            else after["properties"]["ActiveState"] == "active"
        )
        ready = after["readiness"]["protocol"] != "unavailable"
        if out["exit_code"] or not desired:
            return result(
                {
                    "before": before,
                    "after": after,
                    "manager_result": out,
                    "verified": False,
                    "workload_impact": "unknown",
                    "reactivation_units": after["reactivation_units"],
                },
                "partial",
                "Manager action did not reach a verified final state; inspect before retrying.",
            )
        return result(
            {
                "before": before,
                "after": after,
                "verified": desired and (ready or verb == "stop"),
                "verification_level": "process and registered protocol probe",
                "shutdown_policy": "systemd unit stop policy; no global application drain is inferred",
                "workload_impact": "unknown; no other caller jobs were cancelled by LOA",
                "reactivation_units": after["reactivation_units"],
            },
            "ok" if ready or verb == "stop" else "partial",
            "Exact unit action completed; readiness is reported separately.",
        )

    def reconcile(self, op):
        before = op["meta"].get("before")
        action = op["meta"].get("action")
        if not before:
            return None
        try:
            after = self.inspect(
                {"scope": before["daemon"]["scope"], "unit": before["daemon"]["unit"]}
            )
        except Exception:
            return None
        if (
            action == "restart"
            and before["daemon"]["generation"] != after["daemon"]["generation"]
        ):
            return result(
                {
                    "before": before,
                    "after": after,
                    "reconciled": True,
                    "restarted_again": False,
                    "causality": "New invocation observed; an external action may have contributed.",
                },
                "partial",
                "A new invocation exists; no repeat restart was issued.",
            )
        if action == "stop" and after["properties"]["ActiveState"] == "inactive":
            return result({"after": after, "reconciled": True, "replayed": False})
        return None

    def logs(self, a):
        scope, unit = self.validate(a["daemon"])
        args = [
            "journalctl",
            *(["--user"] if scope == "user" else []),
            "--no-pager",
            "-u",
            unit,
            "-n",
            str(a.get("limit", 50)),
            "-o",
            "json",
        ]
        if a.get("since"):
            args += ["--since", a["since"]]
        if a.get("cursor"):
            args += ["--after-cursor", a["cursor"]]
        out = run(args, cap=200000, check=False)
        if out["exit_code"]:
            unavailable(out["stderr"] or "Journal is unavailable.")
        entries = []
        cursor = a.get("cursor")
        for line in out["stdout"].splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            cursor = r.get("__CURSOR", cursor)
            message = r.get("MESSAGE", "")
            if isinstance(message, list):
                message = bytes(message).decode(errors="replace")
            entries.append(
                {
                    "message": redact(str(message)),
                    "timestamp_us": r.get("__REALTIME_TIMESTAMP"),
                    "priority": r.get("PRIORITY"),
                    "cursor": cursor,
                }
            )
        data = {
            "entries": entries,
            "cursor": cursor,
            "truncated": out["truncated"],
            "follow_semantics": "Call logs again with the returned cursor; journal rotation may invalidate it.",
        }
        if a.get("follow"):
            ident = "journal:" + str(uuid.uuid4())
            self.state.put(
                ident,
                {
                    "arguments": {**a, "follow": False},
                    "cursor": cursor,
                    "cancelled": False,
                    "expires": time.time() + 86400,
                },
            )
            return result(
                data,
                "running",
                "Journal subscription is ready; operation_get retrieves new records.",
                operation=self.follow_handle(ident),
            )
        return result(data, "partial" if out["truncated"] else "ok")

    def follow_handle(self, ident, cancelled=False):
        return {
            "owner": "daemons",
            "id": ident,
            "state": "cancelled" if cancelled else "running",
            "lifetime": "persistent",
            "retained_until": timestamp(time.time() + 86400),
            "reconnect_supported": True,
        }

    def follow_get(self, ident, limit):
        rec = self.state.get(ident)
        if not rec or rec["expires"] < time.time():
            conflict("Journal subscription expired; create a new follow subscription.")
        if rec["cancelled"]:
            return result(
                {"cancelled": True},
                "cancelled",
                "Journal subscription cancelled.",
                operation=self.follow_handle(ident, True),
            )
        args = {**rec["arguments"], "limit": limit}
        if rec["cursor"]:
            args["cursor"] = rec["cursor"]
        else:
            args["since"] = "@" + str(int(rec["expires"] - 86400))
        reply = self.logs(args)
        rec["cursor"] = reply["data"]["cursor"]
        self.state.put(ident, rec)
        return {**reply, "status": "running", "operation": self.follow_handle(ident)}

    def configuration(self, verb, a):
        scope, unit = self.validate(a["daemon"])
        cfg = self.app.settings.get("daemons", {}).get(unit, {})
        if verb == "config_set" and scope != "user":
            self.admin(unit, "configure")
        if not cfg.get("target"):
            unavailable(
                "No semantic configuration adapter is registered for this unit; inspect its unit and declared config paths.",
                "daemon_config_unknown",
            )
        if (
            verb == "config_set"
            and cfg.get("allowed_keys") is not None
            and a["key"] not in cfg["allowed_keys"]
        ):
            raise Failure(
                "daemon_setting_scope",
                "Select a documented ordinary setting from this daemon adapter.",
                "needs_input",
            )
        args = {k: v for k, v in a.items() if k != "daemon"}
        args["target"] = cfg["target"]
        out = self.app.adapter("files").call(verb, args)
        out["data"].update(
            daemon=a["daemon"],
            reload_supported=self.inspect(a["daemon"])["capabilities"]["reload"],
            restart_required=cfg.get("restart_required", True),
            runtime_changed=False,
        )
        return out

    def install(self, a):
        if a["template_id"] != "simple-user-service":
            raise Failure(
                "template_unknown",
                "Supported template: simple-user-service; parameters: name, argv, description, working_directory, restart.",
            )
        p = a["parameters"]
        strict_keys(
            p,
            ["name", "argv", "description", "working_directory", "restart"],
            ["name", "argv"],
        )
        scope, unit = self.validate({"scope": "user", "unit": p["name"]})
        if (
            not unit.endswith(".service")
            or not isinstance(p["argv"], list)
            or not p["argv"]
            or not all(
                isinstance(x, str) and "\n" not in x and "\0" not in x
                for x in p["argv"]
            )
        ):
            raise Failure(
                "invalid_service_template",
                "Supply an exact .service name and argument vector.",
            )
        executable = Path(p["argv"][0])
        if not executable.is_absolute() or not executable.is_file():
            raise Failure(
                "executable_missing", "Use an existing absolute executable path."
            )
        if executable.name in ("sudo", "pkexec", "su", "doas"):
            raise Failure(
                "elevation_out_of_scope", "LOA does not install elevation commands."
            )

        def quote(x):
            return (
                '"'
                + x.replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("%", "%%")
                .replace("$", "$$")
                + '"'
            )

        restart = p.get("restart", "on-failure")
        if restart not in ("no", "on-failure", "always"):
            raise Failure("invalid_restart_policy", "Use no, on-failure or always.")
        text = (
            "[Unit]\nDescription="
            + str(p.get("description", unit)).replace("\n", " ")
            + "\n[Service]\nType=simple\nNoNewPrivileges=yes\nExecStart="
            + " ".join(quote(x) for x in p["argv"])
            + "\nRestart="
            + restart
            + "\n"
        )
        if p.get("working_directory"):
            wd = Path(p["working_directory"])
            if not wd.is_absolute() or not wd.is_dir():
                raise Failure(
                    "invalid_working_directory", "Use an existing absolute directory."
                )
            text += "WorkingDirectory=" + quote(str(wd)) + "\n"
        text += "[Install]\nWantedBy=default.target\n"
        target = Path.home() / ".config/systemd/user" / unit
        prior = target.read_text() if target.exists() else None
        check_revision(a.get("expected_revision"), digest(prior))
        if prior is not None and not a.get("expected_revision"):
            conflict("Unit already exists; inspect its revision before replacement.")
        with tempfile.TemporaryDirectory(prefix="loa-unit-") as temp:
            candidate = Path(temp) / unit
            candidate.write_text(text)
            verify = run(
                ["systemd-analyze", "--user", "verify", str(candidate)],
                timeout=15,
                check=False,
            )
            if verify["exit_code"]:
                raise Failure("unit_validation_failed", verify["stderr"])
        ident = self.app.operation_id or str(uuid.uuid4())
        self.state.put(
            "unit_install:" + ident,
            {"path": str(target), "before": prior, "after": text},
        )
        self.state.put(
            "unit_latest:" + str(target),
            {"before_revision": revision(target), "after": text, "record": ident},
        )
        atomic(target, text)
        self.command("user", "daemon-reload", timeout=10)
        return result(
            {
                "daemon": {"scope": "user", "unit": unit},
                "definition": text,
                "revision": digest(text),
                "verified": target.read_text() == text,
                "started": False,
                "enabled": False,
                "recovery_record": ident,
            }
        )

    def maintenance(self, a):
        observed = self.inspect(a["daemon"])
        action = a["action"]
        if action == "inspect":
            return result(
                {
                    "observed": observed,
                    "supported": [
                        "prepare_upgrade",
                        "verify_upgrade",
                        "rollback recorded user unit/config",
                    ],
                    "automatic_model_changes": False,
                }
            )
        if action == "prepare_upgrade":
            path = (
                Path(observed["properties"]["FragmentPath"])
                if observed["properties"].get("FragmentPath")
                else None
            )
            definition = path.read_text() if path else None
            plan = self.state.plan(
                "daemons",
                {
                    "before": observed,
                    "unit_path": str(path) if path else None,
                    "definition_revision": revision(path) if path else None,
                    "rollback_limit": "Unit definition only; no claim to reverse binary/database migrations.",
                },
            )
            self.state.put(
                "maintenance_private:" + plan["plan_id"], {"definition": definition}
            )
            return result(plan)
        if not a.get("operation_id"):
            raise Failure(
                "maintenance_plan_required",
                "Use operation_id for the maintenance plan_id.",
            )
        plan = self.state.get_plan(a["operation_id"], "daemons")
        if (
            plan["before"]["daemon"]["unit"] != observed["daemon"]["unit"]
            or plan["before"]["daemon"]["scope"] != observed["daemon"]["scope"]
        ):
            conflict("Maintenance plan belongs to a different daemon.")
        if action == "verify_upgrade":
            return result(
                {
                    "before": plan["before"],
                    "after": observed,
                    "verified": observed["readiness"]["process_active"]
                    and observed["readiness"]["protocol"] != "unavailable",
                }
            )
        scope, unit = self.validate(a["daemon"])
        if scope != "user":
            self.admin(unit, "rollback")
        path = Path(plan["unit_path"])
        if path.parent != Path.home() / ".config/systemd/user":
            handoff(
                unit,
                "Rollback unit definition",
                "Only a user-owned override can be restored.",
                "Restore the recorded definition with the service owner.",
            )
        known = self.state.get("unit_latest:" + str(path))
        if revision(path) != plan["definition_revision"] and not (
            known
            and known["before_revision"] == plan["definition_revision"]
            and path.read_text() == known["after"]
        ):
            conflict(
                "The definition changed outside this maintenance record; preserve it and inspect the upgrade."
            )
        private = self.state.get("maintenance_private:" + a["operation_id"])
        if not private:
            conflict("The retained definition is unavailable.")
        atomic(path, private["definition"])
        self.command("user", "daemon-reload", timeout=10)
        return result(
            {
                "definition_restored": True,
                "runtime_restarted": False,
                "limits": "No binary, model or data-format rollback was performed.",
            }
        )
