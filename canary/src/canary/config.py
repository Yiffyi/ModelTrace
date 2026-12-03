import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from urllib.parse import urlsplit

from .events import EventType


class ConfigError(ValueError):
    """A Canary configuration could not be loaded."""


_DEFAULT_EVENTS = frozenset((EventType.DRIFT_CONFIRMED, EventType.CHECK_FAILED))


@dataclass(frozen=True)
class BarkConfig:
    device_key: str = field(repr=False)
    server: str = "https://api.day.app"
    events: frozenset[EventType] = _DEFAULT_EVENTS


@dataclass(frozen=True)
class FeishuConfig:
    webhook: str = field(repr=False)
    secret: str | None = field(default=None, repr=False)
    events: frozenset[EventType] = _DEFAULT_EVENTS


def _notification_config(value: object) -> BarkConfig | FeishuConfig:
    if not isinstance(value, dict):
        raise ConfigError("expected a [[notifications]] table")
    kind = value.get("type")
    if kind == "bark":
        allowed = {"type", "events", "server", "device_key"}
    elif kind == "feishu":
        allowed = {"type", "events", "webhook", "secret"}
    else:
        raise ConfigError("type must be bark or feishu")
    if value.keys() - allowed:
        raise ConfigError(f"unknown {kind} field (allowed: {', '.join(sorted(allowed))})")

    events = _DEFAULT_EVENTS
    if "events" in value:
        raw_events = value["events"]
        if not isinstance(raw_events, list) or any(
            not isinstance(item, str) or item not in EventType for item in raw_events
        ):
            raise ConfigError(f"events must be a list drawn from {', '.join(EventType)}")
        events = frozenset(EventType(item) for item in raw_events)

    def text(key: str, default: str | None = None) -> str:
        item = value.get(key, default)
        if not isinstance(item, str) or not item.strip() or not item.isprintable():
            raise ConfigError(f"{key} must be a non-empty string without control characters")
        return item

    def url(key: str, default: str | None = None) -> str:
        item = text(key, default)
        try:
            parts = urlsplit(item)
            if (
                parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.fragment or (key == "server" and parts.query) or any(char.isspace() for char in item)
            ):
                raise ValueError
            _ = parts.port  # Validate the optional port.
        except ValueError:
            raise ConfigError(f"{key} must be a valid HTTP(S) URL") from None
        return item

    if kind == "bark":
        return BarkConfig(text("device_key"), url("server", BarkConfig.server), events)
    return FeishuConfig(url("webhook"), text("secret") if "secret" in value else None, events)


@dataclass(frozen=True)
class Config:
    codex_home: Path
    model: str
    effort: str
    profile: str | None = None
    interval_seconds: int = 21_600
    timeout_seconds: int = 300
    max_samples: int = 3
    early_stop_probability: float | None = None
    database: Path = Path("canary.sqlite3")
    workdir: Path = Path("probe-workdir")
    notifications: tuple[BarkConfig | FeishuConfig, ...] = ()


def load_config(path: Path) -> Config:
    try:
        path = path.expanduser().absolute()
        with path.open("rb") as file:
            values = tomllib.load(file)
    except (OSError, ValueError, RuntimeError) as error:
        raise ConfigError(f"Cannot load {path}: {error}") from error

    unknown = values.keys() - {field.name for field in fields(Config)}
    if unknown:
        names = ", ".join(repr(name) for name in sorted(unknown))
        raise ConfigError(f"{path}: unknown configuration fields: {names}")

    def string(key: str, default: str | None = None) -> str:
        if key not in values and default is None:
            raise ConfigError(f"{path}: missing required field {key!r}")
        value = values.get(key, default)
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{path}: {key!r} must be a non-empty string")
        if "\0" in value:
            raise ConfigError(f"{path}: {key!r} contains a NUL character")
        return value

    def positive_integer(key: str, default: int) -> int:
        value = values.get(key, default)
        if type(value) is not int or value < 1:
            raise ConfigError(f"{path}: {key!r} must be a positive integer")
        return value

    def location(key: str, default: Path | None = None) -> Path:
        value = string(key, str(default) if default is not None else None)
        try:
            return (path.parent / Path(value).expanduser()).resolve()
        except (OSError, RuntimeError, ValueError) as error:
            raise ConfigError(f"{path}: invalid path for {key!r}: {error}") from error

    codex_home = location("codex_home")
    if not codex_home.is_dir():
        raise ConfigError(
            f"{path}: 'codex_home' must point to an existing directory: {codex_home}"
        )

    probability = values.get("early_stop_probability")
    if probability is not None and (
        type(probability) not in (int, float) or not 0 <= probability <= 1
    ):
        raise ConfigError(f"{path}: 'early_stop_probability' must be a number between 0 and 1 inclusive")

    channels = values.get("notifications", [])
    if not isinstance(channels, list):
        raise ConfigError(f"{path}: expected an array of [[notifications]] tables")
    notifications = []
    for index, channel in enumerate(channels, start=1):
        try:
            notifications.append(_notification_config(channel))
        except ConfigError as error:
            raise ConfigError(f"{path}: notifications #{index}: {error}") from None
    return Config(
        codex_home=codex_home,
        model=string("model"),
        effort=string("effort"),
        profile=string("profile") if "profile" in values else None,
        interval_seconds=positive_integer("interval_seconds", Config.interval_seconds),
        timeout_seconds=positive_integer("timeout_seconds", Config.timeout_seconds),
        max_samples=positive_integer("max_samples", Config.max_samples),
        early_stop_probability=float(probability) if probability is not None else None,
        database=location("database", Config.database),
        workdir=location("workdir", Config.workdir),
        notifications=tuple(notifications),
    )
