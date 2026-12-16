"""outcome.py — say what an app task did, from what it did (KI-60).

Three places turned a task's raw result into a spoken sentence, and each wrote
the prompt the same way: *the user asked X; the result was Y; summarise*. A
model given the request and a result that covers only part of it fills the gap
with the request. Live, 2026-12-13, same sentence, three runs:

    typed "hello', and save the file as 'hello3" into a document, saved nothing
        -> "I've saved it as hello3 for you."
    saved the file (a first attempt failed, a recovery worked)
        -> "...the file wasn't saved as requested."
    saved the file
        -> "I had to restart Notepad because the last file was still open."
           (nothing restarted)

The model is not misbehaving; it is completing a request it was handed. So it is
given **the list of what happened** and told to say only that.

Two things were tried and dropped, both against the real model, so they are
recorded here rather than rediscovered. Telling it to *say which parts of the
request it did not do* made it deny what had happened implicitly ("I didn't open
Notepad" -- it was already open; "I did not press Ctrl+N" -- the list said it
had), because a small model checking a request against a list over-denies. And
shorter rules let it claim "saved" for a run that only typed.

What holds is in code, not in the prompt: an effect word the list does not
support ("saved" with no save key or click in it) is replaced by "I couldn't
confirm that it was saved", and what could not be confirmed is added whether or
not the model mentioned it.

Generic by construction: nothing here names an application. The lines it reads
are the vocabulary `native.run_app_steps` writes.
"""
from __future__ import annotations

import logging
import re

from ..core.fence import render_untrusted_block

logger = logging.getLogger("outcome")

# Tools whose result is a list of what was done, not an answer to relay.
EFFECT_TOOLS = frozenset({"app_action"})

# One rule for every composer, so the three cannot drift apart again.
EVIDENCE_RULES = (
    "Use only these facts. Say what you did, nothing else: do not say what you "
    "did not do, and do not guess about anything the facts do not mention. "
    "Anything under 'Not confirmed' is not confirmed, so say that."
)

# The model is asked to stay inside the list and sometimes does not, so the one
# direction that does damage -- claiming an effect that never happened -- is
# also checked in code. Each effect word maps to what, in the list, would show
# it happened. An effect word with no entry here is not checked. Data, not
# logic: a new word is a new row.
EFFECT_EVIDENCE: dict[str, str] = {
    "saved": r"ctrl\+s|\bsav|\bexport",
    "sent": r"\bsend|\bsent\b|\bsubmit",
    "closed": r"\bclos|alt\+f4|ctrl\+w",
    "deleted": r"\bdelet|\bremov",
    "renamed": r"\brenam",
    "restarted": r"\brestart|\blaunch|\bopened\b",
    "created": r"\bcreat|\bnew\b|ctrl\+n",
}
_NEGATED = re.compile(
    r"\b(?:not|never|no longer|unable|didn'?t|couldn'?t|can'?t|wasn'?t|isn'?t)\b|n't\b",
    re.I)
# A full stop ends a sentence only before a space or the end, so "a.txt" stays
# whole, and a closing quote belongs to the sentence it closes.
_SENTENCE = re.compile(r"""[^\n]+?(?:[.!?]+["'”’)]*(?=\s|$)|(?=\n)|$)|\n""")

# A run that ended on a question from the app. Written by the step runner, read
# back here, so the two cannot spell it differently.
_WAITING = re.compile(r"a window titled '(.*)' is still waiting for an answer")


def waiting_note(title: str) -> str:
    return f"a window titled '{title}' is still waiting for an answer"


def waiting_on(result: str) -> str | None:
    """Title of the dialog a run left unanswered, or None."""
    found = _WAITING.search(result or "")
    return found.group(1) if found else None


def waiting_reply(title: str) -> str:
    return (f"It isn't finished: a '{title}' window is open and waiting for your "
            "answer.")


# What the step runner writes, in plain words. Lines it does not know are kept
# as written: they are still evidence, and guessing at them is how this broke.
_RULES: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"^Opened application:\s*(.+)$", re.I), r"opened \1"),
    (re.compile(r"^Clicked\s+(?:name:|role:|automationid:)?(.+)$", re.I), r"clicked \1"),
    (re.compile(r"^Typed text into focus$", re.I), "typed text into the window in front"),
    (re.compile(r"^Typed text into\s+(?:name:|role:|automationid:)?(.+)$", re.I),
     r"typed text into \1"),
    (re.compile(r"^Pressed key:\s*(.+)$", re.I), r"pressed \1"),
    (re.compile(r"^Closed\b(.*)$", re.I), r"closed\1"),
    (re.compile(r"^Extracted:\s*(.+)$", re.I | re.S), r"read this from the screen: \1"),
)
# Not outcomes: bookkeeping the runner writes between the steps that matter.
_NOISE = re.compile(
    r"^(?:Focused window\b|Waited\b|Wait found=)", re.I)
_DOUBT = re.compile(r"^unconfirmed:\s*step\s+\d+\s+\w+\s*[—-]\s*(.+)$", re.I)
# The reply already carries the doubt in its own words.
_HEDGED = re.compile(
    r"\b(?:confirm|verif|not sure|unsure|can'?t tell|couldn'?t tell|unclear)", re.I)


def read_result(result: str) -> tuple[list[str], list[str]]:
    """(what was done, what could not be confirmed), from a step runner's result."""
    done: list[str] = []
    doubts: list[str] = []
    for raw in (result or "").splitlines():
        line = raw.strip()
        if not line or _NOISE.match(line):
            continue
        doubt = _DOUBT.match(line)
        if doubt:
            doubts.append(doubt.group(1).strip())
            continue
        for pattern, plain in _RULES:
            if pattern.match(line):
                line = pattern.sub(plain, line, count=1).strip()
                break
        done.append(line)
    return done, doubts


def _window_now() -> str | None:
    """The window in front right now: the app's own report of how it ended up."""
    try:
        import pygetwindow as gw
        active = gw.getActiveWindow()
        title = (active.title or "").strip() if active else ""
        return title or None
    except Exception as e:
        logger.debug(f"could not read the window in front: {e}")
        return None


def build_prompt(goal: str, done: list[str], doubts: list[str],
                 window_now: str | None = None) -> str:
    """The closed-world prompt: the request, then the complete list of what happened."""
    lines = [f'The user asked: "{goal}"', "",
             "What happened, in order (this list is complete):"]
    # Window titles and text read off the screen are other people's words: they
    # go in a fence, as they did when the planner summarised raw output.
    facts = [f"- {d}" for d in done] or ["- nothing that changed anything"]
    if window_now:
        facts.append(f"- the window in front at the end is titled: {window_now}")
    lines.append(render_untrusted_block("\n".join(facts), label="what_happened"))
    if doubts:
        lines += ["", "Not confirmed:", render_untrusted_block(
            "\n".join(f"- {d}" for d in doubts), label="not_confirmed")]
    lines += ["", "Reply in one or two short spoken sentences. " + EVIDENCE_RULES]
    return "\n".join(lines)


def drop_unbacked_claims(reply: str, evidence: str) -> str:
    """Replace any sentence that claims an effect the evidence does not show.

    "I typed it and saved it as hello3" after a run that pressed no save key
    becomes "I typed it and ... I couldn't confirm that it was saved." A negated
    sentence ("I didn't save it") is not a claim and is left alone.
    """
    shown = (evidence or "").lower()
    out: list[str] = []
    for sentence in _SENTENCE.findall(reply or ""):
        text = sentence.strip()
        if not text or _NEGATED.search(text):
            out.append(sentence)
            continue
        unbacked = next(
            (verb for verb, proof in EFFECT_EVIDENCE.items()
             if re.search(rf"\b{verb}\b", text, re.I)
             and not re.search(proof, shown, re.I)), None)
        if unbacked is None:
            out.append(sentence)
        else:
            logger.info(f"[OUTCOME] dropped an unbacked claim ({unbacked}): {text!r}")
            replacement = f"I couldn't confirm that it was {unbacked}."
            if replacement not in out:
                out.append(replacement + " ")
    return "".join(out).strip()


def ensure_doubt_disclosed(reply: str, doubts: list[str]) -> str:
    """A doubt reaches the user whether or not the model chose to mention it."""
    if not doubts or _HEDGED.search(reply or ""):
        return reply
    return f"{reply.rstrip()} I couldn't confirm: {doubts[0].rstrip('.')}."


def plain_words(done: list[str], doubts: list[str]) -> str:
    """The same facts with no model, for when none is available."""
    said = "I " + "; ".join(done) + "." if done else "I didn't change anything."
    if doubts:
        said += f" I couldn't confirm: {doubts[0].rstrip('.')}."
    return said


# Where the step runners say which step ended a run, and what it was aimed at.
_FAILED_AT = re.compile(
    r"^verify_failed \((pre|post|run)\): step \d+ (\w+)(?: \[(.*?)\])? — ")
_CRASHED = "Error running steps:"
_SPOKEN_STEPS = 3          # a failed run names at most this many finished steps
_SPOKEN_CHARS = 60

# Each step action in words: with its target, and without one.
_WANTED: dict[str, tuple[str, str]] = {
    "click": ("click {}", "click the button"),
    "type": ("type into {}", "type the text"),
    "fill": ("fill in {}", "fill in the field"),
    "press": ("press {}", "press the key"),
    "open": ("open {}", "open the app"),
    "close": ("close {}", "close the window"),
    "focus": ("switch to {}", "switch to the window"),
    "navigate": ("open {}", "open the page"),
    "select": ("choose from {}", "choose the option"),
    "extract": ("read {}", "read the screen"),
}
# A selector written for a machine, which is noise when spoken.
_MACHINE_TARGET = re.compile(r"[#\[\]<>=]|::|^\.|^//")
# What the checks report, in plain words. A reason not listed is said as written.
# The values a check compared are left out: they may be private.
_REASONS: tuple[tuple[re.Pattern, str], ...] = tuple(
    (re.compile(pattern, re.I), plain) for pattern, plain in (
        (r"^focus drift: active window is ['\"](.*?)['\"], expected .*", r"'\1' was in front instead"),
        (r"^active window is ['\"](.*?)['\"], expected .*", r"'\1' stayed in front"),
        (r"^target .* not visible before \w+$", "it is not visible"),
        (r"^target .* disabled before \w+$", "it is greyed out"),
        (r"^no window matching .* after open$", "no window for it appeared"),
        (r"^window .* still present after close$", "its window is still open"),
        (r"^no active window after focus.*", "no window came to the front"),
        (r"^(?:element|field .*?) reads .*, typed .*", "the box doesn't show what I typed"),
        (r"^password field is empty.*", "the password box is still empty"),
        (r"^could not read .*", "I couldn't read it back"),
        (r"^URL is .*", "the page ended up at a different address"),
        (r"^page has no URL.*", "no page loaded"),
        (r"^not found: .*? in window ['\"]\*?(.*?)['\"]$", r"I couldn't find it in '\1'"),
        (r"^not found: .*", "I couldn't find it"),
        (r"^error:\s*", ""),
    ))


def _plain_reason(observation: str) -> str:
    why = observation.strip()
    for pattern, plain in _REASONS:
        if pattern.match(why):
            why = pattern.sub(plain, why, count=1)
            break
    return why.rstrip(".")


def _wanted(action: str, target: str) -> str:
    """What the failed step was trying to do."""
    name = re.sub(r"^(?:name|role|automationid|text):", "", (target or "").strip())
    with_target, without = _WANTED.get(
        action, (f"do the {action} step on {{}}", f"do the {action} step"))
    if not name or _MACHINE_TARGET.search(name):
        return without
    return with_target.format(name[:_SPOKEN_CHARS])


def _split_at_failure(body: str) -> "tuple[list[str], re.Match | None]":
    """The lines for the steps that finished, and the marker for the failed one."""
    lines = [line for line in body.splitlines() if line.strip()]
    for i, line in enumerate(lines):
        at = _FAILED_AT.match(line)
        if at:
            # Unless it never ran, the step's own line comes first. It did not
            # take, so it is not something done.
            end = i if at.group(1) == "pre" else max(i - 1, 0)
            return lines[:end], at
    return lines[:-1], None      # no marker: the last line is the error itself


def failed_reply(result: str) -> str | None:
    """What a failed run could not do, why, and what it did first. None if it
    did not fail.

    No model: given the request and one observation, a model said text had never
    been typed after a run that typed it (KI-69)."""
    from . import verification

    head, _, body = (result or "").partition("\n")
    failed = verification.parse_verify_failed(head)
    if failed:
        lines, at = _split_at_failure(body)
        why = _plain_reason(failed["observation"])
        if why == verification.FOCUS_FAILED_WORDS.rstrip("."):
            said = f"{why}."
        elif not at:
            said = f"It stopped at step {failed['step']}: {why}."
        elif at.group(1) != "post":
            said = f"I couldn't {_wanted(at.group(2), at.group(3))}: {why}."
        else:
            said = (f"I tried to {_wanted(at.group(2), at.group(3))}, "
                    f"but it didn't work: {why}.")
    elif head.startswith(_CRASHED):
        lines = body.removeprefix("Completed: ").splitlines()
        said = f"It stopped partway: {head[len(_CRASHED):].strip().rstrip('.')}."
    else:
        return None
    done, doubts = read_result("\n".join(lines))
    done = [d[:_SPOKEN_CHARS].rstrip(".") for d in done]
    if done:
        start = (" Before that I did: " if len(done) <= _SPOKEN_STEPS
                 else f" Before that, {len(done)} steps worked, the last: ")
        said += f"{start}{'; '.join(done[-_SPOKEN_STEPS:])}."
    if doubts:
        said += f" I couldn't confirm: {doubts[0].rstrip('.')}."
    return said


async def say_outcome(goal: str, result: str, ask=None) -> str | None:
    """One spoken report of an app task, or None when there is nothing to report."""
    done, doubts = read_result(result)
    title = waiting_on(result)
    if title:
        # Nothing to phrase, and a model asked to would call it done.
        return waiting_reply(title)
    if not done and not doubts:
        return None
    if ask is None:
        from ..llm.contracts import ask_for_synthesis as ask
    prompt = build_prompt(goal, done, doubts, _window_now())
    try:
        reply = await ask(prompt, max_tokens=200)
    except Exception as e:
        from ..core.abort import UserAborted
        if isinstance(e, UserAborted):
            raise
        logger.warning(f"outcome phrasing failed: {e}")
        reply = None
    if not reply or reply == "__LLM_UNAVAILABLE__":
        return plain_words(done, doubts)
    reply = drop_unbacked_claims(reply, "\n".join(done))
    return ensure_doubt_disclosed(reply, doubts)
