"""Slow work does not hold up everything else.

Each slow thing is a fake that blocks until the event loop proves it is still
running. Called on the loop, the proof never comes. Nothing here reaches a
network, a speaker, a screen or a keyboard.
"""

import ast
import asyncio
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from assistant.core.abort import abort

ROOT = Path(__file__).resolve().parents[1] / "assistant"


@pytest.fixture(autouse=True)
def clean_flag():
    abort.reset()
    yield
    abort.reset()


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, timeout=20))


class Slow:
    """Blocks its thread until something else gets to run on the loop."""

    def __init__(self):
        self.loop_ran = threading.Event()
        self.waits = []

    def wait(self):
        self.waits.append(self.loop_ran.wait(timeout=2))

    async def during(self, coro):
        async def tick():
            await asyncio.sleep(0.05)
            self.loop_ran.set()

        result, _ = await asyncio.gather(coro, tick())
        assert self.waits, "the slow call never happened"
        assert self.waits[0], "the loop was frozen while it ran"
        return result


# ─── AI replies ─────────────────────────────────────────────────────────

def _provider(slow):
    from assistant.llm.providers.base import ProviderResult

    def answer(*_args, **_kwargs):
        slow.wait()
        return ProviderResult("hi")

    return MagicMock(chat=answer, vision=answer)


def test_a_reply_does_not_freeze_the_loop():
    from assistant.llm import router
    slow = Slow()
    provider = _provider(slow)
    with patch.object(router.provider_registry, "get", lambda name: provider):
        result = run(slow.during(router.get_llm_response("q", "s")))
    assert result.text == "hi"


def test_a_fallback_reply_does_not_freeze_the_loop():
    from assistant import config
    from assistant.llm import router
    slow = Slow()
    provider = _provider(slow)
    with patch.object(router.provider_registry, "get", lambda name: provider), \
         patch.dict(router.TASK_MODEL_MAP, {"default": []}), \
         patch.object(config, "GEMINI_API_KEY", "x"):
        result = run(slow.during(router.get_llm_response("q", "s")))
    assert result.text == "hi"


@pytest.mark.parametrize("name", ["gemini", "groq"])
def test_looking_at_a_picture_does_not_freeze_the_loop(name):
    from assistant.llm import router
    slow = Slow()
    providers = {name: _provider(slow)}
    with patch.object(router.provider_registry, "get", providers.get):
        result = run(slow.during(router.get_vision_response("aGk=", "q", "s")))
    assert result.text == "hi"


# ─── Streamed replies ───────────────────────────────────────────────────

def test_a_stream_does_not_freeze_the_loop_between_words():
    from assistant.llm.providers.ollama import OllamaProvider
    slow = Slow()

    def lines():
        slow.wait()
        yield b'{"message": {"content": "hi"}, "done": true}'

    response = MagicMock(iter_lines=lines)

    async def read():
        return [c async for c in OllamaProvider().stream("q", "s")]

    with patch("requests.post", return_value=response):
        assert run(slow.during(read())) == ["hi"]


def test_every_provider_reads_its_stream_off_the_loop():
    streams = []
    for path in (ROOT / "llm" / "providers").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "stream":
                streams.append(path.name)
                assert any(
                    isinstance(n, ast.AsyncFor)
                    and getattr(getattr(n.iter, "func", None), "id", "")
                    == "iterate_off_loop"
                    for n in ast.walk(node)
                ), f"{path.name} reads its stream on the loop"
    assert len(streams) >= 4, "walked nothing"


# ─── Speech ─────────────────────────────────────────────────────────────

def test_making_speech_does_not_freeze_the_loop():
    import numpy as np
    from assistant import config
    from assistant.io.audio import playback, tts
    slow = Slow()

    def pipeline(text, voice, speed):
        slow.wait()
        yield None, None, np.zeros(10, dtype=np.float32)

    with patch.object(tts, "_pipeline", pipeline), \
         patch.object(config, "VOCAL_VOICE_ENABLED", False), \
         patch.object(playback, "play") as play:
        assert run(slow.during(tts.speak("hello", publish=False))) is True
    play.assert_called_once()


def test_nothing_transcribes_on_the_loop():
    """`transcribe` takes seconds, so it is only ever handed to a thread."""
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8-sig"))
    direct, handed_over = [], 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if getattr(node.func, "id", "") == "transcribe":
            direct.append(node.lineno)
        handed_over += any(getattr(a, "id", "") == "transcribe" for a in node.args)
    assert handed_over >= 3, "walked nothing"
    assert direct == []


# ─── Restore ────────────────────────────────────────────────────────────

def test_restoring_a_backup_does_not_freeze_the_loop():
    import assistant.actions as actions
    from assistant.actions.backup_pending import handle_pending_backup_restore_phrase
    from assistant.core import shutdown_signal
    from assistant.io.backup import crypto, orchestrator
    from assistant.storage import db
    slow = Slow()

    with patch.object(actions, "pending_backup_restore_phrase", MagicMock(active=True)), \
         patch.object(crypto, "is_valid_recovery_phrase", return_value=True), \
         patch.object(db, "get_db", return_value=None), \
         patch.object(orchestrator, "run_restore", lambda *a: slow.wait()), \
         patch.object(shutdown_signal, "request") as asked_to_close:
        run(slow.during(handle_pending_backup_restore_phrase("twelve words")))
    asked_to_close.assert_called_once()


# ─── A stop while two turns overlap ─────────────────────────────────────

def test_a_new_turn_does_not_erase_a_stop_meant_for_one_still_running():
    """With the loop free, a scheduled turn can start while she is still
    thinking about yours."""
    from assistant.brain.turn import run_turn

    def start(work):
        return run_turn(grants=frozenset(), principal=None,
                        raise_context=None, work=work)

    async def both():
        pressed, other_ran = asyncio.Event(), asyncio.Event()

        async def yours():
            abort.request_abort("esc_hold")
            pressed.set()
            await other_ran.wait()
            return abort.is_aborted()

        async def scheduled():
            other_ran.set()

        first = asyncio.create_task(start(yours))
        await pressed.wait()
        await start(scheduled)
        return await first

    async def next_one():
        return abort.is_aborted()

    with patch.dict(sys.modules, {"assistant.actions": MagicMock()}):
        assert run(both()) is True
        assert run(start(next_one)) is False, "the stop outlived its turn"
