"""Offer value type and OfferLedger gating (pure, injected clock and day)."""

from assistant.core import offer as offer_mod
from assistant.core.offer import Offer, OfferLedger, Replay, make_offer

HOUR = 3600.0


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _ledger(clock=None, day=None):
    clock = clock or Clock()
    day = day or (lambda ts: int(ts // 86400))
    return clock, OfferLedger(clock=clock, local_day=day)


def _offer(kind="k", action="do it", now=0.0):
    return make_offer(kind, "hello", action, context_app="x", now=now, ttl_secs=60)


def test_make_offer_rejects_empty_action():
    assert make_offer("k", "text", "  \n ", context_app="", now=0, ttl_secs=1) is None
    assert make_offer("k", "", "act", context_app="", now=0, ttl_secs=1) is None


def test_make_offer_one_line_and_capped_200():
    o = make_offer("k", "a\n  b\t c", "x" * 500, context_app="", now=5.0, ttl_secs=9)
    assert isinstance(o, Offer)
    assert o.text == "a b c"
    assert len(o.action_text) == 200 and "\n" not in o.action_text
    assert Replay("t").text == "t"


def test_budget_caps_the_day_and_zero_means_none():
    _, led = _ledger()
    assert not led.allowed("k", 0)
    assert not led.allowed_any(0)
    assert led.allowed("k", 2)
    led.record_delivered(_offer(action="a"))
    assert led.allowed("k", 2)
    led.record_delivered(_offer(action="b"))
    assert not led.allowed("k", 2)
    assert not led.allowed_any(2)


def test_budget_resets_at_local_midnight_and_survives_clock_going_backwards():
    day = {"d": 10}
    clock, led = _ledger(day=lambda ts: day["d"])
    led.record_delivered(_offer(action="a"))
    assert not led.allowed("k", 1)
    day["d"] = 9  # clock went backwards: must not refund the budget
    assert not led.allowed("k", 1)
    day["d"] = 11
    assert led.allowed("k", 1)


def test_decline_doubles_silence_and_accept_resets():
    clock, led = _ledger()
    led.record_outcome("k", False)
    clock.t += 5.9 * HOUR
    assert not led.allowed("k", 5)
    clock.t += 0.2 * HOUR
    assert led.allowed("k", 5)
    led.record_outcome("k", False)  # second: 12 h
    clock.t += 11.9 * HOUR
    assert not led.allowed("k", 5)
    clock.t += 0.2 * HOUR
    assert led.allowed("k", 5)
    led.record_outcome("k", False)  # third: 24 h
    clock.t += 23.9 * HOUR
    assert not led.allowed("k", 5)
    led.record_outcome("k", True)
    assert led.allowed("k", 5)
    led.record_outcome("k", False)  # back to 6 h
    clock.t += 6.1 * HOUR
    assert led.allowed("k", 5)


def test_silence_is_capped_at_48h():
    clock, led = _ledger()
    for _ in range(10):
        led.record_outcome("k", False)
    clock.t += 48.1 * HOUR
    assert led.allowed("k", 5)


def test_allowed_any_false_only_when_every_known_kind_silenced():
    clock, led = _ledger()
    assert led.allowed_any(3)
    led.record_outcome("a", False)
    assert not led.allowed_any(3)
    led.record_outcome("b", True)
    assert led.allowed_any(3)


def test_dropped_offer_is_not_seen():
    _, led = _ledger()
    o = _offer()
    assert not led.seen(o)
    assert not led.seen(o)  # checking must not record
    assert led.allowed("k", 1)


def test_delivered_offer_is_seen_within_cooldown():
    clock, led = _ledger()
    led.record_delivered(_offer(action="Do It"))
    assert led.seen(_offer(action="do it"))
    assert not led.seen(_offer(kind="other", action="do it"))
    clock.t += offer_mod.SEEN_COOLDOWN_SECS + 1
    assert not led.seen(_offer(action="do it"))
