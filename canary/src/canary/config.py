import re
import tomllib
from dataclasses import MISSING, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from sys import float_info
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadDateError, croniter

from .events import EventType
from .rules import DEFAULT_RULES, RULES


class ConfigError(ValueError):
    """Canary could not use its configuration."""


_DEFAULT_EVENTS = frozenset((EventType.DRIFT_CONFIRMED, EventType.CHECK_FAILED, EventType.RECOVERED))


def _config_text(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ConfigError(f"{key} must be a non-empty string without control characters")
    return value


def _http_url(item: str, key: str, *, allow_query: bool = False) -> str:
    try:
        parts = urlsplit(item)
        if (
            parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.fragment or (not allow_query and parts.query) or any(char.isspace() for char in item)
        ):
            raise ValueError
        _ = parts.port  # Validate the optional port.
    except ValueError:
        raise ConfigError(f"{key} must be a valid HTTP(S) URL") from None
    return item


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


@dataclass(frozen=True)
class CprConfig:
    base_url: str
    admin_api_key: str = field(repr=False)
    probe_prefix: str
    target_group_name: str
    provider_name: str = "canary_cpr"
    drift_group_name: str | None = None
    recovery_group_name: str | None = None
    workers: int = 1
    timeout_seconds: float = 10.0
    max_retries: int = 2
    retry_delay_seconds: float = 1.0
    spot_check_probability: float = 1.0

    def probe_name(self, worker: int) -> str:
        return f"{self.probe_prefix}:{worker}"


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
        return _config_text(value.get(key, default), key)

    def url(key: str, default: str | None = None) -> str:
        return _http_url(text(key, default), key, allow_query=key == "webhook")

    if kind == "bark":
        return BarkConfig(text("device_key"), url("server", BarkConfig.server), events)
    return FeishuConfig(url("webhook"), text("secret") if "secret" in value else None, events)


def _cpr_config(value: object) -> CprConfig:
    if not isinstance(value, dict):
        raise ConfigError("expected a [cpr] table")
    config_fields = fields(CprConfig)
    allowed = {item.name for item in config_fields}
    required = {
        item.name for item in config_fields
        if item.default is MISSING and item.default_factory is MISSING
    }
    if required - value.keys():
        raise ConfigError(f"missing required fields: {', '.join(sorted(required - value.keys()))}")
    if value.keys() - allowed:
        raise ConfigError(f"unknown field (allowed: {', '.join(sorted(allowed))})")
    workers = value.get("workers", CprConfig.workers)
    if type(workers) is not int or workers < 1:
        raise ConfigError("workers must be a positive integer")
    timeout_seconds = value.get("timeout_seconds", CprConfig.timeout_seconds)
    if type(timeout_seconds) not in (int, float) or not 0 < timeout_seconds <= float_info.max:
        raise ConfigError("timeout_seconds must be a finite positive number")
    max_retries = value.get("max_retries", CprConfig.max_retries)
    if type(max_retries) is not int or max_retries < 0:
        raise ConfigError("max_retries must be a non-negative integer")
    retry_delay_seconds = value.get("retry_delay_seconds", CprConfig.retry_delay_seconds)
    if type(retry_delay_seconds) not in (int, float) or not 0 <= retry_delay_seconds <= float_info.max:
        raise ConfigError("retry_delay_seconds must be a finite non-negative number")
    spot_check_probability = value.get("spot_check_probability", CprConfig.spot_check_probability)
    if type(spot_check_probability) not in (int, float) or not 0 <= spot_check_probability <= 1:
        raise ConfigError("spot_check_probability must be a number between 0 and 1 inclusive")
    values = {
        key: _config_text(value[key], key) for key in value
        if key not in {"workers", "timeout_seconds", "max_retries", "retry_delay_seconds", "spot_check_probability"}
    }
    admin_api_key = values["admin_api_key"]
    if not admin_api_key.isascii() or any(char.isspace() for char in admin_api_key):
        raise ConfigError("admin_api_key must contain only ASCII characters without whitespace")
    if values["probe_prefix"] != values["probe_prefix"].lstrip():
        raise ConfigError("probe_prefix must start with a non-whitespace character")
    group_keys = ("target_group_name", "drift_group_name", "recovery_group_name")
    names = [values[key] for key in group_keys if key in values]
    if len(names) != len(set(names)):
        raise ConfigError("target_group_name, drift_group_name and recovery_group_name must be different")
    parts = urlsplit(_http_url(values["base_url"], "base_url"))
    if parts.path.rstrip("/").endswith("/v1"):
        raise ConfigError("base_url must point to the CPR root without the /v1 suffix")
    values["base_url"] = parts.geturl().rstrip("/")
    config = CprConfig(
        **values,
        workers=workers,
        timeout_seconds=float(timeout_seconds),
        max_retries=max_retries,
        retry_delay_seconds=float(retry_delay_seconds),
        spot_check_probability=float(spot_check_probability),
    )
    for key in group_keys:
        name = values.get(key, "")
        prefix, _, suffix = name.rpartition(":")
        if prefix == config.probe_prefix and suffix == "manual":
            raise ConfigError(f"{key} conflicts with the manual probe group")
        if (
            prefix == config.probe_prefix
            and len(suffix) <= len(str(workers))
            and suffix.isascii()
            and suffix.isdecimal()
        ):
            worker = int(suffix)
            if 1 <= worker <= workers and config.probe_name(worker) == name:
                raise ConfigError(f"{key} conflicts with a configured probe group")
    if ("drift_group_name" in values) != ("recovery_group_name" in values):
        raise ConfigError("configure drift_group_name and recovery_group_name together")
    return config


def _rules_config(value: object) -> tuple[str, ...]:
    if not isinstance(value, dict):
        raise ConfigError("expected a [rules] table")
    unknown = value.keys() - {"enabled"}
    if unknown:
        raise ConfigError(f"unknown fields: {', '.join(map(repr, sorted(unknown)))}")
    if "enabled" not in value:
        return DEFAULT_RULES
    enabled = value["enabled"]
    if not isinstance(enabled, list) or any(not isinstance(rule_id, str) for rule_id in enabled):
        raise ConfigError("enabled must be an array of rule IDs")
    enabled_ids = set(enabled)
    if unknown := enabled_ids - RULES.keys():
        raise ConfigError(f"enabled contains unknown rule IDs: {', '.join(map(repr, sorted(unknown)))}")
    if len(enabled_ids) != len(enabled):
        raise ConfigError("enabled contains duplicate rule IDs")
    return tuple(enabled)


@dataclass(frozen=True)
class Config:
    codex_home: Path
    model: str
    effort: str
    profile: str | None = None
    backend: str = "exec"
    max_output_chars_per_sample: int | None = None
    app_server_trace_dir: Path | None = None
    cron: str = "0 */6 * * *"
    timezone: ZoneInfo = ZoneInfo("UTC")
    timeout_seconds: int = 300
    max_samples: int = 3
    early_stop_probability: float | None = None
    accepted_model_pattern: re.Pattern[str] | None = None
    database: Path = Path("canary.sqlite3")
    workdir: Path = Path("probe-workdir")
    notifications: tuple[BarkConfig | FeishuConfig, ...] = ()
    cpr: CprConfig | None = None
    log_file: Path | None = None
    rules: tuple[str, ...] = DEFAULT_RULES
    keep_full_replies: bool = False


def next_run_time(schedule: str, timezone: ZoneInfo, after: datetime) -> datetime:
    """Return the next occurrence in the configured zone after an aware datetime."""
    cron_error = "'cron' must be a valid five-field cron expression"
    if len(schedule.split()) != 5:
        raise ConfigError(cron_error)
    try:
        return croniter(schedule, after.astimezone(timezone)).get_next(datetime)
    except CroniterBadDateError as error:
        raise ConfigError("'cron' must have a future occurrence") from error
    except ValueError as error:
        raise ConfigError(cron_error) from error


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

    def positive_integer(key: str, default: int | None = None) -> int:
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

    backend = string("backend", Config.backend)
    if backend not in ("exec", "app-server"):
        raise ConfigError(f"{path}: 'backend' must be 'exec' or 'app-server'")
    profile = string("profile") if "profile" in values else None
    if backend == "app-server" and profile is not None:
        raise ConfigError(
            f"{path}: 'profile' requires backend = 'exec'. Configure app-server in CODEX_HOME/config.toml"
        )
    max_output_chars_per_sample = None
    if "max_output_chars_per_sample" in values:
        if backend != "app-server":
            raise ConfigError(f"{path}: 'max_output_chars_per_sample' requires backend = 'app-server'")
        max_output_chars_per_sample = positive_integer("max_output_chars_per_sample")
    app_server_trace_dir = None
    if "app_server_trace_dir" in values:
        if backend != "app-server":
            raise ConfigError(f"{path}: 'app_server_trace_dir' requires backend = 'app-server'")
        app_server_trace_dir = location("app_server_trace_dir")

    schedule = string("cron", Config.cron)
    timezone = Config.timezone
    if "timezone" in values:
        timezone_name = string("timezone")
        try:
            timezone = ZoneInfo(timezone_name)
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise ConfigError(f"{path}: 'timezone' must be an IANA time zone name") from error

    try:
        next_run_time(schedule, timezone, datetime.now(timezone))
    except ConfigError as error:
        raise ConfigError(f"{path}: {error}") from error

    probability = values.get("early_stop_probability")
    if probability is not None and (
        type(probability) not in (int, float) or not 0 <= probability <= 1
    ):
        raise ConfigError(f"{path}: 'early_stop_probability' must be a number between 0 and 1 inclusive")

    accepted_model_pattern = None
    if "accepted_model_pattern" in values:
        pattern = string("accepted_model_pattern")
        try:
            accepted_model_pattern = re.compile(pattern)
        except (re.PatternError, OverflowError, RecursionError) as error:
            raise ConfigError(f"{path}: invalid 'accepted_model_pattern': {error}") from error

    channels = values.get("notifications", [])
    if not isinstance(channels, list):
        raise ConfigError(f"{path}: expected an array of [[notifications]] tables")
    notifications = []
    for index, channel in enumerate(channels, start=1):
        try:
            notifications.append(_notification_config(channel))
        except ConfigError as error:
            raise ConfigError(f"{path}: notifications #{index}: {error}") from None
    try:
        cpr = _cpr_config(values["cpr"]) if "cpr" in values else None
    except ConfigError as error:
        raise ConfigError(f"{path}: cpr: {error}") from None
    if cpr is not None and cpr.spot_check_probability < 1 and backend != "app-server":
        raise ConfigError(f"{path}: cpr.spot_check_probability < 1 requires backend = 'app-server'")
    try:
        rules = _rules_config(values["rules"]) if "rules" in values else Config.rules
    except ConfigError as error:
        raise ConfigError(f"{path}: rules: {error}") from None
    keep_full_replies = values.get("keep_full_replies", Config.keep_full_replies)
    if type(keep_full_replies) is not bool:
        raise ConfigError(f"{path}: 'keep_full_replies' must be a boolean")
    return Config(
        codex_home=codex_home,
        model=string("model"),
        effort=string("effort"),
        profile=profile,
        backend=backend,
        max_output_chars_per_sample=max_output_chars_per_sample,
        app_server_trace_dir=app_server_trace_dir,
        cron=schedule,
        timezone=timezone,
        timeout_seconds=positive_integer("timeout_seconds", Config.timeout_seconds),
        max_samples=positive_integer("max_samples", Config.max_samples),
        early_stop_probability=float(probability) if probability is not None else None,
        accepted_model_pattern=accepted_model_pattern,
        database=location("database", Config.database),
        workdir=location("workdir", Config.workdir),
        notifications=tuple(notifications),
        cpr=cpr,
        log_file=location("log_file") if "log_file" in values else None,
        rules=rules,
        keep_full_replies=keep_full_replies,
    )
