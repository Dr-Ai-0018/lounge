"""Read a member's memory and publish validated bedtime updates."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import MemoryConfig

SECTION_BUDGETS = {
    "persona": 600,
    "people": 600,
    "lore": 400,
    "threads": 300,
    "days": 700,
    "notes-to-self": 150,
}
EDITABLE = tuple(name for name in SECTION_BUDGETS if name != "persona")
BACKUP_DAYS = 14


class MemoryError_(ValueError):
    """The memory package or proposed change does not meet the file contract."""


def _token_bound(text: str) -> int:
    # A byte-level upper bound independent of the CLI provider and tokenizer.
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise MemoryError_("memory must be valid UTF-8") from exc


def memory_packet(sections: dict[str, str]) -> str:
    return "\n\n".join(
        f"## {name}\n{text.strip()}"
        for name in SECTION_BUDGETS
        if (text := sections.get(name, "")).strip()
    )


def validate_memory(config: MemoryConfig, sections: dict[str, str]) -> None:
    for name, text in sections.items():
        if _token_bound(text) > SECTION_BUDGETS[name]:
            raise MemoryError_(f"{name}.md exceeds its {SECTION_BUDGETS[name]} token budget")
    if _token_bound(memory_packet(sections)) > config.budget_tokens:
        raise MemoryError_(f"memory package exceeds its {config.budget_tokens} token budget")


def read_memory(config: MemoryConfig) -> dict[str, str]:
    if not config.dir.is_dir():
        raise MemoryError_("memory directory is missing")
    sections = {}
    for name, limit in SECTION_BUDGETS.items():
        path = config.dir / f"{name}.md"
        try:
            # Refuse links and special files. The configured directory is the write boundary.
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise MemoryError_(f"{path.name} must be a regular file")
            raw = file.read(limit + 1)
        if len(raw) > limit:
            raise MemoryError_(f"{path.name} exceeds its {limit} token budget")
        try:
            sections[name] = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MemoryError_(f"{path.name} must be valid UTF-8") from exc
    validate_memory(config, sections)
    return sections


def _unique_object(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise MemoryError_("memory updates must not contain duplicate keys")
        result[key] = value
    return result


def parse_update(text: str) -> dict[str, str]:
    # Accept JSON escaping, including an output where every character is escaped.
    if len(text) > 12 * sum(SECTION_BUDGETS[name] for name in EDITABLE) + 1024:
        raise MemoryError_("memory update is too large")
    text = text.strip()
    if text.startswith("```json\n") and text.endswith("\n```"):
        text = text[len("```json\n") : -len("\n```")]
    try:
        result = json.loads(text, object_pairs_hook=_unique_object)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise MemoryError_("expected a JSON object with complete memory sections") from exc
    if not isinstance(result, dict) or any(
        name not in EDITABLE or not isinstance(value, str) for name, value in result.items()
    ):
        raise MemoryError_("memory update contains an unknown section or a non-text value")
    return {name: value.strip() + "\n" if value.strip() else "" for name, value in result.items()}


def _backup(backup_dir: Path, day: date, sections: dict[str, str]) -> None:
    if backup_dir.is_symlink():
        raise MemoryError_("memory backup directory must not be a symlink")
    backup_dir.mkdir(mode=0o700, exist_ok=True)
    target = backup_dir / day.isoformat()
    if target.exists() or target.is_symlink():
        if target.is_symlink() or not target.is_dir():
            raise MemoryError_("daily backup must be a directory")
        return  # Keep the snapshot from before this day's first write.
    with TemporaryDirectory(prefix=".staging-", dir=backup_dir) as temporary:
        snapshot = Path(temporary) / "snapshot"
        snapshot.mkdir(mode=0o700)
        for name, value in sections.items():
            _stage(snapshot / f"{name}.md", value)
        _sync_dir(snapshot)
        snapshot.rename(target)
        _sync_dir(backup_dir)
        _sync_dir(backup_dir.parent)


def publish_memory(
    config: MemoryConfig,
    day: date,
    original: dict[str, str],
    updates: dict[str, str],
    *,
    fallback_persona: str,
) -> None:
    validate_memory(config, {"persona": fallback_persona} | original | updates)
    if read_memory(config) != original:
        raise MemoryError_("memory changed during consolidation; try again")
    changed = {name: value for name, value in updates.items() if original.get(name) != value}
    backups = config.dir / ".backups"
    if backups.is_symlink():
        raise MemoryError_("memory backup directory must not be a symlink")
    if backups.exists():
        cutoff = (day - timedelta(days=BACKUP_DAYS - 1)).isoformat()
        for path in backups.iterdir():
            if (
                not path.is_symlink()
                and path.is_dir()
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.name)
                and path.name < cutoff
            ):
                shutil.rmtree(path)
    if not changed:
        return

    _backup(backups, day, original)
    with TemporaryDirectory(prefix=".memory-", dir=config.dir) as temporary:
        staging = Path(temporary)
        for name, value in changed.items():
            _stage(staging / name, value)
            if name in original:
                _stage(staging / f"{name}.old", original[name])
        published = []
        try:
            for name in changed:
                (staging / name).replace(config.dir / f"{name}.md")
                published.append(name)
            _sync_dir(config.dir)
        except OSError:
            for name in reversed(published):
                path = config.dir / f"{name}.md"
                if name in original:
                    (staging / f"{name}.old").replace(path)
                else:
                    path.unlink()
            _sync_dir(config.dir)
            raise


def _stage(path: Path, value: str) -> None:
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8"
    ) as file:
        file.write(value)
        file.flush()
        os.fsync(file.fileno())


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
