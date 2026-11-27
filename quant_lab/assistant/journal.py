"""Append-only hash-chained SQLite journal; not protection against an OS owner."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


class Journal:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, kind TEXT NOT NULL,
            event_key TEXT UNIQUE NOT NULL, logical_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
            payload TEXT NOT NULL, previous_hash TEXT NOT NULL, hash TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT,'append only'); END;
            CREATE TRIGGER IF NOT EXISTS no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT,'append only'); END;''')
        try: self.verify()
        except BaseException:
            self.db.close(); raise

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield
                self.db.execute('COMMIT')
            except BaseException:
                self.db.execute('ROLLBACK'); raise

    def append(self, kind, key, logical_at, payload):
        with self.lock:
            encoded = canonical(payload)
            prior = self.db.execute('SELECT * FROM events WHERE event_key=?', (key,)).fetchone()
            if prior:
                if prior['kind'] != kind or prior['logical_at'] != logical_at or prior['payload'] != encoded:
                    raise ValueError('immutable event conflicts with prior record: ' + key)
                return prior['seq']
            tail = self.db.execute('SELECT hash FROM events ORDER BY seq DESC LIMIT 1').fetchone()
            previous = tail['hash'] if tail else '0' * 64
            now = datetime.now(timezone.utc).isoformat()
            value = [kind, key, logical_at, now, encoded, previous]
            digest = hashlib.sha256(canonical(value).encode()).hexdigest()
            cur = self.db.execute('INSERT INTO events(kind,event_key,logical_at,recorded_at,payload,previous_hash,hash) VALUES(?,?,?,?,?,?,?)', (*value, digest))
            return cur.lastrowid

    def events(self, kind=None):
        with self.lock:
            rows = self.db.execute('SELECT * FROM events' + (' WHERE kind=?' if kind else '') + ' ORDER BY seq', (kind,) if kind else ()).fetchall()
            return [{**dict(r), 'payload': json.loads(r['payload'])} for r in rows]

    def latest_observations(self):
        """Restore four cached quotes without decoding every historical bar packet."""
        with self.lock:
            rows=self.db.execute("""SELECT * FROM events WHERE seq IN
                (SELECT max(seq) FROM events WHERE kind='observation'
                 GROUP BY json_extract(payload,'$.symbol')) ORDER BY seq""").fetchall()
            return [{**dict(r),'payload':json.loads(r['payload'])} for r in rows]

    def verify(self):
        previous = '0' * 64
        for r in self.db.execute('SELECT * FROM events ORDER BY seq'):
            value = [r[k] for k in ('kind', 'event_key', 'logical_at', 'recorded_at', 'payload', 'previous_hash')]
            if r['previous_hash'] != previous or hashlib.sha256(canonical(value).encode()).hexdigest() != r['hash']:
                raise ValueError('journal hash chain damaged')
            previous = r['hash']
        return previous
