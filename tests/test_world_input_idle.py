import pytest

from assistant.automation.activity_watcher import ActivityWatcher
from assistant.brain import world


@pytest.fixture(autouse=True)
def _reset():
    world.register(None)
    yield
    world.register(None)


def test_world_seconds_since_input_none_without_provider_or_on_error():
    assert world.seconds_since_input() is None

    class NoMethod:
        def snapshot(self): return None
    world.register(NoMethod())
    assert world.seconds_since_input() is None

    class Boom(NoMethod):
        def seconds_since_input(self): raise RuntimeError("x")
    world.register(Boom())
    assert world.seconds_since_input() is None

    class Ok(NoMethod):
        def seconds_since_input(self): return 4.5
    world.register(Ok())
    assert world.seconds_since_input() == 4.5


def test_watcher_reports_age_of_last_key_not_which_key():
    now = [100.0]
    w = ActivityWatcher(object(), clock=lambda: now[0], synthetic=lambda: False)
    assert w.seconds_since_input() is None
    w.note_key()
    now[0] = 107.0
    assert w.seconds_since_input() == 7.0
    w.note_key()
    assert w.seconds_since_input() == 0.0
