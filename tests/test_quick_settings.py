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
    "notch_position", "notch_autohide",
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
        "needs_restart": True, "order": 999,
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


def test_a_raising_applier_refuses_the_save():
    def boom(_value):
        raise RuntimeError("no")

    result = QuickSettings(appliers={"camera_enabled": boom}).save("camera_enabled", False)
    assert result["saved"] is False
    assert "camera_enabled" not in settings.list_all()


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
