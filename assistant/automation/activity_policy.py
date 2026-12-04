"""Which model may read an app's focused text. Data from settings; names no app."""
from __future__ import annotations

from .event_sources.base import normalize_process_name

# Least permissive first: a conflict resolves toward the front.
_POLICIES = ("off", "local", "cloud")


def stricter(first: str, second: str) -> str:
    return min(first, second, key=_POLICIES.index)


def policy_for(process_name: str, *, overrides: str, default: str) -> str:
    """`off`, `local` or `cloud`. Anything unreadable is `off`."""
    name = normalize_process_name(process_name or "")
    if not name or name == "?":
        return "off"

    matched: list[str] = []
    for entry in (overrides or "").split(","):
        app, _, policy = entry.partition(":")
        if normalize_process_name(app.strip()) != name:
            continue
        policy = policy.strip().lower()
        matched.append(policy if policy in _POLICIES else "off")
    if matched:
        return min(matched, key=_POLICIES.index)

    default = (default or "").strip().lower()
    return default if default in _POLICIES else "off"
