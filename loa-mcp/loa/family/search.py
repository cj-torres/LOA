"""Resumable lexical/name/metadata scans. No inference or vector dependency."""

import fnmatch
import base64
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import uuid
from ..core import Denied
from .common import *

GENERATED = {".git", "__pycache__", "node_modules", ".cache"}
INDEX_PAGE_SIZE = 4096


def matching_names(names, query, case, regex):
    """Apply the same bounded ripgrep expression to a batch of NUL-delimited names."""
    if not query:
        return set(names)
    if regex:
        records = "\0".join(names) + "\0"
        args = ["rg", "--no-config", "--null-data", "--text", "--color=never"]
        if not case:
            args.append("-i")
        out = run(
            [*args, "-e", query], check=False, timeout=2,
            cap=max(4000, len(records.encode())), input_text=records,
        )
        if out["timeout"] or out["truncated"] or out["exit_code"] not in (0, 1):
            raise Failure("regex_failed", out["stderr"] or "Filename regex execution failed.")
        return set(out["stdout"].split("\0")[:-1])
    needle = query if case else query.casefold()
    matches = set()
    for name in names:
        text = name if case else name.casefold()
        if needle in text or fnmatch.fnmatch(text, needle):
            matches.add(name)
    return matches


def visible_below(path, root):
    """An index hit must still be discoverable by listing from this search root."""
    if not path.is_relative_to(root):
        return False
    while path != root:
        path = path.parent
        if not os.access(path, os.R_OK | os.X_OK):
            return False
    return True


class Search:
    def __init__(self, app):
        self.app = app
        self.state = app.state
        self.files = app.adapter("files")

    def connect(self, qid):
        if not re.fullmatch(r"[0-9a-f-]{36}", qid):
            raise Failure("invalid_query", "Invalid query identity.")
        path = self.state.path / "search" / qid
        if not path.exists():
            raise Failure("query_not_found", "Start a new search.", "conflict")
        db = sqlite3.connect(path / "scan.sqlite")
        db.row_factory = sqlite3.Row
        return db

    def create(self, a):
        a = dict(a)
        a.setdefault(
            "case_sensitive", self.state.get("preferences", {}).get("search_case_sensitive", True)
        )
        names = a.get("mode") in ("name", "metadata")
        if names and a.get("regex"):
            matching_names([""], a.get("query"), a["case_sensitive"], True)
        qid = str(uuid.uuid4())
        folder = self.state.path / "search" / qid
        folder.mkdir(parents=True, mode=0o700)
        db = sqlite3.connect(folder / "scan.sqlite")
        db.executescript(
            """PRAGMA journal_mode=WAL;
        CREATE TABLE state(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE pending(location TEXT,path TEXT,offset INTEGER DEFAULT 0,line INTEGER DEFAULT 0,PRIMARY KEY(location,path));
        CREATE TABLE seen(dev INTEGER,inode INTEGER,PRIMARY KEY(dev,inode));
        CREATE TABLE matches(id INTEGER PRIMARY KEY AUTOINCREMENT,payload TEXT);
        CREATE TABLE skipped(id INTEGER PRIMARY KEY AUTOINCREMENT,path TEXT,reason TEXT);
        """
        )
        query = {
            **a,
            "locations": a.get("locations", list(self.app.policy.data["roots"])),
        }
        db.execute("INSERT INTO state VALUES(?,?)", ("query", canonical(query)))
        db.execute(
            "INSERT INTO state VALUES(?,?)",
            ("scope", digest(self.app.policy.data["roots"])),
        )
        db.execute("INSERT INTO state VALUES(?,?)", ("created", str(time.time())))
        try:
            indexes = {}
            for location in query["locations"]:
                target = self.app.policy.target(location, a.get("path", "."))
                db.execute(
                    "INSERT OR IGNORE INTO pending(location,path) VALUES(?,?)",
                    (location, str(target)),
                )
                # Directory listings have their own live, depth-bounded contract.
                if names and "depth_limit" not in a and a.get("use_index", True):
                    index = self.seed_index(db, a, location, target)
                    if index:
                        indexes[location] = index
            if indexes:
                db.execute("INSERT INTO state VALUES('indexes',?)", (canonical(indexes),))
            db.commit()
        finally:
            db.close()
        return qid

    def seed_index(self, db, a, location, target):
        record = self.state.get("lexical_index:" + location)
        if not record or not record.get("available"):
            return None
        # Old indexes have no policy fingerprint. Check scope and every hit under
        # today's policy; the live traversal covers changes and unindexed paths.
        if record.get("scope", self.app.policy.hash) != self.app.policy.hash:
            return None
        paths = []
        for path in record["paths"]:
            try:
                root = self.app.policy.target(location, path)
            except (OSError, ValueError, Denied):
                continue
            if root.is_relative_to(target) or target.is_relative_to(root):
                paths.append(path)
        if not paths:
            return None
        db.execute("CREATE TABLE IF NOT EXISTS candidates(location TEXT,path TEXT,PRIMARY KEY(location,path))")
        db.execute("CREATE TABLE IF NOT EXISTS reported(location TEXT,path TEXT,PRIMARY KEY(location,path))")
        db.execute("CREATE TABLE IF NOT EXISTS index_scans(location TEXT PRIMARY KEY,root TEXT,after TEXT,generation TEXT)")
        if record.get("format") == "sqlite_paths":
            db.execute(
                "INSERT OR IGNORE INTO index_scans VALUES(?,?,?,?)",
                (location, str(target), "", record["generation"]),
            )
        else:
            # Compatibility with the list stored by 0.6.0 before SQLite path indexes.
            entries = self.state.get("lexical_index_data:" + location)
            if not isinstance(entries, list) or self.state.get("lexical_index:" + location) != record:
                return None
            for start in range(0, len(entries), INDEX_PAGE_SIZE):
                batch = [item["path"] for item in entries[start:start + INDEX_PAGE_SIZE]]
                self.queue_candidates(db, a, location, str(target), batch)
        return {
            "generation": record["generation"],
            "observed_at": record["observed_at"],
            "paths": paths,
            "skipped_count": record.get("skipped_count"),
        }

    def queue_candidates(self, db, a, location, root, paths):
        prefix = root.rstrip("/") + "/"
        include_generated = a.get("filters", {}).get("include_generated")
        selected = []
        for path in paths:
            if path != root and not path.startswith(prefix):
                continue
            if not include_generated and GENERATED.intersection(path[len(prefix):].split("/")):
                continue
            selected.append(path)
        if not selected:
            return
        names = [os.path.basename(path) for path in selected]
        matches = matching_names(names, a.get("query"), a["case_sensitive"], a.get("regex"))
        db.executemany(
            "INSERT OR IGNORE INTO candidates VALUES(?,?)",
            ((location, path) for path, name in zip(selected, names) if name in matches),
        )

    def read_index_page(self, db, a, scan):
        """Advance one path range. A concurrent refresh leaves the live scan in charge."""
        location, root, after, generation = scan
        with self.state.lock:
            # One statement ties path rows to their published generation.
            # '/' sorts immediately before '0' in SQLite's binary collation.
            # Trim exact-name siblings from that range in queue_candidates.
            upper = root.rstrip("/") + "0"
            rows = self.state.db.execute(
                """SELECT path FROM lexical_paths JOIN kv ON key=?
                   WHERE json_extract(value,'$.generation')=? AND location=?
                     AND path>=? AND path<? AND path>? ORDER BY path LIMIT ?""",
                ("lexical_index:" + location, generation, location, root, upper, after, INDEX_PAGE_SIZE),
            ).fetchall()
        if len(rows) < INDEX_PAGE_SIZE:
            db.execute("DELETE FROM index_scans WHERE location=?", (location,))
        else:
            db.execute("UPDATE index_scans SET after=? WHERE location=?", (rows[-1][0], location))
        self.queue_candidates(db, a, location, root, [r[0] for r in rows])

    def call(self, verb, a):
        if verb == "find":
            qid = self.create(a)
            return self.next(qid, 0, a.get("limit", 50))
        if verb == "next":
            if not a.get("cursor"):
                return self.next(a["query_id"], 0, a.get("limit", 50))
            try:
                cursor = json.loads(base64.urlsafe_b64decode(a["cursor"]))
            except Exception:
                raise Failure(
                    "invalid_cursor",
                    "Use the search cursor returned with this query.",
                    "conflict",
                )
            if cursor["query_id"] != a["query_id"]:
                conflict("Cursor belongs to a different query.")
            return self.next(a["query_id"], cursor["after"], a.get("limit", 50))
        if verb == "cancel":
            db = self.connect(a["query_id"])
            try:
                db.execute("INSERT OR REPLACE INTO state VALUES('cancelled','true')")
                db.execute("DELETE FROM pending")
                if db.execute("SELECT 1 FROM state WHERE key='indexes'").fetchone():
                    db.execute("DELETE FROM candidates")
                    db.execute("DELETE FROM index_scans")
                db.commit()
            finally:
                db.close()
            return result(
                {
                    "query_id": a["query_id"],
                    "cancelled": True,
                    "scan_complete": False,
                    "workers_running": 0,
                },
                "cancelled",
                "Search cancelled.",
            )
        if verb == "index_status":
            return result(
                self.state.get(
                    "lexical_index:" + a.get("location", ""),
                    {
                        "available": False,
                        "reason": "No optional lexical index built; direct search is available.",
                    },
                )
            )
        if verb == "index_refresh":
            location = a["location"]
            entries = set()
            skipped = 0
            for root in a.get("paths", ["."]):
                for p, st, error in self.files.walk(
                    {"location": location, "path": root}, depth=float("inf")
                ):
                    self.app.check_cancel()
                    if st:
                        entries.add(str(p))
                    else:
                        skipped += 1
                    self.app.progress("indexing", len(entries), None, "paths")
            record = {
                "available": True,
                "generation": str(uuid.uuid4()),
                "location": location,
                "count": len(entries),
                "observed_at": now(),
                "kind": "metadata",
                "format": "sqlite_paths",
                "paths": a.get("paths", ["."]),
                "scope": self.app.policy.hash,
                "skipped_count": skipped,
            }
            # Readers must see entries from the generation they report.
            self.app.check_cancel()
            with self.state.lock, self.state.db:
                self.state.db.execute(
                    "CREATE TABLE IF NOT EXISTS lexical_paths(location TEXT,path TEXT,PRIMARY KEY(location,path)) WITHOUT ROWID"
                )
                self.state.db.execute("DELETE FROM lexical_paths WHERE location=?", (location,))
                self.state.db.executemany(
                    "INSERT OR IGNORE INTO lexical_paths VALUES(?,?)",
                    ((location, path) for path in entries),
                )
                self.state.db.execute(
                    "INSERT OR REPLACE INTO kv VALUES(?,?)", ("lexical_index:" + location, canonical(record))
                )
                self.state.db.execute("DELETE FROM kv WHERE key=?", ("lexical_index_data:" + location,))
            return result(record, "partial" if skipped else "ok")
        raise Failure("unknown_tool", "Unknown lexical search operation.")

    def scan_batch(self, db, a, indexes, end):
        names = a.get("mode") in ("name", "metadata")
        candidates = []
        if indexes:
            candidates = db.execute("SELECT rowid,* FROM candidates LIMIT 256").fetchall()
            if not candidates:
                scan = db.execute("SELECT * FROM index_scans LIMIT 1").fetchone()
                if scan:
                    self.read_index_page(db, a, scan)
                    return True
        rows = candidates or db.execute(
            "SELECT rowid,* FROM pending LIMIT ?", (256 if names else 1,)
        ).fetchall()
        if not rows:
            return False
        found = []
        for row in rows:
            if candidates:
                db.execute("DELETE FROM candidates WHERE rowid=?", (row["rowid"],))
            try:
                self.step(db, a, row, found, indexed=bool(candidates))
            except Exception as e:
                # Obsolete index entries are only hints; the live pass
                # records coverage failures for paths it actually visits.
                if not candidates:
                    db.execute(
                        "INSERT INTO skipped(path,reason) VALUES(?,?)",
                        (row["path"], getattr(e, "code", type(e).__name__)),
                    )
                    db.execute("DELETE FROM pending WHERE rowid=?", (row["rowid"],))
            if time.monotonic() >= end:
                break
        if found:
            basenames = [Path(entry["path"]).name for entry in found]
            selected = set(basenames) if candidates else matching_names(
                basenames, a.get("query"), a["case_sensitive"], a.get("regex")
            )
            for entry, name in zip(found, basenames):
                if name not in selected:
                    continue
                if indexes:
                    inserted = db.execute(
                        "INSERT OR IGNORE INTO reported VALUES(?,?)", (entry["location"], entry["path"])
                    ).rowcount
                    if not inserted:
                        continue
                db.execute("INSERT INTO matches(payload) VALUES(?)", (canonical(entry),))
        return True

    def next(self, qid, after, limit):
        db = self.connect(qid)
        end = time.monotonic() + 0.5
        try:
            # Two clients may resume the same cursor. Serialize scan progress
            # so either reader can replay the matches at its own offset.
            db.execute("BEGIN IMMEDIATE")
            meta = {r["key"]: r["value"] for r in db.execute("SELECT * FROM state")}
            a = json.loads(meta["query"])
            if meta["scope"] != digest(self.app.policy.data["roots"]):
                conflict("Search scope changed; start a fresh query.")
            if float(meta["created"]) < time.time() - 86400:
                conflict("Search cursor expired; start a new query.")
            cancelled = meta.get("cancelled") == "true"
            indexes = json.loads(meta.get("indexes", "{}"))
            if "case_sensitive" not in a:
                a["case_sensitive"] = self.state.get("preferences", {}).get("search_case_sensitive", True)
            while not cancelled and time.monotonic() < end:
                if (
                    db.execute(
                        "SELECT count(*) FROM matches WHERE id>?", (after,)
                    ).fetchone()[0]
                    >= limit
                ):
                    break
                if not self.scan_batch(db, a, indexes, end):
                    break
            db.commit()
            rows = db.execute(
                "SELECT id,payload FROM matches WHERE id>? ORDER BY id LIMIT ?",
                (after, limit),
            ).fetchall()
            entries = []
            last = after
            for row in rows:
                entry = json.loads(row["payload"])
                last = row["id"]
                try:
                    p = self.app.policy.target(entry["location"], entry["path"])
                    if entry.get("source") == "index":
                        root = self.app.policy.target(entry["location"], a.get("path", "."))
                        if str(p) != entry["path"] or not visible_below(p, root):
                            continue
                    st = p.stat()
                    entry["freshness"] = (
                        "unchanged"
                        if st.st_mtime_ns == entry["mtime_ns"]
                        else "changed_since_match"
                    )
                    if entry["freshness"] == "changed_since_match":
                        entry.pop("text", None)
                        entry.pop("context", None)
                        entry["cached_content_withheld"] = True
                    entries.append(entry)
                except Exception:
                    continue
            pending = db.execute("SELECT count(*) FROM pending").fetchone()[0]
            if indexes:
                pending += db.execute("SELECT count(*) FROM candidates").fetchone()[0]
            more = db.execute(
                "SELECT count(*) FROM matches WHERE id>?", (last,)
            ).fetchone()[0]
            skipped = [
                dict(r)
                for r in db.execute(
                    "SELECT path,reason FROM skipped ORDER BY id DESC LIMIT 20"
                )
            ]
            skip_count = db.execute("SELECT count(*) FROM skipped").fetchone()[0]
            complete = not pending and not cancelled
            cursor = base64.urlsafe_b64encode(
                canonical({"query_id": qid, "after": last}).encode()
            ).decode()
            return result(
                {
                    "query_id": qid,
                    **({"index": indexes} if indexes else {}),
                    "matches": entries,
                    "scan_complete": complete,
                    "coverage_complete": complete and skip_count == 0,
                    "remaining_paths": pending,
                    "skipped_count": skip_count,
                    "recent_skips": skipped,
                    "cursor": cursor if pending or more else None,
                },
                (
                    "cancelled"
                    if cancelled
                    else ("partial" if pending or skip_count else "ok")
                ),
                continuation=(
                    {
                        "owner": "search",
                        "cursor": cursor,
                        "query_id": qid,
                        "expires_at": timestamp(float(meta["created"]) + 86400),
                        "semantics": "live",
                        "remaining_work": bool(pending),
                    }
                    if pending or more
                    else None
                ),
            )
        finally:
            db.close()

    def step(self, db, a, row, found_names, indexed=False):
        p = self.app.policy.target(row["location"], row["path"])
        if indexed:
            root = self.app.policy.target(row["location"], a.get("path", "."))
            # A symlink swap or inaccessible ancestor can invalidate a cached name.
            if str(p) != row["path"] or not visible_below(p, root):
                return
        st = p.stat()
        directory = stat.S_ISDIR(st.st_mode)
        mode = a.get("mode", "text")
        query = a.get("query", "")
        case = a["case_sensitive"]
        pattern = a.get("glob", "*")
        matches_path = fnmatch.fnmatch(p.name, pattern) or fnmatch.fnmatch(
            str(p), pattern
        )
        filters = a.get("filters", {})
        strict_keys(
            filters,
            [
                "min_bytes",
                "max_bytes",
                "modified_after",
                "modified_before",
                "type",
                "include_generated",
            ],
        )
        eligible = matches_path and (
            not filters.get("type")
            or filters["type"] == ("directory" if directory else "file")
        )
        eligible = (
            eligible
            and st.st_size >= filters.get("min_bytes", 0)
            and st.st_size <= filters.get("max_bytes", float("inf"))
        )
        for k, compare in [
            ("modified_after", lambda x: st.st_mtime >= x),
            ("modified_before", lambda x: st.st_mtime <= x),
        ]:
            if filters.get(k):
                eligible = eligible and compare(
                    dt.datetime.fromisoformat(
                        filters[k].replace("Z", "+00:00")
                    ).timestamp()
                )
        base = {
            "location": row["location"],
            "path": str(p),
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
            "type": "directory" if directory else "file",
        }
        if eligible and mode in ("name", "metadata"):
            if indexed:
                base["source"] = "index"
            found_names.append(base)
        if indexed:
            return
        if directory:
            seen = db.execute(
                "SELECT 1 FROM seen WHERE dev=? AND inode=?", (st.st_dev, st.st_ino)
            ).fetchone()
            scope_root = self.app.policy.target(row["location"], a.get("path", "."))
            at_limit = (
                "depth_limit" in a
                and len(p.relative_to(scope_root).parts) >= a["depth_limit"]
            )
            if not seen and not at_limit:
                db.execute("INSERT INTO seen VALUES(?,?)", (st.st_dev, st.st_ino))
                with os.scandir(p) as scan:
                    for e in scan:
                        if not filters.get("include_generated") and e.name in GENERATED:
                            continue
                        db.execute(
                            "INSERT OR IGNORE INTO pending(location,path) VALUES(?,?)",
                            (row["location"], e.path),
                        )
            db.execute("DELETE FROM pending WHERE rowid=?", (row["rowid"],))
            return
        if mode != "text" or not eligible or not stat.S_ISREG(st.st_mode):
            db.execute("DELETE FROM pending WHERE rowid=?", (row["rowid"],))
            return
        with p.open("rb") as f:
            f.seek(row["offset"])
            lines = []
            for _ in range(300):
                b = f.readline(262144)
                if not b:
                    break
                if len(b) == 262144 and not b.endswith(b"\n"):
                    raise Failure(
                        "line_too_large",
                        "A source line exceeds the 256 KiB lexical limit.",
                    )
                lines.append(b)
            offset = f.tell()
            finished = offset >= st.st_size
        chunk = b"".join(lines)
        if b"\0" in chunk:
            raise Failure(
                "binary_content",
                "Binary content excluded from text search; use filename search.",
            )
        text = chunk.decode("utf-8", errors="replace")
        found = []
        if a.get("regex"):
            opts = ["rg", "--json", "--no-config", "-e", query]
            if not case:
                opts.append("-i")
            out = run(
                opts, timeout=2, cap=4 * 1024 * 1024, check=False, input_text=text
            )
            if out["timeout"] or out["exit_code"] not in (0, 1):
                raise Failure(
                    "regex_failed", out["stderr"] or "Regex execution failed."
                )
            if out["truncated"]:
                raise Failure(
                    "match_output_limit", "Chunk match output exceeded its bound."
                )
            for line in out["stdout"].splitlines():
                item = json.loads(line)
                if item["type"] == "match":
                    found.append(
                        (
                            item["data"]["line_number"],
                            item["data"]["lines"].get("text", ""),
                        )
                    )
        else:
            needle = query if case else query.casefold()
            for i, line in enumerate(text.splitlines(), 1):
                if needle in (line if case else line.casefold()):
                    found.append((i, line))
        decoded = text.splitlines()
        context = min(a.get("context", 2), 20)
        for number, line in found:
            entry = {
                **base,
                "line": row["line"] + number,
                "text": line.rstrip("\n"),
                "context": decoded[max(0, number - 1 - context) : number + context],
            }
            db.execute("INSERT INTO matches(payload) VALUES(?)", (canonical(entry),))
        if finished:
            db.execute("DELETE FROM pending WHERE rowid=?", (row["rowid"],))
        else:
            db.execute(
                "UPDATE pending SET offset=?,line=? WHERE rowid=?",
                (offset, row["line"] + len(lines), row["rowid"]),
            )
