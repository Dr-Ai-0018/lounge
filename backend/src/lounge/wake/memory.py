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

from ..config import ConfigError, LoungeConfig, MemberConfig, MemoryConfig

SECTION_BUDGETS = {
    "people": 400,
    "lore": 300,
    "threads": 250,
    "days": 550,
    "notes-to-self": 150,
}
EDITABLE = tuple(SECTION_BUDGETS)
PERSONA_MAX_BYTES = 3000
BACKUP_DAYS = 14
# Han, kana, Hangul, Bopomofo, and East Asian punctuation and compatibility forms.
CJK = re.compile(
    r"[\u1100-\u11ff\u2e80-\u2fff\u3000-\u30ff\u3100-\u312f\u3130-\u318f"
    r"\u31a0-\u31bf\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\ua960-\ua97f"
    r"\uac00-\ud7ff\uf900-\ufaff\uff01-\uff60\uff66-\uff9f"
    r"\U0001b000-\U0001b16f\U00020000-\U0002fa1f\U00030000-\U000323af]"
)


class MemoryError_(ValueError):
    """The memory package or proposed change does not meet the file contract."""


def _estimate_tokens(text: str) -> int:
    other = CJK.sub("", text)
    try:
        other_bytes = len(other.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise MemoryError_("memory must be valid UTF-8") from exc
    return len(text) - len(other) + (other_bytes + 2) // 3


def memory_packet(sections: dict[str, str]) -> str:
    return "\n\n".join(
        f"## {name}\n{text.strip()}"
        for name in ("persona", *EDITABLE)
        if (text := sections.get(name, "")).strip()
    )


def _validate_notes(config: MemoryConfig, sections: dict[str, str]) -> None:
    notes = {name: sections[name] for name in EDITABLE if name in sections}
    for name, text in notes.items():
        if _estimate_tokens(text) > SECTION_BUDGETS[name]:
            raise MemoryError_(f"{name}.md exceeds its {SECTION_BUDGETS[name]} token budget")
    if _estimate_tokens(memory_packet(notes)) > config.budget_tokens:
        raise MemoryError_(f"memory package exceeds its {config.budget_tokens} token budget")


def _read_text(
    path: Path, label: str, max_bytes: int, overflow: str, *, follow_symlinks: bool = False
) -> str | None:
    flags = os.O_RDONLY | os.O_NONBLOCK
    if not follow_symlinks:
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise MemoryError_(f"{label} must be a regular file")
        with os.fdopen(fd, "rb", closefd=False) as file:
            raw = file.read(max_bytes + 1)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        raise MemoryError_(overflow)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MemoryError_(f"{label} must be valid UTF-8") from exc


def _read_persona(path: Path, label: str, *, follow_symlinks: bool = False) -> str | None:
    return _read_text(
        path,
        label,
        PERSONA_MAX_BYTES,
        f"{label} exceeds its {PERSONA_MAX_BYTES} byte limit",
        follow_symlinks=follow_symlinks,
    )


def read_persona_file(agent: MemberConfig) -> str | None:
    if agent.persona_file is None:
        return None
    persona = _read_persona(agent.persona_file, "persona_file", follow_symlinks=True)
    if persona is None:
        raise MemoryError_("persona_file is missing")
    return persona


def check_personas(config: LoungeConfig) -> None:
    for agent in config.agents:
        try:
            if agent.memory is not None:
                _read_persona(agent.memory.dir / "persona.md", "persona.md")
            read_persona_file(agent)
        except (MemoryError_, OSError) as exc:
            raise ConfigError(f"member {agent.id}: {exc}") from exc


def read_memory(config: MemoryConfig) -> dict[str, str]:
    if not config.dir.is_dir():
        raise MemoryError_("memory directory is missing")
    sections = {}
    persona = _read_persona(config.dir / "persona.md", "persona.md")
    if persona is not None:
        sections["persona"] = persona
    for name, limit in SECTION_BUDGETS.items():
        path = config.dir / f"{name}.md"
        # An estimated token covers at most four bytes for supplementary CJK characters.
        value = _read_text(
            path, path.name, 4 * limit, f"{path.name} exceeds its {limit} token budget"
        )
        if value is not None:
            sections[name] = value
    _validate_notes(config, sections)
    return sections


def _unique_object(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise MemoryError_("memory updates must not contain duplicate keys")
        result[key] = value
    return result


def parse_update(text: str) -> dict[str, str]:
    # One estimated token can cover three ASCII characters, each escaped as six in JSON.
    if len(text) > 18 * sum(SECTION_BUDGETS.values()) + 1024:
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
) -> None:
    if updates.keys() - SECTION_BUDGETS.keys():
        raise MemoryError_("memory update contains an unknown section")
    _validate_notes(config, original | updates)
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
