import tomllib
from dataclasses import dataclass, fields
from pathlib import Path


class ConfigError(ValueError):
    """A Canary configuration could not be loaded."""


@dataclass(frozen=True)
class Config:
    codex_home: Path
    model: str
    effort: str
    profile: str | None = None
    interval_seconds: int = 21_600
    timeout_seconds: int = 300
    database: Path = Path("canary.sqlite3")
    workdir: Path = Path("probe-workdir")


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

    return Config(
        codex_home=codex_home,
        model=string("model"),
        effort=string("effort"),
        profile=string("profile") if "profile" in values else None,
        interval_seconds=positive_integer("interval_seconds", Config.interval_seconds),
        timeout_seconds=positive_integer("timeout_seconds", Config.timeout_seconds),
        database=location("database", Config.database),
        workdir=location("workdir", Config.workdir),
    )
