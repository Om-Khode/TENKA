"""Proactive offer settings: daily limit, TTL, voice window; idle threshold gone."""
import inspect
import re

import pytest

from assistant import config
from assistant.core import runtime_config


@pytest.fixture
def stored(monkeypatch):
    """Make runtime_config read `value` as the DB-stored setting."""
    def _set(value):
        monkeypatch.setattr(runtime_config, "_get_db_value", lambda key: value)
    return _set


def test_daily_offers_default_3(stored):
    stored(None)
    assert runtime_config.REGISTRY["proactive_daily_offers"]["default"] == 3
    assert runtime_config.resolve("proactive_daily_offers") == 3


@pytest.mark.parametrize("raw,expected", [
    (-5, 0), (99, 20), (0, 0), (20, 20), (7, 7), ("12", 12), ("abc", 3),
])
def test_daily_offers_clamped_0_to_20(stored, raw, expected):
    stored(raw)
    assert runtime_config.resolve("proactive_daily_offers") == expected


def test_ttl_and_voice_window_defaults_and_descriptions():
    reg = runtime_config.REGISTRY
    assert reg["proactive_offer_ttl_secs"]["default"] == 120
    assert reg["proactive_voice_window_secs"]["default"] == 300
    for key in ("proactive_daily_offers", "proactive_offer_ttl_secs",
                "proactive_voice_window_secs"):
        assert reg[key]["description"].strip()
    assert config.PROACTIVE_OFFER_TTL_SECS == 120
    assert config.PROACTIVE_VOICE_WINDOW_SECS == 300
    assert config.PROACTIVE_DAILY_OFFERS == 3


def test_new_settings_reload():
    src = inspect.getsource(config.reload_runtime_settings)
    for key in ("proactive_daily_offers", "proactive_offer_ttl_secs",
                "proactive_voice_window_secs"):
        assert f'"{key}"' in src


def test_mode_description_says_requested_announcements_only():
    desc = runtime_config.REGISTRY["proactive_mode"]["description"].lower()
    assert "requested" in desc and "offers" in desc


# ─── Final review: honest descriptions ──────────────────────────────────────

def test_ttl_description_names_the_cap_from_its_one_source():
    """The analyzer clamps the TTL to the question's own timeout; the
    description must say so, with the number read from that constant."""
    from assistant.core.offer import OFFER_STATE_TIMEOUT_SECS
    desc = runtime_config.REGISTRY["proactive_offer_ttl_secs"]["description"]
    assert f"capped at {int(OFFER_STATE_TIMEOUT_SECS)}" in desc, desc
    src = inspect.getsource(config)
    ttl_block = src[src.index('"proactive_offer_ttl_secs"'):]
    ttl_block = ttl_block[:ttl_block.index(")\n")]
    assert "OFFER_STATE_TIMEOUT_SECS" in ttl_block, "the cap is a second copy"


@pytest.mark.parametrize("key", ["proactive_enabled", "proactive_daily_offers"])
def test_offer_settings_say_they_need_activity_awareness(key):
    desc = runtime_config.REGISTRY[key]["description"].lower()
    assert "activity awareness" in desc, desc


def test_no_orphan_idle_nudge_comment():
    assert "idle nudge" not in inspect.getsource(config)


def test_idle_threshold_setting_is_gone():
    assert not hasattr(config, "PROACTIVE_IDLE_THRESHOLD_MINUTES")
    assert "proactive_idle_threshold_minutes" not in runtime_config.REGISTRY
    cfg_src = inspect.getsource(config)
    assert not re.search(r"idle_threshold", cfg_src, re.I)
    assert "PROACTIVE_IDLE_THRESHOLD_MINUTES" not in inspect.getsource(
        config.reload_runtime_settings)
