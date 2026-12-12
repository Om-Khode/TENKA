"""Whisper uses the graphics card when it can, and never leaves her deaf because of it.

Nothing here loads a model or touches a card: faster-whisper is replaced.
"""
import pathlib
import sys
import types

import pytest

from assistant import config
from assistant.core import known_apps
from assistant.io.audio import stt

BIG, SMALL = "large-v3-turbo", "small.en"


# ─── Which model, on which device ────────────────────────────────────────────

@pytest.mark.parametrize("device, cuda, expected", [
    ("auto", True, (BIG, "cuda", "int8_float16")),
    ("auto", False, (SMALL, "cpu", "int8")),
    ("cpu", True, (SMALL, "cpu", "int8")),
    ("cuda", True, (BIG, "cuda", "int8_float16")),
    ("cuda", False, (SMALL, "cpu", "int8")),    # asked for a card that is not there
    (" CPU ", True, (SMALL, "cpu", "int8")),
    ("", True, (BIG, "cuda", "int8_float16")),
    ("nonsense", True, (BIG, "cuda", "int8_float16")),
    ("nonsense", False, (SMALL, "cpu", "int8")),
])
def test_setup_choice(monkeypatch, device, cuda, expected):
    monkeypatch.setattr(config, "FASTER_WHISPER_COMPUTE_TYPE", "int8")
    assert stt.pick_whisper_setup(BIG, SMALL, device, cuda) == expected


# ─── The model is built the way the choice says ──────────────────────────────

class _Fake:
    """A `faster_whisper` whose WhisperModel records how it was asked for."""

    def __init__(self, fail_on=(), os_error_for=()):
        self.built = []
        self.downloads = []
        fake = self

        class WhisperModel:
            def __init__(self, name, device, compute_type):
                fake.built.append((name, device, compute_type))
                if name in os_error_for:
                    raise OSError(1314, "A required privilege is not held")
                if device in fail_on:
                    raise RuntimeError(f"cannot start on {device}")

            def transcribe(self, audio, **kw):
                return _Segments(None, " open notepad "), None

        def download_model(name, output_dir=None, **kw):
            fake.downloads.append((name, output_dir))
            return str(output_dir)

        self.module = types.ModuleType("faster_whisper")
        self.module.WhisperModel = WhisperModel
        self.utils = types.ModuleType("faster_whisper.utils")
        self.utils.download_model = download_model


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(config, "FASTER_WHISPER_MODEL", BIG)
    monkeypatch.setattr(config, "FASTER_WHISPER_CPU_MODEL", SMALL)
    monkeypatch.setattr(config, "FASTER_WHISPER_DEVICE", "auto")
    monkeypatch.setattr(config, "FASTER_WHISPER_COMPUTE_TYPE", "int8")
    monkeypatch.setattr(stt, "_fw_model", None)
    monkeypatch.setattr(stt, "_fw_on_cuda", False)
    monkeypatch.setitem(sys.modules, "torch", types.ModuleType("torch"))

    def build(cuda, **fake_args):
        fake = _Fake(**fake_args)
        monkeypatch.setitem(sys.modules, "faster_whisper", fake.module)
        monkeypatch.setitem(sys.modules, "faster_whisper.utils", fake.utils)
        monkeypatch.setattr(stt, "_cuda_device_count", lambda: 1 if cuda else 0)
        return fake
    return build


def test_the_card_gets_the_big_model(setup):
    fake = setup(cuda=True)
    stt._get_faster_whisper_model()
    assert fake.built == [(BIG, "cuda", "int8_float16")]


def test_no_card_gets_the_small_model_on_the_processor(setup):
    fake = setup(cuda=False)
    stt._get_faster_whisper_model()
    assert fake.built == [(SMALL, "cpu", "int8")]


def test_a_card_that_fails_to_start_falls_back_to_the_processor(setup):
    fake = setup(cuda=True, fail_on=("cuda",))
    stt._get_faster_whisper_model()
    assert fake.built == [(BIG, "cuda", "int8_float16"), (SMALL, "cpu", "int8")]
    assert stt._fw_on_cuda is False


def test_a_processor_that_fails_still_raises(setup):
    setup(cuda=False, fail_on=("cpu",))
    with pytest.raises(RuntimeError, match="cannot start on cpu"):
        stt._get_faster_whisper_model()


def test_the_model_is_built_once(setup):
    fake = setup(cuda=True)
    first = stt._get_faster_whisper_model()
    assert stt._get_faster_whisper_model() is first
    assert len(fake.built) == 1


def test_a_cache_that_cannot_symlink_gets_a_plain_folder(setup):
    """Windows without symlink rights fails the normal download with error 1314."""
    fake = setup(cuda=True, os_error_for=(BIG,))
    stt._get_faster_whisper_model()
    (name, folder), = fake.downloads
    assert name == BIG
    assert pathlib.Path(folder) == config.PROJECT_ROOT / "models" / "whisper" / BIG
    assert fake.built[-1] == (str(folder), "cuda", "int8_float16")


# ─── A card that fills up while she is listening ─────────────────────────────

class _Segments:
    def __init__(self, error, text):
        self.error, self.text = error, text

    def __iter__(self):
        if self.error:
            raise RuntimeError(self.error)
        yield types.SimpleNamespace(text=self.text)


def _model(error=None, text=" open notepad "):
    calls = []

    def transcribe(audio, **kw):
        calls.append(kw)
        return _Segments(error, text), None

    return types.SimpleNamespace(transcribe=transcribe, calls=calls)


def test_a_full_card_moves_whisper_to_the_processor_and_retries(setup):
    fake = setup(cuda=True)
    on_card = _model("CUDA failed with error out of memory")
    stt._fw_model, stt._fw_on_cuda = on_card, True
    heard = stt._transcribe_faster_whisper(object())
    assert heard == "open notepad"
    assert stt._fw_on_cuda is False
    assert fake.built == [(SMALL, "cpu", "int8")]


def test_any_other_error_is_not_swallowed(setup):
    fake = setup(cuda=True)
    stt._fw_model, stt._fw_on_cuda = _model("something else broke"), True
    with pytest.raises(RuntimeError, match="something else"):
        stt._transcribe_faster_whisper(object())
    assert fake.built == []


def test_a_processor_failure_is_not_retried(setup):
    fake = setup(cuda=False)
    stt._fw_model, stt._fw_on_cuda = _model("out of memory"), False
    with pytest.raises(RuntimeError, match="out of memory"):
        stt._transcribe_faster_whisper(object())
    assert fake.built == []


# ─── What she is told to expect ──────────────────────────────────────────────

def test_the_vocabulary_hint_is_made_from_the_known_apps_table(monkeypatch):
    monkeypatch.setattr(known_apps, "KNOWN_APPS", {
        **known_apps.KNOWN_APPS, "zzzfakeapp": known_apps.AppEntry("music_app", [])})
    assert "Zzzfakeapp" in stt._vocabulary_prompt()


def test_every_known_app_is_in_the_hint():
    prompt = stt._vocabulary_prompt().lower()
    assert known_apps.KNOWN_APPS, "walked nothing"
    for name in known_apps.KNOWN_APPS:
        assert name.lower() in prompt, name


def test_the_hint_is_given_to_whisper(setup):
    setup(cuda=False)
    model = _model()
    stt._fw_model = model
    stt._transcribe_faster_whisper(object())
    (kw,) = model.calls
    assert kw["initial_prompt"] == stt._vocabulary_prompt()
    assert kw["language"] == "en" and kw["vad_filter"] is True


# ─── Loaded at start, not on the first sentence ──────────────────────────────

def test_preload_loads_whisper_when_whisper_is_the_backend(monkeypatch):
    loaded = []
    monkeypatch.setattr(config, "STT_BACKEND", "faster_whisper")
    monkeypatch.setattr(stt, "_get_faster_whisper_model", lambda: loaded.append(1))
    stt.preload()
    assert loaded == [1]


def test_preload_leaves_other_backends_alone(monkeypatch):
    monkeypatch.setattr(config, "STT_BACKEND", "parakeet")
    monkeypatch.setattr(stt, "_get_faster_whisper_model",
                        lambda: pytest.fail("loaded whisper"))
    stt.preload()


def test_a_failed_preload_does_not_stop_startup(monkeypatch):
    def boom():
        raise RuntimeError("no model")

    monkeypatch.setattr(config, "STT_BACKEND", "faster_whisper")
    monkeypatch.setattr(stt, "_get_faster_whisper_model", boom)
    stt.preload()


def test_main_preloads_after_the_voice_starts():
    import assistant.main as main_mod
    source = pathlib.Path(main_mod.__file__).read_text(encoding="utf-8")
    assert source.count("preload_stt()") == 1
    assert source.index("tts.init_tts()") < source.index("preload_stt()")
