"""She answers about herself from live state, or says she cannot.

TENKA-v2 §13. Net-new: before this, a grep for a self-knowledge path returned
nothing and `TENKA_Capabilities.md` was referenced by no code.

The rule that shapes every test here is **K4**, and it is subtler than it
looks. The obvious design gates on a *detail level* -- `public` / `technical` /
`developer` -- and maps those to capabilities. That gets the boundary wrong in
a specific way: `OBSERVE` is in **every** ceiling including `funnel`, so
"technical requires OBSERVE" would hand a publicly reachable URL her current
task and her resolved model chain. A level is something a caller *asks for*; a
capability is something a caller *holds*.

So facts are classified by what they are, and each class names the capability
that already governs the same information elsewhere. The tests below compare
against those routes, not against the table -- a table agreeing with itself
proves nothing.

Run with:  py -3.11 -m pytest tests/test_self_knowledge.py -v
"""
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.brain.selfknowledge import (  # noqa: E402
    UNAVAILABLE, Fact, FactClass, SelfKnowledge, self_knowledge,
)
from assistant.core.capabilities import Capability  # noqa: E402

_ALL = frozenset(Capability)
_NOTHING = frozenset()


# ─── K4: gated on the fact class, matching the route that already gates it ───

def test_architecture_needs_nothing_beyond_the_route():
    """It is all in a public repository. Gating it would be theatre, and
    theatre that makes her unable to describe herself to her own operator."""
    assert self_knowledge.get("intents").requires() is None


def test_configuration_matches_the_settings_route():
    """`GET /v1/settings` is `require(Capability.OBSERVE)`. Self-Knowledge must
    not become a second, cheaper door to the same fact."""
    src = (_ROOT / "assistant" / "io" / "api" / "routes"
           / "settings.py").read_text(encoding="utf-8")
    assert "require(Capability.OBSERVE)" in src, (
        "the settings route no longer requires OBSERVE; re-derive the "
        "CONFIGURATION class against whatever now publishes this fact")

    assert self_knowledge.get("model_chain").requires() is Capability.OBSERVE
    assert self_knowledge.get("personality").requires() is Capability.OBSERVE


def test_transport_matches_the_transports_route():
    """`GET /v1/transports` is `require_admin(SYSTEM_CONTROL)` and
    loopback-only, for exactly this reason."""
    from assistant.brain.selfknowledge import REQUIRED_CAPABILITY

    src = (_ROOT / "assistant" / "io" / "api" / "routes"
           / "transports.py").read_text(encoding="utf-8")
    assert "require_admin(Capability.SYSTEM_CONTROL)" in src

    assert REQUIRED_CAPABILITY[FactClass.TRANSPORT] \
        is Capability.SYSTEM_CONTROL


def test_no_fact_class_is_gated_on_observe_by_default():
    """The trap this design avoids. `OBSERVE` is in every ceiling including
    `funnel`, so a scheme that put everything technical behind it would publish
    her current task to a public URL."""
    from assistant.brain.selfknowledge import REQUIRED_CAPABILITY
    from assistant.io.api.policy import POLICIES

    funnel = frozenset(POLICIES["funnel"].ceiling)
    assert Capability.OBSERVE in funnel, (
        "OBSERVE left the funnel ceiling; K4's argument needs rechecking")

    assert REQUIRED_CAPABILITY[FactClass.ACTIVITY] not in (None,
                                                          Capability.OBSERVE)
    assert REQUIRED_CAPABILITY[FactClass.TRANSPORT] not in (None,
                                                            Capability.OBSERVE)


@pytest.mark.parametrize("key", ["model_chain", "personality"])
def test_a_gated_fact_is_withheld_without_the_capability(key):
    assert self_knowledge.answer(key, _NOTHING) == UNAVAILABLE
    assert self_knowledge.answer(key, None) == UNAVAILABLE


@pytest.mark.parametrize("key", ["model_chain", "personality"])
def test_a_gated_fact_is_given_with_it(key):
    """The control. Withholding everything satisfies the test above and makes
    the feature useless."""
    answer = self_knowledge.answer(key, _ALL)
    assert answer != UNAVAILABLE
    assert answer


def test_an_ungated_fact_needs_no_grants():
    answer = self_knowledge.answer("intents", _NOTHING)
    assert answer != UNAVAILABLE
    assert "small_talk" in answer


def test_a_withheld_fact_is_indistinguishable_from_an_unknown_one():
    """"You may not ask that" tells a caller the fact exists, which is the
    thing `GET /v1/transports` is loopback-only to avoid."""
    assert (self_knowledge.answer("model_chain", _NOTHING)
            == self_knowledge.answer("no_such_fact", _ALL))


# ─── K1 / K2: facts, or an admission. Never a guess. ─────────────────────────

def test_an_unknown_question_gets_the_fixed_sentence():
    assert self_knowledge.answer("what_colour_is_my_car", _ALL) == UNAVAILABLE


def test_a_failing_read_is_unavailable_not_an_excuse():
    """A read that raises is an unavailable fact, not an opportunity to
    describe what it would have said."""
    reg = SelfKnowledge()

    def _boom():
        raise RuntimeError("the registry is on fire")

    reg.register(Fact("broken", FactClass.ARCHITECTURE, "x", _boom))
    assert reg.answer("broken", _ALL) == UNAVAILABLE


def test_an_empty_read_is_unavailable():
    """An empty affordance registry means she has nothing to report, and
    reporting "" would read as an answer."""
    reg = SelfKnowledge()
    reg.register(Fact("empty", FactClass.ARCHITECTURE, "x", lambda: ()))
    assert reg.answer("empty", _ALL) == UNAVAILABLE


def test_the_unavailable_sentence_is_one_literal():
    """K2 asks for a fixed sentence rather than a hedge composed per call, so
    it cannot drift into something that sounds like a soft yes."""
    assert "don't have reliable information" in UNAVAILABLE
    assert "?" not in UNAVAILABLE


def test_the_handler_and_the_brain_agree_on_the_sentence():
    """The handler cannot import `brain/` -- `actions` sits below it -- so the
    literal is duplicated. Two copies is acceptable; two copies that drift
    apart silently is not."""
    from assistant.actions.self_knowledge import UNAVAILABLE as handler_copy

    assert handler_copy == UNAVAILABLE


# ─── K5: live state, never a cache ───────────────────────────────────────────

def test_a_fact_is_read_at_call_time(monkeypatch):
    """A cached answer about her own configuration is exactly the second source
    of truth §19 forbids, and a stale one is worse than none."""
    from assistant import personalities

    first = self_knowledge.answer("personality", _ALL)
    monkeypatch.setattr(personalities, "get_active_personality_id",
                        lambda: "something_else")
    second = self_knowledge.answer("personality", _ALL)

    assert first != second, "the personality answer was cached"
    assert second == "something_else"


def test_the_fact_stores_a_callable_not_a_value():
    """Structurally, so a future fact registered with a computed value fails
    here rather than going stale in production."""
    for key in self_knowledge.keys():
        assert callable(self_knowledge.get(key).read), key


# ─── K3: read-only ───────────────────────────────────────────────────────────

def test_self_knowledge_writes_nothing():
    """It never decides and never changes anything. Asserted by source scan:
    the module must not reach a writer."""
    import ast

    src = (_ROOT / "assistant" / "brain" / "selfknowledge.py").read_text(
        encoding="utf-8")
    called = {
        (getattr(n.func, "attr", None) or getattr(n.func, "id", None))
        for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Call)
    }
    for writer in ("save_turn", "execute", "set_preference", "write_text",
                   "commit", "save_typed_fact", "set_grants"):
        assert writer not in called, f"self-knowledge calls {writer!r}"


# ─── the intent reached all four places ──────────────────────────────────────

def test_the_intent_exists():
    from assistant.config import INTENTS
    assert "self_knowledge" in INTENTS


def test_the_intent_has_a_capability():
    """The fail-closed default would make an unlisted intent cost EXECUTE, so
    an unclassified `self_knowledge` would be refused over every transport --
    a feature that silently never works."""
    from assistant.core.intent_capabilities import REQUIRED_CAPABILITY

    assert REQUIRED_CAPABILITY["self_knowledge"] is Capability.CHAT_SEND


def test_the_intent_has_a_handler():
    from assistant.actions.registry import tool_registry
    import assistant.actions  # noqa: F401

    assert tool_registry.has("self_knowledge")


def test_the_intent_is_in_the_classifier_catalogue():
    from assistant import config
    assert "self_knowledge" in config.INTENT_SYSTEM_PROMPT


def test_the_capabilities_doc_documents_it():
    """The fourth sync point `.claude/rules/llm-and-intents.md` names."""
    doc = (_ROOT / "TENKA_Capabilities.md").read_text(encoding="utf-8")
    assert "`self_knowledge`" in doc


def test_the_capabilities_doc_agrees_with_the_intent_list():
    """P12's exit: the doc is *verified against* the registry rather than
    hand-maintained in parallel, which would be a second source of truth.

    Verified rather than generated, deliberately: each row carries prose a
    generator would flatten, and the prose is the reason anyone reads it.
    """
    from assistant.config import INTENTS

    doc = (_ROOT / "TENKA_Capabilities.md").read_text(encoding="utf-8")
    # Only the intent tables. The transport table further down uses the same
    # row shape for `local` / `tailnet` / `funnel`, which are not intents.
    body = doc.split("## Remote access")[0]
    documented = set(re.findall(r"^\| `([a-z_]+)`", body, re.M))

    # `manifest_dispatch` is synthetic -- fired only by `regex_router`, with
    # params a user cannot ask for -- and is deliberately absent, exactly as it
    # is from the classifier catalogue.
    undocumented = set(INTENTS) - documented - {"manifest_dispatch"}
    assert not undocumented, (
        f"intents with no row in TENKA_Capabilities.md: {sorted(undocumented)}")

    # `browser_action` / `app_action` are registered handlers but internal
    # routing targets, correctly absent from INTENTS.
    invented = documented - set(INTENTS) - {"browser_action", "app_action"}
    assert not invented, (
        f"TENKA_Capabilities.md describes capabilities that do not exist: "
        f"{sorted(invented)} -- a page that lies about her")


# ─── the affordance list is live, not the intent list ────────────────────────

def test_what_she_can_do_comes_from_handlers_not_from_the_intent_list():
    """`config.INTENTS` lists what she can be *asked* for, including anything
    with no handler behind it. Claiming those would be the invented capability
    K1 exists to prevent."""
    from assistant.brain.affordance import affordance_registry, seed_from_handlers
    from assistant.actions.registry import tool_registry
    import assistant.actions  # noqa: F401

    seed_from_handlers()
    entries = getattr(affordance_registry, "_entries", {})
    assert entries, "nothing seeded -- 'what can you do' would report nothing"

    for key, aff in entries.items():
        assert tool_registry.has(aff.intent), (
            f"affordance {key} names {aff.intent}, which has no handler")


def test_seeding_twice_is_safe():
    """`main.py` may call it after a reload, and a duplicate registration would
    otherwise raise at startup."""
    from assistant.brain.affordance import seed_from_handlers

    seed_from_handlers()
    assert seed_from_handlers() == 0


# ═════════════════════════════════════════════════════════════════════════
#  The two gaps live testing found
# ═════════════════════════════════════════════════════════════════════════

def _run_handler(handler, query, synth=None):
    """Drive the async handler with the explanation step stubbed.

    `synth=None` makes the model unavailable, so the raw fact comes back and the
    selection assertions see what the fact said. Patched on the real
    `contracts` module, which is where the handler's deferred import looks.
    """
    import asyncio
    from unittest.mock import patch

    async def _unavailable(prompt, **kw):
        return "__LLM_UNAVAILABLE__"

    with patch("assistant.llm.contracts.ask_for_synthesis", synth or _unavailable):
        return asyncio.run(handler({"query": query}, ""))


class TestMechanismFact:
    """Gap 1. Asked "what do you use for searching files in file_task intent?"
    she recited **every intent she has**. §13.1's table has a row for
    "How do you do X?" -> the affordance's declared mechanism; there was no
    such fact, so the only intent-shaped answer was the whole list."""

    def test_it_names_the_handler_that_actually_runs(self):
        answer = self_knowledge.answer(
            "mechanism", _ALL, "how does file_task work")

        assert "file_task" in answer
        assert "handle_file_task" in answer, (
            "the mechanism is the handler that is really registered, read from "
            "the running process")

    def test_it_says_when_an_intent_has_no_handler(self):
        """`shutdown` is a pre-dispatch branch in `main.py`, not a registry
        handler. Saying so is the point -- this is exactly the case a
        hand-written document gets wrong and never notices."""
        answer = self_knowledge.answer("mechanism", _ALL, "how does shutdown work")
        assert "no handler is registered" in answer

    def test_a_question_naming_no_intent_is_unavailable(self):
        """Guessing which capability someone meant would be a resolver
        returning the closest affordance, except the subject is herself."""
        assert self_knowledge.answer(
            "mechanism", _ALL, "how do you work") == UNAVAILABLE

    def test_the_query_reaches_the_fact(self):
        """`Fact.takes_query` decides, not the caller -- a fact that ignores it
        must keep working when one is passed."""
        assert self_knowledge.get("mechanism").takes_query is True
        assert self_knowledge.get("model_chain").takes_query is False
        assert self_knowledge.answer("model_chain", _ALL, "irrelevant text") \
            != UNAVAILABLE


class TestFactSelection:
    """Which fact answers a question, asserted through the handler.

    Selection is not `_select`'s alone. Whether a question names a capability
    depends on the intent table and the handler docstrings, which live in
    `brain/` -- and `actions` sits below `brain` with no import between them.
    Rather than duplicating that knowledge in the handler (two tables,
    drifting), the handler *tries* `mechanism` and falls back when the fact
    reports it recognised nothing. So the real answer is only visible end to
    end, which is also what a turn does.
    """

    @pytest.fixture
    def ask(self):
        import assistant.actions as A
        from assistant.actions.self_knowledge import set_reader
        from assistant.brain.affordance import seed_from_handlers

        seed_from_handlers()
        set_reader(self_knowledge.answer)
        handler = A.tool_registry.get("self_knowledge")
        token = A.set_grants(_ALL)
        yield lambda q: _run_handler(handler, q)
        A.current_grants.reset(token)

    @pytest.mark.parametrize("query,expected", [
        ("what do you use for searching files in file_task intent?", "mechanism"),
        ("how does web_search work", "mechanism"),
        ("how do you search files", "mechanism"),
        ("which model do you use", "model_chain"),
        ("which model are you using", "model_chain"),
        ("what can you do", "affordances"),
        ("what personality are you", "personality"),
        ("what commands do you know", "intents"),
    ])
    def test_the_right_fact_answers(self, ask, query, expected):
        assert ask(query).startswith(expected + ":"), query

    def test_a_question_naming_a_capability_gets_that_capability(self, ask):
        """**The distinction ordering could not make.** "what do you use for
        file_task" and "which model do you use" both contain "use"; whichever
        key came first in the dict won both. What separates them is that one
        names a capability -- and naming it does not require saying its
        identifier."""
        assert "handle_file_task" in ask("how do you search files")
        assert ask("how does it work") != "mechanism"

    def test_an_existence_question_names_the_capability_not_the_list(self, ask):
        """Live testing: "is there an intent for recording" answered with all
        thirty-eight intents. It is a question about one capability, and the
        answer that lists everything is technically true and useless."""
        answer = ask("is there an intent for recording")

        assert answer.startswith("mechanism:")
        assert "recording" in answer

        # Counted by line, one per intent. The first version of this counted
        # `"intent:"`, which the mechanism format never emits -- so it was
        # vacuous, and a mutation returning every partial match stayed green.
        # Counted by line, one per intent. The first version of this
        # counted `"intent:"`, which the mechanism format never emits --
        # so it was vacuous, and a mutation returning every partial match
        # stayed green.
        lines = [ln for ln in answer.splitlines() if ln.strip()]
        assert len(lines) <= 4, (
            f"{len(lines)} capabilities came back for a question about "
            f"one thing:\n{answer}")
        assert all("record" in ln for ln in lines), (
            f"a capability unrelated to recording came back:\n{answer}")


    def test_an_unrelated_question_selects_nothing(self):
        from assistant.actions.self_knowledge import _select
        assert _select("what is the weather") is None
        assert _select("") is None


class TestTheClassifierReachesSelfKnowledge:
    """Gap 2, and the one that mattered. "is there any intent for recording?"
    routed to **small_talk**, and she answered from the model's own idea of
    what TENKA is -- correctly, that time, because the previous turn had put
    the intent list in her context. Ask it cold and it invents just as
    confidently, and the asker cannot tell the difference.

    The gate held; the classifier never reached it. These pin the prompt's
    coverage, which is what decides whether the handler is consulted at all.
    """

    @pytest.mark.parametrize("shape", [
        "is there an intent for X",
        "do you have a way to X",
        "how do you do X",
        "what do you use for X",
        # Phrased as the trimmed rule phrases it. The rule was cut to fit the
        # prompt's character budget rather than the budget being raised again,
        # and "her limits" is what survived.
        "her limits",
    ])
    def test_the_rule_names_the_shape(self, shape):
        from assistant import config
        assert shape in config.INTENT_SYSTEM_PROMPT, (
            f"the classifier is not told that {shape!r} is a question about "
            f"herself, so it will land in small_talk and be improvised")

    def test_the_prompt_draws_the_line_against_commands(self):
        """The other direction, and the one that would break her: "can you open
        notepad" is an instruction politely phrased, not a question about her
        abilities. A rule that captured it would turn every polite request into
        a description."""
        from assistant import config

        prompt = config.INTENT_SYSTEM_PROMPT
        assert '"can you open notepad"' in prompt
        assert "computer_task" in prompt.split('"can you open notepad"')[1][:120]

    def test_the_live_failure_is_a_few_shot(self):
        """The exact utterance that went wrong, kept as an example."""
        from assistant import config
        assert "is there an intent for recording" in config.INTENT_SYSTEM_PROMPT

    def test_small_talk_is_named_as_the_wrong_answer(self):
        """Naming the trap is what stops the model falling into it: these
        questions look conversational, and that is precisely the problem."""
        from assistant import config

        rule = config.INTENT_SYSTEM_PROMPT.split("16. Questions about")[1][:400]
        assert "NOT small_talk" in rule
        assert "invent" in rule


class TestTheHandlerWiring:
    """**From two green mutants.** Everything above calls
    `self_knowledge.answer()` directly, so dropping the query at the handler --
    `_reader(key, granted)` instead of `_reader(key, granted, query)` --
    changed no result. The handler is the only thing a real turn goes through.
    """

    @pytest.fixture
    def wired(self, monkeypatch):
        import assistant.actions as A
        from assistant.actions.self_knowledge import set_reader
        from assistant.brain.affordance import seed_from_handlers

        seed_from_handlers()
        set_reader(self_knowledge.answer)
        token = A.set_grants(_ALL)
        yield A.tool_registry.get("self_knowledge")
        A.current_grants.reset(token)

    def test_a_mechanism_question_answers_through_the_handler(self, wired):
        answer = _run_handler(wired, "how does file_task work")

        assert "handle_file_task" in answer, (
            "the query did not reach the fact, so the mechanism could not know "
            "which capability was being asked about")

    def test_an_ungated_question_answers_through_the_handler(self, wired):
        assert "small_talk" in _run_handler(wired, "what commands do you know")

    def test_the_handler_withholds_without_the_capability(self, monkeypatch):
        """The gate, through the real door rather than the reader."""
        import assistant.actions as A
        from assistant.actions.self_knowledge import set_reader
        from assistant.actions.self_knowledge import UNAVAILABLE as U

        set_reader(self_knowledge.answer)
        token = A.set_grants(frozenset())
        try:
            answer = _run_handler(A.tool_registry.get("self_knowledge"),
                                  "which model are you using")
        finally:
            A.current_grants.reset(token)
        assert answer == U


def test_the_command_rule_is_stated_not_just_demonstrated():
    """**From a green mutant.** Renaming rule 17 to something meaningless left
    every assertion passing, because they all checked the few-shot beneath it.
    A few-shot without the rule is one example the model may or may not
    generalise from."""
    from assistant import config

    prompt = config.INTENT_SYSTEM_PROMPT
    assert "Asking about a capability vs using it" in prompt
    rule = prompt.split("Asking about a capability vs using it")[1][:400]
    assert "instruction" in rule
    assert "computer_task" in rule
    assert "self_knowledge" in rule
    assert "prefer the ordinary intent" in rule, (
        "the tie-break is gone: doing what was asked and being wrong is "
        "recoverable, describing herself when asked to act is not useful")


def test_only_the_best_matching_capabilities_are_returned():
    """**From a green mutant.** Dropping the best-score filter changed nothing
    for "is there an intent for recording", because nothing else scored at all
    -- so the mutation was behaviourally identical there and the test could not
    see it. This query discriminates: "open and read files" also brushes
    `open_browser` and `read_screen` on one word each, while `file_task`
    matches three.

    Returning every partial match is the resolver failure in a different
    costume: a list of plausible-looking capabilities, presented as the answer
    to a question about one.
    """
    from assistant.brain.selfknowledge import _intents_named_by

    assert _intents_named_by("how do you open and read files") == ["file_task"]


class TestTheFactIsExplainedNotRecited:
    """**The live defect (2026-12-09):** "what can you do" returned the raw
    `affordances: intent:browse_url, ...` string and TTS read all of it aloud
    (39 s). K1 says the model explains the value on the way out; nothing did."""

    @pytest.fixture
    def wired(self):
        import assistant.actions as A
        from assistant.actions.self_knowledge import set_reader
        from assistant.brain.affordance import seed_from_handlers

        seed_from_handlers()
        set_reader(self_knowledge.answer)
        token = A.set_grants(_ALL)
        yield A.tool_registry.get("self_knowledge")
        A.current_grants.reset(token)

    def test_the_reply_is_the_models_phrasing_not_the_raw_fact(self, wired):
        seen = []

        async def synth(prompt, **kw):
            seen.append(prompt)
            return "I can browse, take notes and set reminders."

        out = _run_handler(wired, "what can you do", synth)

        assert out == "I can browse, take notes and set reminders."
        assert not out.startswith("affordances:")

    def test_the_model_is_handed_the_fact_and_told_to_stay_inside_it(self, wired):
        seen = []

        async def synth(prompt, **kw):
            seen.append(prompt)
            return "ok"

        _run_handler(wired, "what can you do", synth)

        assert len(seen) == 1
        assert "affordances:" in seen[0], "the fact never reached the model"
        assert "ONLY" in seen[0]

    def test_an_unavailable_answer_never_reaches_the_model(self, wired):
        """No fact means nothing to explain -- and a model asked to explain
        nothing invents something."""
        from assistant.actions.self_knowledge import UNAVAILABLE

        async def synth(prompt, **kw):
            raise AssertionError("the model was asked about a fact that does not exist")

        assert _run_handler(wired, "what is the weather", synth) == UNAVAILABLE

    def test_a_failing_model_falls_back_to_the_true_fact(self, wired):
        async def synth(prompt, **kw):
            raise RuntimeError("quota")

        assert _run_handler(wired, "what can you do", synth).startswith("affordances:")


class TestHerName:
    """**Live (2026-12-09):** "what's your name?" routed to self_knowledge and
    answered "I don't have reliable information about that part of my current
    implementation" -- no fact claimed a question about her name."""

    @pytest.fixture
    def handler(self):
        import assistant.actions as A
        from assistant.actions.self_knowledge import set_reader
        from assistant.brain.affordance import seed_from_handlers

        seed_from_handlers()
        set_reader(self_knowledge.answer)
        token = A.set_grants(frozenset())          # no capability at all
        yield A.tool_registry.get("self_knowledge")
        A.current_grants.reset(token)

    def test_a_question_about_her_name_gets_her_name(self, handler):
        out = _run_handler(handler, "what's your name?")
        assert out.startswith("identity:")

    def test_the_name_is_the_configured_one_and_needs_no_grant(self, handler, monkeypatch):
        """THE rule: nothing here may know the project's own name. And the name
        is public, so an empty grant set still gets it."""
        from assistant import config
        monkeypatch.setattr(config, "ASSISTANT_NAME_DISPLAY", "Zorblax")
        assert _run_handler(handler, "what are you called") == "identity: Zorblax"

    def test_a_model_question_that_says_name_still_gets_the_model(self):
        """"name" must not steal a question the model fact answers."""
        from assistant.actions.self_knowledge import _select
        assert _select("what is the name of the model you are using",
                       skip=("mechanism",)) == "model_chain"

    def test_a_capability_question_is_not_taken_by_the_name(self):
        from assistant.actions.self_knowledge import _select
        assert _select("what can you do", skip=("mechanism",)) == "affordances"


class TestGapQuestions:
    """**Live (2026-12-09):** "what features do you want to have?" and "what
    feature should you have but don't" both answered UNAVAILABLE, because "have"
    selected `mechanism`, which named nothing, and the fallback knew no word for
    a wish."""

    @pytest.fixture
    def wired(self):
        import assistant.actions as A
        from assistant.actions.self_knowledge import set_reader
        from assistant.brain.affordance import seed_from_handlers

        seed_from_handlers()
        set_reader(self_knowledge.answer)
        token = A.set_grants(_ALL)
        yield A.tool_registry.get("self_knowledge")
        A.current_grants.reset(token)

    @pytest.mark.parametrize("query", [
        "what features do you want to have?",
        "what feature should you have but you don't have it yet?",
        "anything you wish you could do?",
        "what are you missing?",
    ])
    def test_a_gap_question_reads_the_registry_and_uses_the_gap_prompt(self, wired, query):
        seen = []

        async def synth(prompt, **kw):
            seen.append(prompt)
            return "I'd like X."

        out = _run_handler(wired, query, synth)

        assert out == "I'd like X."
        assert len(seen) == 1 and "affordances:" in seen[0]
        assert "MISSING" in seen[0], "the ordinary ONLY-the-facts prompt was used"

    def test_an_ordinary_capability_question_keeps_its_prompt(self, wired):
        seen = []

        async def synth(prompt, **kw):
            seen.append(prompt)
            return "ok"

        _run_handler(wired, "what features do you have", synth)
        _run_handler(wired, "what can you do", synth)

        assert seen and all("MISSING" not in p and "ONLY" in p for p in seen)

    def test_a_named_capability_still_wins_over_a_gap_word(self, wired):
        from assistant.actions.self_knowledge import _select
        assert _select("how does file_task work, should I use it",
                       skip=()) == "mechanism"
