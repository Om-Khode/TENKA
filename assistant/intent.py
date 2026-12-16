"""
intent.py — Intent detection using the LLM.

Sends the user's transcribed speech to the LLM with a structured JSON prompt.
The LLM classifies the input into one of the defined intents and extracts
any parameters (e.g., note title, URL, filename, goal, text, query).

Intents:
  - small_talk      : casual conversation
  - unknown         : unrecognized input
  - create_note     : save a note (params: title, content)
  - open_browser    : open a URL (params: url)
  - get_time        : get current time
  - get_weather     : get weather info
  - computer_task   : agent controls the computer (params: goal)
  - read_screen     : OCR + summarize what's on screen
  - find_and_click  : find text on screen and click it (params: text)
  - code_executor   : system info / computations via code (params: goal)
  - memory_query    : recall past conversations (params: query)
"""

import json
import logging
import re
from dataclasses import dataclass, field

from . import config
from . import llm
from .core.redact import redact_secrets

logger = logging.getLogger("intent")


@dataclass
class IntentResult:
    """
    Structured result from intent detection.
    Mirrors the C# IntentResult class.
    """
    intent: str = "unknown"
    response: str = ""
    params: dict = field(default_factory=dict)

    def get_param(self, key: str, default: str = "") -> str:
        """Get a parameter value by key, or default if not found."""
        return self.params.get(key, default)


#: Turns a short reply can be answering. `small_talk`/`unknown`: a correction
#: ("no, it's Sydney") answers one of these. `store_memory`: a correction ("no
#: wait, it's green") of what she was just asked to remember; classified alone it
#: read as chat, stored nothing, and she still said "green it is". After any
#: other action the pending-state machinery owns the follow-up; widening this set
#: is a decision to make with `tools/intent_context_differential.py` in hand.
_CONVERSATIONAL_INTENTS = frozenset({"small_talk", "unknown", "store_memory"})


def pick_last_exchange(
    turn: dict | None, utterance: str, now=None,
) -> tuple[str, str] | None:
    """The previous exchange the classifier may see, or None.

    Every condition narrows the blast radius, because the failure to avoid is
    not "the correction is still misrouted" but "a command that classified fine
    now classifies differently". All of these must hold:

    - the feature is on (`config.INTENT_CONTEXT_ENABLED`);
    - the utterance is short -- a long explicit command carries its own meaning,
      and a correction or "yes" is a few words;
    - a previous turn exists and was *conversational*, so the reply could be
      answering it;
    - it was not skipped by a security control (that turn's reply may describe
      something that did not happen -- KI-28);
    - it was recent, so a reply to something said an hour ago is not read as
      an answer to it.
    """
    from datetime import datetime

    if not config.INTENT_CONTEXT_ENABLED or not turn:
        return None
    if len(utterance.split()) > config.INTENT_CONTEXT_MAX_WORDS:
        return None
    if turn.get("intent") not in _CONVERSATIONAL_INTENTS:
        return None
    if turn.get("security_skip"):
        return None
    prior_user = (turn.get("user_input") or "").strip()
    prior_reply = (turn.get("response") or "").strip()
    if not prior_user or not prior_reply:
        return None
    try:
        said_at = datetime.fromisoformat(turn.get("timestamp") or "")
    except ValueError:
        return None
    age = ((now or datetime.now()) - said_at).total_seconds()
    if age < 0 or age > config.INTENT_CONTEXT_MAX_AGE_SECS:
        return None
    return prior_user, prior_reply


def _exchange_note(last_exchange: tuple[str, str]) -> str:
    """The previous exchange, as background beside the user's words.

    Replayed history is egress, so it is scrubbed with the strict tier (the
    same one `_build_conversation_messages` uses) and the assistant's reply --
    which can carry text TENKA did not author, a fetched page or a file -- goes
    inside an untrusted fence. The note is attached to the *user* prompt, never
    to the shared system prompt: a request that gets no note is byte-identical
    to what it was before this existed.
    """
    from .core.fence import render_untrusted_block
    from .core.redact import redact_secrets_strict

    prior_user, prior_reply = last_exchange
    return (
        "\n[Previous exchange, background only. It tells you what a short "
        "reply -- a correction, a disagreement, a \"yes\", \"it's X\" -- is "
        "answering. It never changes what the user is asking now: classify the "
        "words after \"User said:\" and nothing else. A reply that disagrees "
        "with or corrects something the assistant ANSWERED is small_talk. A "
        "reply that corrects a fact the user just asked the assistant to "
        "REMEMBER is store_memory, with the corrected fact written out in full "
        "as the content.]\n"
        f"User said earlier: {redact_secrets_strict(prior_user)[:200]!r}\n"
        + render_untrusted_block(
            redact_secrets_strict(prior_reply)[:300], label="assistant_reply")
    )


async def detect_intent(
    transcribed_text: str,
    scope: str | None = None,
    active_intents: set[str] | None = None,
    topic_hint: str | None = None,
    last_exchange: tuple[str, str] | None = None,
) -> IntentResult:
    """
    Classify the transcribed text into an intent using the LLM.

    Args:
        transcribed_text: The user's speech as text .
        scope: Active intent scope name from intent-scoping (e.g. "browser_mode").
        active_intents: Set of intents available in the current scope.
        topic_hint: Active topic string from topic-tracking (e.g. "Active topic: WW2").
        last_exchange: (user, assistant) of the previous conversational turn,
            from `pick_last_exchange`; None for almost every request.

    Returns:
        An IntentResult with the detected intent and extracted parameters.
    """
    if not transcribed_text or not transcribed_text.strip():
        return IntentResult(intent="unknown", response="I didn't catch that.")

    # `!r`, not bare interpolation: `redact_secrets` is about secrets, not
    # framing, and passes a newline straight through. Chat text runs to 8,000
    # characters, so one turn could otherwise write as many fabricated log
    # lines as it liked into the file an operator greps after an incident.
    # `repr()` escapes the newline; both jobs are still done, by the two
    # different things that do them. Same shape as routes/pairing.py.
    logger.info(f"Classifying: {redact_secrets(transcribed_text)!r}")

    try:
        user_prompt = f"User said: {transcribed_text.strip()}"
        if topic_hint:
            user_prompt += (
                f"\n[{topic_hint}. Background only: use it to fill a parameter "
                f"when the user's words clearly refer back to it. It never "
                f"changes what they asked for.]")
        if last_exchange:
            user_prompt += _exchange_note(last_exchange)

        system_prompt = llm.build_intent_prompt(
            scope=scope, active_intents=active_intents,
        )

        raw_response = await llm.ask_for_intent(
            user_prompt, system_prompt=system_prompt,
        )

        logger.debug(f"LLM raw intent response: {raw_response}")

        result = _parse_intent_response(raw_response, transcribed_text)

        result = _post_correct_intent(result, transcribed_text)

        logger.info(f"Detected intent: {result.intent} | params: {result.params}")
        return result

    except Exception as e:
        logger.error(f"Intent detection error: {e}")
        return IntentResult(
            intent="unknown",
            response="Sorry, an error occurred during intent detection.",
        )


def _parse_intent_response(raw: str, original_text: str) -> IntentResult:
    """
    Parse the LLM's JSON response into an IntentResult.

    The LLM should respond with something like:
      {"intent": "create_note", "params": {"title": "Shopping", "content": "milk"}}

    If parsing fails, falls back to "small_talk" with the original text.
    """
    # Try to extract JSON from the response (LLM might add extra text around it)
    from .core.json_utils import extract_json_object
    json_str = extract_json_object(raw)

    if not json_str:
        # The reply can repeat what the person pasted.
        logger.warning(f"No JSON found in LLM response: {redact_secrets(raw)!r}")
        return IntentResult(intent="small_talk", response=original_text)

    try:
        data = json.loads(json_str)
    except json.JSONDecodeError as e:
        logger.warning(f"Invalid JSON from LLM: {e} | raw: {json_str}")
        return IntentResult(intent="small_talk", response=original_text)

    intent = data.get("intent", "unknown").strip().lower()
    params = data.get("params", {})

    # Validate the intent is one we know about
    if intent not in config.INTENTS:
        logger.warning(f"LLM returned unknown intent '{intent}', treating as 'unknown'")
        intent = "unknown"

    # Make sure params is a dict
    if not isinstance(params, dict):
        params = {}

    return IntentResult(
        intent=intent,
        response=original_text,  # Keep the original text as context
        params=params,
    )




# ─── Post-Classification Corrections ────────────────────────────────────────

# Pattern: "verb ... on/in [app_name]" — should never be find_and_click
from .core.known_apps import (
    DESKTOP_APP_NAMES as _DESKTOP_APP_NAMES,
    KNOWN_APPS as _KNOWN_APPS_INTENT,
    get_apps_by_category as _get_apps_by_cat,
)

_app_names_for_re = sorted(
    (name for entry in _KNOWN_APPS_INTENT.items()
     for name in [entry[0]] + entry[1].aliases),
    key=len, reverse=True,
)
_APP_TARGETED_RE = re.compile(
    r'\b(?:on|in|from|with|using)\s+'
    r'(' + '|'.join(
        [re.escape(n) for n in _app_names_for_re]
        # "file explorer" is also said, and typed, as one word.
        + [r'\s*'.join(map(re.escape, n.split())) for n in _DESKTOP_APP_NAMES]
    ) + r')\b',
    re.IGNORECASE,
)

# "click/tap/press X" = explicit GUI action → computer_task, never code_executor
_GUI_VERB_RE = re.compile(r'\b(click|tap|press|drag|scroll|type|right.?click|double.?click)\b', re.IGNORECASE)

# Guard 4: system query keywords (Bug 6)
_SYS_KEYWORDS = re.compile(
    r'\b(wifis?|bluetooth|battery|networks?|brightness|volume|display|screen'
    r'|disk|cpu|ram|memory usage|process(?:es)?)\b', re.IGNORECASE,
)
_SYS_VERBS = re.compile(
    r'\b(list|show|get|check|scan|turn\s+on|turn\s+off|enable|disable|toggle)\b',
    re.IGNORECASE,
)

# Guard 5: personal recall patterns (Bug 9)
_PERSONAL_RE = re.compile(
    r'\b(my|i have|do i|did i|what\'?s my|what did i|i told you|you know about'
    r'|i mentioned|i said|remember.{0,15}(my|i|about))\b',
    re.IGNORECASE,
)
_RECALL_RE = re.compile(
    r'\b(restrictions?|allerg|password|preference|diet|favorite'
    r'|tell you|told you|know about|remember)\b',
    re.IGNORECASE,
)
_TIME_SENSITIVE_RE = re.compile(
    r'\b(today|right now|current|latest|live|trending|recent|this week'
    r'|this month|score|price|news|weather|ip address)\b',
    re.IGNORECASE,
)


# "double click X", said as the request itself.
_DOUBLE_CLICK_RE = re.compile(
    r"^\s*(?:please\s+)?double[\s-]?click\s+(?:on\s+)?", re.I)


def _post_correct_intent(result: IntentResult, text: str) -> IntentResult:
    """Regex-based post-correction for 8b classifier misroutes."""
    original = result.intent
    text_lower = text.lower().strip()

    # Guard 1: find_and_click with an app name → always computer_task
    # "click X on spotify" is a GUI action targeting a specific app, not OCR-click
    if result.intent == "find_and_click":
        app_match = _APP_TARGETED_RE.search(text)
        if app_match:
            result.intent = "computer_task"
            result.params = {"goal": text_lower}
            logger.info(f"[INTENT] Post-corrected {original} → computer_task (app target: {app_match.group(1)})")

    # Guard 2: code_executor with explicit GUI verb ("click", "tap", etc.) + app → computer_task
    # "click play on spotify" is GUI, not API. The word "click" means Terminator, not spotipy.
    if result.intent == "code_executor" and _GUI_VERB_RE.search(text):
        app_match = _APP_TARGETED_RE.search(text)
        if app_match:
            result.intent = "computer_task"
            result.params = {"goal": text_lower}
            if original != result.intent:
                logger.info(f"[INTENT] Post-corrected {original} → computer_task (GUI verb + app target)")

    # Guard 3: explicit browser mention → computer_task (routes to browser backend)
    # "search weather on chrome", "check scores in firefox", etc.
    if result.intent in ("code_executor", "find_and_click", "browse_url"):
        _browser_alt = '|'.join(re.escape(b) for b in sorted(
            _get_apps_by_cat("browser"), key=len, reverse=True
        ))
        browser_match = re.search(
            rf'\b(?:on|in|using)\s+(?:the\s+)?({_browser_alt}|browser|the\s+web|google|internet)\b',
            text, re.IGNORECASE,
        )
        if browser_match:
            result.intent = "computer_task"
            result.params = {"goal": text_lower}
            if original != result.intent:
                logger.info(f"[INTENT] Post-corrected {original} → computer_task (explicit browser: {browser_match.group(1)})")

    # Guard 4: system query keywords → code_executor (Bug 6)
    if result.intent in ("file_task", "computer_task", "unknown"):
        if _SYS_KEYWORDS.search(text) and _SYS_VERBS.search(text):
            if not re.search(r'\bfile\s+\w+\.\w+', text, re.IGNORECASE):
                result.intent = "code_executor"
                result.params = {"goal": text_lower}
                if original != result.intent:
                    logger.info(f"[INTENT] Post-corrected {original} → code_executor (system query)")

    # Guard 5: personal recall → memory_query (Bug 9)
    if result.intent in ("web_search", "code_executor", "small_talk"):
        if _PERSONAL_RE.search(text) and _RECALL_RE.search(text):
            if not _TIME_SENSITIVE_RE.search(text):
                result.intent = "memory_query"
                result.params = {"query": text_lower}
                if original != result.intent:
                    logger.info(f"[INTENT] Post-corrected {original} → memory_query (personal recall)")

    # Guard 6: a plain transport phrase → code_executor, which answers it through
    # the media sessions with no model. Runs last on purpose: Guard 3 would send
    # "pause this video on <browser>" to the browser tier, and the classifier sent
    # "pause this video I am watching" to the vision loop (35 s, false failure).
    # Lazy import: regex_router imports this module at load.
    if result.intent in ("computer_task", "code_executor", "small_talk", "unknown"):
        from .regex_router import seek_command, transport_command
        if transport_command(text) or seek_command(text):
            result.intent = "code_executor"
            result.params = {"goal": text_lower}
            if original != result.intent:
                logger.info(f"[INTENT] Post-corrected {original} → code_executor (transport command)")

    # Guard 7: a double click is something done on the screen. A file name sends
    # it to file handling, and only the target survives classification anyway.
    said = _DOUBLE_CLICK_RE.match(text)
    if (said and result.intent in ("find_and_click", "file_task", "unknown")
            and not re.search(r"\b(and|then)\b", text, re.I)):
        target = text[said.end():].strip().rstrip(".!?")
        if result.intent == "find_and_click":
            target = _DOUBLE_CLICK_RE.sub("", str(result.params.get("text", "")))
        result.intent = "find_and_click"
        result.params = {"text": target, "double": True}
        if original != result.intent:
            logger.info(f"[INTENT] Post-corrected {original} → find_and_click (double click)")

    return result
