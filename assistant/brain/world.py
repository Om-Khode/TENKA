"""What is going on around the user, if anything is observing.

`snapshot()` returning `None` is an ordinary answer -- nothing registered,
nothing seen recently, or the observer failed -- and every caller handles it.
A snapshot is not memory, and nothing here stores one.
"""
from __future__ import annotations

import logging
from typing import Protocol

from ..core.activity import WorldState

logger = logging.getLogger("world")


class WorldModel(Protocol):
    def snapshot(self) -> WorldState | None: ...


_provider: WorldModel | None = None


def register(provider: WorldModel | None) -> None:
    global _provider
    _provider = provider


def snapshot() -> WorldState | None:
    if _provider is None:
        return None
    try:
        return _provider.snapshot()
    except Exception as e:  # noqa: BLE001
        logger.debug("[WORLD] snapshot failed: %s", type(e).__name__)
        return None
