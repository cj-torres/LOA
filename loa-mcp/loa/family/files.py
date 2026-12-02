"""Typed real-filesystem operations with revisions, streaming copies and recovery."""

import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import zipfile
import uuid
from .common import (
    Failure,
    check_revision,
    conflict,
    digest,
    result,
    revision,
    atomic,
    strict_keys,
)


class Files:
    def __init__(self, app):
        self.app = app
        self.policy = app.policy
        self.state = app.state

    def target(self, ref, write=False):
        return self.policy.target(ref["location"], ref.get("path", "."), write=write)

    def ref(self, path):
        p = Path(path).resolve()
        roots = [
            (k, Path(v["path"]))
            for k, v in self.policy.data["roots"].items()
            if p == Path(v["path"]) or Path(v["path"]) in p.parents
        ]
        if not roots:
            raise Failure("scope_denied", "Path is outside named locations.")
        k, base = max(roots, key=lambda x: len(str(x[1])))
        return {"location": k, "path": str(p.relative_to(base))}

    def legacy(self, name, args):
        if name == "workspace_patch" and "include_diff" in args:
            return self.app.workspace.files.patch(**args)
        out = self.app.workspace.call(name, args)
        if not out["ok"]:
            e = out["error"]
            raise Failure(
                e["code"],
                e.get("hint", "Operation failed."),
                (
                    "conflict"
                    if "CONFLICT" in e["code"]
                    else (
                        "needs_input"
                        if e["code"] == "USER_ACTION_REQUIRED"
                        else "failed"
                    )
                ),
                e.get("retry_safe", False),
            )
        return out["data"]

    def walk(self, ref, depth=64):
        root = self.target(ref)
        stack = [(root, 0)]
        seen = set()
        while stack:
            path, level = stack.pop()
            try:
                checked = self.target({"location": ref["location"], "path": str(path)})
                info = checked.stat()
                identity = (info.st_dev, info.st_ino)
                yield checked, info, None
                if (
                    stat.S_ISDIR(info.st_mode)
                    and level < depth
                    and identity not in seen
                ):
                    seen.add(identity)
                    with os.scandir(checked) as scan:
                        for entry in scan:
                            stack.append((Path(entry.path), level + 1))
            except (OSError, Exception) as e:
                if isinstance(e, GeneratorExit):
                    raise
                yield path, None, getattr(e, "code", type(e).__name__)

    def manifest(self, ref):
        root = self.target(ref)
        items = {}
        for p, st, error in self.walk(ref):
            if error:
                raise Failure(
                    "source_unreadable", f'Cannot read all of {ref["path"]}: {error}'
                )
            if not (p == root or root in p.parents):
                raise Failure(
                    "linked_tree_requires_selection",
                    "Select a linked directory separately for a recursive transfer.",
                )
            relative = str(p.relative_to(root))
            if stat.S_ISREG(st.st_mode):
                items[relative] = {
                    "type": "file",
                    "size": st.st_size,
                    "revision": revision(p),
                    "mode": stat.S_IMODE(st.st_mode),
                }
            elif stat.S_ISDIR(st.st_mode):
                items[relative] = {
                    "type": "directory",
                    "mode": stat.S_IMODE(st.st_mode),
                }
            else:
                raise Failure(
                    "special_file_unsupported",
                    "Transfers support regular files and directories.",
                )
        return items

    def call(self, verb, a):
        if verb == "stat":
            entries = []
            for ref in a["targets"]:
                try:
                    p = self.target(ref)
                    st = p.stat()
                    entries.append(
                        {
                            "target": ref,
                            "resolved_path": str(p),
                            "type": "directory" if p.is_dir() else "file",
                            "size": st.st_size,
                            "allocated_bytes": st.st_blocks * 512,
                            "nlink": st.st_nlink,
                            "device": st.st_dev,
                            "inode": st.st_ino,
                            "revision": revision(p),
                        }
                    )
                except Exception as e:
                    entries.append(
                        {"target": ref, "error": getattr(e, "code", type(e).__name__)}
                    )
            return result(
                {"entries": entries},
                "partial" if any("error" in e for e in entries) else "ok",
            )
        if verb == "list":
            search = self.app.adapter("search")
            if a.get("cursor", "").startswith("scan:"):
                try:
                    cursor = json.loads(base64.urlsafe_b64decode(a["cursor"][5:]))
                except Exception:
                    raise Failure(
                        "invalid_cursor",
                        "Use the returned directory cursor.",
                        "conflict",
                    )
                reply = search.next(
                    cursor["query_id"], cursor["after"], a.get("limit", 50)
                )
            elif a.get("cursor"):
                return self.app.page(a["cursor"], a.get("limit", 50), "files")
            else:
                query = search.create(
                    {
                        "locations": [a["location"]],
                        "path": a.get("path", "."),
                        "mode": "metadata",
                        "filters": {"include_generated": True},
                        "depth_limit": a.get("depth", 1),
                    }
                )
                reply = search.next(query, 0, a.get("limit", 50))
            data = reply["data"]
            data["entries"] = data.pop("matches")
            data["complete"] = data["coverage_complete"]
            if reply.get("continuation"):
                reply["continuation"]["owner"] = "files"
                reply["continuation"]["cursor"] = (
                    "scan:" + reply["continuation"]["cursor"]
                )
                data["cursor"] = reply["continuation"]["cursor"]
            return reply
        if verb == "read":
            entries = []
            for path in a["paths"]:
                try:
                    p = self.target({"location": a["location"], "path": path})
                    if not p.is_file():
                        raise Failure("not_regular_file", "Select a regular text file.")
                    if p.stat().st_size > self.policy.limits["file_bytes"]:
                        raise Failure(
                            "file_too_large",
                            "Use search or a format-specific inspector for this file; it exceeds the configured text-read limit.",
                        )
                    raw = p.read_bytes()
                    lines = raw.decode("utf-8").splitlines(keepends=True)
                    start = a.get("start_line", 1)
                    end = min(len(lines), start - 1 + min(a.get("max_lines", 200), 500))
                    item = {
                        "path": path,
                        "root": a["location"],
                        "text": "".join(lines[start - 1 : end]),
                        "start_line": start,
                        "end_line": end,
                        "next_line": end + 1 if end < len(lines) else None,
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    }
                    entries.append(item)
                except Exception as e:
                    entries.append(
                        {
                            "path": path,
                            "error": {
                                "code": getattr(e, "code", type(e).__name__),
                                "message": str(e)[:200],
                            },
                        }
                    )
            return result(
                {"files": entries},
                "partial" if any("error" in e for e in entries) else "ok",
            )
        if verb == "edit":
            raw, _ = self.app.workspace.files.blob(a["location"], a["path"])
            text = raw.decode("utf-8")
            check_revision(a.get("expected_revision"), hashlib.sha256(raw).hexdigest())
            for edit in a["edits"]:
                count = text.count(edit["old_text"])
                if count != edit.get("expected_occurrences", 1):
                    conflict(
                        "The expected text occurrence count changed; inspect before editing."
                    )
                text = text.replace(edit["old_text"], edit["new_text"], count)
            return self.wrap_undo(
                self.legacy(
                    "workspace_patch",
                    {
                        "root": a["location"],
                        "edits": [
                            {
                                "path": a["path"],
                                "expected_sha256": hashlib.sha256(raw).hexdigest(),
                                "content": text,
                            }
                        ],
                        "dry_run": a.get("preview", False),
                    },
                )
            )
        if verb == "create":
            ref = {"location": a["location"], "path": a["path"]}
            p = self.target(ref, True)
            if p.exists():
                conflict("The destination already exists.")
            if a.get("parents"):
                p.parent.mkdir(parents=True, exist_ok=True)
            if a["kind"] == "directory":
                p.mkdir()
                ident = str(uuid.uuid4())
                self.state.put(
                    "file_undo:" + ident,
                    {"kind": "directory", "target": ref, "revision": revision(p)},
                )
                return result(
                    {"created": [str(p)], "revision": revision(p), "undo_id": ident}
                )
            data = self.legacy(
                "workspace_patch",
                {
                    "root": a["location"],
                    "edits": [
                        {
                            "path": a["path"],
                            "content": a.get("content", ""),
                            "expected_sha256": None,
                        }
                    ],
                },
            )
            return self.wrap_undo(data)
        if verb == "transfer":
            return self.transfer(a)
        if verb == "trash":
            return self.trash(a)
        if verb == "restore":
            return self.restore(a)
        if verb == "undo":
            if self.state.get("file_undo:" + a["undo_id"]):
                return self.restore(a)
            return result(
                self.legacy("workspace_undo", {"transaction_id": a["undo_id"]})
            )
        if verb == "recover":
            if self.state.get("file_undo:" + a["transaction_id"]):
                if a["action"] == "inspect":
                    return result(self.state.get("file_undo:" + a["transaction_id"]))
                if a["action"] == "resume":
                    rec = self.state.get("file_undo:" + a["transaction_id"])
                    if rec["kind"] == "transfer":
                        return self.transfer(rec["arguments"], a["transaction_id"])
                    if rec["kind"] == "extract":
                        return self.extract(rec["arguments"], a["transaction_id"])
                    return result({"record": rec, "resume_required": False})
                return self.restore({"undo_id": a["transaction_id"]})
            if a["action"] == "inspect":
                return result(self.legacy("workspace_transactions", {}))
            if a["action"] == "rollback":
                return result(
                    self.legacy(
                        "workspace_undo", {"transaction_id": a["transaction_id"]}
                    )
                )
            return result(
                self.legacy(
                    "workspace_recover", {"transaction_id": a["transaction_id"]}
                )
            )
        if verb == "history":
            if a.get("cursor"):
                return self.app.page(a["cursor"], a.get("limit", 50), "files")
            with self.state.lock:
                rows = self.state.db.execute(
                    "SELECT key,value FROM kv WHERE key LIKE 'file_undo:%' ORDER BY rowid DESC LIMIT 200"
                ).fetchall()
            return self.app.paginate(
                "files",
                {
                    "entries": [
                        {"undo_id": k.split(":", 1)[1], **json.loads(v)}
                        for k, v in rows
                    ],
                    "legacy_transactions": self.legacy("workspace_transactions", {}),
                },
                a.get("limit", 50),
            )
        if verb.startswith("config_"):
            from .settings import Configurations

            return Configurations(self.app).call(verb[7:], a)
        if verb == "inspect":
            return self.inspect(a)
        if verb == "extract":
            return self.extract(a)
        if verb == "query":
            return self.query(a)
        raise Failure("unknown_tool", "Unknown file operation.")

    def wrap_undo(self, data):
        ident = data.get("transaction_id") or data.get("undo_id")
        if ident:
            data["undo"] = {"tool": "loa_files_undo", "arguments": {"undo_id": ident}}
        return result(data)

    def transfer(self, a, resume_id=None):
        saved = self.state.get("file_undo:" + resume_id) if resume_id else None
        if saved and saved["state"] in ("copied", "moved_source_retained_for_recovery"):
            return result(
                {
                    "verified": True,
                    "undo_id": resume_id,
                    "replayed": True,
                    "record": saved,
                }
            )
        source = self.target(a["source"], True if a["mode"] == "move" else False)
        destination = self.target(a["destination"], True)
        if source == destination or source in destination.parents:
            raise Failure(
                "invalid_destination",
                "Destination must be distinct and outside the source tree.",
            )
        check_revision(
            a.get("expected_revision") or a["source"].get("expected_revision"),
            revision(source),
        )
        if destination.exists() and not saved:
            if a.get("collision") == "skip":
                return result({"skipped": True, "reason": "destination_exists"})
            if a.get("collision") == "rename":
                for i in range(1, 10000):
                    p = destination.with_name(
                        destination.stem + f" ({i})" + destination.suffix
                    )
                    if not p.exists():
                        destination = p
                        break
            else:
                conflict("Destination exists; select skip or rename explicitly.")
        self.policy.target(a["destination"]["location"], str(destination), True)
        before = self.manifest(a["source"])
        ident = resume_id or self.app.operation_id or str(uuid.uuid4())
        if saved and before != saved["before"]:
            conflict(
                "Source changed since the interrupted transfer; preserve both copies."
            )
        staging = destination.parent / (".loa-transfer-" + ident)
        record = {
            "kind": "transfer",
            "source": str(source),
            "destination": str(destination),
            "source_ref": a["source"],
            "destination_ref": self.ref(destination),
            "mode": a["mode"],
            "before": before,
            "state": "copying",
            "stage": str(staging),
            "arguments": a,
        }
        if saved:
            record = saved
        self.state.put("file_undo:" + ident, record)
        self.app.progress(
            "copying", 0, sum(x.get("size", 0) for x in before.values()), "bytes"
        )
        count = 0
        committed = destination.exists() and saved is not None
        if committed and self.manifest(self.ref(destination)) != before:
            conflict("The committed destination changed; recovery preserves it.")
        for name, item in [] if committed else before.items():
            self.app.check_cancel()
            src = source if name == "." else source / name
            dst = staging if name == "." else staging / name
            if item["type"] == "directory":
                dst.mkdir(parents=True, exist_ok=True, mode=0o700)
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if revision(dst) != item["revision"]:
                with src.open("rb") as inp, dst.open("wb") as out:
                    while b := inp.read(1024 * 1024):
                        self.app.check_cancel()
                        out.write(b)
                        count += len(b)
                        self.app.progress("copying", count, None, "bytes")
                    out.flush()
                    os.fsync(out.fileno())
                os.chmod(dst, item["mode"])
                shutil.copystat(src, dst)
            if revision(dst) != item["revision"]:
                raise Failure(
                    "copy_verification_failed",
                    "Copied bytes do not match the source snapshot.",
                )
        if not committed:
            for name, item in reversed(list(before.items())):
                if item["type"] == "directory":
                    shutil.copystat(
                        source if name == "." else source / name,
                        staging if name == "." else staging / name,
                    )
        if self.manifest(a["source"]) != before:
            conflict(
                "Source changed during transfer; original and staged copy were preserved."
            )
        if destination.exists() and not committed:
            conflict("Destination appeared during transfer; staged copy retained.")
        # renameat2(NOREPLACE) avoids overwriting a concurrently created destination.
        if not committed:
            self.app.workspace.operations.rename(staging, destination)
        record["state"] = "destination_committed"
        self.state.put("file_undo:" + ident, record)
        if a["mode"] == "move":
            if self.manifest(a["source"]) != before:
                raise Failure(
                    "source_changed",
                    "Destination verified, but source changed; source retained.",
                    "partial",
                    data={
                        "destination": str(destination),
                        "source_retained": True,
                        "undo_id": ident,
                    },
                )
            hold = source.parent / (".loa-move-" + ident)
            record["hold"] = str(hold)
            self.state.put("file_undo:" + ident, record)
            self.app.workspace.operations.rename(source, hold)
            # Preserve the old copy until explicit recovery/retention cleanup; never claim reclaimed bytes.
            record["state"] = "moved_source_retained_for_recovery"
        else:
            record["state"] = "copied"
        self.state.put("file_undo:" + ident, record)
        return result(
            {
                "source": str(source),
                "destination": str(destination),
                "verified": True,
                "source_backup_retained": a["mode"] == "move",
                "undo_id": ident,
                "undo": {"tool": "loa_files_restore", "arguments": {"undo_id": ident}},
            }
        )

    def trash(self, a):
        ident = self.app.operation_id or digest(a)[:32]
        items = []
        for i, ref in enumerate(a["targets"]):
            self.app.check_cancel()
            try:
                src = self.target(ref, True)
                expected = a.get("expected_revisions", {})
                if not isinstance(expected, dict):
                    raise Failure(
                        "revision_map",
                        "expected_revisions maps location:path to revision.",
                    )
                check_revision(
                    ref.get("expected_revision")
                    or expected.get(ref["location"] + ":" + ref["path"]),
                    revision(src),
                )
                manifest = self.manifest(ref)
                dst = src.parent / (".loa-trash-" + ident + "-" + str(i))
                entry = {
                    "source": str(src),
                    "target": str(dst),
                    "ref": ref,
                    "manifest": manifest,
                    "state": "prepared",
                }
                items.append(entry)
                self.state.put("file_undo:" + ident, {"kind": "trash", "items": items})
                self.app.workspace.operations.rename(src, dst)
                entry["state"] = "trashed"
                self.state.put("file_undo:" + ident, {"kind": "trash", "items": items})
            except Exception as e:
                items.append({"ref": ref, "state": "failed", "error": str(e)})
        return result(
            {"items": items, "undo_id": ident},
            "partial" if any(x["state"] == "failed" for x in items) else "ok",
        )

    def restore(self, a):
        ident = a["undo_id"]
        rec = self.state.get("file_undo:" + ident)
        if not rec:
            return result(self.legacy("workspace_restore", {"operation_id": ident}))
        if rec.get("state") == "restored":
            return result({"restored": True, "replayed": True})
        if rec["kind"] == "trash":
            for item in rec["items"]:
                if item["state"] not in ("trashed", "prepared"):
                    continue
                dst = self.target(a.get("destination", item["ref"]), True)
                src = self.policy.target(item["ref"]["location"], item["target"], True)
                if not src.exists() and dst.exists():
                    item["state"] = "restored"
                    continue
                if dst.exists():
                    conflict("Restore would overwrite a later file.")
                self.app.workspace.operations.rename(src, dst)
                item["state"] = "restored"
                self.state.put("file_undo:" + ident, rec)
        elif rec["kind"] == "directory":
            p = self.target(rec["target"], True)
            if p.exists():
                if any(p.iterdir()):
                    conflict("Created directory contains later files; preserve it.")
                p.rmdir()
        elif rec["kind"] == "extract":
            for item in rec["items"]:
                if item.get("state") != "committed":
                    continue
                p = self.target(item["target"], True)
                if p.exists():
                    check_revision(item["revision"], revision(p))
                    self.app.workspace.operations.rename(
                        p,
                        p.with_name(
                            ".loa-trash-undo-"
                            + ident
                            + "-"
                            + str(rec["items"].index(item))
                        ),
                    )
                item["state"] = "restored"
                self.state.put("file_undo:" + ident, rec)
        else:
            dest = self.target(rec["destination_ref"], True)
            source = self.target(a.get("destination", rec["source_ref"]), True)
            if rec["mode"] == "copy" or (rec["state"] == "copying" and source.exists()):
                if dest.exists():
                    if self.manifest(rec["destination_ref"]) != rec["before"]:
                        conflict("Copied destination changed; preserve it.")
                    trash = dest.parent / (".loa-trash-undo-" + ident)
                    self.app.workspace.operations.rename(dest, trash)
                    rec["retained_copy"] = str(trash)
            else:
                if source.exists():
                    conflict("Source path is occupied; preserve the newer contents.")
                hold = Path(rec.get("hold", ""))
                if not hold.is_absolute() or not hold.exists():
                    raise Failure(
                        "recovery_required",
                        "Inspect the transfer record; its source backup is unavailable.",
                        "needs_input",
                    )
                self.policy.target(rec["source_ref"]["location"], str(hold), True)
                self.app.workspace.operations.rename(hold, source)
                if dest.exists():
                    if self.manifest(rec["destination_ref"]) == rec["before"]:
                        retained = dest.parent / (".loa-trash-undo-" + ident)
                        self.app.workspace.operations.rename(dest, retained)
                        rec["retained_copy"] = str(retained)
                    else:
                        rec["destination_preserved"] = "changed since copy"
        rec["state"] = "restored"
        self.state.put("file_undo:" + ident, rec)
        return result({"restored": True, "record": rec})

    def inspect(self, a):
        p = self.target(a["target"])
        kind = a.get("kind", "auto")
        if kind == "database" or p.suffix in (".sqlite", ".sqlite3", ".db"):
            return self.query(
                {
                    "target": a["target"],
                    "query": "SELECT name,type,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name",
                    "limit": 100,
                }
            )
        if kind == "archive" or zipfile.is_zipfile(p) or tarfile.is_tarfile(p):
            if zipfile.is_zipfile(p):
                with zipfile.ZipFile(p) as z:
                    entries = [
                        {
                            "name": i.filename,
                            "size": i.file_size,
                            "compressed_bytes": i.compress_size,
                        }
                        for i in z.infolist()
                    ]
            else:
                with tarfile.open(p) as z:
                    entries = [
                        {
                            "name": i.name,
                            "size": i.size,
                            "type": "file" if i.isfile() else "other",
                        }
                        for i in z
                    ]
            return self.app.paginate(
                "files", {"entries": entries, "format": "archive"}, 50
            )
        return result(
            self.legacy(
                "workspace_inspect",
                {
                    "root": a["target"]["location"],
                    "path": a["target"]["path"],
                    "page": a.get("page", 1),
                },
            )
        )

    def extract(self, a, resume_id=None):
        src = self.target(a["archive"])
        dest = self.target(a["destination"], True)
        if not dest.is_dir():
            raise Failure(
                "destination_missing", "Choose an existing destination directory."
            )
        ident = resume_id or self.app.operation_id or str(uuid.uuid4())
        key = "file_undo:" + ident
        saved = self.state.get(key)
        rec = saved or {
            "kind": "extract",
            "arguments": a,
            "archive_revision": revision(src),
            "items": [],
            "state": "preparing",
        }
        check_revision(rec["archive_revision"], revision(src))
        iszip = zipfile.is_zipfile(src)
        with zipfile.ZipFile(src) if iszip else tarfile.open(src) as archive:
            selected = []
            names = set()
            for name in a["members"]:
                relative = Path(name)
                if relative.is_absolute() or ".." in relative.parts:
                    raise Failure(
                        "archive_path_denied", "Archive member escapes the destination."
                    )
                p = self.policy.target(
                    a["destination"]["location"], str(dest / relative), True
                )
                if p == dest or dest not in p.parents:
                    raise Failure(
                        "archive_path_denied",
                        "Member must be a file inside the destination.",
                    )
                if str(p) in names:
                    raise Failure(
                        "duplicate_member", "Select each destination only once."
                    )
                names.add(str(p))
                info = archive.getinfo(name) if iszip else archive.getmember(name)
                regular = (
                    not info.is_dir() and not stat.S_ISLNK(info.external_attr >> 16)
                    if iszip
                    else info.isfile()
                )
                if not regular:
                    raise Failure(
                        "archive_member_unsupported",
                        "Select regular file members; links are not extracted.",
                    )
                size = info.file_size if iszip else info.size
                if size > 4 * 1024**3:
                    raise Failure(
                        "archive_member_limit", "A member exceeds the 4 GiB limit."
                    )
                previous = next((x for x in rec["items"] if x["name"] == name), None)
                if p.exists() and not (
                    previous
                    and previous.get("state") == "committed"
                    and revision(p) == previous.get("revision")
                ):
                    conflict("Archive destination exists or changed: " + name)
                selected.append((name, p, info, size, previous))
            self.state.put(key, rec)
            for name, p, info, size, previous in selected:
                self.app.check_cancel()
                if previous and previous.get("state") == "committed":
                    continue
                p.parent.mkdir(parents=True, exist_ok=True)
                stage = p.with_name(
                    ".loa-extract-" + ident + "-" + str(len(rec["items"]))
                )
                item = previous or {
                    "name": name,
                    "target": self.ref(p),
                    "stage": str(stage),
                    "state": "copying",
                }
                if not previous:
                    rec["items"].append(item)
                else:
                    stage = Path(item["stage"])
                self.state.put(key, rec)
                with (
                    archive.open(info) if iszip else archive.extractfile(info)
                ) as inp, stage.open("wb") as out:
                    count = 0
                    while chunk := inp.read(1024 * 1024):
                        self.app.check_cancel()
                        count += len(chunk)
                        if count > size:
                            raise Failure(
                                "archive_size_mismatch",
                                "Member exceeds its declared size.",
                            )
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
                if count != size:
                    raise Failure(
                        "archive_size_mismatch", "Member was shorter than declared."
                    )
                item["revision"] = revision(stage)
                item["state"] = "prepared"
                self.state.put(key, rec)
                self.app.workspace.operations.rename(stage, p)
                item["state"] = "committed"
                self.state.put(key, rec)
        rec["state"] = "extracted"
        self.state.put(key, rec)
        return result(
            {
                "created": [x["target"] for x in rec["items"]],
                "verified": True,
                "undo_id": ident,
                "transaction_id": ident,
                "verification": "archive integrity, exact byte count and persisted SHA-256",
            }
        )

    def query(self, a):
        from urllib.parse import quote

        path = self.target(a["target"])
        db = sqlite3.connect("file:" + quote(str(path)) + "?mode=ro", uri=True)
        import time

        end = time.monotonic() + 2
        try:
            db.enable_load_extension(False)
            db.execute("PRAGMA query_only=ON")
            db.set_progress_handler(lambda: int(time.monotonic() > end), 1000)
            allowed = {
                sqlite3.SQLITE_SELECT,
                sqlite3.SQLITE_READ,
                sqlite3.SQLITE_RECURSIVE,
            }
            safe_functions = {
                "count",
                "sum",
                "avg",
                "min",
                "max",
                "length",
                "lower",
                "upper",
                "coalesce",
                "ifnull",
                "round",
                "abs",
                "substr",
                "substring",
                "date",
                "datetime",
                "strftime",
                "typeof",
                "json_extract",
                "json_valid",
                "json_type",
                "group_concat",
                "replace",
                "trim",
                "ltrim",
                "rtrim",
                "hex",
                "quote",
                "total",
            }

            def authorize(code, x, y, db_name, trigger):
                if code in allowed:
                    return sqlite3.SQLITE_OK
                if (
                    code == sqlite3.SQLITE_FUNCTION
                    and (y or x or "").lower() in safe_functions
                ):
                    return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY

            db.set_authorizer(authorize)
            cur = db.execute(a["query"], a.get("parameters", {}))
            rows = cur.fetchmany(a.get("limit", 50) + 1)
            return result(
                {
                    "columns": [d[0] for d in cur.description or []],
                    "rows": [
                        [
                            (
                                {"base64": base64.b64encode(v).decode()}
                                if isinstance(v, bytes)
                                else v
                            )
                            for v in row
                        ]
                        for row in rows[: a.get("limit", 50)]
                    ],
                    "truncated": len(rows) > a.get("limit", 50),
                    "read_only": True,
                }
            )
        except sqlite3.Error as e:
            raise Failure("query_rejected", str(e))
        finally:
            db.close()
