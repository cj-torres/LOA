"""Private bounded audit, immutable result pagination, and transaction metadata."""
import json
import sqlite3
import time
import uuid
from .core import Denied, canonical, digest

class Store:
    def __init__(self, policy):
        self.policy = policy
        self.db = sqlite3.connect(policy.state / 'workspace.sqlite')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS audit(id TEXT, tool TEXT, hash TEXT, phase TEXT, detail TEXT, time REAL);
            CREATE TABLE IF NOT EXISTS results(id TEXT PRIMARY KEY, payload TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS transactions(id TEXT PRIMARY KEY, request_hash TEXT, status TEXT, payload TEXT);
        ''')
        # Scope changes invalidate cached payloads; recovery records remain and are
        # re-authorized against current paths when used. Preferences do not revoke history.
        authority = digest({'roots':policy.data['roots'], 'exclusions':policy.exclusions})
        old = self.db.execute("SELECT value FROM metadata WHERE key='scope_hash'").fetchone()
        if old is None or old[0] != authority: self.db.execute('DELETE FROM results')
        self.db.execute("INSERT OR REPLACE INTO metadata VALUES('scope_hash', ?)", (authority,))
        self.db.commit()
        self.volatile = {}

    def capacity(self, extra=0):
        total = sum(p.stat().st_size for p in self.policy.state.rglob('*') if p.is_file())
        if total + extra > self.policy.limits['state_bytes']:
            raise Denied('STATE_FULL', 'Operator: archive completed jobs/recovery state while LOA is stopped. No automatic deletion.', True)

    def audit(self, event, tool, args, phase, detail=None):
        self.capacity(8192)
        self.db.execute('INSERT INTO audit VALUES(?,?,?,?,?,?)',
                        (event, tool, digest(args), phase, canonical(detail), time.time()))
        self.db.execute('DELETE FROM audit WHERE rowid NOT IN (SELECT rowid FROM audit ORDER BY rowid DESC LIMIT 4000)')
        self.db.commit()

    def save(self, payload):
        raw = canonical(payload)
        key = str(uuid.uuid4())
        try: self.capacity(len(raw.encode()) * 3 + 8192)
        except Denied:
            if len(self.volatile) >= 16: self.volatile.pop(next(iter(self.volatile)))
            self.volatile[key] = raw
            return key
        self.db.execute('INSERT INTO results VALUES(?,?,?)', (key, raw, time.time()))
        self.db.commit()
        return key

    def page(self, result_id, offset=0, limit=50):
        row = self.db.execute('SELECT payload FROM results WHERE id=?', (result_id,)).fetchone()
        if not row and result_id in self.volatile: row = (self.volatile[result_id],)
        if not row: raise Denied('RESULT_NOT_FOUND', 'Use a result_id returned by this workspace instance.')
        payload = json.loads(row[0])
        entries = payload['entries']
        end = min(len(entries), offset + limit)
        # Serialized MCP duplicates structured content in text, so budget conservatively.
        selected = []
        for entry in entries[offset:end]:
            if len(canonical(selected + [entry])) > 24000: break
            selected.append(entry)
        if not selected and offset < len(entries):
            raise Denied('ENTRY_TOO_LARGE', 'Use a smaller source line or artifact section.')
        next_offset = offset + len(selected)
        return {**{k: v for k, v in payload.items() if k != 'entries'}, 'result_id': result_id,
                'entries': selected, 'total': len(entries),
                'next_offset': next_offset if next_offset < len(entries) else None,
                'truncated': next_offset < len(entries) or not payload.get('complete', True)}

    def close(self): self.db.close()
