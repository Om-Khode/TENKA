"""The voice uses the graphics card when it can, and never goes mute because of it.

Nothing here loads a model or touches a card: Kokoro and torch are replaced.
"""
import sys
import types
from unittest.mock import patch

import pytest

from assistant.io.audio import tts


# ─── Which device ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("setting, cuda, expected", [
    ("auto", True, "cuda"),
    ("auto", False, "cpu"),
    ("cpu", True, "cpu"),
    ("cuda", True, "cuda"),
    ("cuda", False, "cpu"),      # asked for a card that is not there: still speak
    (" CPU ", True, "cpu"),
    ("", True, "cuda"),
    ("nonsense", True, "cuda"),  # unreadable means auto
    ("nonsense", False, "cpu"),
])
def test_device_choice(setting, cuda, expected):
    assert tts.pick_tts_device(setting, cuda) == expected


# ─── init_tts hands the choice to Kokoro ─────────────────────────────────────

def _fake_kokoro(fail_on=()):
    """A `kokoro` module whose pipeline records the device it was asked for."""
    asked = []

    class KPipeline:
        def __init__(self, lang_code, repo_id, device=None):
            asked.append(device)
            if device in fail_on:
                raise RuntimeError(f"cannot start on {device}")

    module = types.ModuleType("kokoro")
    module.KPipeline = KPipeline
    return module, asked


def _init(setting, cuda, **fake):
    module, asked = _fake_kokoro(**fake)
    with patch.dict(sys.modules, {"kokoro": module}), \
         patch.object(tts, "_pipeline", None), \
         patch.object(tts, "_cuda_available", return_value=cuda), \
         patch.object(tts, "_notice_mute"), \
         patch.object(tts.config, "TTS_DEVICE", setting, create=True):
        ok = tts.init_tts()
    return ok, asked


def test_the_card_is_used_when_it_is_there():
    assert _init("auto", True) == (True, ["cuda"])


def test_the_processor_is_used_when_there_is_no_card():
    assert _init("auto", False) == (True, ["cpu"])


def test_the_processor_can_be_asked_for():
    assert _init("cpu", True) == (True, ["cpu"])


def test_a_card_that_fails_to_start_falls_back_to_the_processor():
    ok, asked = _init("auto", True, fail_on=("cuda",))
    assert ok and asked == ["cuda", "cpu"]


def test_a_processor_that_fails_still_reports_failure():
    ok, asked = _init("cpu", False, fail_on=("cpu",))
    assert not ok and asked == ["cpu"]


# ─── A card that fills up while she is talking ───────────────────────────────

class _Model:
    def __init__(self, kind):
        self.device = types.SimpleNamespace(type=kind)
        self.moved_to = []

    def to(self, kind):
        self.moved_to.append(kind)
        self.device = types.SimpleNamespace(type=kind)
        return self


class _Pipeline:
    """Fails with `error` while its model is on a device in `fails_on`."""

    def __init__(self, kind, error, fails_on=("cuda",)):
        self.model = _Model(kind)
        self.error = error
        self.fails_on = fails_on
        self.calls = 0

    def __call__(self, text, voice, speed):
        self.calls += 1
        if self.error and self.model.device.type in self.fails_on:
            raise RuntimeError(self.error)
        yield "g", "p", [0.1, 0.2]


def test_a_full_card_moves_the_voice_to_the_processor_and_retries():
    pipe = _Pipeline("cuda", "CUDA out of memory. Tried to allocate 20.00 MiB")
    audio = tts.synthesize(pipe, "hello", "af_heart", 1.0)
    assert audio is not None and len(audio) == 2
    assert pipe.model.moved_to == ["cpu"]
    assert pipe.calls == 2


def test_any_other_error_is_not_swallowed():
    pipe = _Pipeline("cuda", "something else broke")
    with pytest.raises(RuntimeError, match="something else"):
        tts.synthesize(pipe, "hello", "af_heart", 1.0)
    assert pipe.model.moved_to == []


def test_a_processor_out_of_memory_is_not_retried_forever():
    pipe = _Pipeline("cpu", "out of memory", fails_on=("cpu", "cuda"))
    with pytest.raises(RuntimeError, match="out of memory"):
        tts.synthesize(pipe, "hello", "af_heart", 1.0)
    assert pipe.calls == 1


def test_a_card_that_works_is_left_alone():
    pipe = _Pipeline("cuda", None)
    assert tts.synthesize(pipe, "hello", "af_heart", 1.0) is not None
    assert pipe.model.moved_to == [] and pipe.calls == 1


def test_audio_made_on_the_card_is_brought_back_before_it_is_joined():
    """Kokoro hands back tensors, and numpy cannot read one that lives on the card."""
    import numpy as np

    class OnTheCard:
        def __init__(self, values):
            self._values = values

        def __array__(self, *a, **k):
            raise TypeError("can't convert cuda:0 device type tensor to numpy")

        def cpu(self):
            return types.SimpleNamespace(numpy=lambda: np.array(self._values))

    class Pipe:
        model = _Model("cuda")

        def __call__(self, text, voice, speed):
            yield "g", "p", OnTheCard([0.1, 0.2])
            yield "g", "p", OnTheCard([0.3])

    audio = tts.synthesize(Pipe(), "hello", "af_heart", 1.0)
    assert list(audio) == pytest.approx([0.1, 0.2, 0.3])
