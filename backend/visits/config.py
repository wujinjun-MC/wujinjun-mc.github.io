"""Configuration and origin validation for the visitor counter service.

The service is deliberately dependency-free: everything here uses the Python
standard library. Configuration comes from environment variables so a systemd
unit can own it without a separate config parser.
"""

from __future__ import annotations

import os
import secrets
import string
from dataclasses import dataclass
from pathlib import Path
from typing import FrozenSet, Mapping, Optional
from urllib.parse import urlsplit

DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8090
DEFAULT_RETENTION_DAYS = 90
DEFAULT_MAX_UNIQUE_HASHES = 200000

MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 3650
MIN_UNIQUE_HASHES = 1000
MAX_UNIQUE_HASHES = 10000000
MIN_PORT = 1
MAX_PORT = 65535

DEFAULT_PORTS = {"http": 80, "https": 443}
SALT_HEX_LENGTH = 64


class ConfigError(ValueError):
    """Raised when the environment or an origin value is invalid."""


@dataclass(frozen=True)
class Config:
    bind: str
    port: int
    data_dir: Path
    salt_file: Path
    allowed_origins: FrozenSet[str]
    trust_proxy: bool
    retention_days: int
    max_unique_hashes: int


def normalize_origin(value: str) -> str:
    """Return a canonical ``scheme://host[:port]`` origin.

    The allowlist and the stored per-origin keys must agree, so a trailing
    slash, a default port, uppercase host, or a trailing DNS dot are removed.
    Paths, queries, fragments, and credentials are rejected.
    """

    if not isinstance(value, str):
        raise ConfigError("origin must be a string")
    raw = value.strip()
    if not raw:
        raise ConfigError("origin must not be empty")

    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise ConfigError("invalid origin {!r}: {}".format(raw, exc)) from exc

    if parsed.scheme not in DEFAULT_PORTS:
        raise ConfigError("origin {!r} must use http or https".format(raw))
    if not parsed.hostname:
        raise ConfigError("origin {!r} is missing a host".format(raw))
    if parsed.username or parsed.password:
        raise ConfigError("origin {!r} must not contain credentials".format(raw))
    if parsed.query or parsed.fragment:
        raise ConfigError("origin {!r} must not contain a query or fragment".format(raw))
    if parsed.path not in ("", "/"):
        raise ConfigError("origin {!r} must not contain a path".format(raw))

    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError("origin {!r} has an invalid port".format(raw)) from exc

    scheme = parsed.scheme
    host = parsed.hostname.lower().rstrip(".")
    if not host:
        raise ConfigError("origin {!r} is missing a host".format(raw))
    host_part = "[{}]".format(host) if ":" in host else host
    if port is None or port == DEFAULT_PORTS[scheme]:
        return "{}://{}".format(scheme, host_part)
    return "{}://{}:{}".format(scheme, host_part, port)


def parse_origins(value: str) -> FrozenSet[str]:
    """Parse a comma-separated allowlist into normalized origins."""

    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            "VISITS_ALLOWED_ORIGINS must list at least one exact origin, "
            "for example https://example.org"
        )
    origins = set()
    for part in value.split(","):
        if part.strip():
            origins.add(normalize_origin(part))
    if not origins:
        raise ConfigError("VISITS_ALLOWED_ORIGINS must list at least one origin")
    return frozenset(origins)


def _env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ConfigError("{} must be a boolean (1/0, true/false)".format(name))


def _env_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ConfigError("{} must be an integer".format(name)) from exc
    if not minimum <= value <= maximum:
        raise ConfigError(
            "{} must be between {} and {}".format(name, minimum, maximum)
        )
    return value


def _resolve_path(raw: str) -> Path:
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate
    return (Path.cwd() / candidate).resolve()


def load_config(
    env: Optional[Mapping[str, str]] = None,
    base_dir: Optional[Path] = None,
) -> Config:
    """Build a :class:`Config` from environment variables."""

    env = os.environ if env is None else env
    base_dir = Path(__file__).resolve().parent if base_dir is None else Path(base_dir)

    raw_data_dir = env.get("VISITS_DATA_DIR", "").strip()
    data_dir = (
        _resolve_path(raw_data_dir)
        if raw_data_dir
        else (base_dir / "data").resolve()
    )

    raw_salt_file = env.get("VISITS_SALT_FILE", "").strip()
    salt_file = (
        _resolve_path(raw_salt_file)
        if raw_salt_file
        else data_dir / "salt"
    )

    bind = env.get("VISITS_BIND", "").strip() or DEFAULT_BIND
    port = _env_int(env, "VISITS_PORT", DEFAULT_PORT, MIN_PORT, MAX_PORT)
    allowed_origins = parse_origins(env.get("VISITS_ALLOWED_ORIGINS", ""))
    trust_proxy = _env_bool(env, "VISITS_TRUST_PROXY", False)
    retention_days = _env_int(
        env,
        "VISITS_RETENTION_DAYS",
        DEFAULT_RETENTION_DAYS,
        MIN_RETENTION_DAYS,
        MAX_RETENTION_DAYS,
    )
    max_unique_hashes = _env_int(
        env,
        "VISITS_MAX_UNIQUE_HASHES",
        DEFAULT_MAX_UNIQUE_HASHES,
        MIN_UNIQUE_HASHES,
        MAX_UNIQUE_HASHES,
    )

    return Config(
        bind=bind,
        port=port,
        data_dir=data_dir,
        salt_file=salt_file,
        allowed_origins=allowed_origins,
        trust_proxy=trust_proxy,
        retention_days=retention_days,
        max_unique_hashes=max_unique_hashes,
    )


def describe_config(config: Config) -> str:
    """Return a human-readable, secret-free summary for ``--check-config``."""

    lines = [
        "visitor counter configuration:",
        "  bind: {}".format(config.bind),
        "  port: {}".format(config.port),
        "  data dir: {}".format(config.data_dir),
        "  salt file: {}".format(config.salt_file),
        "  allowed origins: {}".format(", ".join(sorted(config.allowed_origins))),
        "  trust proxy: {}".format("yes" if config.trust_proxy else "no"),
        "  retention days: {}".format(config.retention_days),
        "  max unique hashes: {}".format(config.max_unique_hashes),
    ]
    return "\n".join(lines)


def _read_salt(path: Path) -> bytes:
    try:
        raw = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ConfigError("cannot read the salt file {}: {}".format(path, exc)) from exc

    if len(raw) < SALT_HEX_LENGTH or any(char not in string.hexdigits for char in raw):
        raise ConfigError(
            "{} does not contain a valid salt ({} hex characters). Restore it "
            "from backup; deleting it resets unique-visitor dedupe.".format(
                path, SALT_HEX_LENGTH
            )
        )
    return bytes.fromhex(raw)


def load_or_create_salt(path: Path) -> bytes:
    """Read the HMAC salt or create it once with owner-only permissions.

    The salt is never printed or committed. Losing it does not lose counters,
    but existing visitor fingerprints can no longer be matched.
    """

    path = Path(path)
    try:
        return _read_salt(path)
    except FileNotFoundError:
        pass

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    salt = secrets.token_hex(32)
    try:
        descriptor = os.open(
            str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
    except FileExistsError:
        # Another process won the race; read what it wrote.
        return _read_salt(path)
    except OSError as exc:
        raise ConfigError("cannot create the salt file {}: {}".format(path, exc)) from exc

    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as handle:
            handle.write(salt + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        try:
            path.unlink()
        except OSError:
            pass
        raise ConfigError("cannot write the salt file {}: {}".format(path, exc)) from exc

    return bytes.fromhex(salt)
