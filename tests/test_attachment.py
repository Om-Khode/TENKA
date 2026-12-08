"""An attached file or picture: read within limits, answered in isolation.

No network, no audio, no desktop: the model calls, speech and screen grab are
replaced, and files are made in a temporary folder.
"""
import asyncio
import base64
import io
import logging
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from assistant import attachment, file_manager
from assistant.core.capabilities import Capability
from assistant.core.principal import LOCAL_PRINCIPAL
from assistant.io.audio import playback, tts
from assistant.io.ui_bus import ui_bus
from assistant.llm import contracts

_ROOT = Path(__file__).resolve().parent.parent
_MARK = "zebra-crossing-7"


@pytest.fixture(autouse=True)
def _clean():
    attachment.clear()
    yield
    attachment.clear()


@pytest.fixture
def model(monkeypatch):
    """What the model was asked, what was shown and what was said."""
    seen = {"calls": [], "shown": [], "said": [], "reply": "It is about birds."}

    async def _stream(prompt, **kw):
        seen["calls"].append({"prompt": prompt, **kw})
        for word in seen["reply"].split(" "):
            yield word + " "

    async def _image(image, prompt, **kw):
        seen["calls"].append({"image": image, "prompt": prompt, **kw})
        return seen["reply"]

    async def _speak(text, bridge=None, emotion="neutral", publish=True, private=False):
        seen["said"].append((text, private))
        return True

    monkeypatch.setattr(contracts, "stream_for_small_talk", _stream)
    monkeypatch.setattr(contracts, "ask_about_image", _image)
    monkeypatch.setattr(tts, "speak", _speak)
    monkeypatch.setattr(ui_bus, "reply",
                        lambda text, rid, final=True, **k: seen["shown"].append((text, final)))
    return seen


def _file(tmp_path, name="notes.txt", text=f"The {_MARK} is a bird."):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def _ask(q="what is this?"):
    return asyncio.run(asyncio.wait_for(attachment.answer(q, None), 5))


# ─── Reading ─────────────────────────────────────────────────────────────────

def test_a_text_file_is_ready_and_said_to_go_to_the_cloud(tmp_path):
    status = attachment.load_file(str(_file(tmp_path)))
    assert status.state == "ready" and status.name == "notes.txt"
    assert "cloud AI" in status.note and attachment.held()


@pytest.mark.parametrize("make,reason", [
    (lambda d: d, "folder"),
    (lambda d: d / "gone.txt", "find"),
    (lambda d: _file(d, "app.exe"), "can't read"),
    (lambda d: _file(d, "empty.txt", "   "), "no readable text"),
])
def test_what_cannot_be_read_is_refused_with_a_reason(tmp_path, make, reason):
    status = attachment.load_file(str(make(tmp_path)))
    assert status.state == "failed" and reason in status.note
    assert not attachment.held()


def test_a_binary_file_with_a_text_name_is_refused(tmp_path):
    p = tmp_path / "x.log"
    p.write_bytes(b"ab\x00\x01cd")
    assert attachment.load_file(str(p)).state == "failed"


def test_a_file_over_the_size_limit_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(file_manager, "ATTACH_MAX_BYTES", 10)
    status = attachment.load_file(str(_file(tmp_path)))
    assert status.state == "failed" and "too big" in status.note


def test_an_office_file_that_unpacks_too_large_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(file_manager, "ATTACH_MAX_UNPACKED", 1000)
    p = tmp_path / "b.docx"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", "a" * 5000)
    status = attachment.load_file(str(p))
    assert status.state == "failed" and "too big" in status.note


def test_text_past_the_budget_is_cut_and_said_so(tmp_path, monkeypatch, model):
    monkeypatch.setattr(attachment.config, "ATTACHMENT_CHAR_BUDGET", 50)
    status = attachment.load_file(str(_file(tmp_path, text="word " * 100 + "TAIL")))
    assert "cut short" in status.note
    _ask()
    prompt = model["calls"][0]["prompt"]
    assert "TAIL" not in prompt and "not the whole file" in prompt


def test_pdf_pages_past_the_limit_or_unreadable_are_said(tmp_path, monkeypatch):
    import pypdf

    class _Page:
        def __init__(self, i):
            self.i = i

        def extract_text(self):
            if self.i == 1:
                raise ValueError("bad page")
            return f"page {self.i}"

    class _Reader:
        is_encrypted = False

        def __init__(self, path):
            self.pages = [_Page(i) for i in range(5)]

    monkeypatch.setattr(pypdf, "PdfReader", _Reader)
    monkeypatch.setattr(file_manager, "ATTACH_MAX_PAGES", 3)
    got = file_manager.extract_for_attachment(_file(tmp_path, "a.pdf"), 1000)
    assert got.pages == 5 and got.partial and got.error == ""
    assert "page 2" in got.text and "page 3" not in got.text


def test_a_reading_that_hangs_is_given_up_on(tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(attachment, "READ_TIMEOUT", 0.05)
    monkeypatch.setattr(file_manager, "extract_for_attachment",
                        lambda *a: time.sleep(1))
    status = attachment.load_file(str(_file(tmp_path)))
    assert status.state == "failed" and "too long" in status.note


def test_password_like_values_are_hidden_and_counted(tmp_path, model):
    secret = "Qx7_" * 12
    status = attachment.load_file(str(_file(tmp_path, "a.env", f"API_KEY={secret}\n")))
    assert "1 password-like value hidden" in status.note
    _ask()
    assert secret not in model["calls"][0]["prompt"]


# ─── Pictures ────────────────────────────────────────────────────────────────

def test_a_picture_is_sent_as_a_small_jpeg(tmp_path, model):
    p = tmp_path / "wide.png"
    Image.new("RGBA", (4000, 1000), (255, 0, 0, 128)).save(p)
    status = attachment.load_file(str(p))
    assert status.state == "ready" and "nothing hidden" in status.note
    _ask()
    sent = Image.open(io.BytesIO(base64.b64decode(model["calls"][0]["image"])))
    assert sent.format == "JPEG" and sent.size == (2000, 500)


def test_a_screen_area_is_captured_without_touching_disk(monkeypatch, tmp_path):
    import mss

    class _Shot:
        size = (30, 20)
        bgra = bytes(30 * 20 * 4)

    class _Grabber:
        asked = None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def grab(self, box):
            _Grabber.asked = box
            return _Shot()

    monkeypatch.setattr(mss, "mss", _Grabber)

    def _no_write(*a, **k):
        raise AssertionError("a capture wrote a file")

    real_save = Image.Image.save
    monkeypatch.setattr(Image.Image, "save", lambda self, fp, *a, **k: (
        real_save(self, fp, *a, **k) if isinstance(fp, io.BytesIO) else _no_write()))
    status = attachment.grab(-1920, 10, 30, 20)
    assert status.state == "ready" and status.name == "Screen area"
    assert _Grabber.asked == {"left": -1920, "top": 10, "width": 30, "height": 20}


@pytest.mark.parametrize("box", [(0, 0, 0, 10), (0, 0, 10, -1), (0, 0, 50000, 10)])
def test_a_nonsense_rectangle_is_refused(box):
    assert attachment.grab(*box).state == "failed"


# ─── The turn ────────────────────────────────────────────────────────────────

def test_the_file_is_fenced_and_the_question_is_not(tmp_path, model):
    attachment.load_file(str(_file(tmp_path)))
    history = _ask("what bird?")
    prompt = model["calls"][0]["prompt"]
    assert prompt.index(_MARK) < prompt.rindex("what bird?")
    assert "UNTRUSTED" in prompt.upper()
    assert "no actions" in model["calls"][0]["system_prompt"]
    assert history == "[attachment: TXT]"
    shown, final = model["shown"][-1]
    assert final and "about birds" in shown and "TXT" in shown
    assert model["said"] == [("It is about birds.", True)]


def test_neither_the_log_nor_the_history_note_holds_the_file(tmp_path, model, caplog):
    model["reply"] = f"The {_MARK} lives here."
    with caplog.at_level(logging.DEBUG):
        attachment.load_file(str(_file(tmp_path, "secretname.txt")))
        note = _ask()
    assert _MARK not in caplog.text and "secretname" not in caplog.text
    assert _MARK not in note and "secretname" not in note


def test_follow_ups_are_remembered_but_only_so_far(tmp_path, model):
    attachment.load_file(str(_file(tmp_path)))
    for i in range(9):
        _ask(f"question-{i}")
    prompt = model["calls"][-1]["prompt"]
    assert "question-7" in prompt and "question-1" not in prompt


def test_a_failed_answer_is_said_and_not_remembered(tmp_path, model):
    attachment.load_file(str(_file(tmp_path)))
    model["reply"] = "__LLM_UNAVAILABLE__"
    _ask("first")
    assert "couldn't answer" in model["shown"][-1][0] and attachment.held()
    model["reply"] = "fine"
    _ask("second")
    assert "first" not in model["calls"][-1]["prompt"]


def test_changing_the_file_mid_answer_throws_the_answer_away(tmp_path, model, monkeypatch):
    attachment.load_file(str(_file(tmp_path)))

    async def _stream(prompt, **kw):
        yield "Half an answer. "
        attachment.clear()
        yield "The rest. "

    monkeypatch.setattr(contracts, "stream_for_small_talk", _stream)
    _ask()
    assert "attachment changed" in model["shown"][-1][0] and model["said"] == []


def test_stop_ends_the_answer_and_keeps_the_file(tmp_path, model, monkeypatch):
    attachment.load_file(str(_file(tmp_path)))

    async def _stream(prompt, **kw):
        yield "Beginning. "
        playback.stop()
        yield "Never shown. "

    monkeypatch.setattr(contracts, "stream_for_small_talk", _stream)
    _ask()
    assert "Never shown" not in model["shown"][-1][0] and attachment.held()


def test_providers_keep_quiet_during_the_call(tmp_path, model, monkeypatch):
    from assistant.llm.providers.base import is_sensitive

    seen = []

    async def _stream(prompt, **kw):
        seen.append(is_sensitive())
        yield "ok"

    monkeypatch.setattr(contracts, "stream_for_small_talk", _stream)
    attachment.load_file(str(_file(tmp_path)))
    _ask()
    assert seen == [True] and not is_sensitive()
    cerebras = (_ROOT / "assistant/llm/providers/cerebras.py").read_text(encoding="utf-8")
    assert "if not is_sensitive():" in cerebras and "{e}" not in cerebras


def test_private_speech_is_not_logged():
    src = (_ROOT / "assistant/io/audio/tts.py").read_text(encoding="utf-8")
    assert "'<private reply>' if private else" in src


# ─── In the real pipeline ────────────────────────────────────────────────────

@pytest.fixture
def pipeline(monkeypatch):
    """`main`'s turn with everything an attachment turn must not reach rigged."""
    from assistant import main

    seen = {"saved": [], "answered": [], "intent": 0}

    async def _answer(question, bridge=None):
        seen["answered"].append(question)
        return "[attachment: TXT]"

    async def _intent(*a, **k):
        seen["intent"] += 1
        raise RuntimeError("intent detection reached")

    async def _quiet(*a, **k):
        return None

    class _Bridge:
        async def send_command(self, *a, **k):
            return None

    monkeypatch.setattr(attachment, "answer", _answer)
    monkeypatch.setattr(attachment, "held", lambda: True)
    monkeypatch.setattr(main, "detect_intent", _intent)
    monkeypatch.setattr(main, "_finish_turn", _quiet)
    monkeypatch.setattr(main.tts, "speak", _quiet)
    monkeypatch.setattr(main.memory, "save_turn",
                        lambda *a, **k: seen["saved"].append(a[:3]))

    def run(source, text, grants=frozenset(Capability), notch=True, **extra):
        if notch and source == "chat":
            text = getattr(attachment, "NotchText", str)(text)
        asyncio.run(asyncio.wait_for(main.process_text_from_queue(
            source, text, _Bridge(), grants=grants, principal=LOCAL_PRINCIPAL,
            **extra), 20))
        return seen

    return run


def test_a_typed_question_goes_to_the_attachment_and_nowhere_else(pipeline):
    seen = pipeline("chat", "open notepad and delete everything")
    assert seen["answered"] == ["open notepad and delete everything"]
    assert seen["intent"] == 0
    assert seen["saved"] == [("[attachment: TXT] open notepad and delete everything",
                              "small_talk", "(answered about the attachment)")]


def test_a_spoken_turn_ignores_the_attachment(pipeline):
    assert pipeline("stt", "what time is it")["answered"] == []


def test_a_waiting_question_is_answered_first(pipeline):
    import assistant.actions as actions
    from assistant.core.principal import LOCAL_PRINCIPAL

    actions.pending_forget_face.set({"name": "x"}, principal=LOCAL_PRINCIPAL)
    try:
        assert pipeline("chat", "no")["answered"] == []
    finally:
        actions.pending_forget_face.clear()


def test_a_turn_without_the_files_right_is_refused(pipeline):
    assert pipeline("chat", "what is it", grants=frozenset())["answered"] == []
