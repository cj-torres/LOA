"""Read-only checks from the server's session and bounded display history."""

from collections import deque
import datetime as dt
import json
import os
from pathlib import Path
import re
import socket
import stat

from .common import Failure, result, run


def probe(argv):
    try:
        reply = run(argv, timeout=1, cap=4096, check=False)
    except (Failure, OSError) as exc:
        return {"reachable": False, "reason": str(exc)}
    if reply["timeout"]:
        return {"reachable": False, "reason": "Session probe timed out."}
    if reply["exit_code"]:
        return {"reachable": False, "reason": reply["stderr"].strip()[:240] or "Session probe failed."}
    return {"reachable": True}


def user_services_readiness():
    return {
        "user_bus": probe(["busctl", "--user", "--auto-start=no", "call", "org.freedesktop.DBus",
                           "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetId"]),
        "user_manager": probe(["systemctl", "--user", "show", "--property=Version", "--value"]),
    }


def session_readiness():
    """Probe the same endpoints inherited by the adapters; never switch sessions."""
    session = {key: os.environ.get(key) for key in (
        "XDG_SESSION_ID", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "DISPLAY", "WAYLAND_DISPLAY"
    )}
    x11 = (probe(["xrandr", "--current", "--query"]) if session["DISPLAY"]
           else {"reachable": False, "reason": "DISPLAY is unset."})
    wayland = {"reachable": False, "reason": "WAYLAND_DISPLAY is unset."}
    if session["WAYLAND_DISPLAY"]:
        endpoint = Path(session["WAYLAND_DISPLAY"])
        if not endpoint.is_absolute() and os.environ.get("XDG_RUNTIME_DIR"):
            endpoint = Path(os.environ["XDG_RUNTIME_DIR"]) / endpoint
        if endpoint.is_absolute():
            try:
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(0.5)
                    client.connect(str(endpoint))
                wayland = {"reachable": True, "verification": "compositor socket accepted a connection"}
            except OSError as exc:
                wayland = {"reachable": False, "reason": str(exc)}
        else:
            wayland = {"reachable": False, "reason": "Relative Wayland socket with no runtime directory."}
    return {
        **session, "x11": x11, "wayland": wayland,
        "display_layout_available": x11["reachable"] and session["XDG_SESSION_TYPE"] != "wayland",
        **user_services_readiness(),
    }


_CONNECTOR = re.compile(
    r"\b(?:card\d+-)?(?:HDMI(?:-A|-B)?|DisplayPort|DP|eDP|DFP|DVI(?:-I|-D|-A)?|VGA|LVDS)-?\d+(?:-\d+)*\b",
    re.I,
)
_STATE = re.compile(r"\b(disconnected|not\s+connected|connected|unknown)\b", re.I)
_XORG_STAMP = re.compile(r"^\[\s*(\d+(?:\.\d+)?)\]")
_GPU = re.compile(r"(?:NVIDIA\((GPU-\d+)\)|\b(card\d+)-)", re.I)
_XORG_BYTES = 2 * 1024 * 1024


def connection_state(message):
    # Drivers report observations repeatedly. Multi-output descriptions cannot
    # unambiguously associate one state with one connector.
    connectors = {m.group() for m in _CONNECTOR.finditer(message)}
    states = _STATE.findall(message)
    if len(connectors) != 1 or not states or states[-1].lower() == "unknown":
        return None
    gpu = _GPU.search(message)
    state = "connected" if states[-1].lower() == "connected" else "disconnected"
    return {"connector": connectors.pop(), "state": state,
            "gpu": (gpu.group(1) or gpu.group(2)) if gpu else None}


def xorg_tail(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Expected a regular Xorg log.")
        start = max(0, info.st_size - _XORG_BYTES)
        if start:
            stream.seek(start - 1)
            if stream.read(1) != b"\n":
                stream.readline(_XORG_BYTES)
        data = stream.read(_XORG_BYTES)
    return data.decode(errors="replace").splitlines(), bool(start)


def xorg_records(args):
    display = re.fullmatch(r"(?::|unix:)(\d+)(?:\.\d+)?", os.environ.get("DISPLAY", ""))
    number = args.get("display_number", int(display[1]) if display else 0)
    name = f"Xorg.{number}.log" + (".old" if args.get("previous") else "")
    user_data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    candidates = [user_data / "xorg" / name, Path("/var/log") / name]
    errors = []
    for candidate in candidates:
        try:
            lines, truncated = xorg_tail(candidate)
        except OSError as exc:
            errors.append(str(exc))
            continue
        records = []
        for line in lines:
            stamp = _XORG_STAMP.match(line)
            if stamp and (entry := connection_state(line)):
                records.append({**entry, "monotonic_seconds": float(stamp[1])})
        return records, str(candidate), truncated
    raise Failure("display_log_unavailable", "No readable Xorg log for the selected display.",
                  "unavailable", data={"reasons": errors})


def journal_records(args):
    if "display_number" in args:
        raise Failure("invalid_arguments", "display_number selects an Xorg log.")
    # Select only display-related emitters and states before reading any messages.
    window = min(2000, max(200, args["limit"] * 10))
    argv = ["journalctl", "--no-pager", "-o", "json", "-b", "-1" if args.get("previous") else "0",
            "--grep", "(?i)\\b(disconnected|connected)\\b", "-n", str(window),
            "--output-fields=MESSAGE,_COMM", "_TRANSPORT=kernel", "+", "_COMM=Xorg", "+",
            "_COMM=kwin_wayland", "+", "_COMM=gnome-shell", "+", "_COMM=cinnamon"]
    reply = run(argv, timeout=3, cap=2 * 1024 * 1024, check=False)
    diagnostic = reply["stderr"].strip()
    if reply["timeout"] or reply["exit_code"] not in (0, 1) or (reply["exit_code"] and diagnostic):
        raise Failure("display_journal_unavailable", diagnostic[:240] or "Journal probe failed.",
                      "unavailable")
    lines = reply["stdout"].splitlines()
    records = []
    for line in lines:
        try:
            row = json.loads(line)
            event = connection_state(row["MESSAGE"])
            if event:
                timestamp = int(row["__REALTIME_TIMESTAMP"]) / 1_000_000
                records.append({**event, "at": dt.datetime.fromtimestamp(timestamp, dt.timezone.utc).isoformat(),
                                "emitter": row.get("_COMM")})
        except (ValueError, TypeError, KeyError, OverflowError, OSError):
            continue
    records.sort(key=lambda row: row["at"])
    return records, "accessible system journal", len(lines) >= window or reply["truncated"] or bool(diagnostic)


def display_events(args):
    source = args.get("source", "journal" if os.environ.get("XDG_SESSION_TYPE") == "wayland" else "xorg")
    records, origin, truncated = journal_records(args) if source == "journal" else xorg_records(args)
    recent = deque(maxlen=args["limit"])
    last = {}
    count = 0
    for row in records:
        key = row["gpu"], row["connector"].casefold(), row.get("emitter")
        previous = last.get(key)
        if previous == row["state"]:
            continue
        last[key] = row["state"]
        recent.append({**row, "observation": "initial" if previous is None else "transition"})
        count += 1
    limited = truncated or count > len(recent)
    return result({"source": source, "log": origin, "entries": list(recent), "truncated": limited,
                   "coverage": "Latest logged connector observations, oldest first within the returned window. "
                               "An initial state has no preceding state in the scanned records."},
                  "partial" if limited else "ok")
