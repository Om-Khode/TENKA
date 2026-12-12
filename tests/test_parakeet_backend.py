"""Parakeet is a speech-recognition backend you can choose, never one you are stuck with.

No model is loaded and nothing is recorded: the model object is a fake.
"""
import logging
import types

import numpy as np
import pytest

from assistant import config
from assistant.io.audio import stt

SECOND = np.full(config.RECORD_SAMPLE_RATE, 0.1, dtype="float32")


class FakeParakeet:
    def __init__(self, text="  open the calculator  "):
        self.text = text
        self.calls = []

    def recognize(self, waveform, *, sample_rate):
        self.calls.append((waveform, sample_rate))
        return self.text


@pytest.fixture
def parakeet(monkeypatch):
    model = FakeParakeet()
    monkeypatch.setattr(stt, "_get_parakeet_model", lambda: model)
    return model


# ─── Choosing it ─────────────────────────────────────────────────────────────

def test_the_default_backend_is_still_whisper():
    assert config.STT_BACKEND == "faster_whisper"


def test_choosing_parakeet_uses_parakeet(monkeypatch, parakeet):
    monkeypatch.setattr(config, "STT_BACKEND", "parakeet")
    monkeypatch.setattr(stt, "_transcribe_faster_whisper",
                        lambda a: pytest.fail("whisper answered"))
    assert stt.transcribe(SECOND) == "open the calculator"


def test_choosing_whisper_does_not_touch_parakeet(monkeypatch):
    monkeypatch.setattr(config, "STT_BACKEND", "faster_whisper")
    monkeypatch.setattr(stt, "_transcribe_parakeet",
                        lambda a: pytest.fail("parakeet answered"))
    monkeypatch.setattr(stt, "_transcribe_faster_whisper", lambda a: "whisper heard this")
    assert stt.transcribe(SECOND) == "whisper heard this"


def test_an_unknown_backend_still_hears_nothing(monkeypatch):
    monkeypatch.setattr(config, "STT_BACKEND", "no-such-engine")
    assert stt.transcribe(SECOND) == ""


# ─── What it is given ────────────────────────────────────────────────────────

def test_it_gets_the_recording_at_the_recording_rate(parakeet):
    stt._transcribe_parakeet(SECOND)
    (waveform, rate), = parakeet.calls
    assert rate == config.RECORD_SAMPLE_RATE
    assert waveform.dtype == np.float32 and waveform.ndim == 1
    assert len(waveform) == len(SECOND)


def test_a_blip_too_short_to_be_speech_is_not_sent(parakeet):
    """The model turns a 50 ms click into "Mm". Whisper's silence filter drops it."""
    assert stt._transcribe_parakeet(np.zeros(800, dtype="float32")) == ""
    assert parakeet.calls == []


def test_short_words_are_still_heard(parakeet):
    parakeet.text = "yes"
    half_second = np.full(config.RECORD_SAMPLE_RATE // 2, 0.1, dtype="float32")
    assert stt._transcribe_parakeet(half_second) == "yes"


# ─── What is said is not logged ──────────────────────────────────────────────

def test_the_text_goes_through_the_masking_used_by_every_backend(
        monkeypatch, parakeet, caplog):
    parakeet.text = "my secret phrase"
    monkeypatch.setattr(stt.sensitive_input, "loggable", lambda text: "[masked]")
    caplog.set_level(logging.DEBUG)
    assert stt._transcribe_parakeet(SECOND) == "my secret phrase"
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "[masked]" in logged
    assert "secret phrase" not in logged


# ─── It must never leave her deaf ────────────────────────────────────────────

def test_a_parakeet_that_cannot_start_falls_back_to_whisper(monkeypatch, caplog):
    def broken():
        raise ImportError("no onnx_asr")

    monkeypatch.setattr(stt, "_get_parakeet_model", broken)
    monkeypatch.setattr(stt, "_transcribe_faster_whisper", lambda a: "whisper heard this")
    caplog.set_level(logging.WARNING)
    assert stt._transcribe_parakeet(SECOND) == "whisper heard this"
    assert any("Parakeet" in r.getMessage() for r in caplog.records)


def test_a_parakeet_that_fails_mid_sentence_falls_back_to_whisper(monkeypatch):
    class Dies:
        def recognize(self, *a, **k):
            raise RuntimeError("onnx runtime error")

    monkeypatch.setattr(stt, "_get_parakeet_model", lambda: Dies())
    monkeypatch.setattr(stt, "_transcribe_faster_whisper", lambda a: "whisper heard this")
    assert stt._transcribe_parakeet(SECOND) == "whisper heard this"


def test_the_model_is_loaded_once(monkeypatch):
    loads = []
    fake_module = types.SimpleNamespace(
        load_model=lambda name, quantization=None: loads.append((name, quantization)) or FakeParakeet())
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", fake_module)
    monkeypatch.setattr(stt, "_parakeet_model", None)
    first = stt._get_parakeet_model()
    assert stt._get_parakeet_model() is first
    assert loads == [(config.PARAKEET_MODEL, "int8")]
