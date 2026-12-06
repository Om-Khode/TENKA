"""Quick settings: the short list a local UI renders without knowing any name.

A setting appears here when its `runtime_config.setting()` call passes a
`QuickSpec`. Only for a caller at this computer: `local_only` settings are
writable through it, so an instance is never handed to a remote surface.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from . import config, settings
from .core import runtime_config
from .core.runtime_config import QuickSpec

logger = logging.getLogger("quick_settings")


class QuickSettings:
    """`appliers[key](value)` runs before the value is stored, and raising
    refuses the save. `choice_sources[key]()` supplies choices known only at
    runtime. A row shows the value TENKA is running with, and `waiting` when a
    different one is stored but not applied. `value_sources` and
    `hint_sources` override that value and the registered hint where the
    truth lives elsewhere. `also_accepts[key]`
    is a predicate for values a choice key takes besides its listed choices
    (the notch's dragged position)."""

    def __init__(
        self,
        appliers: dict[str, Callable] | None = None,
        choice_sources: dict[str, Callable] | None = None,
        *,
        value_sources: dict[str, Callable] | None = None,
        hint_sources: dict[str, Callable] | None = None,
        also_accepts: dict[str, Callable[[Any], bool]] | None = None,
    ) -> None:
        self._appliers = appliers or {}
        self._choice_sources = choice_sources or {}
        self._value_sources = value_sources or {}
        self._hint_sources = hint_sources or {}
        self._also_accepts = also_accepts or {}

    def _choices(self, key: str, spec: QuickSpec) -> list[str]:
        source = self._choice_sources.get(key)
        return list(source() if source else spec.choices)

    def rows(self) -> list[dict]:
        rows = []
        for key, meta in list(runtime_config.REGISTRY.items()):
            spec = meta.get("quick")
            if spec is None:
                continue
            value_source = self._value_sources.get(key)
            hint_source = self._hint_sources.get(key)
            if value_source:
                value, waiting = value_source(), False
            else:
                # The running value, not the stored one: a value stored but
                # not applied (a remote save that waits) is not yet true.
                value = runtime_config.applied(key)
                waiting = runtime_config.resolve(key) != value
            rows.append({
                "key": key,
                "label": spec.label,
                "hint": hint_source() if hint_source else spec.hint,
                "group": spec.group,
                "control": spec.control,
                "value": value,
                # A different value is stored and waits to be applied.
                "waiting": waiting,
                "minimum": spec.minimum,
                "maximum": spec.maximum,
                "step": spec.step,
                "choices": self._choices(key, spec) if spec.control == "choice" else [],
                "needs_restart": bool(meta.get("needs_restart")),
                # Values that apply without a restart, so a UI can say which
                # way round the restart is needed.
                "live_values": list(spec.live_values),
                "order": spec.order,
            })
        return sorted(rows, key=lambda row: (row["order"], row["key"]))

    def save(self, key: str, value: Any) -> dict:
        meta = runtime_config.REGISTRY.get(key)
        spec = meta.get("quick") if meta else None
        if spec is None:
            return _refused("not a quick setting")

        # The same type rule Studio saves under, then this panel's own limits.
        if not runtime_config.matches_cast(meta["cast"], value):
            return _refused("value does not match the setting's type")
        value = meta["cast"](value)
        if spec.control == "slider" and not spec.minimum <= value <= spec.maximum:
            return _refused(f"must be between {spec.minimum} and {spec.maximum}")
        if spec.control == "choice" and value not in self._choices(key, spec):
            accepts = self._also_accepts.get(key)
            if accepts is None or not accepts(value):
                return _refused("not one of the choices")

        applier = self._appliers.get(key)
        if applier:
            # Where the running value can be read, an applier that switched and
            # then failed on its own write is told apart from one that did not.
            running = self._value_sources.get(key)
            before = running() if running else None
            try:
                applier(value)
            except Exception as exc:
                _log_failure("applying", key, exc)
                if running and running() != before:
                    return _refused(_CHANGED_NOT_STORED)
                return _refused("could not apply")
        try:
            settings.set(key, value, source="quick")
        except Exception as exc:
            _log_failure("storing", key, exc)
            # An applier that returned has already changed what is running.
            return _refused(_CHANGED_NOT_STORED if applier else "could not save")
        try:
            # This key only: another key's stored value may be waiting on
            # purpose (a remote save that does not apply at once).
            config.reload_runtime_settings(only={key})
        except Exception as exc:
            _log_failure("reloading", key, exc)
            return {"saved": True, "reason": "stored, but not applied until restart",
                    "needs_restart": True}
        return {"saved": True, "reason": "",
                "needs_restart": _needs_restart(meta, spec, value)}


_CHANGED_NOT_STORED = "changed now, but could not be stored"


def _needs_restart(meta: dict, spec: QuickSpec, value: Any) -> bool:
    """Does this value wait for a restart? Not if it is one of the spec's
    `live_values`."""
    return bool(meta.get("needs_restart")) and value not in spec.live_values


def _log_failure(step: str, key: str, exc: Exception) -> None:
    # The type only: a message can quote the value.
    logger.warning("[quick] %s %s failed: %s", step, key, type(exc).__name__)


def _refused(reason: str) -> dict:
    return {"saved": False, "reason": reason, "needs_restart": False}


# ─── Wiring ──────────────────────────────────────────────────────────────────

def _wake_hint() -> str:
    """Names the phrase the listener will really load (`io/audio/wake_word.py`)."""
    model = config.WAKE_WORD_MODEL_PATH
    if model.exists():
        phrase = config._display_name(model.stem)
    elif config.WAKE_WORD_BUILTIN:
        phrase = config.WAKE_WORD_BUILTIN.split("_v")[0].replace("_", " ")
    else:
        return "No wake word model is installed. Push-to-talk still works."
    return f'Listen for "{phrase}". Off means push-to-talk only.'


def default_quick_settings(
    on_personality_switched: Callable[[], None] | None = None,
) -> QuickSettings:
    """The instance TENKA runs with."""
    from . import personality
    from .notch_control import is_dragged_position
    from .personalities import get_active_personality_id

    def switch(name: str) -> None:
        result = personality.switch_personality(name)
        if result.startswith("Unknown"):
            raise ValueError(result)
        if on_personality_switched:
            on_personality_switched()

    return QuickSettings(
        appliers={"personality": switch},
        choice_sources={"personality": personality.list_personalities},
        value_sources={"personality": get_active_personality_id},
        hint_sources={"wake_word_enabled": _wake_hint},
        also_accepts={"notch_position": is_dragged_position},
    )
