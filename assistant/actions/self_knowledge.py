"""self_knowledge.py — the handler for questions about TENKA herself.

TENKA-v2 §13. The facts live in `brain/selfknowledge.py`; this is the door
`actions.execute()` opens onto them.

**The handler cannot reach the Brain**, and that is the fourth time this plan
has met the same wall: `actions/` sits below `brain/`, there is no
`actions -> brain` import in the tree, and adding one would be a layer
inversion. So the Brain injects its reader here, the way `main.py` injects the
event-bus dispatcher and the `ChatDispatch` protocol. With nothing injected the
handler answers `UNAVAILABLE` -- which is also the honest answer, since without
the registry there are no facts to report.

**K1 in one line: this handler does not compose prose.** It selects a fact and
returns what the fact read. The model's job is to explain the value it is
handed on the way out, never to supply it.
"""
from __future__ import annotations

import logging
from typing import Callable, Optional

from .registry import tool_registry

logger = logging.getLogger("actions")

# K2's sentence, duplicated as a literal rather than imported from `brain/`,
# because importing it would be the inversion this file exists to avoid. Pinned
# equal to the Brain's by `test_self_knowledge.py` -- two copies of a sentence
# is acceptable; two copies that can drift apart silently is not.
UNAVAILABLE = (
    "I don't have reliable information about that part of my current "
    "implementation."
)

# Set by `main.py` at startup. `Optional` and checked, never assumed: a handler
# that raises because nobody wired it is a worse answer than one that says it
# does not know.
_reader: Optional[Callable[..., object]] = None


def set_reader(reader: Callable[..., object]) -> None:
    """Injected by `main.py`, which may import both packages."""
    global _reader
    _reader = reader
    logger.info("[SELF] self-knowledge reader wired")


# Which fact answers which shape of question. Word overlap against the fact's
# own vocabulary -- no model call, and no table of phrasings to maintain.
#
# Deliberately small and deliberately not clever: a question this does not
# recognise gets `UNAVAILABLE`, which is correct. Guessing at the closest fact
# would be the same failure as a resolver returning a wrong affordance, except
# the answer is about herself and therefore harder for the asker to check.
_VOCABULARY: "dict[str, tuple[str, ...]]" = {
    "model_chain": ("model", "models", "llm", "provider", "gemini", "chain"),
    "personality": ("personality", "persona", "character", "mood"),
    # No "do". It appears in "what do you do", "which model do you use" and
    # "what commands do you know" alike, so it claimed every question and the
    # first key to score 1 won -- which was this one. Same over-claim shape as
    # `regex_router.pre_route`: a pattern that matches all of ordinary English
    # steals the request from whatever would have answered it correctly.
    "affordances": ("can", "capable", "capabilities", "able", "affordance",
                    "abilities", "skills", "tasks"),
    "intents": ("intent", "intents", "commands", "vocabulary"),
    # Her name. Deliberately only the words about a *name*: "who are you" also
    # asks what she is for, which `affordances` answers, and claiming it here
    # would answer a bigger question with one word.
    "identity": ("name", "called", "named"),
    # "What changed recently" -- development history, never a capability
    # claim. Placed before `mechanism` in the fallback loop's order so
    # "what changed" is not read as "how does change work".
    "development": ("changed", "recently", "commits", "commit", "updated",
                    "changelog", "worked", "lately", "new"),
    # "How do you do X". Checked before the others in `_select` because these
    # words are about *mechanism*, and a question naming both a mechanism word
    # and an intent name ("what do you use for file_task") is asking how, not
    # which. Without this the only intent-shaped answer was the whole list,
    # which is what live testing produced.
    # "how", plus the existence question -- "is there an intent for
    # recording", "do you have a way to X". Live testing routed that one to
    # self_knowledge correctly and then answered with all thirty-eight
    # intents, because nothing here recognised it as being *about* one
    # capability. It is safe to be broad now: mechanism is tried first and
    # hands back when the question names nothing it recognises.
    "mechanism": ("how", "mechanism", "implemented", "implementation",
                  "handler", "works", "uses", "use", "there", "have", "any",
                  "support", "supports"),
}


# Questions about what she *lacks* or *wishes for*. Narrow on purpose: "feature"
# alone is absent because "what features do you have" is an ordinary capability
# question and already reaches `affordances`. These words ask for an opinion,
# which the registry cannot supply -- but it can supply the list the opinion must
# not repeat.
_GAP_WORDS = frozenset({"missing", "lack", "lacking", "wish", "wishes",
                        "want", "wants", "should"})


def _is_gap_question(query: str) -> bool:
    words = {w.strip(".,!?;:'\"").lower() for w in (query or "").split()}
    return bool(words & _GAP_WORDS)


def _select(query: str, skip: "tuple[str, ...]" = ()) -> Optional[str]:
    """Which fact answers this question, or None.

    **Mechanism first, but only when the question names an intent.** Word
    overlap alone cannot separate these two:

        "what do you use for file_task"     -> mechanism
        "which model do you use"            -> model_chain

    Both contain "use". Ordering the dict does not help -- whichever comes
    first wins both. What actually distinguishes them is that the first names
    a capability and the second does not, so that is the test. Live testing
    produced exactly this confusion: asked how she searches files, she recited
    every intent she has, because "intent" scored for `intents` and won the
    tie.

    "can" is in the affordance vocabulary and "do" is not, which looks
    arbitrary until you count: "do" appears in "what do you do", "which model
    do you use" and "what commands do you know" alike, so it matched every
    question and the first key to score won. "can" carries capability in a way
    "do" does not -- and the risk is smaller here than in `pre_route` anyway,
    because this runs only after the classifier has decided the question is
    about TENKA herself.

    Ties otherwise go to the earlier key, which is why `model_chain` is first:
    "which model can you use" scores one for each, and the model is the answer.
    """
    words = {w.strip(".,!?;:'\"").lower() for w in (query or "").split()}
    if not skip and words & set(_VOCABULARY["mechanism"]):
        return "mechanism"
    if words & _GAP_WORDS:
        # The facts are what she has; the question is about what she lacks.
        # Hand the model the list so its wishes are measured against it.
        return "affordances"
    best, score = None, 0
    for key, vocabulary in _VOCABULARY.items():
        if key in skip or key == "mechanism":
            # `mechanism` is handled above and deliberately not eligible in
            # this loop: its words ("how", "use", "works") are common enough
            # to steal questions they do not answer.
            continue
        hits = len(words & set(vocabulary))
        if hits > score:
            best, score = key, hits
    return best


def read_self_fact(params: dict, llm_response: str) -> str:
    """Select and read the fact a question asks for, or say she cannot.

    Returns the raw `key: value` the fact read -- a *datum*, not a reply. It is
    never spoken as is: `handle_self_knowledge` hands it to the model to explain.

    The grant set is read from the turn's contextvar rather than passed in:
    every other capability decision on this path reads the same one, and a
    second channel for "what may this caller see" is a second thing to keep in
    sync.
    """
    query = (params.get("query") or llm_response or "").strip()
    key = _select(query)
    if key is None or _reader is None:
        return UNAVAILABLE

    from . import current_grants
    granted = current_grants.get()

    def _read(fact_key: str):
        try:
            # The query goes through so a mechanism question can name what it
            # is about. Facts that do not want it ignore it --
            # `Fact.takes_query` decides, not the caller.
            return _reader(fact_key, granted, query)
        except Exception as e:
            logger.debug(f"[SELF] read of {fact_key!r} failed: {e}")
            return UNAVAILABLE

    value = _read(key)

    # **Mechanism is tried, not decided.** Whether a question names a
    # capability is a question about the intent table and the handler
    # docstrings, which live in `brain/` -- and `actions` sits below `brain`
    # with no import between them. Rather than duplicating that knowledge here
    # (two tables, drifting), the handler asks by trying: the fact answers
    # UNAVAILABLE when the question named nothing it recognises, and the
    # ordinary selection runs instead.
    #
    # This is why "which model do you use" still reaches `model_chain`. It
    # contains "use", so mechanism is tried first, finds no capability named,
    # and hands back.
    if key == "mechanism" and value == UNAVAILABLE:
        fallback = _select(query, skip=("mechanism",))
        if fallback is not None:
            key, value = fallback, _read(fallback)

    if value == UNAVAILABLE or value is None:
        return UNAVAILABLE

    if isinstance(value, (tuple, list)):
        value = ", ".join(str(v) for v in value)
    return f"{key}: {value}"


# ─── Explaining the fact ─────────────────────────────────────────────────────

# K1's second half. The fact is read above; here the model only *phrases* it.
# Before this existed the raw `affordances: intent:browse_url, ...` string was
# the reply, and TTS read thirty-nine identifiers aloud (39 s of audio).
_EXPLAIN_PROMPT = (
    'The user asked: "{query}"\n\n'
    "Here is what I know about myself, read from my own registry:\n{fact}\n\n"
    "Answer the question using ONLY the facts above. Never claim an ability, "
    "model or setting that is not listed. Summarise: group related items, name "
    "a few that matter, and do not recite the list. Do not say identifiers like "
    "'intent:file_task' -- describe what each does in plain words. Two or "
    "three short sentences, conversational, no markdown."
)

# A wish is not a fact, so K1's "ONLY the facts above" cannot apply -- but the
# model still must not claim a listed ability as missing, or an unlisted one as
# present. The wish is labelled as a wish.
_GAP_PROMPT = (
    'The user asked: "{query}"\n\n'
    "Here is what I can already do, read from my own registry:\n{fact}\n\n"
    "They want my opinion on what is MISSING. Name one or two things a desktop "
    "assistant could plausibly add that are NOT covered by the list above, and "
    "phrase them as wishes (\"I'd like...\"), never as things I can do. Never "
    "suggest anything already covered by the list. Do not say identifiers like "
    "'intent:file_task'. Two or three short sentences, conversational, no markdown."
)


@tool_registry.decorator("self_knowledge")
async def handle_self_knowledge(params: dict, llm_response: str, bridge=None) -> str:
    """Answer a question about TENKA herself: read the fact, then explain it.

    The fact is selected and read deterministically (`read_self_fact`); the
    model's only job is to put the value it was handed into words. When the
    model is unavailable the raw fact is returned -- true, if ugly -- rather
    than an invented answer.

    `bridge` is unused. The dispatcher passes it to every async handler, and a
    handler that does not accept it fails the whole intent at call time.
    """
    raw = read_self_fact(params, llm_response)
    if raw == UNAVAILABLE:
        return raw
    query = (params.get("query") or llm_response or "").strip()
    try:
        from ..llm.contracts import ask_for_synthesis
        phrased = await ask_for_synthesis(
            (_GAP_PROMPT if _is_gap_question(query) else _EXPLAIN_PROMPT)
            .format(query=query, fact=raw), max_tokens=200)
    except Exception as e:
        logger.debug(f"[SELF] explanation failed: {e}")
        return raw
    phrased = (phrased or "").strip()
    if not phrased or phrased == "__LLM_UNAVAILABLE__":
        return raw
    return phrased
