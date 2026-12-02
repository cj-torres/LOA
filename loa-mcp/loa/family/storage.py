"""Drive identity, accurate usage accounting and selected recoverable cleanup."""

import json
import os
from pathlib import Path
import shutil
import stat
from .common import *


class Storage:
    def __init__(self, app):
        self.app = app
        self.state = app.state

    def volumes(self):
        out = run(
            [
                "lsblk",
                "--json",
                "--bytes",
                "--output",
                "NAME,PATH,TYPE,SIZE,FSTYPE,UUID,MOUNTPOINTS,MODEL,SERIAL,MAJ:MIN,RO,RM",
            ],
            cap=200000,
        )
        tree = json.loads(out["stdout"])
        entries = []

        def visit(node):
            mounts = [m for m in node.get("mountpoints", []) if m]
            identity = {
                k: node.get(k) for k in ("path", "uuid", "serial", "maj:min", "size")
            }
            try:
                identity["attachment_ctime_ns"] = (
                    Path("/sys/dev/block/" + node["maj:min"]).stat().st_ctime_ns
                )
            except OSError:
                identity["attachment_ctime_ns"] = None
            data = {k: v for k, v in node.items() if k != "children"}
            key = self.state.reference("volume", identity, data)
            entry = {"volume_id": key, **data}
            entry["capacity"] = []
            for mount in mounts:
                try:
                    s = os.statvfs(mount)
                    entry["capacity"].append(
                        {
                            "mount": mount,
                            "capacity_bytes": s.f_blocks * s.f_frsize,
                            "available_bytes": s.f_bavail * s.f_frsize,
                            "free_bytes": s.f_bfree * s.f_frsize,
                            "inodes_free": s.f_favail,
                        }
                    )
                except OSError as e:
                    entry["capacity"].append(
                        {"mount": mount, "error": type(e).__name__}
                    )
            entries.append(entry)
            for child in node.get("children", []):
                visit(child)

        for n in tree["blockdevices"]:
            visit(n)
        return entries

    def resolve(self, ident):
        old = self.state.resolve(ident, "volume")
        for entry in self.volumes():
            if entry["volume_id"] == ident:
                return entry
        conflict("The selected device was removed or its attachment identity changed.")

    def call(self, verb, a):
        if verb == "volumes":
            return result({"volumes": self.volumes()})
        if verb == "usage":
            files = self.app.adapter("files")
            root = files.target(a["target"])
            seen = set()
            total = 0
            apparent = 0
            count = 0
            errors = []
            groups = {}
            depth = a.get("depth", 1)
            for p, st, error in files.walk(a["target"]):
                self.app.check_cancel()
                if error:
                    errors.append({"path": str(p), "error": error})
                    continue
                count += 1
                apparent += st.st_size if stat.S_ISREG(st.st_mode) else 0
                identity = (st.st_dev, st.st_ino)
                allocated = 0 if identity in seen else st.st_blocks * 512
                seen.add(identity)
                total += allocated
                try:
                    parts = p.relative_to(root).parts
                    group = "/".join(parts[: max(1, depth)]) or "."
                except ValueError:
                    group = "authorized linked targets"
                groups[group] = groups.get(group, 0) + allocated
                self.app.progress("scanning", count, None, "paths")
            previous = self.state.get("usage:" + str(root))
            current = {
                "observed_at": now(),
                "allocated_bytes": total,
                "apparent_bytes": apparent,
                "paths": count,
            }
            self.state.put("usage:" + str(root), current)
            return result(
                {
                    **current,
                    "target": a["target"],
                    "largest": [
                        {"path": p, "allocated_bytes": n}
                        for p, n in sorted(
                            groups.items(), key=lambda x: x[1], reverse=True
                        )[:200]
                    ],
                    "hardlinks_counted_once": True,
                    "shared_extent_accounting": "unknown; filesystem block counts can include shared reflink extents",
                    "previous_observation": previous,
                    "growth_bytes": (
                        total - previous["allocated_bytes"] if previous else None
                    ),
                    "skipped": errors[:100],
                    "skipped_count": len(errors),
                },
                "partial" if errors else "ok",
            )
        if verb == "health":
            v = self.resolve(a["volume_id"])
            data = {
                "volume": v,
                "smart": {"available": False, "reason": "No accessible SMART adapter"},
                "holders": self.holders(v),
            }
            if shutil.which("smartctl"):
                out = run(["smartctl", "-j", "-H", v["path"]], check=False, timeout=3)
                try:
                    data["smart"] = json.loads(out["stdout"])
                except ValueError:
                    data["smart"] = {
                        "available": False,
                        "reason": out["stderr"]
                        or "SMART requires device access from its owner.",
                    }
            return result(data)
        if verb == "attach":
            v = self.resolve(a["volume_id"])
            mode = a["mode"]
            if mode in ("unmount", "eject"):
                holders = self.holders(v)
                if holders:
                    raise Failure(
                        "device_busy",
                        "Processes hold files on the selected volume; close them before detaching.",
                        "needs_input",
                        data={"holders": holders},
                    )
            command = "power-off" if mode == "eject" else mode
            out = run(
                [
                    "udisksctl",
                    command,
                    "--no-user-interaction",
                    "--block-device",
                    v["path"],
                ],
                timeout=30,
                check=False,
            )
            if out["exit_code"]:
                handoff(
                    v["path"],
                    mode,
                    out["stderr"]
                    or "The session cannot perform this device operation.",
                    "Use the disk manager for this exact device; LOA will not prompt for administrator access.",
                    ["loa_storage_health"],
                )
            after = self.volumes()
            still = next(
                (
                    x
                    for x in after
                    if x.get("uuid") == v.get("uuid") and x["path"] == v["path"]
                ),
                None,
            )
            verified = (
                bool(still and any(still.get("mountpoints") or []))
                if mode == "mount"
                else not still or not any(still.get("mountpoints") or [])
            )
            return result(
                {"before": v, "after": still, "mode": mode, "verified": verified},
                "ok" if verified else "partial",
            )
        if verb == "cleanup_plan":
            entries = []
            files = self.app.adapter("files")
            for ref in a.get("targets", []):
                p = files.target(ref, True)
                if any(
                    x in ("loa-vector", "qdrant", "models", "backups", ".git")
                    for x in p.parts
                ) or p.suffix in (".db", ".sqlite", ".sqlite3"):
                    raise Failure(
                        "owner_cleanup_required",
                        "Database, model, repository and backup storage must be managed by its owner.",
                        "needs_input",
                    )
                manifest = files.manifest(ref)
                if any(
                    Path(name).suffix in (".db", ".sqlite", ".sqlite3")
                    or any(
                        part in ("qdrant", "models", "backups", ".git")
                        for part in Path(name).parts
                    )
                    for name in manifest
                ):
                    raise Failure(
                        "owner_cleanup_required",
                        "Selected contents include database, model, repository or backup data; choose the owning service.",
                        "needs_input",
                    )
                entries.append(
                    {
                        "target": ref,
                        "revision": revision(p),
                        "manifest": manifest,
                        "bytes": sum(x.get("size", 0) for x in manifest.values()),
                    }
                )
            if not entries:
                raise Failure(
                    "explicit_targets_required",
                    "Select exact cleanup targets; a generic category does not authorize broad deletion.",
                )
            return result(
                self.state.plan(
                    "storage",
                    {
                        "entries": entries,
                        "mode": "recoverable_trash",
                        "immediate_reclaimed_bytes": 0,
                        "note": "Trash retains bytes until explicitly managed by the user; no permanent deletion is implied.",
                    },
                )
            )
        if verb == "cleanup_apply":
            p = self.state.get_plan(a["plan_id"], "storage", a.get("expected_revision"))
            files = self.app.adapter("files")
            for e in p["entries"]:
                check_revision(e["revision"], revision(files.target(e["target"])))
                if files.manifest(e["target"]) != e["manifest"]:
                    conflict("Cleanup contents changed after planning.")
            return files.trash({"targets": [e["target"] for e in p["entries"]]})
        raise Failure("unknown_tool", "Unknown storage operation.")

    def holders(self, volume):
        mounts = [Path(p) for p in volume.get("mountpoints", []) if p]
        holders = []
        for p in Path("/proc").iterdir():
            if not p.name.isdecimal():
                continue
            try:
                if p.stat().st_uid != os.getuid():
                    continue
                found = []
                for fd in (p / "fd").iterdir():
                    try:
                        target = Path(os.readlink(fd))
                    except OSError:
                        continue
                    if any(target == m or m in target.parents for m in mounts):
                        found.append(str(target))
                    if len(found) >= 5:
                        break
                if found:
                    holders.append(
                        {"identity": process_identity(int(p.name)), "paths": found}
                    )
            except OSError:
                continue
            if len(holders) >= 100:
                break
        return holders
