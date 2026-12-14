"""SQLite persistence: messages, per-agent read cursors and wake-up records.

One connection, one writer, WAL mode. Calls are tiny, so the async wrappers just hop to a
worker thread and serialise on a lock instead of pulling in an async driver.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from .config import SKIM_RECENT_MESSAGES, RunLogConfig
from .wake.initiative import MAX_PENDING_LATER, Initiative, Later, Reminder
from .wake.schedule import Morning

T = TypeVar("T")

WAKE_RUNS_TABLE = """
CREATE TABLE IF NOT EXISTS wake_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id    TEXT NOT NULL,
    trigger     TEXT NOT NULL CHECK (trigger IN ('human', 'agent', 'keepalive', 'self')),
    day         TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT NOT NULL DEFAULT 'running',
    message_id  INTEGER REFERENCES messages(id),
    cost_usd    REAL,
    error       TEXT,
    counts_as_turn INTEGER NOT NULL DEFAULT 1,
    during_rest INTEGER NOT NULL DEFAULT 0
)
"""
WAKE_RUNS_DAY_INDEX = "CREATE INDEX IF NOT EXISTS wake_runs_day ON wake_runs(day, trigger, status)"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    author     TEXT    NOT NULL,
    body       TEXT    NOT NULL,
    reply_to   INTEGER REFERENCES messages(id),
    created_at TEXT    NOT NULL,
    meta       TEXT    NOT NULL DEFAULT '{{}}'
);
CREATE TABLE IF NOT EXISTS agent_cursors (
    agent_id     TEXT PRIMARY KEY,
    last_seen_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_sessions (
    agent_id    TEXT PRIMARY KEY,
    current_id  TEXT NOT NULL,
    previous_id TEXT,
    session_day TEXT
);
CREATE TABLE IF NOT EXISTS reactions (
    message_id INTEGER NOT NULL REFERENCES messages(id),
    member     TEXT NOT NULL,
    emoji      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (message_id, member, emoji)
);
{WAKE_RUNS_TABLE};
{WAKE_RUNS_DAY_INDEX};
CREATE INDEX IF NOT EXISTS wake_runs_agent ON wake_runs(agent_id, id);
CREATE TABLE IF NOT EXISTS room_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS later_reminders (
    id           INTEGER PRIMARY KEY,
    agent_id     TEXT NOT NULL,
    due_at       TEXT NOT NULL,
    morning_only INTEGER NOT NULL,
    topic        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_credentials (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    password_hash BLOB,
    totp_secret   TEXT,
    last_counter  INTEGER NOT NULL DEFAULT -1
);
CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash BLOB PRIMARY KEY,
    expires_at REAL NOT NULL
);
"""

RUN_LOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS wake_run_traces (
    run_id INTEGER PRIMARY KEY REFERENCES wake_runs(id) ON DELETE CASCADE,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS claude_session_costs (
    session_id TEXT PRIMARY KEY,
    total_usd REAL NOT NULL
);
"""


def _save_trace(db: sqlite3.Connection, run_id: int, payload: str) -> None:
    db.execute(
        "INSERT INTO wake_run_traces (run_id, payload) VALUES (?, ?)"
        " ON CONFLICT(run_id) DO UPDATE SET payload = excluded.payload",
        (run_id, payload),
    )


@dataclass(frozen=True)
class Credentials:
    password_hash: bytes
    totp_secret: str


def _credentials(db: sqlite3.Connection) -> Credentials | None:
    row = db.execute(
        "SELECT password_hash, totp_secret FROM auth_credentials WHERE id = 1"
    ).fetchone()
    if row and row[0] and row[1]:
        return Credentials(row[0], row[1])
    return None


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
    reactions: dict[str, list[str]] = field(default_factory=dict)
    reply_preview: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "author": self.author,
            "body": self.body,
            "reply_to": self.reply_to,
            "created_at": self.created_at,
            "meta": self.meta,
            "reactions": self.reactions,
        }


@dataclass(frozen=True)
class SkippedMessages:
    count: int
    first_id: int
    last_id: int

    def notice(self) -> str:
        return f"中间还有 {self.count} 条没细看（#{self.first_id}–#{self.last_id}）"


@dataclass(frozen=True)
class UnreadBatch:
    messages: list[Message]
    through: int | None
    skipped: SkippedMessages | None = None
    overnight_count: int | None = None


@dataclass(frozen=True)
class SocialFeedback:
    sent: int
    replies: int
    reactions: dict[str, int]


def _row_to_message(row: sqlite3.Row, reactions: dict[str, list[str]]) -> Message:
    return Message(
        id=row["id"],
        author=row["author"],
        body=row["body"],
        reply_to=row["reply_to"],
        created_at=row["created_at"],
        meta=json.loads(row["meta"]),
        reactions=reactions,
    )


def _reaction_maps(
    db: sqlite3.Connection, message_ids: list[int]
) -> dict[int, dict[str, list[str]]]:
    maps: dict[int, dict[str, list[str]]] = {}
    # Bound the placeholders even for an unbounded unread-history query.
    for offset in range(0, len(message_ids), 500):
        batch = message_ids[offset : offset + 500]
        placeholders = ",".join("?" for _ in batch)
        rows = db.execute(
            f"SELECT message_id, member, emoji FROM reactions WHERE message_id IN ({placeholders})"
            " ORDER BY created_at, rowid",
            batch,
        )
        for row in rows:
            maps.setdefault(row["message_id"], {}).setdefault(row["emoji"], []).append(
                row["member"]
            )
    return maps


def _messages_with_reactions(db: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[Message]:
    maps = _reaction_maps(db, [row["id"] for row in rows])
    return [_row_to_message(row, maps.get(row["id"], {})) for row in rows]


def _set_cursor(db: sqlite3.Connection, agent_id: str, last_seen_id: int) -> None:
    db.execute(
        "INSERT INTO agent_cursors (agent_id, last_seen_id) VALUES (?, ?)"
        " ON CONFLICT(agent_id) DO UPDATE SET last_seen_id = excluded.last_seen_id",
        (agent_id, last_seen_id),
    )


class Store:
    def __init__(self, data_dir: Path, run_log: RunLogConfig | None = None) -> None:
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._run_log = run_log if run_log is not None else RunLogConfig()
        db_path = data_dir / "lounge.db"
        db_path.touch(mode=0o600, exist_ok=True)
        db_path.chmod(0o600)  # SQLite creates -wal/-shm with the database file's mode
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)
        self._migrate_wake_runs()
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in self._db.execute("PRAGMA table_info(agent_sessions)")}
            if "session_day" not in columns:
                self._db.execute("ALTER TABLE agent_sessions ADD COLUMN session_day TEXT")
        self._db.executescript(RUN_LOG_SCHEMA)

    def _migrate_wake_runs(self) -> None:
        db = self._db
        # Keep existing wake_run_traces pointing at wake_runs while replacing its CHECKs.
        db.execute("PRAGMA foreign_keys=OFF")
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                schema = db.execute(
                    "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'wake_runs'"
                ).fetchone()[0]
                columns = {row["name"] for row in db.execute("PRAGMA table_info(wake_runs)")}
                if "counts_as_turn" not in columns:
                    db.execute(
                        "ALTER TABLE wake_runs ADD COLUMN counts_as_turn INTEGER NOT NULL DEFAULT 1"
                    )
                if "during_rest" not in columns:
                    db.execute(
                        "ALTER TABLE wake_runs ADD COLUMN during_rest INTEGER NOT NULL DEFAULT 0"
                    )
                if "'self'" not in schema or re.search(
                    r"\bCHECK\s*\(\s*status\b", schema, re.IGNORECASE
                ):
                    self._replace_wake_runs(db)
        finally:
            db.execute("PRAGMA foreign_keys=ON")

    @staticmethod
    def _replace_wake_runs(db: sqlite3.Connection) -> None:
        sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'wake_runs'").fetchone()
        db.execute(WAKE_RUNS_TABLE.replace("wake_runs", "wake_runs_new", 1))
        db.execute(
            "INSERT INTO wake_runs_new SELECT id, agent_id, trigger, day, started_at,"
            " finished_at, status, message_id, cost_usd, error, counts_as_turn, during_rest"
            " FROM wake_runs"
        )
        db.execute("DROP TABLE wake_runs")
        db.execute("ALTER TABLE wake_runs_new RENAME TO wake_runs")
        if sequence is not None:
            db.execute(
                "UPDATE sqlite_sequence SET seq = ? WHERE name = 'wake_runs'", (sequence[0],)
            )
        db.execute(WAKE_RUNS_DAY_INDEX)
        db.execute("CREATE INDEX wake_runs_agent ON wake_runs(agent_id, id)")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    async def _run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        def locked() -> T:
            with self._lock, self._db:
                return fn(self._db)

        return await asyncio.to_thread(locked)

    # -- authentication -------------------------------------------------------

    @staticmethod
    def check_credentials(data_dir: Path) -> bool:
        path = data_dir / "lounge.db"
        if not path.is_file():
            return False
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            table = db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'auth_credentials'"
            ).fetchone()
            return table is not None and _credentials(db) is not None

    async def credentials(self) -> Credentials | None:
        return await self._run(_credentials)

    async def set_password(self, password_hash: bytes) -> None:
        def op(db: sqlite3.Connection) -> None:
            db.execute(
                "INSERT INTO auth_credentials (id, password_hash) VALUES (1, ?)"
                " ON CONFLICT(id) DO UPDATE SET password_hash = excluded.password_hash",
                (password_hash,),
            )
            db.execute("DELETE FROM auth_sessions")

        await self._run(op)

    async def set_totp(self, secret: str) -> None:
        def op(db: sqlite3.Connection) -> None:
            db.execute(
                "INSERT INTO auth_credentials (id, totp_secret) VALUES (1, ?)"
                " ON CONFLICT(id) DO UPDATE SET"
                " last_counter = CASE WHEN totp_secret = excluded.totp_secret"
                " THEN last_counter ELSE -1 END, totp_secret = excluded.totp_secret",
                (secret,),
            )
            db.execute("DELETE FROM auth_sessions")

        await self._run(op)

    async def open_session(
        self, credentials: Credentials, counter: int, digest: bytes, now: float, expires: float
    ) -> bool:
        def op(db: sqlite3.Connection) -> bool:
            updated = db.execute(
                "UPDATE auth_credentials SET last_counter = ? WHERE id = 1"
                " AND last_counter < ? AND password_hash = ? AND totp_secret = ?",
                (counter, counter, credentials.password_hash, credentials.totp_secret),
            ).rowcount
            if updated:
                db.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (now,))
                db.execute("INSERT INTO auth_sessions VALUES (?, ?)", (digest, expires))
            return bool(updated)

        return await self._run(op)

    async def session_expiry(self, digest: bytes, now: float) -> float | None:
        def op(db: sqlite3.Connection) -> float | None:
            row = db.execute(
                "SELECT expires_at FROM auth_sessions WHERE token_hash = ? AND expires_at > ?",
                (digest, now),
            ).fetchone()
            return row[0] if row else None

        return await self._run(op)

    async def end_session(self, digest: bytes) -> None:
        def op(db: sqlite3.Connection) -> None:
            db.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (digest,))

        await self._run(op)

    async def end_all_sessions(self, digest: bytes, now: float) -> bool:
        def op(db: sqlite3.Connection) -> bool:
            db.execute("BEGIN IMMEDIATE")
            valid = db.execute(
                "SELECT 1 FROM auth_sessions WHERE token_hash = ? AND expires_at > ?",
                (digest, now),
            ).fetchone()
            if valid is None:
                return False
            db.execute("DELETE FROM auth_sessions")
            return True

        return await self._run(op)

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
            return _messages_with_reactions(db, [row])[0] if row else None

        return await self._run(op)

    async def messages_after(self, after_id: int, limit: int | None = None) -> list[Message]:
        """Messages with id > after_id, oldest first."""

        def op(db: sqlite3.Connection) -> list[Message]:
            sql = "SELECT * FROM messages WHERE id > ? ORDER BY id"
            params: tuple[Any, ...] = (after_id,)
            if limit is not None:
                sql += " LIMIT ?"
                params += (limit,)
            return _messages_with_reactions(db, db.execute(sql, params).fetchall())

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
            return _messages_with_reactions(db, list(reversed(rows)))

        return await self._run(op)

    async def messages_in_day(self, start: str, end: str, limit: int) -> list[Message]:
        def op(db: sqlite3.Connection) -> list[Message]:
            rows = db.execute(
                "SELECT * FROM messages WHERE julianday(created_at) >= julianday(?)"
                " AND julianday(created_at) < julianday(?)"
                " ORDER BY julianday(created_at) DESC, id DESC LIMIT ?",
                (start, end, limit),
            ).fetchall()
            return [_row_to_message(row, {}) for row in reversed(rows)]

        return await self._run(op)

    async def social_feedback(self, agent_id: str, start: str, end: str) -> SocialFeedback:
        def op(db: sqlite3.Connection) -> SocialFeedback:
            db.execute("BEGIN")
            own = """
                WITH own AS (
                    SELECT id FROM messages WHERE author = ?
                    AND julianday(created_at) >= julianday(?)
                    AND julianday(created_at) < julianday(?)
                )
            """
            bounds = (agent_id, start, end)
            sent = db.execute(f"{own} SELECT COUNT(*) FROM own", bounds).fetchone()[0]
            replies = db.execute(
                f"{own} SELECT COUNT(*) FROM messages AS m JOIN own ON m.reply_to = own.id"
                " WHERE author != ? AND julianday(m.created_at) >= julianday(?)"
                " AND julianday(m.created_at) < julianday(?)",
                (*bounds, *bounds),
            ).fetchone()[0]
            reactions = dict(
                db.execute(
                    f"{own} SELECT emoji, COUNT(*) FROM reactions AS r"
                    " JOIN own ON r.message_id = own.id"
                    " WHERE member != ? AND julianday(r.created_at) >= julianday(?)"
                    " AND julianday(r.created_at) < julianday(?) GROUP BY emoji ORDER BY emoji",
                    (*bounds, *bounds),
                ).fetchall()
            )
            return SocialFeedback(sent, replies, reactions)

        return await self._run(op)

    async def unread_batch(
        self,
        agent_id: str,
        after_id: int | None,
        *,
        limit: int,
        first_page: int,
        overnight: tuple[datetime, datetime] | None = None,
    ) -> UnreadBatch:
        """Fetch a wake snapshot, retaining direct messages and the latest 30 on overflow."""

        def count_overnight(messages: list[Message]) -> int:
            assert overnight is not None
            start, end = overnight
            return sum(start <= datetime.fromisoformat(msg.created_at) < end for msg in messages)

        def op(db: sqlite3.Connection) -> UnreadBatch:
            db.execute("BEGIN")
            through = db.execute(
                "SELECT MAX(id) FROM messages WHERE id > ?", (after_id or 0,)
            ).fetchone()[0]
            if through is None:
                return UnreadBatch([], after_id, overnight_count=0 if overnight else None)
            lower = after_id or 0
            bounds = (lower, through, agent_id)
            night_filter = (
                "julianday(m.created_at) >= julianday(?) AND julianday(m.created_at) < julianday(?)"
            )
            night_bounds = tuple(stamp.isoformat() for stamp in overnight) if overnight else ()
            overflow = db.execute(
                "SELECT 1 FROM messages WHERE id > ? AND id <= ? AND author != ?"
                " ORDER BY id DESC LIMIT 1 OFFSET ?",
                (*bounds, limit),
            ).fetchone()
            if overflow is None:
                if after_id is None:
                    rows = db.execute(
                        "SELECT * FROM (SELECT * FROM messages WHERE id <= ?"
                        " ORDER BY id DESC LIMIT ?) WHERE author != ? ORDER BY id",
                        (through, first_page, agent_id),
                    )
                else:
                    rows = db.execute(
                        "SELECT * FROM messages WHERE id > ? AND id <= ? AND author != ?"
                        " ORDER BY id",
                        bounds,
                    )
                messages = [_row_to_message(row, {}) for row in rows]
                night_count = None
                if overnight is not None:
                    if after_id is None:
                        night_count = db.execute(
                            "SELECT COUNT(*) FROM messages AS m"
                            f" WHERE id > ? AND id <= ? AND author != ? AND {night_filter}",
                            (*bounds, *night_bounds),
                        ).fetchone()[0]
                    else:
                        night_count = count_overnight(messages)
                return UnreadBatch(messages, through, overnight_count=night_count)

            recent_start = db.execute(
                "SELECT id FROM messages WHERE id > ? AND id <= ? AND author != ?"
                " ORDER BY id DESC LIMIT 1 OFFSET ?",
                (*bounds, SKIM_RECENT_MESSAGES - 1),
            ).fetchone()[0]
            # Classify older rows without fetching their message bodies.
            older = """
                FROM messages AS m
                LEFT JOIN messages AS parent ON parent.id = m.reply_to
                WHERE m.id > ? AND m.id < ? AND m.author != ?
            """
            direct = """
                (COALESCE(parent.author = ?, 0) OR EXISTS (
                    SELECT 1 FROM json_each(m.meta, '$.mentions') WHERE value = ?
                ))
            """
            params = (lower, recent_start, agent_id, agent_id, agent_id)
            # Reuse the skim scan to count overnight messages among the skipped rows.
            night_column = f", COUNT(*) FILTER (WHERE {night_filter})" if overnight else ", NULL"
            count, first, last, skipped_overnight = db.execute(
                f"SELECT COUNT(*), MIN(m.id), MAX(m.id){night_column} {older} AND NOT {direct}",
                (*night_bounds, *params),
            ).fetchone()
            rows = db.execute(
                f"SELECT m.* {older} AND {direct}"
                " UNION ALL SELECT * FROM messages WHERE id >= ? AND id <= ? AND author != ?"
                " ORDER BY id",
                (*params, recent_start, through, agent_id),
            )
            messages = [_row_to_message(row, {}) for row in rows]
            skipped = SkippedMessages(count, first, last) if count else None
            night_count = (
                None if skipped_overnight is None else skipped_overnight + count_overnight(messages)
            )
            return UnreadBatch(messages, through, skipped, night_count)

        return await self._run(op)

    async def with_reply_previews(self, messages: list[Message]) -> list[Message]:
        """Attach up to 80 characters of the quoted message for private prompts."""
        targets = sorted({m.reply_to for m in messages if m.reply_to is not None})
        if not targets:
            return messages

        def op(db: sqlite3.Connection) -> list[Message]:
            previews: dict[int, str] = {}
            for offset in range(0, len(targets), 500):
                batch = targets[offset : offset + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = db.execute(
                    f"SELECT id, substr(body, 1, 81) FROM messages WHERE id IN ({placeholders})",
                    batch,
                )
                previews.update(
                    (message_id, body[:80] + ("…" if len(body) > 80 else ""))
                    for message_id, body in rows
                )
            return [
                replace(m, reply_preview=previews[m.reply_to]) if m.reply_to in previews else m
                for m in messages
            ]

        return await self._run(op)

    async def messages_around(self, message_id: int, through: int) -> list[Message]:
        """The requested historical message plus up to five neighbours on either side."""
        if not 0 < message_id <= through:
            return []

        def op(db: sqlite3.Connection) -> list[Message]:
            rows = db.execute(
                "SELECT * FROM (SELECT * FROM messages WHERE id < ? ORDER BY id DESC LIMIT 5)"
                " UNION ALL SELECT * FROM messages WHERE id = ?"
                " UNION ALL SELECT * FROM (SELECT * FROM messages"
                " WHERE id > ? AND id <= ? ORDER BY id LIMIT 5) ORDER BY id",
                (message_id, message_id, message_id, through),
            ).fetchall()
            if not any(row["id"] == message_id for row in rows):
                return []
            return [_row_to_message(row, {}) for row in rows]

        return await self._run(op)

    async def latest_message_id(self) -> int:
        def op(db: sqlite3.Connection) -> int:
            row = db.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()
            return int(row[0])

        return await self._run(op)

    async def recent_own_messages(
        self, agent_id: str, after_id: int, through: int, limit: int
    ) -> list[Message]:
        def op(db: sqlite3.Connection) -> list[Message]:
            rows = db.execute(
                "SELECT * FROM messages WHERE author = ? AND id > ? AND id <= ?"
                " ORDER BY id DESC LIMIT ?",
                (agent_id, after_id, through, limit),
            ).fetchall()
            return [_row_to_message(row, {}) for row in reversed(rows)]

        return await self._run(op)

    # -- reactions ------------------------------------------------------------

    async def react(
        self, message_id: int, member: str, emoji: str, *, toggle: bool = False
    ) -> dict[str, list[str]] | None:
        """Add or toggle a reaction atomically; return None for an unchanged add."""

        def op(db: sqlite3.Connection) -> dict[str, list[str]] | None:
            if (
                not 0 < message_id <= 2**63 - 1
                or not db.execute("SELECT 1 FROM messages WHERE id = ?", (message_id,)).fetchone()
            ):
                raise ValueError(f"reaction message {message_id} does not exist")
            params = (message_id, member, emoji)
            if toggle:
                deleted = db.execute(
                    "DELETE FROM reactions WHERE message_id = ? AND member = ? AND emoji = ?",
                    params,
                ).rowcount
                if deleted:
                    return _reaction_maps(db, [message_id]).get(message_id, {})
            added = db.execute(
                "INSERT OR IGNORE INTO reactions (message_id, member, emoji, created_at)"
                " VALUES (?, ?, ?, ?)",
                (*params, utcnow()),
            ).rowcount
            return _reaction_maps(db, [message_id]).get(message_id, {}) if added else None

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
        await self._run(lambda db: _set_cursor(db, agent_id, last_seen_id))

    # -- agent sessions -------------------------------------------------------

    async def claim_idle_bedtime(self, agent_id: str, day: str) -> bool:
        def op(db: sqlite3.Connection) -> bool:
            claimed = db.execute(
                "INSERT OR IGNORE INTO room_state (key, value) VALUES (?, '1')",
                (f"idle-bedtime:{agent_id}:{day}",),
            ).rowcount
            if claimed:
                _set_state(db, f"idle-bedtime-rotate:{agent_id}", "1")
            return bool(claimed)

        return await self._run(op)

    async def agent_session(self, agent_id: str) -> tuple[str, str | None] | None:
        def op(db: sqlite3.Connection) -> tuple[str, str | None] | None:
            row = db.execute(
                "SELECT current_id, previous_id FROM agent_sessions WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            return (row["current_id"], row["previous_id"]) if row else None

        return await self._run(op)

    async def set_agent_session(
        self,
        agent_id: str,
        session_id: str,
        *,
        fallback: str | None,
        day: str | None = None,
        memory_through: int | None = None,
        clear_bedtime_rotation: bool = False,
    ) -> None:
        def op(db: sqlite3.Connection) -> None:
            db.execute(
                "INSERT INTO agent_sessions (agent_id, current_id, previous_id, session_day)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(agent_id) DO UPDATE SET"
                " previous_id = agent_sessions.current_id, current_id = excluded.current_id,"
                " session_day = excluded.session_day"
                " WHERE agent_sessions.current_id != excluded.current_id",
                (agent_id, session_id, fallback if fallback != session_id else None, day),
            )
            if memory_through is not None:
                _set_state(db, f"idle-memory-through:{agent_id}", str(memory_through))
            if clear_bedtime_rotation:
                db.execute(
                    "DELETE FROM room_state WHERE key = ?", (f"idle-bedtime-rotate:{agent_id}",)
                )

        await self._run(op)

    async def dated_agent_session(self, agent_id: str) -> tuple[str, str] | None:
        def op(db: sqlite3.Connection) -> tuple[str, str] | None:
            row = db.execute(
                "SELECT current_id, session_day FROM agent_sessions"
                " WHERE agent_id = ? AND session_day IS NOT NULL",
                (agent_id,),
            ).fetchone()
            return (row["current_id"], row["session_day"]) if row else None

        return await self._run(op)

    # -- wake runs ------------------------------------------------------------

    async def last_successful_wake(
        self, agent_id: str, *, include_keepalive: bool = False
    ) -> datetime | None:
        def op(db: sqlite3.Connection) -> datetime | None:
            row = db.execute(
                "SELECT finished_at FROM wake_runs WHERE agent_id = ?"
                " AND status IN ('ok', 'pass') AND during_rest = 0"
                " AND (? OR trigger != 'keepalive')"
                " ORDER BY id DESC LIMIT 1",
                (agent_id, include_keepalive),
            ).fetchone()
            return datetime.fromisoformat(row[0]) if row and row[0] else None

        return await self._run(op)

    async def last_wake_started(self, agent_id: str) -> datetime | None:
        """When my latest wake (other than cache refreshes and rest wakes) began, any outcome."""

        def op(db: sqlite3.Connection) -> datetime | None:
            row = db.execute(
                "SELECT started_at FROM wake_runs WHERE agent_id = ?"
                " AND trigger != 'keepalive' AND during_rest = 0"
                " ORDER BY id DESC LIMIT 1",
                (agent_id,),
            ).fetchone()
            return datetime.fromisoformat(row[0]) if row and row[0] else None

        return await self._run(op)

    async def start_run(
        self,
        agent_id: str,
        trigger: str,
        day: str,
        *,
        during_rest: bool = False,
        initiative: Initiative | None = None,
    ) -> int:
        def op(db: sqlite3.Connection) -> int:
            cur = db.execute(
                "INSERT INTO wake_runs"
                " (agent_id, trigger, day, started_at, counts_as_turn, during_rest)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (agent_id, trigger, day, utcnow(), trigger != "keepalive", during_rest),
            )
            if initiative is None:
                return int(cur.lastrowid)
            if initiative.morning is not None:
                _set_state(db, f"morning:{agent_id}", str(initiative.morning.day))
            if initiative.reminders:
                db.executemany(
                    "DELETE FROM later_reminders WHERE id = ? AND agent_id = ?",
                    [(reminder.id, agent_id) for reminder in initiative.reminders],
                )
                if trigger == "self" and initiative.morning is None:
                    count = _later_wakes(db, agent_id, day) + 1
                    _set_state(db, f"later-count:{agent_id}", f"{day} {count}")
            return int(cur.lastrowid)

        return await self._run(op)

    # -- private reminders and daily initiative budget ------------------------

    async def add_reminders(self, agent_id: str, reminders: list[Later]) -> None:
        if not reminders:
            return

        def op(db: sqlite3.Connection) -> None:
            db.execute("BEGIN IMMEDIATE")
            used = db.execute(
                "SELECT COUNT(*) FROM later_reminders WHERE agent_id = ?", (agent_id,)
            ).fetchone()[0]
            db.executemany(
                "INSERT INTO later_reminders (agent_id, due_at, morning_only, topic)"
                " VALUES (?, ?, ?, ?)",
                [
                    (
                        agent_id,
                        item.due_at.isoformat(timespec="microseconds"),
                        item.morning_only,
                        item.topic,
                    )
                    for item in reminders[: max(0, MAX_PENDING_LATER - used)]
                ],
            )

        await self._run(op)

    async def due_reminders(
        self, agent_id: str, now: datetime, morning: Morning | None
    ) -> tuple[Reminder, ...]:
        def op(db: sqlite3.Connection) -> tuple[Reminder, ...]:
            rows = db.execute(
                "SELECT id, due_at, morning_only, topic FROM later_reminders WHERE agent_id = ?"
                " AND ((morning_only = 0 AND due_at <= ?) OR (morning_only = 1 AND due_at < ?))"
                " ORDER BY due_at, id",
                (
                    agent_id,
                    now.astimezone(UTC).isoformat(timespec="microseconds"),
                    morning.woke_at.isoformat(timespec="microseconds") if morning else None,
                ),
            )
            return tuple(
                Reminder(datetime.fromisoformat(due), bool(morning_only), topic, reminder_id)
                for reminder_id, due, morning_only, topic in rows
            )

        return await self._run(op)

    async def next_reminder_at(self, now: datetime) -> datetime | None:
        def op(db: sqlite3.Connection) -> datetime | None:
            stamp = db.execute(
                "SELECT MIN(due_at) FROM later_reminders WHERE morning_only = 0 AND due_at > ?",
                (now.astimezone(UTC).isoformat(timespec="microseconds"),),
            ).fetchone()[0]
            return datetime.fromisoformat(stamp) if stamp else None

        return await self._run(op)

    async def self_wake_allowed(
        self, agent_id: str, day: str, room_cap: int, later_cap: int | None
    ) -> bool:
        def op(db: sqlite3.Connection) -> bool:
            used = db.execute(
                "SELECT COUNT(*) FROM wake_runs WHERE day = ? AND trigger = 'self'", (day,)
            ).fetchone()[0]
            return used < room_cap and (
                later_cap is None or _later_wakes(db, agent_id, day) < later_cap
            )

        return await self._run(op)

    async def finish_run(
        self,
        run_id: int,
        status: str,
        message_id: int | None = None,
        cost_usd: float | None = None,
        error: str | None = None,
        counts_as_turn: bool = True,
        *,
        seen_through: int | None = None,
        trace: str | None = None,
    ) -> None:
        def op(db: sqlite3.Connection) -> None:
            row = db.execute(
                "UPDATE wake_runs SET finished_at = ?, status = ?, message_id = ?,"
                " cost_usd = ?, error = ?, counts_as_turn = ? WHERE id = ?",
                (utcnow(), status, message_id, cost_usd, error, counts_as_turn, run_id),
            )
            if seen_through is not None and row.rowcount:
                agent_id, during_rest = db.execute(
                    "SELECT agent_id, during_rest FROM wake_runs WHERE id = ?", (run_id,)
                ).fetchone()
                _set_cursor(db, agent_id, seen_through)
                if during_rest:
                    # Keep anything that arrived after the bell's snapshot deferred.
                    db.execute(
                        "UPDATE room_state SET value = '' WHERE key = ?"
                        " AND NOT EXISTS (SELECT 1 FROM messages WHERE id > ? AND author != ?)",
                        (f"deferred:{agent_id}", seen_through, agent_id),
                    )
            if trace is not None and row.rowcount:
                _save_trace(db, run_id, trace)
                self._prune_run_traces(db)

        await self._run(op)

    async def save_run_trace(self, run_id: int, payload: str) -> None:
        await self._run(lambda db: _save_trace(db, run_id, payload))

    def _prune_run_traces(self, db: sqlite3.Connection) -> None:
        if self._run_log.retention_runs is not None:
            db.execute(
                "DELETE FROM wake_run_traces WHERE run_id IN ("
                " SELECT run_id FROM wake_run_traces JOIN wake_runs ON id = run_id"
                " WHERE status != 'running' ORDER BY run_id DESC LIMIT -1 OFFSET ?)",
                (self._run_log.retention_runs,),
            )
        else:
            cutoff = datetime.now(UTC) - timedelta(days=self._run_log.retention_days)
            db.execute(
                "DELETE FROM wake_run_traces WHERE run_id IN ("
                " SELECT run_id FROM wake_run_traces JOIN wake_runs ON id = run_id"
                " WHERE status != 'running' AND started_at < ?)",
                (cutoff.isoformat(timespec="milliseconds"),),
            )

    async def prune_run_traces(self) -> None:
        await self._run(self._prune_run_traces)

    async def run_trace(self, run_id: int) -> dict[str, Any] | None:
        def op(db: sqlite3.Connection) -> dict[str, Any] | None:
            self._prune_run_traces(db)
            row = db.execute(
                "SELECT id, agent_id, trigger, started_at, finished_at, status, message_id,"
                " cost_usd, error, payload FROM wake_run_traces"
                " JOIN wake_runs ON id = run_id WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            run = dict(row)
            payload = json.loads(run.pop("payload"))
            return {"run": run, **payload}

        return await self._run(op)

    async def claude_cost_delta(
        self, session_id: str, total_usd: float, *, update: bool = True
    ) -> float | None:
        def op(db: sqlite3.Connection) -> float | None:
            if update:
                db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT total_usd FROM claude_session_costs WHERE session_id = ?", (session_id,)
            ).fetchone()
            if update:
                db.execute(
                    "INSERT INTO claude_session_costs (session_id, total_usd) VALUES (?, ?)"
                    " ON CONFLICT(session_id) DO UPDATE SET total_usd = excluded.total_usd",
                    (session_id, total_usd),
                )
            if previous is None or total_usd < previous[0]:
                return None
            return round(total_usd - previous[0], 6)

        return await self._run(op)

    async def agent_turns_on(self, day: str, *, include_running: bool = True) -> int:
        """Count charged turns, optionally including reservations for active runs."""

        def op(db: sqlite3.Connection) -> int:
            row = db.execute(
                "SELECT COUNT(*) FROM wake_runs WHERE day = ? AND trigger = 'agent'"
                " AND (status IN ('ok', 'pass') OR message_id IS NOT NULL"
                " OR (? AND status = 'running'))"
                " AND counts_as_turn = 1",
                (day, include_running),
            ).fetchone()
            return int(row[0])

        return await self._run(op)

    async def agent_stats(self, agent_id: str, day: str) -> dict[str, Any]:
        def op(db: sqlite3.Connection) -> dict[str, Any]:
            totals = db.execute(
                "SELECT COUNT(CASE WHEN trigger != 'keepalive' THEN 1 END) AS runs_today,"
                " COUNT(CASE WHEN trigger = 'agent'"
                " AND (status IN ('ok', 'pass') OR message_id IS NOT NULL)"
                " AND counts_as_turn = 1 THEN 1 END) AS turns_today,"
                " SUM(cost_usd) AS cost_today_usd"
                " FROM wake_runs WHERE agent_id = ? AND day = ? AND status != 'running'",
                (agent_id, day),
            ).fetchone()
            last_run = db.execute(
                "SELECT started_at, finished_at, status, trigger FROM wake_runs"
                " WHERE agent_id = ? AND status != 'running' AND trigger != 'keepalive'"
                " ORDER BY id DESC LIMIT 1",
                (agent_id,),
            ).fetchone()
            return {**dict(totals), "last_run": dict(last_run) if last_run else None}

        return await self._run(op)

    async def recent_runs(
        self, agent_id: str, limit: int, *, include_keepalive: bool = True
    ) -> list[dict[str, Any]]:
        def op(db: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = db.execute(
                "SELECT id, trigger, started_at, finished_at, status, message_id, cost_usd, error"
                " FROM wake_runs WHERE agent_id = ? AND status != 'running'"
                " AND (? OR trigger != 'keepalive')"
                " ORDER BY id DESC LIMIT ?",
                (agent_id, include_keepalive, limit),
            )
            return [dict(row) for row in rows]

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
        await self._run(lambda db: _set_state(db, key, value))

    async def delete_state(self, key: str) -> None:
        await self._run(lambda db: db.execute("DELETE FROM room_state WHERE key = ?", (key,)))

    async def get_or_create_state(self, key: str, create: Callable[[], str]) -> str:
        def op(db: sqlite3.Connection) -> str:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM room_state WHERE key = ?", (key,)).fetchone()
            if row is not None:
                return row[0]
            value = create()
            _set_state(db, key, value)
            return value

        return await self._run(op)


def _set_state(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO room_state (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _later_wakes(db: sqlite3.Connection, agent_id: str, day: str) -> int:
    row = db.execute(
        "SELECT value FROM room_state WHERE key = ?", (f"later-count:{agent_id}",)
    ).fetchone()
    if row is not None:
        saved_day, count = row[0].split()
        if saved_day == day:
            return int(count)
    return 0
