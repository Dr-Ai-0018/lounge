"""Append existing conversation history to the room, e.g. notes from before Lounge existed.

Input is JSONL: one object per line with `author` (a member id), `body` and optionally
`created_at` (ISO 8601; defaults to now). Lines are validated before anything is written.
Imported messages wake nobody.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from .config import LoungeConfig
from .store import Store


class ImportError_(Exception):  # noqa: N801 - avoid shadowing the builtin ImportError
    pass


def _parse(config: LoungeConfig, path: Path) -> list[tuple[str, str, str | None]]:
    rows = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ImportError_(f"cannot read {path}: {exc}") from exc
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ImportError_(f"line {n}: not valid JSON ({exc.msg})") from exc
        if not isinstance(obj, dict):
            raise ImportError_(f"line {n}: expected an object")
        author, body, created = obj.get("author"), obj.get("body"), obj.get("created_at")
        if not isinstance(author, str) or config.member(author) is None:
            raise ImportError_(f"line {n}: author {author!r} is not a configured member id")
        if not isinstance(body, str) or not body.strip():
            raise ImportError_(f"line {n}: body must be a non-empty string")
        if created is not None:
            try:
                ts = datetime.fromisoformat(str(created))
            except ValueError as exc:
                raise ImportError_(f"line {n}: created_at is not ISO 8601") from exc
            if ts.tzinfo is None:
                raise ImportError_(f"line {n}: created_at needs a timezone offset")
            created = ts.astimezone(UTC).isoformat(timespec="milliseconds")
        rows.append((author, body.strip(), created))
    return rows


def import_jsonl(config: LoungeConfig, file: str | Path) -> int:
    rows = _parse(config, Path(file))
    store = Store(config.server.data_dir)

    async def write() -> None:
        for author, body, created in rows:
            await store.add_message(author, body, meta={"imported": True}, created_at=created)

    try:
        asyncio.run(write())
    finally:
        store.close()
    return len(rows)
