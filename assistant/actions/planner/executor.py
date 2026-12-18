"""
executor.py — Single-step execution for the planner.

Dispatches each PlanStep to either a pseudo-tool (handled locally) or
a real tool handler via actions.execute(). Manages pending-state
snapshotting for suspension detection.
"""

import logging
import re

from ...core import private_output
from ...core.principal import not_live
from ...core.step_params import build_step_params

logger = logging.getLogger("planner")

_STEP_REF_RE = re.compile(r'\$step_(\d+)')

#: `_planner_goal` becomes the Tavily recon query in `automation/router.py`,
#: which is network egress. A user goal is a sentence; anything longer is
#: something else having got in.
_MAX_PLANNER_GOAL_CHARS = 400


# --- Pending state snapshotting ---

def egress_consent_question(url: str) -> str:
    """The sentence the person is asked, and the one the notch card shows.

    The host, not the whole address: it is spoken, and a query string is both
    the thing being worried about and unreadable aloud. The full URL is in the
    log. Under 120 characters, no path.
    """
    from urllib.parse import urlsplit
    try:
        host = urlsplit(url).hostname or url
    except ValueError:
        host = url
    return f"That address came from a file, not from you: {host[:60]}. Open it?"


def _ask_egress_consent(step, url: str, manifest: dict) -> "str | None":
    """Arm the consent question for `step`, or None if it cannot be asked.

    Armed through `try_arm`, like every other arming site: a state another
    principal still owns is not replaced, and the caller then fails the step
    rather than open the address unasked.
    """
    import assistant.actions as _act
    from assistant.pending import try_arm

    param_key = (manifest.get(step.tool) or {}).get("param_key", "url")
    armed = try_arm(_act.pending_egress_confirm, {
        "tool": step.tool, "param_key": param_key, "url": url,
    })
    if not armed:
        return None
    logger.info(f"[PLANNER] Consent requested for [{step.tool}] {url[:120]}")
    return egress_consent_question(url)


def _snapshot_pending_states() -> dict:
    """Return {name: is_active} for every registered PendingState."""
    from assistant.pending import pending_registry
    return pending_registry.snapshot()


def _pending_state_changed(before: dict, after: dict) -> bool:
    """Check if any pending state went from inactive to active."""
    for var_name, was_active in before.items():
        if not was_active and after.get(var_name, False):
            logger.info(
                f"[PLANNER] Pending state activated: {var_name}"
            )
            return True
    return False


def _clear_auth_pending_states(pending_before: dict) -> "list[str]":
    """Tear down pending states this step armed while asking for credentials.

    A step that returns an auth sentinel has parked an OAuth or device-auth
    prompt that the planner is not going to answer, so it is cleared rather
    than left armed for the next unrelated utterance to collide with. Only
    states that were inactive *before* this step are touched -- anything
    already armed belonged to someone else's conversation.

    **KI-27.** This was a bare `state.clear()`, and the variable name is why it
    was a known hole: both pending arm/clear AST sweeps match on the
    *receiver's name*, so a clear reached through a loop-local called `state`
    was invisible to them while every other clear in the tree was covered.
    Reasoned safe at the time -- same-request teardown of a state this same
    call armed -- but the sweeps' whole promise is that a new unguarded site
    cannot ship silently, and this was the one shape where that promise did not
    hold.

    Two changes close it. `try_clear` is the mechanism built for exactly this
    position: a clear in an ordinary flow rather than inside a
    `handle_pending_*` that the dispatch loop already gates by ownership. For
    the owner it behaves identically to the bare clear; for anyone else it
    refuses and parks the attempt via `note_foreign_attempt`, so the owner is
    told rather than finding her open question silently gone. And the sweep now
    follows a name back to `pending_registry.get(...)`, so the next clear
    written this way is visible whatever it is called.

    Extracted from `execute_step` so the refusal branch is reachable by a test
    without standing up a whole plan run. Returns the names actually cleared.
    """
    from assistant.pending import pending_registry, try_clear

    cleared: "list[str]" = []
    for name, was_active in pending_before.items():
        if was_active:
            continue
        state = pending_registry.get(name)
        if not (state and state.active):
            continue
        if try_clear(state):
            cleared.append(name)
            logger.info(f"[PLANNER] Cleared auth pending state: {name}")
        else:
            logger.warning(
                f"[PLANNER] Auth pending state {name} is owned by another "
                f"principal — left armed"
            )
    return cleared


# --- Step execution ---

async def execute_step(
    step,
    plan,
    llm_func,
    bridge=None,
    tts_func=None,
) -> None:
    """
    Execute a single plan step by dispatching to the appropriate tool handler.

    Calls EXISTING handlers via actions.execute().
    Pseudo-tools are handled via pseudo_tools module.
    """
    from .planner import (
        _evaluate_condition, _split_references, _step_failed,
        _brief, _extract_note_params, TOOL_MANIFEST, EGRESS_REFUSED,
        EGRESS_NEEDS_CONSENT, _drops_reference, _refers_to_private,
        _can_send, _PRIVATE_REFUSAL,
    )
    from .pseudo_tools import (
        run_synthesize_step, run_vision_analyze_step,
        run_camera_preview_step, run_prompt_user_step,
    )

    # ── Check condition ────────────────────────────────────────────
    if not _evaluate_condition(step.condition, plan):
        step.status = "skipped"
        step.error = "condition not met"
        logger.info(f"[PLANNER] Step {step.step_id} SKIPPED: condition not met")
        return

    # Private if it was written after something private was seen, or pulls in a
    # private step's output -- through `synthesize` too. Its own run can also
    # make it private (below).
    step.private = step.private or any(
        _refers_to_private(text, plan)
        for text in (step.goal, *(getattr(step, "parameters", None) or {}).values())
    )

    # ── Resolve $step_N references in the goal ─────────────────────
    # The fence (milestone 6a.5, spec §5.3). Prior-step output is untrusted --
    # a planted file, OCR of the screen, a fetched page -- so it is split out
    # of the instruction and carried separately in `step_context`. Everything
    # downstream of here (TTS, logging, llm_response, the cache key) uses the
    # instruction, which is the user's own words.
    resolved_goal, step_context = _split_references(step.goal, plan, step.tool)

    # "blocked:" also keeps it out of recovery, which would only reword it.
    if _drops_reference(step.goal, step.tool):
        step.status = "failed"
        step.error = ("blocked: I won't pass what I read earlier on to "
                      "another app or website, so I didn't do that part.")
        step.output = step.error
        logger.warning(
            f"[PLANNER] Step {step.step_id} BLOCKED [{step.tool}]: needs "
            f"output it cannot be given"
        )
        return

    # A structured value the planner chose (a note's body) can carry a `$step_N`
    # too -- "save $step_1 as a note" is the feature whether the model wrote it
    # in the goal or in `parameters.content`. It goes through the same function
    # with the same tool row, so it is fenced, inlined or refused by exactly the
    # rule the goal is, and a value cannot be a way around it.
    step_parameters: dict = {}
    for _key, _value in (getattr(step, "parameters", None) or {}).items():
        _resolved_value, _ = _split_references(_value, plan, step.tool)
        step_parameters[_key] = _resolved_value
        if _resolved_value.startswith(EGRESS_REFUSED)                 and not resolved_goal.startswith(EGRESS_REFUSED):
            resolved_goal = _resolved_value
        elif (_resolved_value.startswith(EGRESS_NEEDS_CONSENT)
                and not resolved_goal.startswith(
                    (EGRESS_REFUSED, EGRESS_NEEDS_CONSENT))):
            resolved_goal = _resolved_value

    # What a script read does not leave: no search, no address, no screen
    # control. Replaces a consent question too.
    if step.private and _can_send(step.tool):
        resolved_goal = f"{EGRESS_REFUSED} {_PRIVATE_REFUSAL}"

    # An egress param (a URL to navigate to, a query shipped to a search
    # provider) would not reduce to one -- 6a.5 review H1. Fail the step here
    # rather than hand a planted document to the network. The reason is the
    # step's error, so recovery and the final synthesis both see it.
    if resolved_goal.startswith(EGRESS_REFUSED):
        reason = resolved_goal[len(EGRESS_REFUSED):].strip()
        step.status = "failed"
        step.error = f"blocked: {reason}"
        step.output = step.error
        logger.warning(
            f"[PLANNER] Step {step.step_id} BLOCKED [{step.tool}]: {reason}"
        )
        return

    # KI-14: a file chose this destination and the user never named the host.
    # Ask, and suspend the plan on the answer -- the same path an interactive
    # step takes. "Yes" opens it (`handle_pending_egress_confirm`) and the plan
    # carries on; anything else fails the step. Never run the tool unasked.
    if resolved_goal.startswith(EGRESS_NEEDS_CONSENT):
        url = resolved_goal[len(EGRESS_NEEDS_CONSENT):].strip()
        question = _ask_egress_consent(step, url, TOOL_MANIFEST)
        if question is None:
            step.status = "failed"
            step.error = ("blocked: I couldn't ask you about that address, "
                          "so I didn't open it.")
            step.output = step.error
            logger.warning(
                f"[PLANNER] Step {step.step_id} BLOCKED [{step.tool}]: "
                f"consent could not be requested"
            )
            return
        step.status = "waiting"
        step.output = question
        logger.info(
            f"[PLANNER] Step {step.step_id} WAITING [{step.tool}]: asking "
            f"before opening an address a file chose"
        )
        return

    step.status = "running"

    logger.info(f"[PLANNER] Step {step.step_id} RUNNING: [{step.tool}] "
                f"{resolved_goal[:120]}")

    # ── Announce step via TTS ──────────────────────────────────────
    if tts_func and len(plan.steps) > 1:
        _silent_tools = ("vision_analyze", "synthesize", "camera_preview",
                         "code_executor", "browser_action", "app_action")
        if step.tool in _silent_tools:
            pass
        elif step.tool == "prompt_user":
            pass
        elif step.step_id == 1:
            await tts_func(
                f"Let me work on this. First — {_brief(resolved_goal)}."
            )
        else:
            await tts_func(f"Next — {_brief(resolved_goal)}.")

    try:
        # ── Handle pseudo-tools internally ─────────────────────────
        if step.tool == "synthesize":
            result = await run_synthesize_step(resolved_goal, llm_func,
                                               context=step_context)
        elif step.tool == "vision_analyze":
            result = await run_vision_analyze_step(resolved_goal, tts_func,
                                                   context=step_context)
        elif step.tool == "camera_preview":
            result = await run_camera_preview_step(resolved_goal, tts_func)
        elif step.tool == "prompt_user":
            result = await run_prompt_user_step(resolved_goal, tts_func)
        else:
            # ── Dispatch to existing tool via actions.execute() ────
            import assistant.actions as _actions_mod

            _entry = TOOL_MANIFEST.get(step.tool, {})
            param_key = _entry.get("param_key", "goal")

            # P5. Built through the shared merge rather than as a bare dict, so
            # the rule about pinned values has one implementation. `brain`'s
            # Executor calls the same function -- it cannot be called from
            # there, or this from it, because `brain` sits above `actions` and
            # an import either way would be the fifth layer inversion.
            #
            # Behaviour is unchanged today: a `PlanStep` carries no structured
            # parameters and no constraints, so this reduces to
            # `{param_key: resolved_goal}` exactly as before. What it buys is
            # that the moment a step *does* carry either, the pin wins and the
            # sentence stops being the meaning -- without a second merge
            # written here by someone who did not read the first one.
            params = build_step_params(
                step_parameters,
                getattr(step, "constraints", None),
                resolved_goal,
                goal_key=param_key,
            )

            # Prior-step output travels in its own param, never merged back
            # into the instruction. Omitted entirely when there is none, so a
            # single-step goal does not carry an empty labelled block.
            context_key = _entry.get("context_key")
            if step_context and context_key:
                params[context_key] = step_context

            if step.tool in ("browser_action", "app_action"):
                # 6a.5 review H3. This is a SECOND string reaching two tools
                # whose manifest rows say they accept no prior-step output,
                # and `_split_references` never sees it. Two things make it
                # safe rather than one: the 3D continuation no longer splices
                # a step's output into `original_goal` (planner.py), and the
                # value is scrubbed here so a future path that reintroduces a
                # reference cannot deliver it. `$step_N` is dropped rather
                # than resolved -- this field is the user's words or nothing.
                _pg = _STEP_REF_RE.sub("", plan.original_goal or "")
                params["_planner_goal"] = _pg[:_MAX_PLANNER_GOAL_CHARS]

            if step.tool == "create_note":
                # Re-parses the sentence into `title` and `content`, which is
                # the re-interpretation P5 is aimed at -- and it *replaced* the
                # merged dict, so a value the user pinned for this step was
                # discarded without a word. Layered under the merge instead:
                # the derived fields are a base, and anything the step states
                # or the user pinned still wins.
                #
                # The re-parse itself stays until the planner emits `title` and
                # `content` as structured fields at plan time. That is planner
                # work with a live test attached, not something to fold into
                # the phase that built the seam.
                params = build_step_params(
                    {**_extract_note_params(resolved_goal),
                     **step_parameters},
                    getattr(step, "constraints", None),
                    goal="",
                    goal_key=param_key,
                )

            if step.private and step.tool == "code_executor":
                params["_private_context"] = True

            # Snapshot pending states BEFORE the step runs
            pending_before = _snapshot_pending_states()

            # `not_live()`: a step the plan chose is not one the person named,
            # so it never reads as a live request (`core/principal.py`).
            # `_from_planner=True` is the second, separate reason it cannot.
            with private_output.watching() as watch, not_live():
                try:
                    result = await _actions_mod.execute(
                        intent=step.tool,
                        params=params,
                        llm_response=resolved_goal,
                        bridge=bridge,
                        _from_planner=True,
                    )
                finally:
                    step.private = step.private or watch.private

            # ── Auth sentinel check BEFORE pending state check ────────
            # Only match machine-readable sentinels and the specific setup
            # prompt prefix. Generic phrases like "developer app" cause
            # false positives on web search result content.
            _AUTH_SENTINELS = (
                "__NEEDS_OAUTH__", "NEEDS_OAUTH|",
                "__NEEDS_DEVICE_AUTH__", "NEEDS_DEVICE_AUTH|",
                "I need to set up",
            )
            if result and any(s in result for s in _AUTH_SENTINELS):
                _clear_auth_pending_states(pending_before)
                step.status = "failed"
                step.error = (
                    f"Authentication required — set up the service "
                    f"first, then retry: {result[:150]}"
                )
                step.output = result
                logger.info(
                    f"[PLANNER] Step {step.step_id} FAILED: auth "
                    f"required (not suspending)"
                )
                return

            # Check if step triggered an interactive pending state
            pending_after = _snapshot_pending_states()
            if _pending_state_changed(pending_before, pending_after):
                step.status = "waiting"
                step.output = result or "(awaiting user input)"
                logger.info(
                    f"[PLANNER] Step {step.step_id} WAITING: "
                    f"interactive pending state detected"
                )
                return

        # ── Verify output ─────────────────────────────────────────
        if result is None:
            result = "(no output)"

        if _step_failed(result):
            step.status = "failed"
            step.error = result[:300]
            step.output = result
            logger.warning(
                f"[PLANNER] Step {step.step_id} FAILED (verified): "
                f"{step.error[:100]}"
            )
            # Self-heal: invalidate cached automation steps that led
            # to a semantic failure (e.g. "No results found")
            if step.tool == "browser_action":
                try:
                    from assistant.automation.step_cache import delete_cached_steps
                    delete_cached_steps("browser", "browser", resolved_goal)
                    logger.info("[PLANNER] Invalidated browser cache for failed step")
                except Exception:
                    pass
            return

        # ── Success ───────────────────────────────────────────────
        step.status = "success"
        step.output = result
        clean_result = re.sub(
            r'^\[(?:neutral|happy|excited|sad|angry|sarcastic|worried|surprised)\]\s*',
            '', result
        )
        plan.context[f"step_{step.step_id}"] = clean_result
        logger.info(
            f"[PLANNER] Step {step.step_id} SUCCESS: {result[:120]}"
        )

    except Exception as e:
        # user-initiated abort must propagate up — do NOT mark the step
        # as failed (which would trigger the planner's recovery path and
        # require a second ESC to actually stop).
        from assistant.core.abort import UserAborted
        if isinstance(e, UserAborted):
            raise
        step.status = "failed"
        step.error = str(e)
        step.output = f"Error: {e}"
        logger.error(f"[PLANNER] Step {step.step_id} EXCEPTION: {e}")
