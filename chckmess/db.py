"""Хранилище на SQLite: журнал сообщений, очередь «на подпись», черновики, обратная связь."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    user_id INTEGER,
    user_name TEXT,
    text TEXT,
    reply_to INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, id);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,       -- исходное сообщение с просьбой
    requester_id INTEGER,
    requester_name TEXT,
    title TEXT NOT NULL,
    deadline TEXT,                     -- YYYY-MM-DD или NULL
    method TEXT,                       -- как подписывать
    file_id TEXT,                      -- документ из Telegram, если прислали
    urgency TEXT NOT NULL DEFAULT 'normal',
    status TEXT NOT NULL DEFAULT 'open',   -- open | done | dropped
    reminded_before INTEGER NOT NULL DEFAULT 0,
    reminded_today INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    done_at TEXT
);

CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,       -- вопрос, на который отвечаем
    asker_name TEXT,
    question TEXT NOT NULL,
    draft TEXT NOT NULL,
    card_message_id INTEGER,           -- карточка у владельца в личке
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | sent | skipped
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


class DB:
    def __init__(self, path: Path):
        self.path = path
        self.conn: aiosqlite.Connection | None = None

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript(SCHEMA)
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    @property
    def c(self) -> aiosqlite.Connection:
        assert self.conn is not None, "DB.open() не вызван"
        return self.conn

    # ---- журнал сообщений -------------------------------------------------

    async def log_message(self, chat_id, message_id, user_id, user_name, text, reply_to, now: datetime):
        await self.c.execute(
            "INSERT INTO messages (chat_id, message_id, user_id, user_name, text, reply_to, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (chat_id, message_id, user_id, user_name, text, reply_to, now.isoformat(timespec="minutes")),
        )
        await self.c.commit()

    async def recent_messages(self, chat_id: int, limit: int = 25) -> list[aiosqlite.Row]:
        cur = await self.c.execute(
            "SELECT * FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?", (chat_id, limit)
        )
        rows = await cur.fetchall()
        return list(reversed(rows))

    # ---- задачи «на подпись» ---------------------------------------------

    async def add_task(self, *, chat_id, message_id, requester_id, requester_name, title, deadline,
                       method, file_id, urgency, now: datetime) -> int:
        cur = await self.c.execute(
            "INSERT INTO tasks (chat_id, message_id, requester_id, requester_name, title, deadline,"
            " method, file_id, urgency, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (chat_id, message_id, requester_id, requester_name, title, deadline, method, file_id,
             urgency, now.isoformat(timespec="minutes")),
        )
        await self.c.commit()
        return cur.lastrowid

    async def update_task(self, task_id: int, **fields) -> None:
        fields = {k: v for k, v in fields.items() if v is not None}
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        await self.c.execute(f"UPDATE tasks SET {sets} WHERE id=?", (*fields.values(), task_id))
        await self.c.commit()

    async def get_task(self, task_id: int):
        cur = await self.c.execute("SELECT * FROM tasks WHERE id=?", (task_id,))
        return await cur.fetchone()

    async def open_tasks(self, chat_id: int | None = None) -> list[aiosqlite.Row]:
        q = "SELECT * FROM tasks WHERE status='open'"
        args: tuple = ()
        if chat_id is not None:
            q += " AND chat_id=?"
            args = (chat_id,)
        q += " ORDER BY deadline IS NULL, deadline, id"
        cur = await self.c.execute(q, args)
        return list(await cur.fetchall())

    async def tasks_done_since(self, since_iso: str) -> list[aiosqlite.Row]:
        cur = await self.c.execute(
            "SELECT * FROM tasks WHERE status='done' AND done_at>=? ORDER BY done_at", (since_iso,)
        )
        return list(await cur.fetchall())

    # ---- черновики ответов ------------------------------------------------

    async def add_draft(self, *, chat_id, message_id, asker_name, question, draft, now: datetime) -> int:
        cur = await self.c.execute(
            "INSERT INTO drafts (chat_id, message_id, asker_name, question, draft, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (chat_id, message_id, asker_name, question, draft, now.isoformat(timespec="minutes")),
        )
        await self.c.commit()
        return cur.lastrowid

    async def set_draft_card(self, draft_id: int, card_message_id: int) -> None:
        await self.c.execute("UPDATE drafts SET card_message_id=? WHERE id=?", (card_message_id, draft_id))
        await self.c.commit()

    async def set_draft_status(self, draft_id: int, status: str) -> None:
        await self.c.execute("UPDATE drafts SET status=? WHERE id=?", (status, draft_id))
        await self.c.commit()

    async def get_draft(self, draft_id: int):
        cur = await self.c.execute("SELECT * FROM drafts WHERE id=?", (draft_id,))
        return await cur.fetchone()

    async def draft_by_card(self, card_message_id: int):
        cur = await self.c.execute(
            "SELECT * FROM drafts WHERE card_message_id=? AND status='pending'", (card_message_id,)
        )
        return await cur.fetchone()

    async def pending_drafts(self) -> list[aiosqlite.Row]:
        cur = await self.c.execute("SELECT * FROM drafts WHERE status='pending' ORDER BY id")
        return list(await cur.fetchall())

    # ---- обратная связь по срочности --------------------------------------

    async def add_feedback(self, text: str, note: str, now: datetime) -> None:
        await self.c.execute(
            "INSERT INTO feedback (text, note, created_at) VALUES (?,?,?)",
            (text, note, now.isoformat(timespec="minutes")),
        )
        await self.c.commit()

    async def recent_feedback(self, limit: int = 20) -> list[aiosqlite.Row]:
        cur = await self.c.execute("SELECT * FROM feedback ORDER BY id DESC LIMIT ?", (limit,))
        return list(await cur.fetchall())

    # ---- служебное --------------------------------------------------------

    async def kv_get(self, key: str) -> str | None:
        cur = await self.c.execute("SELECT value FROM kv WHERE key=?", (key,))
        row = await cur.fetchone()
        return row["value"] if row else None

    async def kv_set(self, key: str, value: str) -> None:
        await self.c.execute(
            "INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        await self.c.commit()
