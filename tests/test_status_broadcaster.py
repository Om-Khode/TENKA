# tests/test_status_broadcaster.py
import threading
import time
import pytest
from assistant.io.status_broadcaster import StatusBroadcaster, StatusPhase


class Sink(list):
    """The IPC sink: `overlay_manager.send` in production."""
    def __call__(self, event):
        self.append(event)

    def getvalue(self):
        """One line per event, as the old pipe writer produced."""
        return "".join(f"{e}\n" for e in self)


def test_set_hands_the_event_to_the_attached_sink():
    sink = Sink()
    b = StatusBroadcaster()
    b.attach_ipc(sink)
    b.set(StatusPhase.CLICKING, detail="Send", cursor_follows=True)
    assert len(sink) == 1
    payload = sink[0]
    # The status event's own shape version, which Studio's frame carries.
    # The overlay pipe stamps its protocol version (3) when it encodes.
    assert payload["v"] == 2
    assert payload["type"] == "status"
    assert payload["phase"] == "CLICKING"
    assert payload["detail"] == "Send"
    assert payload["cursor_follows"] is True
    assert payload["step"] is None
    assert payload["tier"] is None
    assert "ts" in payload


def test_set_emits_step_and_tier_when_provided():
    sink = Sink()
    b = StatusBroadcaster()
    b.attach_ipc(sink)
    b.set(StatusPhase.READING, detail="OCR", step=(2, 3), tier="vision")
    payload = sink[0]
    assert payload["step"] == [2, 3]
    assert payload["tier"] == "vision"


def test_set_rejects_invalid_tier():
    b = StatusBroadcaster()
    try:
        b.set(StatusPhase.CLICKING, tier="bogus")
        assert False, "should have raised"
    except ValueError:
        pass


def test_set_rejects_malformed_step():
    b = StatusBroadcaster()
    try:
        b.set(StatusPhase.CLICKING, step=(1, 2, 3))
        assert False, "should have raised"
    except TypeError:
        pass


def test_dedupe_same_phase_detail_skipped():
    sink = Sink()
    b = StatusBroadcaster()
    b.attach_ipc(sink)
    b.set(StatusPhase.THINKING, detail="x")
    b.set(StatusPhase.THINKING, detail="x")
    assert sink.getvalue().count("\n") == 1


def test_rate_limit_drops_writes_under_50ms():
    sink = Sink()
    b = StatusBroadcaster()
    b.attach_ipc(sink)
    b.set(StatusPhase.CLICKING, detail="a")
    b.set(StatusPhase.CLICKING, detail="b")  # different detail, but <50ms
    # Second should be rate-limited
    assert sink.getvalue().count("\n") == 1


def test_idle_always_fires_regardless_of_rate_limit():
    sink = Sink()
    b = StatusBroadcaster()
    b.attach_ipc(sink)
    b.set(StatusPhase.CLICKING, detail="x")
    b.set(StatusPhase.IDLE)
    assert sink.getvalue().count("\n") == 2


def test_in_proc_subscribers_fire():
    received = []
    b = StatusBroadcaster()
    b.subscribe(lambda evt: received.append(evt))
    b.set(StatusPhase.THINKING, detail="planning")
    assert len(received) == 1
    assert received[0]["phase"] == "THINKING"


def test_a_sink_that_raises_breaks_neither_set_nor_subscribers():
    def broken(_event):
        raise BrokenPipeError()
    received = []
    b = StatusBroadcaster()
    b.subscribe(received.append)
    b.attach_ipc(broken)
    b.set(StatusPhase.THINKING)
    b.set(StatusPhase.IDLE)
    assert [e["phase"] for e in received] == ["THINKING", "IDLE"]


def test_set_does_not_wait_on_the_pipe():
    """The broadcaster writes nothing itself: it hands the event to the sink
    and returns. A pipe that never drains is the sink's to absorb (the
    overlay manager queues); here a sink that returns at once is all `set`
    may depend on, and no pipe or file is touched."""
    import assistant.io.status_broadcaster as sb
    assert not hasattr(sb, "select"), "the select() probe cannot work on Windows pipes"
    assert not hasattr(StatusBroadcaster, "_write_ipc")
    done = threading.Event()
    sink = Sink()
    b = StatusBroadcaster()
    b.attach_ipc(sink)

    def run():
        for i in range(200):
            b.set(StatusPhase.IDLE if i % 2 else StatusPhase.THINKING,
                  detail=str(i))
        done.set()
    threading.Thread(target=run, daemon=True).start()
    assert done.wait(2.0)


def test_detach_ipc_stops_writes_but_keeps_subscribers():
    sink = Sink()
    received = []
    b = StatusBroadcaster()
    b.attach_ipc(sink)
    b.subscribe(lambda e: received.append(e))
    b.detach_ipc()
    b.set(StatusPhase.IDLE)
    assert len(sink) == 0
    assert len(received) == 1


def test_unknown_phase_label_handled():
    # set() takes StatusPhase enum; non-enum input is a programming error
    b = StatusBroadcaster()
    with pytest.raises((TypeError, AttributeError)):
        b.set("CLICKING")
