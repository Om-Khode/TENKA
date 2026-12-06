"""Runtime setting resolution.

Precedence: DB (if available) -> env var (uppercase key) -> hardcoded default.
DB access is lazy — returns None until main.py calls init_db().
"""

import logging
import os
from dataclasses import dataclass
from typing import Any, Literal

_logger = logging.getLogger("runtime_config")

REGISTRY: dict[str, dict] = {}

# Each setting's value as last handed to the running process: at registration,
# and by `config.reload_runtime_settings` for the keys it applied. A stored
# value that differs is waiting -- for a restart, or a reload at this computer.
_APPLIED: dict[str, Any] = {}


@dataclass(frozen=True)
class QuickSpec:
    """How a setting appears in a quick-settings panel. A UI renders a row from
    this alone, so it never needs to know a setting's name."""

    label: str
    hint: str
    group: str
    control: Literal["toggle", "slider", "choice"]
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    choices: tuple[str, ...] = ()
    order: int = 0
    # For a setting that `needs_restart`: values that take effect without one
    # (switching a sensor off is read live, switching it on starts a thread).
    live_values: tuple = ()


def _get_db_value(key: str) -> Any | None:
    """Read a setting value from the DB, or None if DB unavailable."""
    try:
        from assistant.storage.db import get_db
        db = get_db()
        if db is None:
            return None
        from assistant.storage.repos.settings import SettingsRepo
        repo = SettingsRepo(db)
        return repo.get(key)
    except Exception as e:
        _logger.debug(f"DB setting read failed for '{key}': {e}")
        return None


def setting(
    key: str,
    default: Any,
    cast=str,
    description: str = "",
    needs_restart: bool = False,
    local_only: bool = False,
    quick: QuickSpec | None = None,
    remote_live: bool | tuple = False,
) -> Any:
    """Register and resolve a runtime-configurable setting.

    Precedence: DB value -> env var (uppercase key) -> hardcoded default.

    `local_only` marks a setting no remote surface may write.
    `quick` lists it in the quick-settings panel.
    `remote_live` opts a setting into being applied the moment a remote surface
    saves it: True for any value, or a tuple of the only values that may be
    (the narrowing ones). By default a remote save is stored and waits for a
    restart or a reload at this computer. Never opt in anything that turns on a
    sensor or a cloud send, takes over a browser, changes who is obeyed, or
    weakens a safety check.
    """
    value = _register(key, default, cast, description, needs_restart,
                      local_only, quick, remote_live)
    # Registration is the import-time assignment to the module global.
    _APPLIED[key] = value
    return value


def _register(key, default, cast, description, needs_restart, local_only,
              quick, remote_live) -> Any:
    REGISTRY[key] = {
        "default": default,
        "cast": cast,
        "description": description,
        "needs_restart": needs_restart,
        "local_only": local_only,
        "quick": quick,
        "remote_live": remote_live,
    }
    return resolve(key)


def mark_applied(values: dict[str, Any]) -> None:
    """Record values the running process now uses (`config` calls this)."""
    _APPLIED.update(values)


def applied(key: str) -> Any:
    """The value of `key` the running process uses: the stored one is only a
    request until a reload applies it. A key never applied reads as stored."""
    return _APPLIED[key] if key in _APPLIED else resolve(key)


def resolve(key: str) -> Any:
    """The current value of a registered setting."""
    default, cast = REGISTRY[key]["default"], REGISTRY[key]["cast"]

    db_value = _get_db_value(key)
    if db_value is not None:
        try:
            if cast is bool:
                return bool(db_value)
            return cast(db_value)
        except (ValueError, TypeError):
            pass

    env_value = os.getenv(key.upper())
    if env_value is not None:
        try:
            if cast is bool:
                return env_value.strip().lower() in ("true", "1", "yes", "on")
            return cast(env_value)
        except (ValueError, TypeError):
            pass

    return default


def matches_cast(cast: type, value: Any) -> bool:
    """Whether `value` is a legitimate value for a setting declared with `cast`.

    Every write path that takes a typed value asks this. A value that fails its
    cast would be stored as-is and then silently read back as the default, so a
    UI would show one thing while the assistant used another.

    `bool` is checked by identity: `bool("anything")` never raises. It is also
    a subclass of `int`, so True/False are excluded before the other casts.
    """
    if cast is bool:
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    try:
        cast(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return True


def applies_remotely(meta: dict, value: Any) -> bool:
    """Whether a remote save of `value` may take effect at once."""
    allowed = meta.get("remote_live", False)
    return allowed is True or bool(allowed) and value in allowed


def reload_all() -> dict[str, Any]:
    """Re-resolve every registered setting. Returns {key: new_value}.

    Reached only through `config.reload_runtime_settings()`, which assigns the
    values to its module globals: all of them at startup and after a change made
    at this computer, or only the keys named. Anything a remote turn can reach
    must name its keys, or it also applies what a remote save left waiting.
    """
    results = {}
    for key, meta in list(REGISTRY.items()):
        # Re-registered, not marked applied: the caller applies what it keeps.
        results[key] = _register(
            key, meta["default"], meta["cast"], meta["description"],
            meta.get("needs_restart", False), meta.get("local_only", False),
            meta.get("quick"), meta.get("remote_live", False),
        )
    return results


def get_user_region() -> dict:
    """Return cached user region info. Call detect_region() first at startup."""
    from .geolocation import get_cached_region
    return get_cached_region()
