"""Settings: a TOML file for what to send, environment variables for secrets."""

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

MAX_DAYS = 14
_LAYOUT_FIELD = re.compile(r"\{([^{}]+)\}")


class ConfigError(Exception):
    """The settings are missing or wrong."""


@dataclass(frozen=True)
class SyncServer:
    url: str
    username: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class HintRule:
    """Which intervals, in days, show how much of the initials. New and lapsed cards count as 0."""

    full_until: int
    start_until: int = -1  # only the first three characters
    start_has_button: bool = False
    button_until: int = -1  # nothing, but they can be asked for


@dataclass(frozen=True)
class CardLayout:
    question: tuple[str, ...]
    answer: tuple[str, ...]
    initials: str | None = None
    hint: HintRule | None = None

    def field_names(self) -> set[str]:
        names = {name for line in self.question + self.answer for name in _LAYOUT_FIELD.findall(line)}
        return names | ({self.initials} if self.initials else set())


@dataclass(frozen=True)
class Config:
    sync: SyncServer
    decks: tuple[str, ...]
    days: int
    layouts: Mapping[tuple[str, str], CardLayout]  # by note type and card template


def load_config(path: Path, env: Mapping[str, str] = os.environ) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        decks = _strings(data, "decks")
        days = int(data.get("days", 7))
        layouts = {
            (layout["note_type"], layout["template"]): _layout(layout, data.get("hints", {}))
            for layout in data.get("layouts", [])
        }
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError, ValueError) as error:
        raise ConfigError(f"{path}: {error!r}") from error
    if not decks or not 1 <= days <= MAX_DAYS:
        raise ConfigError(f"{path}: needs at least one deck, and 1 to {MAX_DAYS} days")
    # Anki starts a new day by the local clock, so UTC would put evening answers
    # on the wrong day.
    try:
        ZoneInfo(_required(env, "TZ"))
    except (KeyError, ValueError, OSError) as error:
        raise ConfigError(f"TZ: unknown time zone {env['TZ']!r}") from error
    sync = SyncServer(
        url=_required(env, "ANKI_SYNC_URL"),
        username=_required(env, "ANKI_SYNC_USERNAME"),
        password=_required(env, "ANKI_SYNC_PASSWORD"),
    )
    return Config(sync=sync, decks=decks, days=days, layouts=layouts)


def _layout(data: Mapping[str, Any], hints: Mapping[str, Any]) -> CardLayout:
    has_hint = "initials" in data
    if has_hint:
        if not isinstance(data["initials"], str):
            raise TypeError("initials must be the name of a field")
        if not all(isinstance(value, int) for value in hints[data["hint"]].values()):
            raise TypeError("the days of a hint must be whole numbers")
    return CardLayout(
        question=_strings(data, "question"),
        answer=_strings(data, "answer"),
        initials=data.get("initials"),
        hint=HintRule(**hints[data["hint"]]) if has_hint else None,
    )


def _strings(data: Mapping[str, Any], name: str) -> tuple[str, ...]:
    value = data[name]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise TypeError(f"{name} must be a list of strings")
    return tuple(value)


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    if not value:
        raise ConfigError(f"{name} is not set")
    return value
