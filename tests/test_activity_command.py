"""`/activity`, the world snapshot, and the startup gate. Nothing real starts."""
import ast
import pathlib
import time

import pytest

from assistant import config, slash_commands
from assistant.automation import activity_watcher as aw
from assistant.brain import world
from assistant.core.activity import Reading, WorldState
from tests.test_6a5_predispatch_gate import _local_grants, _remote_grants, turn  # noqa: F401

FIRST_LINE = "Activity shown on console."
UNKNOWN = "I don't know what you're doing right now."


class Provider:
    def __init__(self, state):
        self.state = state

    def snapshot(self):
        if isinstance(self.state, Exception):
            raise self.state
        return self.state


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(config, "ACTIVITY_ENABLED", True)
    world.register(None)
    yield
    world.register(None)


def state(**over):
    now = time.monotonic()
    body = dict(app="someapp", activity="writing", topic="whales",
                guess="a documentary", since=now - 125, observed_at=now)
    body.update(over)
    return WorldState(**body)


def test_no_provider_is_none_and_says_so():
    assert world.snapshot() is None
    assert slash_commands.handle("/activity") == f"{FIRST_LINE}\n{UNKNOWN}"


def test_failing_provider_is_none():
    world.register(Provider(RuntimeError("x")))
    assert world.snapshot() is None


def test_summary_is_shown_below_a_fixed_first_line():
    world.register(Provider(state()))
    first, rest = slash_commands.handle("/activity").split("\n", 1)
    assert first == FIRST_LINE
    assert "someapp" in rest and "writing" in rest and "whales" in rest
    assert "a documentary (guess)" in rest
    assert "2 min" in rest


def test_unknown_activity_shows_no_topic():
    world.register(Provider(state(activity="unknown", topic=None, guess=None)))
    out = slash_commands.handle("/activity")
    assert "unknown" in out and "topic" not in out and "guess" not in out


def test_disabled_says_off_and_shows_nothing(monkeypatch):
    monkeypatch.setattr(config, "ACTIVITY_ENABLED", False)
    world.register(Provider(state()))
    out = slash_commands.handle("/activity")
    assert "off" in out and "whales" not in out


def test_provider_reads_the_store_and_honours_expiry(monkeypatch):
    monkeypatch.setattr(config, "ACTIVITY_EXPIRY_SECS", 600.0)
    aw.activity_store.clear()
    aw.activity_store.update(Reading("someapp", "writing", "whales", None, 0.9),
                             now=time.monotonic() - 100)
    try:
        assert aw.ActivityProvider().snapshot().topic == "whales"
        monkeypatch.setattr(config, "ACTIVITY_EXPIRY_SECS", 50.0)
        assert aw.ActivityProvider().snapshot() is None
    finally:
        aw.activity_store.clear()


class FakeWatcher:
    started = []

    def __init__(self, store):
        pass

    def start(self, *, bus):
        FakeWatcher.started.append(bus)


@pytest.fixture
def fresh_fake():
    FakeWatcher.started = []
    return FakeWatcher


def test_disabled_starts_no_watcher(monkeypatch, fresh_fake):
    monkeypatch.setattr(config, "ACTIVITY_ENABLED", False)
    assert aw.start_if_enabled("bus", factory=fresh_fake) is None
    assert fresh_fake.started == []


def test_enabled_starts_the_watcher(fresh_fake):
    assert aw.start_if_enabled("bus", factory=fresh_fake) is not None
    assert fresh_fake.started == ["bus"]


def test_a_start_failure_is_not_fatal():
    def broken(store):
        raise RuntimeError("no hook")
    assert aw.start_if_enabled("bus", factory=broken) is None


def test_main_wires_start_provider_and_stop():
    src = (pathlib.Path(__file__).parent.parent / "assistant" / "main.py").read_text(
        encoding="utf-8")
    assert "_activity.start_if_enabled(_event_bus)" in src
    assert "_world.register(_activity.ActivityProvider())" in src
    assert "_activity_watcher.stop()" in src


def test_world_imports_neither_io_nor_main():
    src = pathlib.Path(world.__file__).read_text(encoding="utf-8")
    names = [n.module or "" for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.ImportFrom)]
    assert not [n for n in names if "io" in n.split(".") or "main" in n.split(".")]


@pytest.mark.asyncio
async def test_studio_never_receives_the_summary(turn):
    world.register(Provider(state()))
    out = await turn("/activity", _local_grants(), source="studio")
    assert out.saved and "whales" not in str(out.saved) + str(out.spoken)


@pytest.mark.asyncio
async def test_a_caller_without_system_control_is_refused(turn, capsys):
    world.register(Provider(state()))
    out = await turn("/activity", _remote_grants(), source="chat")
    assert "whales" not in str(out.saved) + str(out.spoken) + capsys.readouterr().out


@pytest.mark.asyncio
async def test_the_console_sees_it(turn, capsys):
    world.register(Provider(state()))
    await turn("/activity", _local_grants(), source="chat")
    assert "whales" in capsys.readouterr().out
