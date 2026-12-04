"""Per-app policy, and that no remote surface can change activity settings."""
import pytest

from assistant import config, settings as settings_facade
from assistant.actions.studio_runtime import LiveSettingsRuntime
from assistant.automation.activity_policy import policy_for
from assistant.core import runtime_config

DEFAULTS = {
    "activity_enabled": False,
    "activity_default_policy": "local",
    "activity_app_policies": "",
    "activity_cloud_provider": "gemini",
    "activity_cloud_model": "gemini-2.5-flash-lite",
    "activity_local_model": "qwen3.5:2b",
    "activity_min_chars": 40,
    "activity_pause_secs": 5.0,
    "activity_min_gap_secs": 60.0,
    "activity_expiry_secs": 600.0,
    "activity_excerpt_chars": 600,
    "activity_min_confidence": 0.6,
}


@pytest.fixture
def stored(monkeypatch):
    writes = {}
    monkeypatch.setattr(settings_facade, "set",
                        lambda k, v, source="user": writes.__setitem__(k, v))
    return writes


def test_every_activity_setting_is_registered_local_only_with_its_default():
    found = {k: m for k, m in runtime_config.REGISTRY.items()
             if k.startswith("activity_")}
    assert {k: m["default"] for k, m in found.items()} == DEFAULTS
    assert all(m["local_only"] for m in found.values())


@pytest.mark.parametrize("key", sorted(DEFAULTS))
def test_studio_cannot_save_an_activity_setting(stored, key):
    outcome = LiveSettingsRuntime._save_sync({key: DEFAULTS[key]})
    assert outcome.rejected == {key: "only settable at this computer"}
    assert outcome.saved == [] and stored == {}


def test_studio_still_saves_an_ordinary_setting(stored):
    outcome = LiveSettingsRuntime._save_sync({"proactive_mode": "idle_only"})
    assert outcome.saved == ["proactive_mode"]


def test_local_only_survives_reload():
    runtime_config.reload_all()
    assert runtime_config.REGISTRY["activity_enabled"]["local_only"] is True


def test_reload_refreshes_activity_globals(monkeypatch):
    monkeypatch.setenv("ACTIVITY_APP_POLICIES", "someapp:cloud")
    monkeypatch.setattr(runtime_config, "_get_db_value", lambda k: None)
    before = config.ACTIVITY_APP_POLICIES
    try:
        config.reload_runtime_settings()
        assert config.ACTIVITY_APP_POLICIES == "someapp:cloud"
    finally:
        monkeypatch.delenv("ACTIVITY_APP_POLICIES")
        config.reload_runtime_settings()
        assert config.ACTIVITY_APP_POLICIES == before


def resolve(name, overrides="", default="local"):
    return policy_for(name, overrides=overrides, default=default)


def test_unlisted_app_takes_the_default():
    assert resolve("anything-at-all") == "local"
    assert resolve("anything-at-all", default="off") == "off"


@pytest.mark.parametrize("name", ["SomeApp.exe", "someapp", r"C:\x\SOMEAPP.EXE"])
def test_match_ignores_case_extension_and_directory(name):
    assert resolve(name, "other:off, Someapp.exe : Cloud") == "cloud"


@pytest.mark.parametrize("entry", ["someapp", "someapp:", "someapp:clod"])
def test_malformed_entry_is_off(entry):
    assert resolve("someapp", entry, default="cloud") == "off"


def test_conflicting_entries_take_the_least_permissive():
    assert resolve("someapp", "someapp:off,someapp:cloud") == "off"
    assert resolve("someapp", "someapp:cloud,someapp:local") == "local"


def test_unknown_default_is_off():
    assert resolve("someapp", default="yes") == "off"


@pytest.mark.parametrize("name", ["", "?"])
def test_unnamed_process_is_off(name):
    assert resolve(name, default="cloud") == "off"
