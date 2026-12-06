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


def test_make_offer_one_line_and_capped():
    o = make_offer("k", "a\n  b\t c", "x" * 500, context_app="", now=5.0, ttl_secs=9)
    assert isinstance(o, Offer)
    assert o.text == "a b c"
    assert len(o.action_text) == offer_mod.MAX_ACTION_CHARS == 120
    assert "\n" not in o.action_text
    long_text = make_offer("k", "y" * 500, "act", context_app="", now=0, ttl_secs=1)
    assert len(long_text.text) == offer_mod.MAX_NUDGE_CHARS == 100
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


# ─── Unanswered offers (counted by the ledger itself) ───────────────────────
# `_offer` has ttl_secs=60.

def test_an_unanswered_offer_past_its_ttl_counts_as_an_ignore():
    clock, led = _ledger()
    led.record_delivered(_offer())
    clock.t += 59
    assert led.allowed("k", 5), "control: still inside the TTL, nothing counted"
    clock.t += 2
    assert not led.allowed("k", 5), "an unanswered offer did not silence its kind"
    assert led.allowed("other", 5), "the ignore silenced an unrelated kind"
    clock.t += offer_mod.BACKOFF_BASE_SECS
    assert led.allowed("k", 5), "an ignore is one decline's worth of silence"


def test_every_read_settles_an_unanswered_offer():
    for read in (lambda led: led.allowed_any(5),
                 lambda led: led.seen(_offer(action="other")),
                 lambda led: led.record_delivered(_offer(kind="j", action="b"))):
        clock, led = _ledger()
        led.record_delivered(_offer())
        clock.t += 61
        read(led)
        assert led._streak.get("k") == 1, "this read did not count the ignore"


def test_an_answered_offer_is_not_counted_again_after_its_ttl():
    clock, led = _ledger()
    led.record_delivered(_offer())
    led.record_outcome("k", False)  # declined in time
    clock.t += 61
    led.allowed("k", 5)
    assert led._streak["k"] == 1, "a declined offer was counted twice"


def test_an_ignore_is_counted_exactly_once():
    clock, led = _ledger()
    led.record_delivered(_offer())
    clock.t += 61
    led.allowed("k", 5)
    led.allowed("k", 5)
    led.allowed_any(5)
    assert led._streak["k"] == 1


def test_accept_before_ttl_clears_it_and_resets_the_streak():
    clock, led = _ledger()
    led.record_outcome("k", False)
    clock.t += offer_mod.BACKOFF_BASE_SECS + 1
    led.record_delivered(_offer())
    led.record_outcome("k", True)
    clock.t += 61
    assert led.allowed("k", 5), "an accepted offer was later counted as ignored"
    assert led._streak["k"] == 0


# ─── Fix round 2: no slash commands, one count under concurrency ────────────

def test_an_action_that_is_a_slash_command_makes_no_offer():
    for action in ("/studio revoke all", "  /set x", "\n/reset"):
        assert make_offer("k", "t", action, context_app="", now=0, ttl_secs=1) is None, action
    ok = make_offer("k", "t", "remind me at 5 / 6", context_app="", now=0, ttl_secs=1)
    assert ok is not None and ok.action_text == "remind me at 5 / 6"


class _StallingDict(dict):
    """`items()` holds the first caller until a second caller arrives (or a
    short timeout), so two unlocked sweeps both snapshot the same expired
    entry before either removes it. With the ledger locked, the second caller
    never reaches `items()` while the first is inside, and the wait times out."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        import threading
        self._calls = 0
        self._second = threading.Event()

    def items(self):
        self._calls += 1
        snapshot = list(super().items())  # what the caller is about to act on
        if self._calls == 1:
            self._second.wait(0.5)
        else:
            self._second.set()
        return snapshot


def test_two_concurrent_sweeps_count_one_ignore():
    import threading
    clock, led = _ledger()
    led.record_delivered(_offer())
    led._open = _StallingDict(led._open)
    clock.t += 61
    errors = []

    def sweep():
        try:
            led.allowed("k", 5)
        except Exception as e:  # noqa: BLE001 -- the failure being tested for
            errors.append(e)

    threads = [threading.Thread(target=sweep) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert errors == [], f"a concurrent sweep raised: {errors!r}"
    assert led._streak["k"] == 1, "two sweeps counted the same ignore twice"


def test_the_shared_state_timeout_is_the_pending_states():
    import assistant.actions as act
    assert act.pending_offer.timeout == offer_mod.OFFER_STATE_TIMEOUT_SECS


# ─── Fix round 3: the action leads the line, and the line fits the card ─────

def test_the_prompt_line_puts_the_action_first():
    o = make_offer("k", "Report due soon.", "remind me at 5",
                   context_app="", now=0, ttl_secs=1)
    assert offer_mod.offer_prompt(o) == "Say yes and I'll: remind me at 5 (Report due soon.)"


def test_the_longest_possible_line_fits_the_card():
    """The notch card elides after roughly 250-280 characters, and what it
    cuts is the tail -- so the whole line must fit, with room to spare."""
    o = make_offer("k", "t" * 1000, "a" * 1000, context_app="", now=0, ttl_secs=1)
    line = offer_mod.offer_prompt(o)
    assert len(line) <= 255, len(line)
    assert line.startswith("Say yes and I'll: " + "a" * offer_mod.MAX_ACTION_CHARS)


def test_a_nudge_that_spells_the_action_template_makes_no_offer():
    """Otherwise the model could show a harmless fake action in its own text."""
    for text in ("Want help? Say yes and I'll: tidy your desk",
                 "SAY  YES\nAND I'LL open notes",
                 "Just say yes and I will sort it"):
        assert make_offer("k", text, "delete my files", context_app="",
                          now=0, ttl_secs=1) is None, text
    assert make_offer("k", "Say yes if you want help.", "open notes",
                      context_app="", now=0, ttl_secs=1) is not None


# ─── A cut nudge is visibly cut, at a word ───────────────────────────────────

def test_a_long_nudge_is_cut_at_a_word_with_an_ellipsis():
    text = "You have been asking about backups quite a bit yesterday and this morning so " * 3
    o = make_offer("k", text, "act", context_app="", now=0, ttl_secs=1)
    assert len(o.text) <= offer_mod.MAX_NUDGE_CHARS
    assert o.text.endswith("…")
    assert not o.text[:-1].endswith(" ")
    # the cut is on a word boundary: what precedes the ellipsis is whole words of the input
    assert text.startswith(o.text[:-1])
    assert text[len(o.text) - 1] == " "


def test_a_short_nudge_is_left_alone():
    o = make_offer("k", "Short and sweet", "act", context_app="", now=0, ttl_secs=1)
    assert o.text == "Short and sweet"


# ─── An unseen kind is not silenced because another kind is ──────────────────

KINDS = ("deadline", "pattern", "preference")


def test_allowed_any_over_known_kinds_ignores_kinds_never_offered():
    _, led = _ledger()
    led.record_outcome("pattern", False)          # pattern silenced
    assert not led.allowed_any(3)                 # old behaviour: only pattern is known
    assert led.allowed_any(3, kinds=KINDS)        # deadline/preference were never offered


def test_allowed_any_is_false_when_every_known_kind_is_silenced():
    _, led = _ledger()
    for k in KINDS:
        led.record_outcome(k, False)
    assert not led.allowed_any(3, kinds=KINDS)
