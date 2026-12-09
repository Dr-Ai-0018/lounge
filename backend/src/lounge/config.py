"""Load and validate the Lounge configuration file.

The config is the only place where a deployment's people, agents, sessions and limits live;
the code itself never names a specific member. Invalid configs are rejected at startup with
a message pointing at the offending field.
"""

from __future__ import annotations

import os
import re
import tomllib
from datetime import time
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    IPvAnyAddress,
    ValidationError,
    field_validator,
    model_validator,
)

from .avatars import validate_avatar_emoji
from .wake.schedule import Bedtime

MEMBER_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"
CONFIG_ENV = "LOUNGE_CONFIG"
SKIM_RECENT_MESSAGES = 30


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ServerConfig(_Strict):
    host: str = "127.0.0.1"
    port: int = Field(8790, ge=1, le=65535)
    data_dir: Path = Path("./data")
    # Built frontend to serve at "/". Unset: use frontend/dist from the source checkout if built.
    static_dir: Path | None = None


class AuthConfig(_Strict):
    enabled: bool = False
    session_days: int = Field(30, ge=1)
    secure_cookie: bool = True
    # Local reverse proxies; their X-Forwarded-For is believed (guide/auth.md).
    trusted_proxies: list[IPvAnyAddress] = Field(
        default_factory=lambda: ["127.0.0.1", "::1"]  # type: ignore[list-item]
    )


class RoomConfig(_Strict):
    name: str = "Lounge"
    reactions: list[str] = Field(
        default_factory=lambda: ["❤️", "😂", "👍", "🥺", "🌙", "☕"],
        min_length=1,
        max_length=12,
    )

    @field_validator("reactions")
    @classmethod
    def _valid_reactions(cls, value: list[str]) -> list[str]:
        if any(not emoji.strip() for emoji in value):
            raise ValueError("reactions must be non-empty strings")
        if len(set(value)) != len(value):
            raise ValueError("reactions must not contain duplicates")
        return value


_WakeDelaySeconds = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]


class LimitsConfig(_Strict):
    agent_turns_per_day: int = Field(20, ge=0)
    self_wakes_per_day: int = Field(6, ge=0, strict=True)
    later_wakes_per_agent_per_day: int = Field(3, ge=0, strict=True)
    timezone: str = "UTC"
    history_page_size: int = Field(50, ge=1, le=500)
    unread_message_limit: int = Field(100, ge=SKIM_RECENT_MESSAGES, le=2**63 - 1, strict=True)
    max_message_chars: int = Field(20000, ge=1)
    wake_delay_seconds: tuple[_WakeDelaySeconds, _WakeDelaySeconds] = (2, 20)

    @field_validator("wake_delay_seconds")
    @classmethod
    def _ordered_wake_delay(cls, value: tuple[float, float]) -> tuple[float, float]:
        minimum, maximum = value
        if minimum > maximum:
            raise ValueError("minimum wake delay must be at most the maximum")
        return value

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value


class RunLogConfig(_Strict):
    retention_days: int = Field(30, ge=1, le=36500)
    retention_runs: int | None = Field(None, ge=1, le=2**63 - 1)
    message_thoughts: bool = False


class _AdapterBase(_Strict):
    timeout_seconds: float = Field(300, gt=0, le=3600)
    extra_args: list[str] = Field(default_factory=list)
    # Working directory for the agent process. Claude Code finds sessions by project
    # directory, so set this to the directory the session was created in.
    cwd: Path | None = None


class ClaudeCliAdapter(_AdapterBase):
    type: Literal["claude_cli"]
    session_id: str | None = Field(None, min_length=1)
    executable: str = "claude"
    # Per wake-up spending cap passed to --max-budget-usd; unset means no cap.
    max_budget_usd: float | None = Field(None, gt=0)
    # Woken agents only chat by default; loosen per member if you trust the room.
    allow_tools: bool = False


class CodexCliAdapter(_AdapterBase):
    type: Literal["codex_cli"]
    session_id: str | None = Field(None, min_length=1)
    executable: str = "codex"
    profile: str | None = None
    sandbox: Literal["read-only", "workspace-write"] = "read-only"


class CommandAdapter(_AdapterBase):
    """Run an arbitrary command: prompt on stdin, reply on stdout. Used for tests and scripts."""

    type: Literal["command"]
    argv: list[str] = Field(min_length=1)


AdapterConfig = Annotated[
    ClaudeCliAdapter | CodexCliAdapter | CommandAdapter, Field(discriminator="type")
]


class MemoryConfig(_Strict):
    dir: Path
    budget_tokens: int = Field(1700, ge=1, strict=True)


_KeepaliveMinute = Annotated[int, Field(gt=0, lt=60, strict=True)]
_KeepaliveRange = tuple[_KeepaliveMinute, _KeepaliveMinute]


class RhythmConfig(_Strict):
    session: Literal["persistent", "daily", "idle"] = "persistent"
    idle_rotate_minutes: int | None = Field(None, gt=0, strict=True)
    keepalive_minutes: _KeepaliveRange | None = None
    keepalive_early_minutes: _KeepaliveRange = (30, 45)
    keepalive_early_chance: float = Field(0.2, ge=0, le=1, strict=True)
    keepalive_max: int = Field(3, gt=0, strict=True)
    consolidate: bool = False

    @field_validator("keepalive_minutes", mode="before")
    @classmethod
    def _legacy_keepalive_minutes(cls, value: object) -> object:
        return (value, value) if type(value) is int else value

    @field_validator("keepalive_minutes", "keepalive_early_minutes")
    @classmethod
    def _ordered_keepalive_minutes(cls, value: _KeepaliveRange | None) -> _KeepaliveRange | None:
        if value is not None and value[0] > value[1]:
            raise ValueError("minimum keepalive interval must be at most the maximum")
        return value

    @model_validator(mode="after")
    def _idle_threshold(self) -> RhythmConfig:
        if (self.session == "idle") != (self.idle_rotate_minutes is not None):
            raise ValueError("idle_rotate_minutes is required and only used for idle sessions")
        return self


class ScheduleConfig(_Strict):
    online: list[str] | None = Field(None, min_length=1)
    bedtime: tuple[str, str] | None = None
    drowsy_jitter_minutes: int = Field(0, ge=0, strict=True)
    wake_jitter_minutes: int = Field(0, ge=0, strict=True)

    @field_validator("online")
    @classmethod
    def _valid_windows(cls, windows: list[str] | None) -> list[str] | None:
        for window in windows or ():
            if not re.fullmatch(
                r"(?:[01][0-9]|2[0-3]):[0-5][0-9]-(?:[01][0-9]|2[0-3]):[0-5][0-9]", window
            ):
                raise ValueError("online windows must use HH:MM-HH:MM")
            if window[:5] == window[6:]:
                raise ValueError("online windows need different start and end times")
        return windows

    @model_validator(mode="after")
    def _valid_bedtime(self) -> ScheduleConfig:
        if self.drowsy_jitter_minutes and self.bedtime is None:
            raise ValueError("drowsy_jitter_minutes needs bedtime")
        if self.wake_jitter_minutes and not self.online:
            raise ValueError("wake_jitter_minutes needs online windows")
        if self.bedtime is not None:
            if not self.online:
                raise ValueError("bedtime needs online windows")
            if any(not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", t) for t in self.bedtime):
                raise ValueError("bedtime times must use HH:MM")
            starts = [time.fromisoformat(window[:5]) for window in self.online]
            Bedtime.from_times(starts, self.bedtime)
        return self


class MemberConfig(_Strict):
    id: str = Field(pattern=MEMBER_ID_PATTERN)
    display_name: str = Field(min_length=1, max_length=64)
    kind: Literal["human", "agent"]
    color: str | None = Field(None, pattern=r"^#[0-9a-fA-F]{6}$")
    avatar_emoji: str | None = None
    # What others in the room usually call this member, shown to agents when they wake.
    nicknames: list[Annotated[str, Field(min_length=1, max_length=32)]] = Field(
        default_factory=list, max_length=12
    )
    persona_file: Path | None = None
    adapter: AdapterConfig | None = None
    memory: MemoryConfig | None = None
    rhythm: RhythmConfig = Field(default_factory=RhythmConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)

    @field_validator("avatar_emoji")
    @classmethod
    def _avatar_emoji(cls, value: str | None) -> str | None:
        return validate_avatar_emoji(value) if value is not None else None

    @model_validator(mode="after")
    def _adapter_matches_kind(self) -> MemberConfig:
        if self.kind == "agent" and self.adapter is None:
            raise ValueError(f"agent {self.id!r} needs an [members.adapter] table")
        if self.kind == "human" and (self.adapter is not None or self.persona_file is not None):
            raise ValueError(f"human {self.id!r} cannot have an adapter or persona_file")
        if self.kind == "human" and (
            self.memory is not None
            or self.rhythm != RhythmConfig()
            or self.schedule.online is not None
        ):
            raise ValueError("memory, rhythm and schedule are agent settings")
        if self.rhythm.session in ("daily", "idle") and self.memory is None:
            raise ValueError("daily and idle sessions need a [members.memory] table")
        if self.rhythm.session == "idle" and isinstance(self.adapter, CommandAdapter):
            raise ValueError("idle sessions need a session adapter")
        if self.rhythm.keepalive_minutes is not None and not isinstance(
            self.adapter, ClaudeCliAdapter
        ):
            raise ValueError("keepalive_minutes needs the Claude CLI adapter")
        if self.rhythm.consolidate and (
            self.rhythm.session == "persistent" or isinstance(self.adapter, CommandAdapter)
        ):
            raise ValueError("consolidation needs daily or idle rotation and a session adapter")
        if self.memory is not None and (
            (isinstance(self.adapter, ClaudeCliAdapter) and self.adapter.allow_tools)
            or (isinstance(self.adapter, CodexCliAdapter) and self.adapter.sandbox != "read-only")
        ):
            raise ValueError("memory needs Claude tools disabled or Codex read-only sandbox")
        return self


class LoungeConfig(_Strict):
    server: ServerConfig = Field(default_factory=ServerConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    room: RoomConfig = Field(default_factory=RoomConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    run_log: RunLogConfig = Field(default_factory=RunLogConfig)
    members: list[MemberConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _members_consistent(self) -> LoungeConfig:
        ids = [m.id for m in self.members]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate member ids: {', '.join(dupes)}")
        humans = [m for m in self.members if m.kind == "human"]
        if len(humans) != 1:
            raise ValueError(f"v1 needs exactly one human member, found {len(humans)}")
        return self

    @property
    def human(self) -> MemberConfig:
        return next(m for m in self.members if m.kind == "human")

    @property
    def agents(self) -> list[MemberConfig]:
        return [m for m in self.members if m.kind == "agent"]

    def member(self, member_id: str) -> MemberConfig | None:
        return next((m for m in self.members if m.id == member_id), None)


class ConfigError(Exception):
    """Raised when the config file is missing, unreadable or invalid."""


def _format_validation(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "(root)"
        lines.append(f"  {loc}: {err['msg']}")
    return "\n".join(lines)


def load_config(path: Path | str | None = None) -> LoungeConfig:
    """Read the TOML config at `path` (or $LOUNGE_CONFIG) and validate it.

    Relative paths inside the config (data_dir, persona_file, memory.dir) resolve against the
    config file's directory so the service does not depend on its working directory.
    """
    raw_path = path if path is not None else os.environ.get(CONFIG_ENV)
    if not raw_path:
        raise ConfigError(f"no config file given; pass a path or set {CONFIG_ENV}")
    config_path = Path(raw_path).expanduser().resolve()
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {config_path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"config file is not valid TOML ({config_path}): {exc}") from exc
    try:
        config = LoungeConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"invalid config {config_path}:\n{_format_validation(exc)}") from exc
    return _resolve_paths(config, config_path.parent)


def _resolve_paths(config: LoungeConfig, base: Path) -> LoungeConfig:
    def resolve(p: Path) -> Path:
        p = p.expanduser()
        return p if p.is_absolute() else (base / p).resolve()

    server_update: dict[str, object] = {"data_dir": resolve(config.server.data_dir)}
    if config.server.static_dir:
        server_update["static_dir"] = resolve(config.server.static_dir)
    server = config.server.model_copy(update=server_update)
    members = []
    for m in config.members:
        update: dict[str, object] = {}
        if m.persona_file:
            update["persona_file"] = resolve(m.persona_file)
        if m.memory:
            update["memory"] = m.memory.model_copy(update={"dir": resolve(m.memory.dir).resolve()})
        if m.adapter and m.adapter.cwd:
            update["adapter"] = m.adapter.model_copy(update={"cwd": resolve(m.adapter.cwd)})
        members.append(m.model_copy(update=update) if update else m)
    memory_dirs = [member.memory.dir for member in members if member.memory is not None]
    if len(memory_dirs) != len(set(memory_dirs)):
        raise ConfigError("each member needs a separate memory directory")
    return config.model_copy(update={"server": server, "members": members})
