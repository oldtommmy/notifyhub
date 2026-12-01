"""Durable Feishu request routing and result delivery, scoped to one bot."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import time

from .sanitize import clean

RESULT_RETENTION = 7 * 24 * 3600


def _path(app_id):
    digest = sha256(app_id.encode()).hexdigest()
    return Path.home() / '.local/state/notifyhub' / f'continuation-{digest}.sqlite'


def read_health(app_id):
    if not app_id:
        return {}
    try:
        db = sqlite3.connect(_path(app_id).as_uri() + '?mode=ro', uri=True, timeout=1)
        try:
            row = db.execute('SELECT value FROM runtime WHERE name = ?', ('health',)).fetchone()
            last = db.execute("SELECT delivery, updated FROM requests WHERE result IS NOT NULL ORDER BY updated DESC LIMIT 1").fetchone()
        finally:
            db.close()
        health = json.loads(row[0]) if row else {}
        if last:
            health['last_result'] = {'delivery': last[0], 'updated': last[1]}
        return health
    except (OSError, ValueError, sqlite3.Error):
        return {}


class ContinuationState:
    def __init__(self, app_id):
        self.path = _path(app_id)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        with self.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS requests (
                    id TEXT PRIMARY KEY, chat TEXT NOT NULL, sender TEXT NOT NULL,
                    chat_type TEXT NOT NULL, engine TEXT NOT NULL, phase TEXT NOT NULL,
                    created REAL NOT NULL, updated REAL NOT NULL, result TEXT,
                    delivery TEXT, session TEXT
                )
                """)
            db.execute('CREATE TABLE IF NOT EXISTS runtime (name TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS request_delivery ON requests (delivery, updated)')
            db.execute('CREATE INDEX IF NOT EXISTS request_chat ON requests (chat, sender, created)')
            # The gateway holds its instance lock. Anything interrupted after
            # reserving an outbound attempt has an ambiguous delivery outcome.
            db.execute("UPDATE requests SET delivery = 'unknown' WHERE delivery = 'attempting'")
            db.execute("""
                DELETE FROM requests WHERE updated < ?
                  AND (delivery IN ('delivered', 'unknown', 'not_sent')
                       OR (result IS NULL AND phase IN ('abandoned', 'rejected', 'error', 'busy', 'offline', 'blocked', 'not_submitted')))
                """, (time.time() - RESULT_RETENTION,))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def register(self, message, engine):
        now = time.time()
        with self.connect() as db:
            db.execute("""
                INSERT OR IGNORE INTO requests (id, chat, sender, chat_type, engine, phase, created, updated)
                VALUES (?, ?, ?, ?, ?, 'received', ?, ?)
                """, (message['message_id'], message['chat_id'], message.get('sender_id') or '',
                      message.get('chat_type') or '', engine, now, now))

    def progress(self, identity, phase, session=None):
        with self.connect() as db:
            db.execute("""
                UPDATE requests SET phase = ?, session = COALESCE(?, session), updated = ?
                WHERE id = ? AND result IS NULL
                  AND phase != 'abandoned'
                  AND (? != 'queued' OR phase NOT IN ('running', 'waiting_input', 'waiting_approval', 'unknown'))
                  AND (? != 'not_submitted' OR phase = 'received')
                """, (phase, json.dumps(clean(session)) if session else None, time.time(), identity, phase, phase))

    def target(self, identity, engine):
        with self.connect() as db:
            row = db.execute('SELECT chat, sender, chat_type FROM requests WHERE id = ? AND engine = ?',
                             (identity, engine)).fetchone()
            return dict(row) if row else None

    def store_result(self, response, engine=None):
        identity = response['message_id']
        with self.connect() as db:
            row = db.execute('SELECT engine, result FROM requests WHERE id = ?', (identity,)).fetchone()
            if row is None or (engine and row['engine'] != engine):
                return False
            if row['result'] is None:
                db.execute("""
                    UPDATE requests SET result = ?, phase = 'finished', delivery = 'pending', updated = ?
                    WHERE id = ? AND result IS NULL
                    """, (json.dumps(clean(response), ensure_ascii=False), time.time(), identity))
            return True

    def claim_result(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""
                SELECT * FROM requests WHERE delivery = 'pending' ORDER BY updated LIMIT 1
                """).fetchone()
            if row is None:
                return None
            db.execute("UPDATE requests SET delivery = 'attempting' WHERE id = ?", (row['id'],))
        return dict(row), json.loads(row['result'])

    def finish_delivery(self, identity, status):
        with self.connect() as db:
            db.execute('UPDATE requests SET delivery = ?, updated = ? WHERE id = ? AND delivery = ?',
                       (status, time.time(), identity, 'attempting'))

    def health(self, values):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO runtime VALUES (?, ?)', ('health', json.dumps(values)))

    def lookup(self, chat, sender, identity=None):
        with self.connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT * FROM requests
                WHERE chat = ? AND sender = ? AND (? IS NULL OR id = ?)
                ORDER BY created DESC LIMIT 5
                """, (chat, sender, identity, identity))]
