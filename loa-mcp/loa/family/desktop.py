"""Cinnamon/GNOME settings, X11 windows/displays, audio and peripheral adapters."""

import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid
from .common import *
from .display_diagnostics import display_events, session_readiness

AREAS = {
    "appearance": {
        "org.gnome.desktop.interface": [
            "color-scheme",
            "gtk-theme",
            "icon-theme",
            "enable-animations",
            "text-scaling-factor",
            "clock-format",
        ],
        "org.cinnamon.desktop.interface": [
            "gtk-theme",
            "icon-theme",
            "enable-animations",
            "text-scaling-factor",
            "clock-use-24h",
        ],
    },
    "input": {
        "org.gnome.desktop.peripherals.mouse": [
            "left-handed",
            "natural-scroll",
            "speed",
        ],
        "org.cinnamon.desktop.peripherals.mouse": [
            "left-handed",
            "natural-scroll",
            "speed",
        ],
        "org.gnome.desktop.peripherals.touchpad": [
            "tap-to-click",
            "natural-scroll",
            "speed",
        ],
        "org.cinnamon.desktop.peripherals.touchpad": [
            "tap-to-click",
            "natural-scroll",
            "speed",
        ],
        "org.gnome.desktop.peripherals.keyboard": ["delay", "repeat-interval"],
        "org.cinnamon.desktop.peripherals.keyboard": ["delay", "repeat-interval"],
    },
    "accessibility": {
        "org.gnome.desktop.a11y.applications": [
            "screen-reader-enabled",
            "screen-magnifier-enabled",
            "screen-keyboard-enabled",
        ],
        "org.cinnamon.desktop.a11y.applications": [
            "screen-reader-enabled",
            "screen-magnifier-enabled",
            "screen-keyboard-enabled",
        ],
    },
    "power": {
        "org.gnome.settings-daemon.plugins.power": [
            "sleep-inactive-ac-timeout",
            "sleep-inactive-battery-timeout",
            "idle-dim",
        ],
        "org.cinnamon.settings-daemon.plugins.power": [
            "sleep-inactive-ac-timeout",
            "sleep-inactive-battery-timeout",
            "idle-dim",
        ],
    },
    "notifications": {
        "org.gnome.desktop.notifications": ["show-banners", "show-in-lock-screen"],
        "org.cinnamon.desktop.notifications": ["display-notifications", "remove-old"],
    },
    "defaults": {
        "org.gnome.desktop.interface": ["clock-format"],
        "org.cinnamon.desktop.interface": ["clock-use-24h"],
    },
}


def decode(raw):
    if raw in ("true", "false"):
        return raw == "true"
    raw = re.sub(r"^@[A-Za-z0-9{}()]+\s+", "", raw)
    raw = re.sub(r"^(?:u?int(?:16|32|64)|byte|double)\s+", "", raw)
    try:
        return ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        return raw


class Desktop:
    def __init__(self, app):
        self.app = app
        self.state = app.state

    def call(self, verb, a):
        if verb == "snapshot":
            data = {
                "session": {
                    k: os.environ.get(k)
                    for k in (
                        "XDG_SESSION_TYPE",
                        "XDG_CURRENT_DESKTOP",
                        "DISPLAY",
                        "WAYLAND_DISPLAY",
                    )
                }
            }
            for area in a.get(
                "areas", ["session", "audio", "displays", "gpu", "power"]
            ):
                try:
                    if area == "session":
                        data["session"].update(session_readiness())
                    elif area == "audio":
                        data[area] = self.audio()
                    elif area == "displays":
                        data[area] = self.displays()
                    elif area == "gpu":
                        if shutil.which("nvidia-smi"):
                            r = run(
                                [
                                    "nvidia-smi",
                                    "--query-gpu=uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                                    "--format=csv,noheader,nounits",
                                ]
                            )
                            data[area] = {
                                "fields": [
                                    "uuid",
                                    "name",
                                    "utilization_percent",
                                    "memory_used_MiB",
                                    "memory_total_MiB",
                                    "temperature_C",
                                ],
                                "rows": [
                                    x.split(", ") for x in r["stdout"].splitlines()
                                ],
                            }
                        else:
                            data[area] = {
                                "available": False,
                                "reason": "No supported GPU telemetry adapter.",
                            }
                    elif area == "power":
                        data[area] = run(["upower", "--dump"], check=False)
                except Failure as e:
                    data[area] = e.reply()
            incomplete = any(
                isinstance(value, dict)
                and (
                    value.get("status")
                    in ("unavailable", "failed", "needs_input", "partial")
                    or value.get("available") is False
                    or value.get("exit_code", 0) != 0
                )
                for value in data.values()
            )
            return result(data, "partial" if incomplete else "ok")
        if verb == "windows":
            return self.app.paginate(
                "desktop",
                {"entries": self.windows(a.get("app_id"))},
                a.get("limit", 50),
            )
        if verb == "window_set":
            item = self.state.resolve(a["window_id"], "window")
            current = next(
                (w for w in self.windows() if w["window_id"] == a["window_id"]), None
            )
            if not current:
                conflict("Window identity changed or the window closed.")
            wid = item["identity"]["window"]
            action = a["action"]
            values = a.get("values", {})
            strict_keys(values, ["x", "y", "width", "height"])
            if any(type(v) != int or not -32768 <= v <= 32768 for v in values.values()):
                raise Failure(
                    "window_geometry", "Geometry values must be bounded integers."
                )
            if action == "focus":
                args = ["wmctrl", "-i", "-a", wid]
            elif action == "minimize":
                args = [
                    "/usr/bin/python3",
                    "-I",
                    str(self.app.source / "deploy/window_action.py"),
                    wid,
                ]
            else:
                vals = [values.get(k, -1) for k in ("x", "y", "width", "height")]
                if any(values.get(k, 1) <= 0 for k in ("width", "height")):
                    raise Failure(
                        "window_geometry", "Width and height must be positive."
                    )
                args = [
                    "wmctrl",
                    "-i",
                    "-r",
                    wid,
                    "-e",
                    "0," + ",".join(map(str, vals)),
                ]
            run(args)
            return result(
                {
                    "requested": action,
                    "window": next(
                        (w for w in self.windows() if w["window_id"] == a["window_id"]),
                        None,
                    ),
                    "verification_level": "window manager properties",
                }
            )
        if verb == "audio_get":
            return result(self.audio())
        if verb == "audio_set":
            return self.audio_set(a)
        if verb == "display_get":
            return result(self.displays())
        if verb == "display_events":
            return display_events(a)
        if verb == "display_apply":
            return self.display_apply(a)
        if verb == "display_keep":
            rec = self.state.get("display:" + a["change_id"])
            if not rec:
                conflict("Display trial does not exist.")
            if rec["state"] == "kept":
                return result(
                    {
                        "kept": True,
                        "confirmed_by": "onscreen user dialog",
                        "change_id": a["change_id"],
                    }
                )
            if rec["state"] in ("reverted", "revert_failed"):
                return result(
                    rec,
                    "conflict",
                    "Display trial ended.",
                    error={
                        "code": "display_trial_ended",
                        "message": "The trial already ended.",
                        "retry_safe": False,
                    },
                )
            handoff(
                a["change_id"],
                "Keep display layout",
                "Visibility has not been confirmed in the on-screen dialog.",
                "Confirm that the display is usable in the dialog before the timer expires.",
                ["loa_desktop_display_get"],
            )
        if verb in ("preferences_get", "preferences_set"):
            return self.preferences(verb, a)
        if verb == "peripherals":
            return self.peripherals(a.get("kind", "all"))
        if verb == "peripheral_action":
            return self.peripheral_action(a)
        raise Failure("unknown_tool", "Unknown desktop operation.")

    def windows(self, app_id=None):
        if os.environ.get("XDG_SESSION_TYPE") == "wayland":
            unavailable(
                "Window control is not available for this Wayland compositor.",
                "compositor_unsupported",
            )
        out = run(["wmctrl", "-lpGx"], cap=100000)
        entries = []
        for line in out["stdout"].splitlines():
            p = line.split(None, 9)
            if len(p) < 9:
                continue
            try:
                proc = process_identity(int(p[2]))
                identity = {
                    "window": p[0],
                    "process": proc,
                    "class": p[7],
                    "display": os.environ.get("DISPLAY"),
                }
                data = {
                    "x": int(p[3]),
                    "y": int(p[4]),
                    "width": int(p[5]),
                    "height": int(p[6]),
                    "desktop": p[1],
                    "title": p[9] if len(p) > 9 else "",
                }
                key = self.state.reference("window", identity, data)
                entries.append({"window_id": key, "identity": identity, **data})
            except ValueError:
                continue
        if app_id:
            app = self.app.adapter("apps").resolve(app_id)
            exe = app["data"].get("executable")
            ids = {
                p["identity"]["pid"]
                for p in self.app.adapter("apps").processes()
                if p["executable"] == exe
            }
            entries = [
                w
                for w in entries
                if w["identity"]["process"] and w["identity"]["process"]["pid"] in ids
            ]
        return entries

    def audio(self):
        info = json.loads(run(["pactl", "-f", "json", "info"])["stdout"])
        info = {
            k: info.get(k)
            for k in (
                "server_name",
                "server_version",
                "default_sink_name",
                "default_source_name",
            )
        }
        nodes = []
        for kind in ("sinks", "sources", "sink-inputs", "source-outputs"):
            out = run(["pactl", "-f", "json", "list", kind], cap=200000)
            for n in json.loads(out["stdout"]):
                props = n.get("properties", {})
                identity = {
                    "kind": kind,
                    "index": n["index"],
                    "name": n.get("name"),
                    "serial": props.get("object.serial"),
                    "process_id": props.get("application.process.id"),
                    "session": os.environ.get("XDG_RUNTIME_DIR"),
                }
                item = {
                    "description": n.get("description", props.get("application.name")),
                    "mute": n.get("mute"),
                    "volume": n.get("volume", {}),
                    "sink": n.get("sink"),
                    "source": n.get("source"),
                    "state": n.get("state"),
                }
                key = self.state.reference("audio", identity, item)
                nodes.append({"target_id": key, "identity": identity, **item})
        return {
            "server": info,
            "nodes": nodes,
            "revision": digest({"server": info, "nodes": nodes}),
            "change_schema": {
                "type": "object",
                "properties": {
                    "volume_percent": {"type": "number", "minimum": 0, "maximum": 100},
                    "mute": {"type": "boolean"},
                    "default": {"const": True},
                    "move_to": {"type": "string"},
                },
                "additionalProperties": False,
            },
        }

    def audio_set(self, a):
        before = self.audio()
        check_revision(a.get("expected_revision"), before["revision"])
        node = next(
            (n for n in before["nodes"] if n["target_id"] == a["target_id"]), None
        )
        if node is None:
            conflict("Audio node disappeared or its identity changed.")
        from jsonschema import Draft202012Validator

        if not Draft202012Validator(before["change_schema"]).is_valid(a["changes"]):
            raise Failure(
                "invalid_audio_change", "Use the advertised audio changes schema."
            )
        kinds = {
            "sinks": "sink",
            "sources": "source",
            "sink-inputs": "sink-input",
            "source-outputs": "source-output",
        }
        kind = kinds[node["identity"]["kind"]]
        index = str(node["identity"]["index"])
        changes = a["changes"]
        if changes.get("default") and kind not in ("sink", "source"):
            raise Failure(
                "invalid_audio_default",
                "Only an output or input device can be a default.",
            )
        if "move_to" in changes:
            target = next(
                (n for n in before["nodes"] if n["target_id"] == changes["move_to"]),
                None,
            )
            required = (
                "sinks"
                if kind == "sink-input"
                else "sources" if kind == "source-output" else None
            )
            if not target or target["identity"]["kind"] != required:
                raise Failure(
                    "audio_route_type", "Move streams to a matching sink/source device."
                )
        self.state.put(
            "audio_undo:" + a["target_id"], {"before": before, "target": node}
        )
        if "volume_percent" in changes:
            run(
                [
                    "pactl",
                    "set-" + kind + "-volume",
                    index,
                    str(changes["volume_percent"]) + "%",
                ]
            )
        if "mute" in changes:
            run(
                [
                    "pactl",
                    "set-" + kind + "-mute",
                    index,
                    "1" if changes["mute"] else "0",
                ]
            )
        if changes.get("default"):
            if kind not in ("sink", "source"):
                raise Failure(
                    "invalid_audio_default",
                    "Only an output or input device can be a default.",
                )
            run(["pactl", "set-default-" + kind, node["identity"]["name"]])
        if "move_to" in changes:
            target = next(
                (n for n in before["nodes"] if n["target_id"] == changes["move_to"]),
                None,
            )
            required = (
                "sinks"
                if kind == "sink-input"
                else "sources" if kind == "source-output" else None
            )
            if not target or target["identity"]["kind"] != required:
                raise Failure(
                    "audio_route_type", "Move streams to a matching sink/source device."
                )
            run(["pactl", "move-" + kind, index, str(target["identity"]["index"])])
        after = self.audio()
        actual = next(
            (n for n in after["nodes"] if n["target_id"] == a["target_id"]), None
        )
        verified = actual is not None
        if actual and "mute" in changes:
            verified = verified and actual["mute"] == changes["mute"]
        if actual and "volume_percent" in changes:
            verified = verified and all(
                abs(x["value"] / 65536 * 100 - changes["volume_percent"]) < 0.1
                for x in actual["volume"].values()
            )
        if changes.get("default"):
            verified = (
                verified
                and after["server"]["default_" + kind + "_name"]
                == node["identity"]["name"]
            )
        if actual and "move_to" in changes:
            verified = (
                verified
                and actual["sink" if kind == "sink-input" else "source"]
                == target["identity"]["index"]
            )
        undo = []
        changes_back = {}
        if "mute" in changes:
            changes_back["mute"] = node["mute"]
        if "volume_percent" in changes:
            volumes = [v["value"] / 65536 * 100 for v in node["volume"].values()]
            if len(set(volumes)) == 1:
                changes_back["volume_percent"] = volumes[0]
        if "move_to" in changes:
            previous = next(
                (
                    n
                    for n in before["nodes"]
                    if n["identity"]["kind"] == required
                    and n["identity"]["index"]
                    == node["sink" if kind == "sink-input" else "source"]
                ),
                None,
            )
            if previous:
                changes_back["move_to"] = previous["target_id"]
        if changes_back:
            undo.append(
                {
                    "tool": "loa_desktop_audio_set",
                    "arguments": {"target_id": a["target_id"], "changes": changes_back},
                }
            )
        if changes.get("default"):
            previous = next(
                (
                    n
                    for n in before["nodes"]
                    if n["identity"]["kind"] == node["identity"]["kind"]
                    and n["identity"]["name"]
                    == before["server"]["default_" + kind + "_name"]
                ),
                None,
            )
            if previous:
                undo.append(
                    {
                        "tool": "loa_desktop_audio_set",
                        "arguments": {
                            "target_id": previous["target_id"],
                            "changes": {"default": True},
                        },
                    }
                )
        return result(
            {
                "before": node,
                "after": actual,
                "server": after["server"],
                "revision": after["revision"],
                "verified": verified,
                "undo_actions": undo,
                "verification_level": "PulseAudio/PipeWire effective node state",
                "recording_started": False,
            },
            "ok" if verified else "partial",
        )

    def displays(self):
        if os.environ.get("XDG_SESSION_TYPE") == "wayland":
            unavailable(
                "Display trials currently support the XRandR X11 adapter.",
                "display_backend_unavailable",
            )
        out = run(["xrandr", "--props"], cap=100000)
        edids = {}
        connector = None
        collecting = False
        for line in out["stdout"].splitlines():
            if line and not line[0].isspace():
                connector = line.split()[0]
                collecting = False
            elif line.strip() == "EDID:":
                collecting = True
                edids[connector] = ""
            elif collecting:
                if re.fullmatch(r"[0-9a-fA-F]{32}", line.strip()):
                    edids[connector] += line.strip()
                else:
                    collecting = False
        outputs = []
        current = None
        for line in out["stdout"].splitlines():
            if line and not line[0].isspace():
                m = re.match(
                    r"(\S+) connected(?: (primary))?(?: (\d+)x(\d+)\+(-?\d+)\+(-?\d+))?",
                    line,
                )
                if not m:
                    current = None
                    continue
                name, primary, w, h, x, y = m.groups()
                identity = {
                    "connector": name,
                    "edid_digest": digest(edids[name]) if edids.get(name) else None,
                    "display": os.environ.get("DISPLAY"),
                    "session": os.environ.get("XDG_SESSION_ID"),
                }
                key = self.state.reference("display", identity, {"connector": name})
                current = {
                    "id": key,
                    "connector": name,
                    "enabled": w is not None,
                    "primary": bool(primary),
                    "mode": f"{w}x{h}" if w else None,
                    "x": int(x or 0),
                    "y": int(y or 0),
                    "rate": None,
                    "rotation": next(
                        (
                            r
                            for r in ("left", "right", "inverted")
                            if re.search(
                                r"\b" + r + r"\b", line[m.end() :].split("(")[0]
                            )
                        ),
                        "normal",
                    ),
                    "modes": {},
                }
                outputs.append(current)
            elif current:
                m = re.match(r"\s+(\d+x\d+)\s+(.*)", line)
                if m:
                    rates = []
                    for r in m[2].split():
                        try:
                            value = float(r.rstrip("*+"))
                            rates.append(value)
                        except ValueError:
                            continue
                        if "*" in r:
                            current["rate"] = value
                            current["mode"] = m[1]
                    current["modes"][m[1]] = rates
        return {
            "outputs": outputs,
            "revision": digest(outputs),
            "backend": "xrandr",
            "layout_schema": {
                "type": "object",
                "required": ["outputs"],
                "additionalProperties": False,
                "properties": {
                    "outputs": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "enabled": {"type": "boolean"},
                                "primary": {"type": "boolean"},
                                "mode": {"type": "string"},
                                "rate": {"type": "number"},
                                "x": {
                                    "type": "integer",
                                    "minimum": 0,
                                    "maximum": 32767,
                                },
                                "y": {
                                    "type": "integer",
                                    "minimum": 0,
                                    "maximum": 32767,
                                },
                                "rotation": {
                                    "enum": ["normal", "left", "right", "inverted"]
                                },
                            },
                            "required": ["id"],
                            "additionalProperties": False,
                        },
                    }
                },
            },
        }

    def display_argv(self, outputs):
        args = ["xrandr"]
        if not any(d.get("primary") for d in outputs):
            args.append("--noprimary")
        for d in outputs:
            args += ["--output", d["connector"]]
            if not d.get("enabled", True):
                args += ["--off"]
                continue
            if not d.get("mode"):
                raise Failure(
                    "display_mode_required",
                    "An enabled output needs an explicit supported mode.",
                )
            args += [
                "--mode",
                d["mode"],
                "--pos",
                str(d.get("x", 0)) + "x" + str(d.get("y", 0)),
                "--rotate",
                d.get("rotation", "normal"),
            ]
            if d.get("rate"):
                args += ["--rate", str(d["rate"])]
            if d.get("primary"):
                args += ["--primary"]
        return args

    def display_apply(self, a):
        from jsonschema import Draft202012Validator

        before = self.displays()
        check_revision(a.get("expected_revision"), before["revision"])
        if not Draft202012Validator(before["layout_schema"]).is_valid(a["layout"]):
            raise Failure("invalid_display_layout", "Use the advertised layout schema.")
        changes = {d["id"]: d for d in a["layout"]["outputs"]}
        if len(changes) != len(a["layout"]["outputs"]):
            raise Failure("duplicate_display", "Select each output only once.")
        known = {d["id"]: d for d in before["outputs"]}
        if set(changes) - set(known):
            conflict("A selected display is no longer attached.")
        after = [{**d, **changes.get(d["id"], {})} for d in before["outputs"]]
        primary = [d["id"] for d in changes.values() if d.get("primary")]
        if len(primary) > 1:
            raise Failure("multiple_primary_displays", "Choose one primary display.")
        if primary:
            for d in after:
                d["primary"] = d["id"] == primary[0]
        if not any(d["enabled"] for d in after):
            raise Failure(
                "display_all_off", "At least one display must remain enabled."
            )
        for d in after:
            if d["enabled"] and (
                d["mode"] not in d["modes"]
                or d.get("rate") not in d["modes"][d["mode"]]
            ):
                raise Failure(
                    "unsupported_display_mode",
                    "Choose an advertised mode and refresh rate.",
                )
        change_id = str(uuid.uuid4())
        record = {
            "id": change_id,
            "state": "prepared",
            "before": before,
            "after": after,
            "apply_argv": self.display_argv(after),
            "revert_argv": self.display_argv(before["outputs"]),
            "expires": time.time() + a.get("revert_after_seconds", 20),
            "dialog_confirmation": False,
        }
        self.state.put("display:" + change_id, record)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(self.app.source / "deploy/display_guard.py"),
                str(self.app.config_path),
                change_id,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            current = self.state.get("display:" + change_id)
            if current.get("guard_ready"):
                break
            if proc.poll() is not None:
                break
            time.sleep(0.025)
        if not current.get("guard_ready"):
            current["state"] = "cancelled"
            self.state.put("display:" + change_id, current)
            raise Failure(
                "display_guard_unavailable",
                "Rollback supervisor did not become ready; display unchanged.",
            )
        record = current
        run(record["apply_argv"], timeout=5)
        record["state"] = "trial"
        self.state.put("display:" + change_id, record)
        return result(
            {
                "change_id": change_id,
                "trial_active": True,
                "revert_at": timestamp(record["expires"]),
                "confirmation": "Use the on-screen visibility dialog; backend success alone does not keep the layout.",
                "observed": self.displays(),
            }
        )

    def preferences(self, verb, a):
        if a["area"] == "defaults":
            return self.defaults(verb, a)
        area = a["area"]
        schemas = set(
            run(["gsettings", "list-schemas"], cap=100000)["stdout"].splitlines()
        )
        entries = []
        for schema, keys in AREAS[area].items():
            if schema not in schemas:
                continue
            installed = set(
                run(["gsettings", "list-keys", schema])["stdout"].splitlines()
            )
            for key in keys:
                if key in installed:
                    entries.append(
                        {"key": schema + "/" + key, "schema": schema, "name": key}
                    )
        if not a.get("key"):
            return result(
                {"area": area, "entries": entries, "available": bool(entries)}
            )
        item = next((x for x in entries if x["key"] == a["key"]), None)
        if item is None:
            raise Failure(
                "setting_not_available",
                "Select a key returned by preferences_get for this area.",
                "unavailable",
            )
        schema, key = item["schema"], item["name"]
        before = run(["gsettings", "get", schema, key])["stdout"].strip()
        current = decode(before)
        rev = digest(before)
        bounds = run(["gsettings", "range", schema, key])["stdout"].strip()
        writable = (
            run(["gsettings", "writable", schema, key])["stdout"].strip() == "true"
        )
        if verb == "preferences_get":
            return result(
                {
                    **item,
                    "value": current,
                    "revision": rev,
                    "range": bounds,
                    "writable": writable,
                    "scope": "current user",
                    "effective_value": current,
                }
            )
        check_revision(a.get("expected_revision"), rev)
        if not writable:
            handoff(
                item["key"],
                "Change desktop preference",
                "This preference is locked by desktop policy.",
                "Change it through the policy owner.",
            )
        if not a.get("reset") and type(a.get("value")) is not type(current):
            raise Failure("setting_type", "Match the current value type and range.")
        self.state.put(
            "desktop_undo:" + item["key"], {"before": before, "revision": rev}
        )
        if a.get("reset"):
            run(["gsettings", "reset", schema, key])
        else:
            run(
                [
                    "gsettings",
                    "set",
                    schema,
                    key,
                    json.dumps(a["value"], ensure_ascii=False),
                ]
            )
        after = run(["gsettings", "get", schema, key])["stdout"].strip()
        return result(
            {
                "key": item["key"],
                "previous": current,
                "value": decode(after),
                "revision": digest(after),
                "verified": a.get("reset", False) or decode(after) == a["value"],
                "undo": {
                    "tool": "loa_desktop_preferences_set",
                    "arguments": {
                        "area": area,
                        "key": item["key"],
                        "value": current,
                        "expected_revision": digest(after),
                    },
                },
            }
        )

    def defaults(self, verb, a):
        types = [
            "text/plain",
            "application/pdf",
            "image/png",
            "audio/mpeg",
            "video/mp4",
            "x-scheme-handler/http",
            "x-scheme-handler/https",
            "x-scheme-handler/mailto",
        ]
        if not a.get("key"):
            return result(
                {
                    "area": "defaults",
                    "entries": [
                        {
                            "key": mime,
                            "value": run(["xdg-mime", "query", "default", mime])[
                                "stdout"
                            ].strip(),
                        }
                        for mime in types
                    ],
                    "value_schema": {
                        "type": "string",
                        "description": "Existing desktop application ID from loa_apps_list.",
                    },
                }
            )
        mime = a["key"]
        if not re.fullmatch(r"[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+", mime):
            raise Failure(
                "mime_type", "Select an exact MIME type or URL scheme handler."
            )
        before = run(["xdg-mime", "query", "default", mime])["stdout"].strip()
        rev = digest(before)
        if verb == "preferences_get":
            return result(
                {
                    "key": mime,
                    "value": before,
                    "revision": rev,
                    "scope": "effective current-user default",
                }
            )
        check_revision(a.get("expected_revision"), rev)
        if a.get("reset"):
            # A selective edit removes only this MIME override in the user's file.
            import configparser, io

            target = (
                Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
                / "mimeapps.list"
            )
            if target.exists():
                text = target.read_text()
                lines = text.splitlines(keepends=True)
                section = ""
                changed = []
                for line in lines:
                    if line.strip().startswith("["):
                        section = line.strip()
                    if (
                        section == "[Default Applications]"
                        and line.partition("=")[0].strip() == mime
                    ):
                        continue
                    changed.append(line)
                atomic(target, "".join(changed))
        else:
            apps = self.app.adapter("apps").desktop_entries()
            if a.get("value") not in apps:
                raise Failure(
                    "default_app_missing", "Select an installed desktop application ID."
                )
            run(["xdg-mime", "default", a["value"], mime])
        actual = run(["xdg-mime", "query", "default", mime])["stdout"].strip()
        return result(
            {
                "previous": before,
                "value": actual,
                "revision": digest(actual),
                "verified": a.get("reset", False) or actual == a["value"],
                "undo": {
                    "tool": "loa_desktop_preferences_set",
                    "arguments": {
                        "area": "defaults",
                        "key": mime,
                        "value": before,
                        "expected_revision": digest(actual),
                    },
                },
            }
        )

    def peripherals(self, kind):
        entries = []
        errors = []
        if kind in ("all", "bluetooth"):
            try:
                for line in run(["bluetoothctl", "devices"])["stdout"].splitlines():
                    m = re.match(r"Device ([0-9A-F:]+) (.*)", line)
                    if m:
                        ident = {"kind": "bluetooth", "address": m[1]}
                        key = self.state.reference("peripheral", ident, {"name": m[2]})
                        entries.append(
                            {"device_id": key, "identity": ident, "name": m[2]}
                        )
            except Failure as e:
                errors.append(e.reply())
        if kind in ("all", "usb"):
            try:
                entries.extend(
                    {"kind": "usb", "description": x}
                    for x in run(["lsusb"])["stdout"].splitlines()
                )
            except Failure as e:
                errors.append(e.reply())
        if kind in ("all", "printer"):
            try:
                out = run(["lpstat", "-p"], check=False)
                for line in out["stdout"].splitlines():
                    m = re.match(r"printer (\S+) ", line)
                    if m:
                        ident = {"kind": "printer", "name": m[1]}
                        key = self.state.reference("peripheral", ident, {})
                        entries.append(
                            {
                                "device_id": key,
                                "identity": ident,
                                "status": line,
                                "jobs": run(
                                    ["lpstat", "-W", "not-completed", "-o", m[1]],
                                    check=False,
                                )["stdout"].splitlines(),
                            }
                        )
                if out["exit_code"]:
                    errors.append({"printer": out["stderr"]})
            except Failure as e:
                errors.append(e.reply())
        if kind in ("all", "scanner"):
            try:
                for line in run(
                    ["scanimage", "--formatted-device-list=%d\t%v %m%n"], timeout=2
                )["stdout"].splitlines():
                    name, _, label = line.partition("\t")
                    ident = {"kind": "scanner", "name": name}
                    key = self.state.reference("peripheral", ident, {"name": label})
                    entries.append({"device_id": key, "identity": ident, "name": label})
            except Failure as e:
                errors.append(e.reply())
        return result(
            {"entries": entries, "unavailable": errors}, "partial" if errors else "ok"
        )

    def peripheral_action(self, a):
        item = self.state.resolve(a["device_id"], "peripheral")
        i = item["identity"]
        action = a["action"]
        p = a.get("parameters", {})
        if i["kind"] == "bluetooth" and action in ("connect", "disconnect", "pair"):
            strict_keys(p, [])
            out = run(
                ["bluetoothctl", "--timeout", "30", action, i["address"]],
                timeout=35,
                check=False,
            )
            if out["exit_code"] or "Failed" in out["stdout"]:
                handoff(
                    i["address"],
                    action,
                    "Bluetooth needs an available controller or a real pairing agent.",
                    "Complete pairing/PIN confirmation in the desktop Bluetooth application.",
                )
            return result(
                {
                    "requested": action,
                    "device": i,
                    "backend": out,
                    "observed": run(
                        ["bluetoothctl", "info", i["address"]], check=False
                    )["stdout"],
                }
            )
        if i["kind"] == "printer" and action == "print_submit":
            strict_keys(p, ["document", "copies", "duplex"], ["document"])
            path = self.app.adapter("files").target(p["document"])
            copies = p.get("copies", 1)
            if type(copies) != int or not 1 <= copies <= 100:
                raise Failure("print_copies", "Copies must be 1–100.")
            argv = ["lp", "-d", i["name"], "-n", str(copies)]
            if p.get("duplex"):
                argv += ["-o", "sides=two-sided-long-edge"]
            out = run([*argv, "--", str(path)], timeout=30)
            return result(
                {
                    "accepted": True,
                    "receipt": out["stdout"],
                    "printed": "not yet verified",
                }
            )
        if i["kind"] == "printer" and action == "print_cancel":
            strict_keys(p, ["job_id"], ["job_id"])
            jobs = run(["lpstat", "-W", "not-completed", "-o", i["name"]])[
                "stdout"
            ].splitlines()
            own = [
                line.split()[0]
                for line in jobs
                if len(line.split()) > 1 and line.split()[1] == os.environ.get("USER")
            ]
            if p["job_id"] not in own:
                raise Failure(
                    "print_job_scope", "Select an active print job owned by this user."
                )
            run(["cancel", "--", p["job_id"]])
            return result({"cancelled_job": p["job_id"]})
        if i["kind"] == "scanner" and action == "scan":
            strict_keys(p, ["destination", "resolution"], ["destination"])
            target = self.app.adapter("files").target(p["destination"], True)
            if target.exists():
                conflict("Scan destination already exists.")
            resolution = p.get("resolution", 150)
            if resolution not in (75, 150, 300, 600):
                raise Failure("scan_resolution", "Choose 75, 150, 300 or 600 dpi.")
            out = run(
                [
                    "scanimage",
                    "-d",
                    i["name"],
                    "--format=png",
                    "--resolution",
                    str(resolution),
                    "--output-file",
                    str(target),
                ],
                timeout=300,
                cap=4000,
                check=False,
            )
            if out["exit_code"]:
                raise Failure(
                    "scan_failed",
                    out["stderr"],
                    data={"partial_file": str(target) if target.exists() else None},
                )
            return result(
                {
                    "destination": p["destination"],
                    "revision": revision(target),
                    "verified": target.exists(),
                    "bytes": target.stat().st_size,
                }
            )
        unavailable(
            "This action is not supported by the selected peripheral.",
            "peripheral_action_unsupported",
        )
