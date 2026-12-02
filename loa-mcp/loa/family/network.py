"""NetworkManager observations and user-profile operations without elevation."""

import json
import os
import socket
import ssl
from urllib.parse import urlsplit
from .common import *

FIELDS = {
    "connection.id": {"type": "string"},
    "connection.autoconnect": {"type": "boolean"},
    "connection.metered": {"type": "string", "enum": ["yes", "no", "unknown"]},
    "ipv4.method": {
        "type": "string",
        "enum": ["auto", "manual", "disabled", "link-local"],
    },
    "ipv4.addresses": {"type": "string"},
    "ipv4.gateway": {"type": "string"},
    "ipv4.dns": {"type": "string"},
    "ipv4.ignore-auto-dns": {"type": "boolean"},
    "ipv6.method": {
        "type": "string",
        "enum": ["auto", "manual", "disabled", "link-local", "ignore"],
    },
    "ipv6.addresses": {"type": "string"},
    "ipv6.gateway": {"type": "string"},
    "ipv6.dns": {"type": "string"},
    "ipv6.ignore-auto-dns": {"type": "boolean"},
}


def split_escaped(text):
    out = []
    buf = ""
    escaped = False
    for c in text:
        if escaped:
            buf += c
            escaped = False
        elif c == "\\":
            escaped = True
        elif c == ":":
            out.append(buf)
            buf = ""
        else:
            buf += c
    out.append(buf)
    return out


class Network:
    def __init__(self, app):
        self.app = app
        self.state = app.state

    def profiles(self):
        out = run(["nmcli", "-t", "-f", "NAME,UUID,TYPE,DEVICE", "connection", "show"])
        entries = []
        for line in out["stdout"].splitlines():
            p = split_escaped(line)
            if len(p) < 4:
                continue
            ident = {"backend": "NetworkManager", "uuid": p[1]}
            d = {"name": p[0], "uuid": p[1], "type": p[2], "device": p[3]}
            key = self.state.reference("network", ident, d)
            entries.append({"profile_id": key, **d})
        return entries

    def resolve(self, pid):
        old = self.state.resolve(pid, "network")
        for p in self.profiles():
            if p["uuid"] == old["identity"]["uuid"]:
                return p
        conflict("The profile no longer exists.")

    def get(self, profile):
        names = ["connection.permissions", *FIELDS]
        out = run(
            [
                "nmcli",
                "-t",
                "-f",
                ",".join(names),
                "connection",
                "show",
                "uuid",
                profile["uuid"],
            ]
        )
        values = {}
        for line in out["stdout"].splitlines():
            parts = split_escaped(line)
            if len(parts) >= 2:
                values[parts[0]] = ":".join(parts[1:])
        for name, schema in FIELDS.items():
            if schema["type"] == "boolean" and name in values:
                values[name] = values[name] == "yes"
        return {
            "profile": profile,
            "values": values,
            "revision": digest(values),
            "change_schema": {
                "type": "object",
                "properties": FIELDS,
                "additionalProperties": False,
            },
            "credentials": "not retrieved",
            "scope": (
                "user"
                if "user:" + os.environ.get("USER", "")
                in values.get("connection.permissions", "")
                else "system/shared"
            ),
        }

    def call(self, verb, a):
        if verb == "snapshot":
            data = {}
            for key, argv in [
                (
                    "state",
                    ["nmcli", "-t", "-f", "STATE,CONNECTIVITY,NETWORKING", "general"],
                ),
                (
                    "devices",
                    ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"],
                ),
                ("addresses", ["ip", "-j", "address"]),
                ("routes", ["ip", "-j", "route"]),
            ]:
                try:
                    out = run(argv, check=False)
                    data[key] = (
                        json.loads(out["stdout"])
                        if key in ("addresses", "routes") and out["exit_code"] == 0
                        else out
                    )
                except Failure as e:
                    data[key] = e.reply()
            try:
                data["profiles"] = self.profiles()
            except Failure as e:
                data["profiles_error"] = e.reply()
            return result(data, "partial" if "profiles_error" in data else "ok")
        if verb == "connections":
            if a.get("cursor"):
                return self.app.page(a["cursor"], a.get("limit", 50), "network")
            out = run(["ss", "-H", "-t", "-u", "-a", "-n"], check=False)
            return self.app.paginate(
                "network",
                {
                    "entries": [
                        {"fields": line.split()} for line in out["stdout"].splitlines()
                    ],
                    "meaning": "Active and listening local TCP/UDP sockets; no remote scanning.",
                },
                a.get("limit", 50),
            )
        if verb == "profile_get":
            return result(self.get(self.resolve(a["profile_id"])))
        if verb == "profile_set":
            p = self.resolve(a["profile_id"])
            before = self.get(p)
            check_revision(a.get("expected_revision"), before["revision"])
            if before["scope"] != "user":
                handoff(
                    p["uuid"],
                    "Edit network profile",
                    "This is a shared/system profile.",
                    "Edit it in the connection manager or provide an existing user-owned profile.",
                    ["loa_network_profile_get"],
                )
            from jsonschema import Draft202012Validator

            if not Draft202012Validator(before["change_schema"]).is_valid(a["changes"]):
                raise Failure(
                    "invalid_settings",
                    "Changes do not match the advertised network settings schema.",
                )
            perms = run(
                ["nmcli", "-t", "-f", "PERMISSION,VALUE", "general", "permissions"]
            )["stdout"]
            if "org.freedesktop.NetworkManager.settings.modify.own:yes" not in perms:
                handoff(
                    p["uuid"],
                    "Save user network profile",
                    "NetworkManager requires additional authorization.",
                    "Save this profile in the connection manager.",
                )
            values = []
            for k, v in a["changes"].items():
                values.extend([k, "yes" if v is True else "no" if v is False else v])
            self.state.put("network_undo:" + p["uuid"], before)
            run(
                ["nmcli", "connection", "modify", "uuid", p["uuid"], *values],
                timeout=10,
            )
            after = self.get(p)
            return result(
                {
                    "before": before,
                    "after": after,
                    "verification_level": "saved_profile",
                    "activation_required": True,
                    "undo_values": {k: before["values"].get(k) for k in a["changes"]},
                }
            )
        if verb == "profile_activate":
            p = self.resolve(a["profile_id"])
            before = self.get(p)
            check_revision(a.get("expected_revision"), before["revision"])
            if os.environ.get("SSH_CONNECTION"):
                handoff(
                    p["uuid"],
                    "Activate network profile",
                    "This session may depend on the connection being changed.",
                    "Activate from a local session or independently supervised maintenance window.",
                    ["loa_network_profile_get"],
                )
            perms = run(
                ["nmcli", "-t", "-f", "PERMISSION,VALUE", "general", "permissions"]
            )["stdout"]
            if "org.freedesktop.NetworkManager.network-control:yes" not in perms:
                handoff(
                    p["uuid"],
                    "Activate connection",
                    "NetworkManager does not authorize this session directly.",
                    "Use the desktop connection manager; LOA will not trigger administrative authorization.",
                )
            prior = [e for e in self.profiles() if e["device"] and e["device"] != "--"]
            self.app.progress("activating", previous_profiles=prior)
            out = run(
                ["nmcli", "--wait", "30", "connection", "up", "uuid", p["uuid"]],
                timeout=35,
                check=False,
            )
            after = self.resolve(a["profile_id"])
            verified = bool(after["device"] and after["device"] != "--")
            if not verified or out["exit_code"]:
                return result(
                    {
                        "target": after,
                        "previous_profiles": prior,
                        "backend": out,
                        "verified": False,
                    },
                    "partial",
                    "Activation failed or is incomplete; previous profiles are recorded for recovery.",
                )
            return result(
                {
                    "profile": after,
                    "verified": True,
                    "verification_level": "NetworkManager active profile; internet reachability not inferred",
                }
            )
        if verb == "diagnose":
            return self.diagnose(a)
        raise Failure("unknown_tool", "Unknown network operation.")

    def diagnose(self, a):
        target = a["target"]
        parsed = urlsplit(target if "://" in target else "//" + target)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host or parsed.username or parsed.password:
            raise Failure(
                "invalid_endpoint",
                "Use a hostname or URL without embedded credentials.",
            )
        if parsed.scheme not in ("", "http", "https"):
            raise Failure("endpoint_scheme", "Use HTTP, HTTPS or a hostname.")
        checks = a.get(
            "checks",
            (
                ["dns", "tcp", "tls", "http"]
                if parsed.scheme == "https"
                else (
                    ["dns", "tcp", "http"]
                    if parsed.scheme == "http"
                    else ["dns", "tcp"]
                )
            ),
        )
        if set(checks) - {"dns", "tcp", "tls", "http"}:
            raise Failure("unsupported_check", "Supported checks: dns, tcp, tls, http.")
        rows = []
        addresses = []
        out = run(["getent", "ahosts", host], check=False, timeout=2)
        for line in out["stdout"].splitlines():
            if line.split() and line.split()[0] not in addresses:
                addresses.append(line.split()[0])
        rows.append(
            {
                "check": "dns",
                "ok": bool(addresses),
                "addresses": addresses,
                "requested_host": host,
            }
        )
        if addresses and any(k in checks for k in ("tcp", "tls", "http")):
            family = socket.AF_INET6 if ":" in addresses[0] else socket.AF_INET
            try:
                with socket.socket(family, socket.SOCK_STREAM) as sock:
                    sock.settimeout(2)
                    sock.connect((addresses[0], port))
                    rows.append(
                        {
                            "check": "tcp",
                            "ok": True,
                            "address": addresses[0],
                            "port": port,
                        }
                    )
                    stream = sock
                    if "tls" in checks or parsed.scheme == "https":
                        stream = ssl.create_default_context().wrap_socket(
                            sock, server_hostname=host
                        )
                        rows.append(
                            {
                                "check": "tls",
                                "ok": True,
                                "protocol": stream.version(),
                                "certificate_verified": True,
                            }
                        )
                    if "http" in checks:
                        path = parsed.path or "/"
                        if parsed.query:
                            path += "?" + parsed.query
                        if any(c in path + host for c in ("\r", "\n", "\0")):
                            raise Failure(
                                "endpoint_characters",
                                "Endpoint contains invalid HTTP characters.",
                            )
                        stream.sendall(
                            (
                                "HEAD "
                                + path
                                + " HTTP/1.1\r\nHost: "
                                + host
                                + "\r\nConnection: close\r\n\r\n"
                            ).encode("ascii")
                        )
                        header = b""
                        while b"\r\n\r\n" not in header and len(header) < 16384:
                            chunk = stream.recv(min(2048, 16384 - len(header)))
                            if not chunk:
                                break
                            header += chunk
                        first = header.split(b"\r\n", 1)[0].decode(errors="replace")
                        parts = first.split()
                        status = (
                            int(parts[1])
                            if len(parts) > 1 and parts[1].isdigit()
                            else None
                        )
                        rows.append(
                            {
                                "check": "http",
                                "status_code": status,
                                "ok": status is not None and status < 400,
                                "redirect_followed": False,
                            }
                        )
                    if stream is not sock:
                        stream.close()
            except (OSError, ssl.SSLError) as e:
                rows.append({"check": "connection", "ok": False, "error": str(e)})
        return result(
            {
                "target": target,
                "checks": rows,
                "scope": "Only the requested endpoint was probed.",
            }
        )
