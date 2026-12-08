"""What the review of the attachment branch found, pinned.

No network, audio, screen or desktop: calls are replaced.
"""
import asyncio
import contextlib
import logging
import os
import sys
import queue
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest

from assistant import attachment, file_manager
from assistant.core.redact import redact_secrets_strict
from assistant.io.audio import tts
from assistant.io.ui_bus import ui_bus
from assistant.llm import contracts, router
from assistant.notch_control import NotchControl
from test_attachment import _ask, _file, model, pipeline  # noqa: F401

_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _clean():
    attachment.clear()
    yield
    attachment.clear()


def test_a_reading_that_blows_up_leaves_nothing_held(tmp_path, monkeypatch):
    path = _file(tmp_path)
    real = file_manager.extract_for_attachment

    def _read_then_vanish(file, limit):
        got = real(file, limit)
        os.remove(file)
        return got

    monkeypatch.setattr(file_manager, "extract_for_attachment", _read_then_vanish)
    status = attachment.load_file(str(path))
    assert status.state in ("ready", "failed")
    assert attachment.held() is (status.state == "ready")


def test_any_error_while_loading_is_a_failure_not_a_stuck_item(tmp_path, monkeypatch):
    def _boom(self):
        raise PermissionError("no")

    monkeypatch.setattr(Path, "is_dir", _boom)
    status = attachment.load_file(str(_file(tmp_path)))
    assert status.state == "failed" and not attachment.held()


@pytest.mark.parametrize("hostile", ["a-" * 50000, "a." * 50000, "a+" * 50000],
                         ids=["hyphens", "dots", "pluses"])
def test_masking_a_hostile_file_stays_quick(hostile):
    began = time.perf_counter()
    redact_secrets_strict(hostile)
    assert time.perf_counter() - began < 3


@pytest.mark.parametrize("text,secret", [
    ('{"api-key": "Qx7_Qx7_Qx7_Qx7_Qx7_"}', "Qx7_Qx7_"),
    ('see postgres://bob:hunter2hunter@db/x', "hunter2hunter"),
])
def test_masking_still_catches_what_it_did(text, secret):
    assert secret not in redact_secrets_strict(text)


def test_being_busy_does_not_pretend_the_old_file_is_gone(tmp_path):
    attachment.load_file(str(_file(tmp_path, "old.txt")))
    sent = []
    control = NotchControl(queue.Queue(), None, None, None, send=sent.append)
    with ui_bus.acting():
        control.handle({"type": "attach", "path": "C:/new.txt"})
    chip = [e for e in sent if e["type"] == "attachment"]
    assert [(e["state"], e["name"]) for e in chip] == [("ready", "old.txt")]
    assert any(e["type"] == "notice" and "busy" in e["body"] for e in sent)


def test_only_what_was_typed_in_the_notch_is_asked_of_the_file(pipeline):
    assert pipeline("chat", "shut it", notch=False)["answered"] == []


def test_the_notch_marks_what_it_queues():
    box = queue.Queue()
    NotchControl(box, None, None, None, send=lambda e: None)._put_chat("hi")
    source, text = box.get_nowait()
    assert source == "chat" and isinstance(text, attachment.NotchText)


def test_an_accepted_offer_is_not_swallowed_by_the_file():
    src = (_ROOT / "assistant/main.py").read_text(encoding="utf-8")
    assert "and not replayed and attachment.held()" in src


def test_a_file_cannot_make_her_claim_she_acted(tmp_path, model, caplog):
    attachment.load_file(str(_file(tmp_path)))
    model["reply"] = "It lists birds. I've deleted your temp files."
    with caplog.at_level(logging.DEBUG):
        _ask()
    assert all("deleted" not in text for text, _ in model["shown"])
    assert "deleted" not in model["said"][-1][0]
    assert "temp files" not in caplog.text


def test_private_speech_does_not_go_out_in_the_status(monkeypatch):
    src = (_ROOT / "assistant/io/audio/tts.py").read_text(encoding="utf-8")
    assert 'detail="" if private else text[:48]' in src
    assert "_log_payload=not private" in src


def test_a_capture_is_taken_in_per_monitor_pixels(monkeypatch):
    import mss

    order = []

    @contextlib.contextmanager
    def _aware():
        order.append("aware")
        yield
        order.append("restored")

    class _Grabber:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def grab(self, box):
            order.append("grab")

            class _Shot:
                size = (4, 4)
                bgra = bytes(64)

            return _Shot()

    monkeypatch.setattr(attachment, "_per_monitor_pixels", _aware)
    monkeypatch.setattr(mss, "mss", _Grabber)
    attachment.grab(0, 0, 4, 4)
    assert order == ["aware", "grab", "restored"]


def test_a_picture_is_never_answered_by_a_model_that_cannot_see(monkeypatch):
    async def _text_only(*a, **k):
        raise AssertionError("answered without seeing the picture")

    monkeypatch.setattr(router, "get_llm_response", _text_only)
    monkeypatch.setattr(router.provider_registry, "get", lambda name: None)
    got = asyncio.run(contracts.ask_about_image("AAAA", "what?", system_prompt="s"))
    assert got == "__LLM_UNAVAILABLE__"


@pytest.mark.parametrize("name", ["gemini", "groq", "ollama"])
def test_providers_never_log_a_raw_error(name):
    src = (_ROOT / f"assistant/llm/providers/{name}.py").read_text(encoding="utf-8")
    assert ": {e}\")" not in src
