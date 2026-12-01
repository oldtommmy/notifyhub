"""Personal Feishu shortcuts to existing desktop conversations."""
from collections import OrderedDict
from hashlib import sha256
import threading
import time
import unicodedata

from .sanitize import clean

FAVORITE_LIMIT = 8
RECENT_LIMIT = 5
CHOICE_LIFETIME = 300
OPEN_LIFETIME = 90
COMMANDS = {
    '工作台': 'workspace', '收藏': 'workspace', '/desk': 'workspace',
    '收藏当前': 'workspace_pin_current', '/pin': 'workspace_pin_current',
}
NUMBERED_COMMANDS = {
    '打开': 'workspace_open', '/open': 'workspace_open',
    '取消收藏': 'workspace_unpin', '/unpin': 'workspace_unpin',
}


class SessionWorkspace:
    def __init__(self, state):
        self.state = state
        self.lock = threading.Lock()
        self.contexts = OrderedDict()
        self.selections = OrderedDict()
        self.opening = {}
        with state.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS session_shortcuts (
                    chat TEXT NOT NULL, sender TEXT NOT NULL, id TEXT NOT NULL,
                    engine TEXT NOT NULL, session_id TEXT NOT NULL, title TEXT NOT NULL,
                    project TEXT NOT NULL, used REAL NOT NULL, pinned REAL,
                    PRIMARY KEY (chat, sender, id)
                )
                """)

    def remember(self, message, engine, operation=None):
        scope = message['chat_id'], message.get('sender_id')
        if message.get('chat_type') != 'p2p' or not all(scope):
            return
        identity = message['message_id']
        with self.lock:
            self.contexts[identity] = (scope, engine, operation)
            if len(self.contexts) > 512:
                self.contexts.popitem(last=False)
            if operation == 'open':
                self.opening[scope] = (identity, time.monotonic() + OPEN_LIFETIME)

    def is_opening(self, chat, sender):
        with self.lock:
            scope = chat, sender
            item = self.opening.get(scope)
            if item and item[1] > time.monotonic():
                return True
            self.opening.pop(scope, None)
            return False

    def receive(self, identity):
        with self.lock:
            return self.contexts.pop(identity, None)

    def is_current_open(self, scope, identity):
        with self.lock:
            active, deadline = self.opening.get(scope, (None, 0))
            return active == identity and deadline > time.monotonic()

    def finish_open(self, scope, identity):
        with self.lock:
            if self.opening.get(scope, (None,))[0] == identity:
                del self.opening[scope]

    def touch(self, scope, engine, session):
        session_id = session['id']
        identity = sha256(f'{engine}\0{session_id}'.encode()).hexdigest()[:32]
        title = str(session.get('title') or '未命名会话')[:100]
        project = str(session.get('project') or '')[:60]
        with self.state.connect() as db:
            db.execute("""
                INSERT INTO session_shortcuts (chat, sender, id, engine, session_id, title, project, used)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat, sender, id) DO UPDATE SET title=excluded.title, project=excluded.project, used=excluded.used
                """, (*scope, identity, engine, session_id, clean(title), clean(project), time.time()))
            db.execute("""
                DELETE FROM session_shortcuts WHERE chat = ? AND sender = ? AND pinned IS NULL AND id NOT IN (
                    SELECT id FROM session_shortcuts WHERE chat = ? AND sender = ? AND pinned IS NULL
                    ORDER BY used DESC, id LIMIT ?
                )
                """, (*scope, *scope, RECENT_LIMIT * 4))
        return identity

    def snapshot(self, scope, selected):
        with self.state.connect() as db:
            rows = [dict(row) for row in db.execute("""
                SELECT id, engine, title, project, used, pinned FROM session_shortcuts
                WHERE chat = ? AND sender = ? ORDER BY used DESC, id
                """, scope)]
        current = next((row['id'] for row in rows if row['engine'] == selected), None)
        pinned = sorted((row for row in rows if row['pinned']), key=lambda row: row['pinned'], reverse=True)
        recent = [row for row in rows if not row['pinned']][:RECENT_LIMIT]
        visible = pinned + recent
        with self.lock:
            self.selections[scope] = ([row['id'] for row in visible], time.monotonic() + CHOICE_LIFETIME)
            self.selections.move_to_end(scope)
            if len(self.selections) > 128:
                self.selections.popitem(last=False)
        return {'type': 'workspace', 'favorites': pinned, 'recent': recent, 'current': current}

    def shortcut(self, scope, reference):
        reference = str(reference or '').strip()
        if len(reference) <= 2:
            number = unicodedata.normalize('NFKC', reference)
            if number.isascii() and number.isdigit():
                with self.lock:
                    ids, expiry = self.selections.get(scope, ([], 0))
                index = int(number) - 1
                reference = ids[index] if expiry > time.monotonic() and 0 <= index < len(ids) else ''
        with self.state.connect() as db:
            row = db.execute('SELECT id, engine, session_id, title, pinned FROM session_shortcuts '
                             'WHERE chat = ? AND sender = ? AND id = ?', (*scope, reference)).fetchone()
            return dict(row) if row else None

    def pin(self, scope, identity, *, enabled):
        with self.state.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT pinned FROM session_shortcuts WHERE chat = ? AND sender = ? AND id = ?',
                             (*scope, identity)).fetchone()
            if row is None:
                return '这个会话已从工作台移出。请发「工作台」刷新。'
            if enabled and row['pinned'] is None:
                total = db.execute('SELECT COUNT(*) FROM session_shortcuts '
                                   'WHERE chat = ? AND sender = ? AND pinned IS NOT NULL', scope).fetchone()[0]
                if total >= FAVORITE_LIMIT:
                    return f'已收藏 {FAVORITE_LIMIT} 个会话。请先取消一个收藏。'
                db.execute('UPDATE session_shortcuts SET pinned = ? WHERE chat = ? AND sender = ? AND id = ?',
                           (time.time(), *scope, identity))
            elif not enabled:
                db.execute('UPDATE session_shortcuts SET pinned = NULL WHERE chat = ? AND sender = ? AND id = ?',
                           (*scope, identity))
            return '已收藏到工作台。' if enabled else '已取消收藏。'
