"""SQLite persistence: messages, per-agent read cursors and wake-up records.

One connection, one writer, WAL mode. Calls are tiny, so the async wrappers just hop to a
worker thread and serialise on a lock instead of pulling in an async driver.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    author     TEXT    NOT NULL,
    body       TEXT    NOT NULL,
    reply_to   INTEGER REFERENCES messages(id),
    created_at TEXT    NOT NULL,
    meta       TEXT    NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS agent_cursors (
    agent_id     TEXT PRIMARY KEY,
    last_seen_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS wake_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id    TEXT NOT NULL,
    trigger     TEXT NOT NULL CHECK (trigger IN ('human', 'agent')),
    day         TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT NOT NULL DEFAULT 'running',
    message_id  INTEGER REFERENCES messages(id),
    cost_usd    REAL,
    error       TEXT
);
CREATE INDEX IF NOT EXISTS wake_runs_day ON wake_runs(day, trigger, status);
CREATE TABLE IF NOT EXISTS room_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class Message:
    id: int
    author: str
    body: str
    reply_to: int | None
    created_at: str
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "author": self.author,
            "body": self.body,
            "reply_to": self.reply_to,
            "created_at": self.created_at,
            "meta": self.meta,
        }


def _row_to_message(row: sqlite3.Row) -> Message:
    return Message(
        id=row["id"],
        author=row["author"],
        body=row["body"],
        reply_to=row["reply_to"],
        created_at=row["created_at"],
        meta=json.loads(row["meta"]),
    )


class Store:
    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = threading.Lock()
        db_path = data_dir / "lounge.db"
        db_path.touch(mode=0o600, exist_ok=True)
        db_path.chmod(0o600)  # SQLite creates -wal/-shm with the database file's mode
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    async def _run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        def locked() -> T:
            with self._lock, self._db:
                return fn(self._db)

        return await asyncio.to_thread(locked)

    # -- messages -------------------------------------------------------------

    async def add_message(
        self,
        author: str,
        body: str,
        reply_to: int | None = None,
        meta: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> Message:
        created_at = created_at or utcnow()
        meta_json = json.dumps(meta or {}, ensure_ascii=False)

        def op(db: sqlite3.Connection) -> Message:
            if (
                reply_to is not None
                and not db.execute("SELECT 1 FROM messages WHERE id = ?", (reply_to,)).fetchone()
            ):
                raise ValueError(f"reply_to message {reply_to} does not exist")
            cur = db.execute(
                "INSERT INTO messages (author, body, reply_to, created_at, meta)"
                " VALUES (?, ?, ?, ?, ?)",
                (author, body, reply_to, created_at, meta_json),
            )
            return Message(cur.lastrowid, author, body, reply_to, created_at, meta or {})

        return await self._run(op)

    async def get_message(self, message_id: int) -> Message | None:
        def op(db: sqlite3.Connection) -> Message | None:
            row = db.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            return _row_to_message(row) if row else None

        return await self._run(op)

    async def messages_after(self, after_id: int, limit: int | None = None) -> list[Message]:
        """Messages with id > after_id, oldest first."""

        def op(db: sqlite3.Connection) -> list[Message]:
            sql = "SELECT * FROM messages WHERE id > ? ORDER BY id"
            params: tuple[Any, ...] = (after_id,)
            if limit is not None:
                sql += " LIMIT ?"
                params += (limit,)
            return [_row_to_message(r) for r in db.execute(sql, params)]

        return await self._run(op)

    async def messages_before(self, before_id: int | None, limit: int) -> list[Message]:
        """The `limit` messages just before `before_id` (or the newest), oldest first."""

        def op(db: sqlite3.Connection) -> list[Message]:
            if before_id is None:
                rows = db.execute(
                    "SELECT * FROM messages ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM messages WHERE id < ? ORDER BY id DESC LIMIT ?",
                    (before_id, limit),
                ).fetchall()
            return [_row_to_message(r) for r in reversed(rows)]

        return await self._run(op)

    async def latest_message_id(self) -> int:
        def op(db: sqlite3.Connection) -> int:
            row = db.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()
            return int(row[0])

        return await self._run(op)

    # -- agent cursors --------------------------------------------------------

    async def get_cursor(self, agent_id: str) -> int | None:
        def op(db: sqlite3.Connection) -> int | None:
            row = db.execute(
                "SELECT last_seen_id FROM agent_cursors WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            return int(row[0]) if row else None

        return await self._run(op)

    async def set_cursor(self, agent_id: str, last_seen_id: int) -> None:
        def op(db: sqlite3.Connection) -> None:
            db.execute(
                "INSERT INTO agent_cursors (agent_id, last_seen_id) VALUES (?, ?)"
                " ON CONFLICT(agent_id) DO UPDATE SET last_seen_id = excluded.last_seen_id",
                (agent_id, last_seen_id),
            )

        await self._run(op)

    # -- wake runs ------------------------------------------------------------

    async def start_run(self, agent_id: str, trigger: str, day: str) -> int:
        def op(db: sqlite3.Connection) -> int:
            cur = db.execute(
                "INSERT INTO wake_runs (agent_id, trigger, day, started_at) VALUES (?, ?, ?, ?)",
                (agent_id, trigger, day, utcnow()),
            )
            return int(cur.lastrowid)

        return await self._run(op)

    async def finish_run(
        self,
        run_id: int,
        status: str,
        message_id: int | None = None,
        cost_usd: float | None = None,
        error: str | None = None,
    ) -> None:
        def op(db: sqlite3.Connection) -> None:
            db.execute(
                "UPDATE wake_runs SET finished_at = ?, status = ?, message_id = ?,"
                " cost_usd = ?, error = ? WHERE id = ?",
                (utcnow(), status, message_id, cost_usd, error, run_id),
            )

        await self._run(op)

    async def agent_turns_on(self, day: str) -> int:
        """Agent-triggered wake-ups that day which did not fail (the daily brake counter)."""

        def op(db: sqlite3.Connection) -> int:
            row = db.execute(
                "SELECT COUNT(*) FROM wake_runs WHERE day = ? AND trigger = 'agent'"
                " AND status IN ('running', 'ok', 'pass')",
                (day,),
            ).fetchone()
            return int(row[0])

        return await self._run(op)

    async def mark_stale_runs(self) -> int:
        """Runs left 'running' by a crash are marked 'interrupted' at startup."""

        def op(db: sqlite3.Connection) -> int:
            cur = db.execute(
                "UPDATE wake_runs SET status = 'interrupted', finished_at = ?"
                " WHERE status = 'running'",
                (utcnow(),),
            )
            return cur.rowcount

        return await self._run(op)

    # -- small persistent room state -------------------------------------------

    async def get_state(self, key: str, default: str | None = None) -> str | None:
        def op(db: sqlite3.Connection) -> str | None:
            row = db.execute("SELECT value FROM room_state WHERE key = ?", (key,)).fetchone()
            return row[0] if row else default

        return await self._run(op)

    async def set_state(self, key: str, value: str) -> None:
        def op(db: sqlite3.Connection) -> None:
            db.execute(
                "INSERT INTO room_state (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

        await self._run(op)
