"""Quick settings are rows of data, saved under the same rules as Studio's."""
import pytest

from assistant import config, personality, quick_settings, settings
from assistant.actions.studio_runtime import LiveSettingsRuntime
from assistant.core import runtime_config
from assistant.core.runtime_config import QuickSpec
from assistant.io.audio import tts
from assistant.personalities import get_active_personality_id, set_active_personality
from assistant.quick_settings import QuickSettings, default_quick_settings
from assistant.storage.db import _reset_for_testing, init_db

QUICK_KEYS = {
    "wake_word_enabled", "vocal_voice_enabled", "tts_speed", "personality",
    "camera_enabled", "activity_enabled", "proactive_enabled",
    "notch_position", "notch_autohide", "tts_muted", "tts_volume", "duck_mode",
}


@pytest.fixture(autouse=True)
def db(tmp_path):
    _reset_for_testing()
    settings._repo = None
    personality._repo = None
    active = get_active_personality_id()
    init_db(tmp_path / "t.db")
    settings.init_settings_db()
    config.reload_runtime_settings()
    yield
    _reset_for_testing()
    settings._repo = None
    personality._repo = None
    set_active_personality(active)
    config.reload_runtime_settings()


def _row(qs, key):
    return next(r for r in qs.rows() if r["key"] == key)


def _register(monkeypatch, key, default, cast, quick, **kwargs):
    monkeypatch.setitem(runtime_config.REGISTRY, key, {})
    runtime_config.setting(key, default, cast=cast, quick=quick, **kwargs)


def test_a_newly_registered_quick_setting_appears_with_no_other_change(monkeypatch):
    _register(monkeypatch, "brand_new_thing", 3, int,
              QuickSpec("New", "A new one.", "Other", "slider",
                        minimum=1, maximum=5, step=1, order=999),
              needs_restart=True)
    assert QuickSettings().rows()[-1] == {
        "key": "brand_new_thing", "label": "New", "hint": "A new one.",
        "group": "Other", "control": "slider", "value": 3,
        "minimum": 1, "maximum": 5, "step": 1, "choices": [],
        "needs_restart": True, "live_values": [], "order": 999,
        "waiting": False,
    }
    assert QuickSettings().save("brand_new_thing", 4) == {
        "saved": True, "reason": "", "needs_restart": True}
    assert _row(QuickSettings(), "brand_new_thing")["value"] == 4


def test_the_marked_set_and_what_is_left_out():
    keys = [r["key"] for r in default_quick_settings().rows()]
    assert set(keys) == QUICK_KEYS
    for excluded in ("speaker_verify_enabled", "listen_to_everyone"):
        assert runtime_config.REGISTRY[excluded]["quick"] is None


def test_quick_survives_a_reload():
    config.reload_runtime_settings()
    config.reload_runtime_settings()
    assert {r["key"] for r in QuickSettings().rows()} == QUICK_KEYS


@pytest.mark.parametrize("key", ["speaker_verify_enabled", "listen_to_everyone",
                                 "no_such_setting"])
def test_a_key_without_quick_is_refused(key):
    result = QuickSettings().save(key, True)
    assert result == {"saved": False, "reason": "not a quick setting",
                      "needs_restart": False}
    assert key not in settings.list_all()


@pytest.mark.parametrize("key,value,reason", [
    ("camera_enabled", "true", "type"),
    ("camera_enabled", 1, "type"),
    ("tts_speed", "fast", "type"),
    ("tts_speed", True, "type"),
    ("tts_speed", None, "type"),
    ("tts_speed", 0.49, "between"),
    ("tts_speed", 2.01, "between"),
    ("tts_speed", float("nan"), "between"),
    ("notch_position", "bottom", "choices"),
    ("notch_position", 3, "choices"),
    ("personality", "pirate", "choices"),
])
def test_bad_values_are_refused_and_not_stored(key, value, reason):
    result = default_quick_settings().save(key, value)
    assert result["saved"] is False
    assert reason in result["reason"]
    assert key not in settings.list_all()


@pytest.mark.parametrize("value", [0.5, 2.0])
def test_the_range_limits_themselves_are_allowed(value):
    assert QuickSettings().save("tts_speed", value)["saved"] is True


def test_a_save_takes_effect_after_reload():
    result = QuickSettings().save("camera_enabled", False)
    assert result == {"saved": True, "reason": "", "needs_restart": False}
    assert config.CAMERA_ENABLED is False
    assert settings.get("camera_enabled") is False
    assert _row(QuickSettings(), "camera_enabled")["value"] is False
    QuickSettings().save("notch_position", "top_left")
    QuickSettings().save("notch_autohide", True)
    assert (config.NOTCH_POSITION, config.NOTCH_AUTOHIDE) == ("top_left", True)


@pytest.mark.asyncio
async def test_local_only_is_saveable_here_and_still_refused_from_studio():
    assert runtime_config.REGISTRY["activity_enabled"]["local_only"] is True
    outcome = await LiveSettingsRuntime().save({"activity_enabled": True})
    assert outcome.saved == []
    assert outcome.rejected == {"activity_enabled": "only settable at this computer"}

    assert QuickSettings().save("activity_enabled", True) == {
        "saved": True, "reason": "", "needs_restart": True}
    assert config.ACTIVITY_ENABLED is True


def test_privacy_hints_say_data_can_reach_a_cloud_model():
    for key in ("camera_enabled", "activity_enabled", "proactive_enabled"):
        assert "cloud model" in _row(QuickSettings(), key)["hint"], key


def test_restart_flags_on_rows():
    flags = {r["key"]: r["needs_restart"] for r in QuickSettings().rows()}
    assert {k for k, v in flags.items() if v} == {
        "wake_word_enabled", "activity_enabled", "proactive_enabled"}


@pytest.mark.parametrize("key,value,waits", [
    ("activity_enabled", False, False),     # the watcher reads it every time
    ("activity_enabled", True, True),       # the watcher starts at startup
    ("proactive_enabled", False, False),    # see test_a_running_nudge_analyzer_honours_off
    ("proactive_enabled", True, True),
    ("wake_word_enabled", False, True),     # read only at startup, either way
])
def test_a_restart_is_reported_only_for_the_direction_that_needs_one(key, value, waits):
    assert QuickSettings().save(key, value)["needs_restart"] is waits
    row = _row(QuickSettings(), key)
    assert row["needs_restart"] is True
    assert (value in row["live_values"]) is (not waits)


def test_a_raising_applier_refuses_the_save():
    def boom(_value):
        raise RuntimeError("no")

    result = QuickSettings(appliers={"camera_enabled": boom}).save("camera_enabled", False)
    assert result["saved"] is False
    assert "camera_enabled" not in settings.list_all()


def _fail(*args, **kwargs):
    raise OSError("disk")


@pytest.mark.parametrize("applied,reason", [
    (True, "changed now, but could not be stored"),
    (False, "could not save"),
])
def test_a_failed_store_says_whether_anything_changed(monkeypatch, applied, reason):
    seen = []
    appliers = {"camera_enabled": seen.append} if applied else {}
    monkeypatch.setattr(settings, "set", _fail)
    result = QuickSettings(appliers=appliers).save("camera_enabled", False)
    assert result == {"saved": False, "reason": reason, "needs_restart": False}
    assert seen == ([False] if applied else [])


def test_a_failed_reload_reports_stored_and_needing_a_restart(monkeypatch):
    with monkeypatch.context() as patched:
        patched.setattr(config, "reload_runtime_settings", _fail)
        result = QuickSettings().save("camera_enabled", False)
    assert result == {"saved": True, "reason": "stored, but not applied until restart",
                      "needs_restart": True}
    assert settings.get("camera_enabled") is False


# ─── A value stored elsewhere and deliberately not applied ──────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("key,value", [
    ("tts_speed", 1.2),
    ("notch_autohide", True),
    ("notch_position", "40,-12"),           # a drag, as the notch sends it
])
async def test_a_save_here_does_not_apply_what_studio_left_waiting(key, value):
    QuickSettings().save("camera_enabled", False)
    outcome = await LiveSettingsRuntime().save({"camera_enabled": True})
    assert outcome.restart_required == ["camera_enabled"], "control: it waits"
    assert config.CAMERA_ENABLED is False

    assert default_quick_settings().save(key, value)["saved"] is True
    assert runtime_config.applied(key) == value, "control: this save applied"
    assert config.CAMERA_ENABLED is False


@pytest.mark.asyncio
async def test_a_row_shows_the_running_value_and_says_one_is_waiting():
    QuickSettings().save("camera_enabled", False)
    await LiveSettingsRuntime().save({"camera_enabled": True})
    row = _row(QuickSettings(), "camera_enabled")
    assert (row["value"], row["waiting"]) == (False, True)

    config.reload_runtime_settings()        # a restart, or a reload here
    row = _row(QuickSettings(), "camera_enabled")
    assert (row["value"], row["waiting"]) == (True, False)
    assert config.CAMERA_ENABLED is True


def test_rows_wait_for_nothing_after_a_save_here():
    QuickSettings().save("tts_speed", 1.3)
    assert not any(r["waiting"] for r in default_quick_settings().rows())


# ─── Studio's save path ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_camera_off_from_studio_takes_effect():
    assert config.CAMERA_ENABLED is True, "control: on before the save"
    outcome = await LiveSettingsRuntime().save({"camera_enabled": False})
    assert (outcome.saved, outcome.restart_required) == (["camera_enabled"], [])
    assert config.CAMERA_ENABLED is False


@pytest.mark.asyncio
async def test_a_studio_save_applies_only_the_live_keys_it_wrote():
    """Rows stored by someone else, or waiting for a restart, stay put."""
    before = (config.ACTIVITY_DEFAULT_POLICY, config.TTS_SPEED,
              config.STUDIO_API_PORT)
    settings.set("activity_default_policy", "cloud")  # stored, never reloaded
    settings.set("tts_speed", 1.7)
    outcome = await LiveSettingsRuntime().save(
        {"camera_enabled": False, "studio_api_port": 9999})
    assert outcome.restart_required == ["studio_api_port"]
    assert config.CAMERA_ENABLED is False
    assert (config.ACTIVITY_DEFAULT_POLICY, config.TTS_SPEED,
            config.STUDIO_API_PORT) == before


@pytest.mark.asyncio
async def test_a_studio_save_reloads_once_and_only_when_something_is_live(monkeypatch):
    calls = []
    monkeypatch.setattr(config, "reload_runtime_settings",
                        lambda only=None: calls.append(only))
    await LiveSettingsRuntime().save({"studio_api_port": 9999, "nope": 1})
    assert calls == []
    await LiveSettingsRuntime().save({"camera_enabled": False, "tts_speed": 1.5})
    assert calls == [{"camera_enabled", "tts_speed"}]


@pytest.mark.asyncio
async def test_a_studio_save_that_cannot_apply_asks_for_a_restart(monkeypatch):
    with monkeypatch.context() as patched:
        patched.setattr(config, "reload_runtime_settings", _fail)
        outcome = await LiveSettingsRuntime().save({"camera_enabled": False})
    assert outcome.saved == ["camera_enabled"]
    assert outcome.restart_required == ["camera_enabled"]


@pytest.mark.asyncio
async def test_a_personality_saved_from_studio_really_switches():
    personality.init_personality_db()
    outcome = await LiveSettingsRuntime().save({"personality": "minimal"})
    assert (outcome.saved, outcome.restart_required) == (["personality"], [])
    assert get_active_personality_id() == "minimal"

    refused = await LiveSettingsRuntime().save({"personality": "pirate"})
    assert refused.saved == [] and refused.rejected["personality"].startswith("Unknown")
    assert settings.get("personality") == "minimal"
    assert get_active_personality_id() == "minimal"


# ─── What a Studio save may apply at once ───────────────────────────────────

# The whole opt-in list. Adding to it is a security decision.
REMOTE_LIVE = {
    "tts_speed": True,
    "vocal_voice_enabled": True,
    "personality": True,
    "camera_enabled": (False,),
    "proactive_enabled": (False,),
    "activity_enabled": (False,),
}

# key -> (config constant, a value that differs from the default)
MUST_WAIT = {
    "listen_to_everyone": ("LISTEN_TO_EVERYONE", True),
    "speaker_verify_enabled": ("SPEAKER_VERIFY_ENABLED", False),
    "speaker_verify_threshold": ("SPEAKER_VERIFY_THRESHOLD", 0.01),
    "followup_timer": ("FOLLOW_UP_LISTEN_SECONDS", 600.0),
    "wake_word_sensitivity": ("WAKE_WORD_THRESHOLD", 0.001),
    "browser_prefer_extension": ("BROWSER_PREFER_EXTENSION", False),
    "verify_enabled": ("VERIFY_ENABLED", False),
    "dialog_engagement_gate_enabled": ("DIALOG_ENGAGEMENT_GATE_ENABLED", False),
}


def test_only_the_listed_settings_opt_in():
    config.reload_runtime_settings()  # the opt-in must survive re-registration
    assert {k: m["remote_live"] for k, m in runtime_config.REGISTRY.items()
            if m.get("remote_live")} == REMOTE_LIVE


@pytest.mark.asyncio
async def test_a_setting_registered_without_opting_in_waits(monkeypatch):
    _register(monkeypatch, "brand_new_thing", 3, int, None)
    outcome = await LiveSettingsRuntime().save({"brand_new_thing": 4})
    assert outcome.restart_required == ["brand_new_thing"]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", sorted(MUST_WAIT))
async def test_a_studio_save_waits_unless_opted_in(key):
    name, value = MUST_WAIT[key]
    before = getattr(config, name)
    assert before != value, "control: the save asks for a change"

    outcome = await LiveSettingsRuntime().save({key: value})
    assert (outcome.saved, outcome.restart_required) == ([key], [key])
    assert settings.get(key) == value
    assert getattr(config, name) == before

    # Nor does a later save of something else.
    await LiveSettingsRuntime().save({"camera_enabled": False})
    assert config.CAMERA_ENABLED is False, "control: that save did apply"
    assert getattr(config, name) == before

    row = next(r for r in await LiveSettingsRuntime().all() if r.key == key)
    assert row.needs_restart is True

    config.reload_runtime_settings()  # a restart, or a reload at the keyboard
    assert getattr(config, name) == value


@pytest.mark.asyncio
@pytest.mark.parametrize("key,name", [("camera_enabled", "CAMERA_ENABLED"),
                                      ("proactive_enabled", "PROACTIVE_ENABLED")])
async def test_only_the_off_direction_applies_from_studio(monkeypatch, key, name):
    monkeypatch.setattr(config, name, True)
    off = await LiveSettingsRuntime().save({key: False})
    assert (off.restart_required, getattr(config, name)) == ([], False)

    on = await LiveSettingsRuntime().save({key: True})
    assert on.restart_required == [key]
    assert getattr(config, name) is False


@pytest.mark.parametrize("enabled,passes", [(False, 0), (True, 1)])
def test_a_running_nudge_analyzer_honours_off(monkeypatch, enabled, passes):
    """Why proactive off may be reported as applied."""
    from assistant import proactive

    loaded = []
    monkeypatch.setattr(config, "PROACTIVE_ENABLED", enabled)
    from assistant.core.activity import WorldState
    from assistant.core.quiet_gate import QuietSignals
    monkeypatch.setattr(proactive, "gather_signals",
                        lambda: QuietSignals(False, False, False, False, 60.0, False))
    monkeypatch.setattr(proactive.world, "snapshot",
                        lambda: WorldState("a", "other", None, None, 0.0, 0.0))
    monkeypatch.setattr(proactive, "_load_recent_turns",
                        lambda memory: loaded.append(1) or [])
    monkeypatch.setattr(proactive, "_load_recent_facts", lambda memory: [])
    proactive._run_analysis()
    assert len(loaded) == passes


@pytest.mark.parametrize("key", sorted(k for k in MUST_WAIT))
def test_set_at_the_keyboard_still_applies_at_once(key):
    from assistant import slash_commands

    name, value = MUST_WAIT[key]
    out = slash_commands.handle(f"/set {key} {value}")
    assert getattr(config, name) == value
    assert "Restart required" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_the_listen_phrase_applies_only_its_own_key(enabled):
    """A Studio chat turn can say it."""
    from assistant.io.audio import speaker_verify

    waiting = {k: v for k, v in MUST_WAIT.items() if k != "listen_to_everyone"}
    before = {k: getattr(config, name) for k, (name, _) in waiting.items()}
    outcome = await LiveSettingsRuntime().save(
        {k: v for k, (_, v) in waiting.items()})
    assert sorted(outcome.restart_required) == sorted(waiting)

    speaker_verify.set_listen_to_everyone(enabled)
    assert config.LISTEN_TO_EVERYONE is enabled
    assert {k: getattr(config, name)
            for k, (name, _) in waiting.items()} == before


@pytest.mark.asyncio
async def test_studio_says_when_a_personality_changed_but_was_not_stored(monkeypatch):
    personality.init_personality_db()
    monkeypatch.setattr(settings, "set", _fail)
    outcome = await LiveSettingsRuntime().save(
        {"personality": "minimal", "tts_speed": 1.5})
    assert outcome.saved == []
    assert outcome.rejected["personality"] == "changed now, but could not be stored"
    assert outcome.rejected["tts_speed"].startswith("could not save")
    assert get_active_personality_id() == "minimal"


def _fail_the_switch_write(monkeypatch):
    """The write `switch_personality` makes after it has already switched."""
    from assistant.storage.db import get_db

    db = get_db()
    real = db.execute

    def execute(sql, *args, **kwargs):
        if "INSERT INTO metadata" in sql:
            raise OSError("disk")
        return real(sql, *args, **kwargs)

    monkeypatch.setattr(db, "execute", execute)


@pytest.mark.asyncio
@pytest.mark.parametrize("target,changes", [("minimal", True), (None, False)])
async def test_a_failed_write_inside_the_switch_is_reported_truthfully(
        monkeypatch, target, changes):
    """`None` re-selects the running personality, so nothing changes."""
    personality.init_personality_db()
    before = get_active_personality_id()
    target = target or before
    assert (target != before) is changes
    _fail_the_switch_write(monkeypatch)

    outcome = await LiveSettingsRuntime().save({"personality": target})
    assert get_active_personality_id() == target
    assert outcome.saved == []
    reason = outcome.rejected["personality"]
    if changes:
        assert reason == "changed now, but could not be stored"
    else:
        assert reason.startswith("could not save")

    set_active_personality(before)
    result = default_quick_settings().save("personality", target)
    assert get_active_personality_id() == target
    assert result == {
        "saved": False, "needs_restart": False,
        "reason": ("changed now, but could not be stored" if changes
                   else "could not apply"),
    }
    assert "personality" not in settings.list_all()


def test_personality_goes_through_the_existing_switch():
    personality.init_personality_db()
    switched = []
    qs = default_quick_settings(on_personality_switched=lambda: switched.append(1))
    row = _row(qs, "personality")
    assert row["choices"] == personality.list_personalities()

    assert qs.save("personality", "minimal")["saved"] is True
    assert get_active_personality_id() == "minimal"
    assert switched == [1]
    assert _row(qs, "personality")["value"] == "minimal"

    # The row reports who is speaking, even when a switch bypassed the setting.
    personality.switch_personality("tsundere")
    assert _row(qs, "personality")["value"] == "tsundere"


def test_wake_hint_names_the_configured_phrase(tmp_path, monkeypatch):
    model = tmp_path / "luna.onnx"
    monkeypatch.setattr(config, "WAKE_WORD_MODEL_PATH", model)
    monkeypatch.setattr(config, "WAKE_WORD_BUILTIN", "")
    assert "No wake word model" in quick_settings._wake_hint()
    monkeypatch.setattr(config, "WAKE_WORD_BUILTIN", "hey_jarvis_v0.1")
    assert '"hey jarvis"' in quick_settings._wake_hint()
    model.write_bytes(b"")
    assert '"Luna"' in quick_settings._wake_hint()
    assert _row(default_quick_settings(), "wake_word_enabled")["hint"] == \
        quick_settings._wake_hint()


@pytest.mark.parametrize("vocal", [True, False])
@pytest.mark.parametrize("emotion", ["neutral", "excited", "not_an_emotion"])
def test_voice_speed_scales_what_is_synthesised(monkeypatch, vocal, emotion):
    monkeypatch.setattr(config, "VOCAL_VOICE_ENABLED", vocal)
    monkeypatch.setattr(config, "TTS_SPEED", 1.0)
    voice, normal = tts.voice_and_speed(emotion)
    monkeypatch.setattr(config, "TTS_SPEED", 1.5)
    assert tts.voice_and_speed(emotion) == (voice, pytest.approx(normal * 1.5))
    monkeypatch.setattr(config, "TTS_SPEED", 0.0)
    assert tts.voice_and_speed(emotion)[1] == pytest.approx(normal * 0.5)


@pytest.mark.asyncio
async def test_streaming_synthesises_at_the_chosen_speed(monkeypatch):
    from assistant.io.audio import streaming

    speeds = []

    async def _worker(sentences, audio, voice, speed, emotion):
        speeds.append(speed)
        while await sentences.get() is not None:
            pass
        await audio.put(None)

    async def _tokens():
        yield "A sentence that is long enough to be queued."

    monkeypatch.setattr(streaming, "_tts_worker", _worker)
    # Nothing may load the voice model or open the speaker.
    monkeypatch.setattr(streaming, "init_tts", lambda: False)
    monkeypatch.setattr(streaming, "_play_interruptible", lambda *a: None)
    monkeypatch.setattr(config, "TTS_SPEED", 2.0)
    expected = tts.voice_and_speed("neutral")[1]
    await streaming.speak_streaming(_tokens(), emotion="neutral")
    assert speeds == [pytest.approx(expected)]


def test_camera_off_applies_without_a_restart(monkeypatch):
    """Why its row carries no restart label."""
    import asyncio
    import sys
    from assistant.actions.planner.pseudo_tools import run_vision_analyze_step

    # No path here may reach a real camera, even with the check broken.
    monkeypatch.setitem(sys.modules, "cv2", None)
    QuickSettings().save("camera_enabled", False)
    result = asyncio.run(run_vision_analyze_step("what is this", None))
    assert result == "ERROR: Camera is currently disabled."
