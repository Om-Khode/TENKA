"""A typed question gets a written answer; aloud she says only the gist.

No model, no audio device: the stream and `tts.speak` are fakes.

Run with:  py -3.11 -m pytest tests/test_written_replies.py -v
"""
import asyncio
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.core.speech_text import speakable, spoken_lead  # noqa: E402
from assistant.core.written import filter_written  # noqa: E402

_CODE = "Here is the script.\n\n```python\nprint('hi')\n```\n\nRun it with Python."


# ─── What is said aloud ──────────────────────────────────────────────────────

def test_plain_speech_is_left_alone():
    text = "It's 9:26 PM. Don't be late, a_b_c and 2 * 3."
    assert speakable(text) == text


def test_marks_code_tables_and_addresses_are_not_read_out():
    said = speakable(
        "# Title\n**Bold** and *soft* with `x = 1`.\n- first\n- second\n"
        "See [the docs](https://example.org/a/b?c=1) or https://www.youtube.com/watch?v=abc.\n"
        "\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```\nsecret_code()\n```")
    for gone in ("#", "**", "`", "|", "https", "watch?v", "secret_code", "- "):
        assert gone not in said, gone
    for kept in ("Title", "Bold", "soft", "x = 1", "first", "the docs", "youtube.com"):
        assert kept in said, kept


def test_a_short_plain_answer_is_said_whole():
    assert spoken_lead("Sure. It is Tuesday.") == "Sure. It is Tuesday."


def test_code_is_announced_not_read():
    said = spoken_lead(_CODE)
    assert said == "Here is the script. The rest is on screen."


def test_a_long_answer_is_cut_at_a_sentence():
    said = spoken_lead("This sentence has some words in it. " * 40)
    assert said.endswith("The rest is on screen.")
    assert len(said) < 340 and "it. The rest" in said


def test_code_alone_still_says_something():
    assert spoken_lead("```\nx\n```") == "It's on screen."


# ─── What is shown ───────────────────────────────────────────────────────────

def test_filtering_keeps_the_layout_and_the_code():
    text = "Intro.\n\n- one\n    - nested\n\n```python\nif x:\n    y()\n```"
    assert filter_written(text, "small_talk") == text


def test_filtering_still_drops_a_false_claim():
    from assistant.core import claims

    bad = "I've sent the email to him."
    assert claims.strip_effect_claims(bad, "small_talk") != bad, "control"
    shown = filter_written(f"Here is a draft.\n{bad}\nChange what you like.",
                           "small_talk")
    assert bad not in shown
    assert "Here is a draft." in shown and "Change what you like." in shown


# ─── The turn ────────────────────────────────────────────────────────────────

@pytest.fixture
def fakes(monkeypatch):
    from assistant.io.audio import tts
    from assistant.io.ui_bus import ui_bus

    shown, said = [], []
    monkeypatch.setattr(ui_bus, "reply",
                        lambda text, rid, final=True, **k: shown.append((text, rid, final)))

    async def _speak(text, bridge=None, emotion="neutral", publish=True):
        said.append((text, publish))
        return True

    monkeypatch.setattr(tts, "speak", _speak)
    return shown, said


async def _tokens(*parts):
    for part in parts:
        yield part


@pytest.mark.asyncio
async def test_the_answer_appears_as_it_is_written_and_only_the_lead_is_said(fakes):
    from assistant.io.audio.written import write_reply

    shown, said = fakes
    ok, text = await asyncio.wait_for(write_reply(_tokens(
        "Here is the ", "script.\n\n```py", "thon\nprint('hi')\n",
        "```\n\nRun it with Python."), intent="small_talk"), 10)
    assert ok and text == _CODE
    assert shown[-1] == (_CODE, shown[0][1], True)
    assert len(shown) > 1 and not any(final for _, _, final in shown[:-1])
    assert all(_CODE.startswith(t.rstrip()) for t, _, _ in shown)
    assert said == [("Here is the script. The rest is on screen.", False)]


@pytest.mark.asyncio
async def test_half_a_word_is_never_shown(fakes):
    """A secret split across chunks must reach the mask in one piece."""
    from assistant.io.audio.written import write_reply

    shown, _ = fakes
    await asyncio.wait_for(write_reply(
        _tokens("The key is sk-abc", "def123. ", "Done."), intent="small_talk"), 10)
    for text, _, final in shown:
        assert "sk-abc" not in text or "sk-abcdef123" in text


@pytest.mark.asyncio
async def test_stop_ends_the_writing(fakes):
    from assistant.io.audio import playback
    from assistant.io.audio.written import write_reply

    shown, _ = fakes

    async def _stream():
        yield "First line.\n"
        playback.stop()
        yield "Second line.\n"
        yield "Third line.\n"

    ok, text = await asyncio.wait_for(write_reply(_stream(), intent="small_talk"), 10)
    assert text == "First line."


@pytest.mark.asyncio
async def test_speak_can_stay_off_the_screen(monkeypatch):
    from assistant.io.audio import tts

    shown = []
    monkeypatch.setattr(tts, "_publish_reply", shown.append)
    monkeypatch.setattr(tts, "_pipeline", None)
    monkeypatch.setattr(tts, "init_tts", lambda *a: False)
    await asyncio.wait_for(tts.speak("Quiet one.", publish=False), 10)
    assert shown == []


# ─── The prompt and the wiring ───────────────────────────────────────────────

def test_only_a_written_prompt_drops_the_spoken_length_rule():
    from assistant.llm.prompts import build_personality_prompt

    spoken, written = build_personality_prompt(), build_personality_prompt(written=True)
    rule = "Keep responses to 1-3 sentences"
    assert rule in spoken and rule not in written
    assert "markdown" in written and "markdown" not in spoken


def test_the_pipeline_writes_only_for_a_typed_local_turn():
    src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    assert '_written = source == "chat"' in src
    assert "build_personality_prompt(written=_written)" in src
    assert "write_reply(" in src


# ─── Found in review ─────────────────────────────────────────────────────────

_CLAIM = "I've sent the email to him."


@pytest.mark.parametrize("opening", [
    "```ok``` is how you write code.", "~~~ is a tilde fence mark, ~~~ twice."])
def test_inline_backticks_do_not_switch_the_filters_off(opening):
    from assistant.io.overlay.markdown import blocks

    shown = filter_written(f"{opening}\n{_CLAIM}", "small_talk")
    if all(b["kind"] == "text" for b in blocks(f"{opening}\n{_CLAIM}")):
        assert _CLAIM not in shown


@pytest.mark.parametrize("code", [
    f"````md\n```\nx\n```\n{_CLAIM}\n````",
    f"Intro.\n\n    {_CLAIM}\n    y()\n",
])
def test_what_is_drawn_as_code_is_never_edited(code):
    assert filter_written(code, "small_talk") == code


def test_hostile_brackets_do_not_stall_speech():
    import time

    start = time.perf_counter()
    speakable("[" * 4000 + "](" * 4000)
    speakable("[a](" * 2000)
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize("text", [
    "x is 2 ** 10 and 3 ** 2.", "Open __init__.py first.", "| means or in a shell."])
def test_ordinary_symbols_survive(text):
    assert speakable(text) == text


def test_a_long_old_answer_is_shortened_in_history(monkeypatch):
    from assistant import main

    turns = [{"user_input": "write it", "response": "word " * 2000, "timestamp": "9"}]
    monkeypatch.setattr(main.memory, "get_recent", lambda *a, **k: turns)
    messages, _ = asyncio.run(main._build_conversation_messages())
    (answer,) = [m for m in messages if m["role"] == "assistant"]
    assert 500 < len(answer["content"]) < 1600


# ─── Typed search ────────────────────────────────────────────────────────────

_RESULTS = {"answer": "", "results": [
    {"title": "Git [book]", "url": "https://git-scm.com/book", "content": "a"},
    {"title": "Bad", "url": "file:///c:/x", "content": "b"},
    {"title": "", "url": "https://learngitbranching.js.org/", "content": "c"},
]}


def _search(monkeypatch, written: bool):
    import requests
    from assistant.actions import web
    from assistant.core.written import written_turn
    from assistant.llm import contracts

    asked = {}

    async def _synth(prompt, **kw):
        asked.update(prompt=prompt, **kw)
        return "Two good places to start."

    class _Response:
        def raise_for_status(self):
            pass

        def json(self):
            return _RESULTS

    monkeypatch.setattr(requests, "post", lambda *a, **k: _Response())
    monkeypatch.setattr(web, "_current_tavily_key", "k")
    monkeypatch.setattr(contracts, "ask_for_synthesis", _synth)
    token = written_turn.set(written)
    try:
        answer = asyncio.run(web._web_search_body(
            {}, "", None, False, query="learn git"))
    finally:
        written_turn.reset(token)
    return answer, asked


def test_a_typed_search_is_written_in_full_with_its_real_sources(monkeypatch):
    answer, asked = _search(monkeypatch, True)
    assert "2-3 sentences" not in asked["prompt"] and "markdown" in asked["prompt"]
    assert asked["max_tokens"] >= 1000
    assert answer.startswith("Two good places to start.")
    assert "](https://git-scm.com/book)" in answer
    assert "](https://learngitbranching.js.org/)" in answer
    assert "file:" not in answer
    from assistant.io.overlay.markdown import blocks
    assert "".join(b.get("html", "") for b in blocks(answer)).count("<a ") == 2


def test_a_spoken_search_is_as_before(monkeypatch):
    answer, asked = _search(monkeypatch, False)
    assert "2-3 sentences" in asked["prompt"] and asked["max_tokens"] == 200
    assert answer == "Two good places to start."


@pytest.mark.parametrize("source,expected", [("chat", True), ("stt", False),
                                             ("studio", False)])
def test_only_a_typed_local_turn_is_marked_written(monkeypatch, source, expected):
    from assistant import main
    from assistant.brain import turn as brain_turn
    from assistant.core.written import written_turn

    seen = []

    async def _run_turn(**kw):
        seen.append(written_turn.get())

    monkeypatch.setattr(brain_turn, "run_turn", _run_turn)
    asyncio.run(main.process_text_from_queue(source, "hi", None))
    assert seen == [expected] and written_turn.get() is False


def test_a_written_search_reply_is_shown_whole_and_said_in_brief():
    src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    assert 'written_turn.get() and intent_result.intent == "web_search"' in src


def test_the_classifier_is_shown_that_writing_is_not_running():
    from assistant import config

    prompt = (_ROOT / "assistant" / "config.py").read_text(encoding="utf-8")
    for line in ('"write an essay on', '"give me a link to', '"give a long answer on'):
        assert line in prompt, line


@pytest.mark.parametrize("gap", ["\n\n", "\n"])
def test_a_long_answer_is_introduced_not_listed(gap):
    text = ("He runs a large company." + gap + "- Born: 1957\n- Education: St. "
            "Xavier's College\n" + "- more detail here\n" * 30)
    assert spoken_lead(text) == "He runs a large company. The rest is on screen."


def test_a_heading_is_skipped_to_reach_the_opening():
    text = "# Title\n\nThe opening line.\n\n## Part\n\n" + "Detail follows. " * 40
    assert spoken_lead(text) == "The opening line. The rest is on screen."


def test_an_answer_that_is_only_a_list_is_not_read_out():
    assert spoken_lead("- item number one\n" * 40) == "It's on screen."
