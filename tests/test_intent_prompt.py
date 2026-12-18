"""
test_intent_prompt.py — Validate INTENT_SYSTEM_PROMPT structure.

Ensures:
  1. Every intent in config.INTENTS appears in the prompt (except aliases).
  2. All few-shot JSON examples are valid and reference known intents.

Run: python -m pytest tests/test_intent_prompt.py -v
"""

import json
import re

from assistant import config


# Intents that are valid in config but intentionally not surfaced to the
# classifier prompt.
#
# `manifest_dispatch` is the case the hook was left here for: a synthetic
# intent fired only by `regex_router.py`, carrying params that name a manifest
# resolved at runtime. The classifier has no way to invent those, so offering
# it the name buys nothing and costs a wrong route.
#
# `shutdown` is deliberately NOT in here, and it was the second name this test
# reported missing. It is classifier-reachable -- `main.py` has a branch for a
# classified `shutdown` -- and leaving it out of the catalogue did not make the
# utterance unroutable, it made it route somewhere else: the routing
# differential recorded the classifier calling "shut down" and "exit"
# `computer_task`. `shutdown` is in `system_commands.ALLOWED_EXECUTABLES` with
# no banning pattern, so that path exists and its object is the machine rather
# than TENKA. The catalogue row and rule 15 now draw that line explicitly.
_ALIAS_INTENTS: set[str] = {"manifest_dispatch"}


def test_all_intents_present_in_prompt():
    """Every intent from config.INTENTS (except aliases) appears in INTENT_SYSTEM_PROMPT."""
    prompt = config.INTENT_SYSTEM_PROMPT
    missing = []
    for intent in config.INTENTS:
        if intent in _ALIAS_INTENTS:
            continue
        if intent not in prompt:
            missing.append(intent)
    assert not missing, f"Intents missing from INTENT_SYSTEM_PROMPT: {missing}"


def test_few_shot_examples_are_valid_json():
    """Every → {...} example in the prompt parses as valid JSON with a known intent."""
    prompt = config.INTENT_SYSTEM_PROMPT
    # Match lines like: "some text" → {"intent":...}
    pattern = re.compile(r'→\s*(\{.*\})\s*$', re.MULTILINE)
    matches = pattern.findall(prompt)
    assert len(matches) >= 10, f"Expected ≥10 few-shot examples, found {len(matches)}"

    known_intents = set(config.INTENTS)
    for raw_json in matches:
        parsed = json.loads(raw_json)
        assert "intent" in parsed, f"Example missing 'intent' key: {raw_json}"
        assert "params" in parsed, f"Example missing 'params' key: {raw_json}"
        assert parsed["intent"] in known_intents, (
            f"Example intent '{parsed['intent']}' not in config.INTENTS"
        )


def test_prompt_starts_with_classifier_instruction():
    """Prompt opens with the output format instruction."""
    prompt = config.INTENT_SYSTEM_PROMPT
    assert prompt.startswith("You are an intent classifier")


def test_prompt_char_size_reasonable():
    """The prompt is paid for on every classified turn, so it has a budget.

    The old figure was 7500 and the prompt is 10.2k. That gap is not the
    verbosity the message warned about -- it is four milestones of intents
    (`manage_monitor`, `manage_backup`, `store_memory`, `forget_memory`) each
    bringing a catalogue row, a disambiguation rule and a few-shot, on a cap
    set before any of them existed. Re-set with headroom for a few more, and
    kept low enough that a pasted-in section still trips it.

    Raised again to 13000 at 12.7k, for later intents and the rules that keep
    quizzes and word games in chat. And to 13500 at 13.2k, for one catalogue
    row (`web_intelligence`) with no rule and no few-shot.
    """
    prompt = config.INTENT_SYSTEM_PROMPT
    assert len(prompt) < 13500, (
        f"Prompt too large: {len(prompt)} chars (limit 13500). "
        f"Did someone add verbose examples or a new section?"
    )


def test_the_catalogue_stays_one_line_per_intent():
    """What the size cap was standing in for, asserted directly.

    A total-character budget cannot tell a new intent from a paragraph pasted
    into an existing row, and the compact pipe table is the part that has to
    stay compact -- it is the section the classifier reads as a list.
    """
    prompt = config.INTENT_SYSTEM_PROMPT
    block = prompt[prompt.index("Intent catalog"):prompt.index("Param rules")]
    rows = [ln for ln in block.splitlines() if "|" in ln and not ln.startswith("Intent")]
    assert rows, "walked nothing -- the catalogue section moved or was renamed"

    expected = set(config.INTENTS) - _ALIAS_INTENTS
    named = {ln.split("|")[0].strip() for ln in rows}
    assert named == expected, (
        f"catalogue rows and INTENTS disagree; "
        f"only in catalogue: {sorted(named - expected)}, "
        f"only in INTENTS: {sorted(expected - named)}"
    )
    # Two rows have to say what they are not, which takes the room: a quiz
    # with rules must not be planned, and closing TENKA is not closing Windows.
    longer = {"small_talk": 320, "shutdown": 250}
    for ln in rows:
        limit = longer.get(ln.split("|")[0].strip(), 220)
        assert len(ln) <= limit, f"catalogue row is prose, not a row: {ln[:80]}..."


def _catalogue_row(name: str) -> str:
    rows = [ln for ln in config.INTENT_SYSTEM_PROMPT.splitlines()
            if re.match(rf"{name}\s+\|", ln)]
    assert len(rows) == 1, f"expected one catalogue row for {name}, got {len(rows)}"
    return rows[0]


def test_exact_computation_is_routed_to_code_not_chat():
    """A language model miscounts letters and invents words; code does not.

    The prompt used to hand "math" to both `small_talk` (stable knowledge) and
    `code_executor`, and listed "word games" under chat, so a letter puzzle was
    classified as conversation and answered from a model's guess. The property:
    chat does not claim math, and the disambiguation rule sends exact work on
    user-supplied text or numbers to `code_executor`.
    """
    small_talk = _catalogue_row("small_talk")
    code_row = _catalogue_row("code_executor")
    rule_4 = next(ln for ln in config.INTENT_SYSTEM_PROMPT.splitlines()
                  if ln.lstrip().startswith("4. "))

    assert "math" not in small_talk, "small_talk still claims math"
    assert "math" not in rule_4.split("→")[0].split("Exact work")[0], (
        "rule 4 still files math under small_talk"
    )
    assert "Exact work" in rule_4 and "code_executor" in rule_4.split("Exact work")[1]
    assert "letter" in code_row and "counting" in code_row
