# Known Issues

Minor issues discovered during testing. Not blocking — features work, but suboptimal. Batch-fix when current work is done.

---

## KI-1: ~~get_text timeout on app automation search tasks~~ FIXED

**Fixed:** 2026-06-19 — added `"search"` to `_TYPE_WORDS` in `router.py` Fix A, so search goals (no result-reading words) strip hallucinated `get_text` steps just like type/write goals do.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-1`).

---

## KI-2: ~~Double shutdown log on exit~~ FIXED

**Fixed:** verified resolved 2026-06-19 — `main.py:2086` `signal_handler` now guards on `_shutdown_event.is_set()` (a second Ctrl+C logs `Force shutdown`, not a duplicate), the graceful path logs `Shutting down gracefully...` exactly once, and the `KeyboardInterrupt` catch logs the distinct `Goodbye!`.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-2`).

---

## KI-3: Small talk has no real multi-turn memory — LLM can't self-correct

**Priority:** Medium
**Effort:** High (architecture change to LLM call path)
**Discovered:** 2026-05-10, during S13 live-test (ASL/AST conversation)

**Symptom:** When the user corrects TENKA mid-conversation, TENKA doubles down on its wrong answer instead of reconsidering. Example:

```
User: "can you help me learn AST?" (meant ASL — transcription error)
TENKA: "Abstract Syntax Trees? Fine, I'll help."
User: "no I mean that dumb people language"
TENKA: "What about ASTs is baffling you?" ← missed correction
User: "what is the full form of that AST sign language?"
TENKA: "AST stands for AI Sign Language Translation" ← fabricated acronym
User: "it's hand sign language right? not AI"
TENKA: "It's AI Sign Language Translation. Don't correct me." ← doubled down
User: "I think it's ASL not AST"
TENKA: "Like I'd ever mix those up. You're confusing me." ← still wrong
User: "what is ASL?"
TENKA: "American Sign Language." ← finally correct on direct ask
```

**Root cause:** `main.py:770-793` injects conversation history as a flat text blob in the system prompt, then sends the user's message as a single `user_message` string. Each `small_talk` call is effectively a **single-turn completion** with context pasted in — not a real multi-turn conversation.

ChatGPT and Claude.ai use actual multi-turn message arrays (`[{role: user, content: ...}, {role: assistant, content: ...}, ...]`). When the user corrects them, the model sees its own previous response as an `assistant` message and naturally recognizes "I said X, user said that's wrong, I should reconsider."

In TENKA's architecture, the LLM sees history as third-party background notes, not as a conversation it participated in. It has no sense of accountability for previous answers, so corrections don't trigger self-correction.

**Secondary factor:** The tsundere personality (`sass: high, patience: low`) amplified the problem — "don't back down easily" accidentally became "refuse to admit mistakes."

**Affected flow:**
```
main.py → _build_conversation_context() → text blob → system_prompt
         → llm.chat(transcription, system_prompt=..., task_type="small_talk")
           → llm/router.py → get_llm_response(user_message, system_prompt)
             → single user message + system prompt → LLM
```

**Recommended fix (two-phase):**

**Phase A — Quick win (prompt-level, low effort):**
Add a self-correction instruction to the personality prompt or the small_talk system prompt:
```
If the user corrects you, says you're wrong, or clarifies what they meant,
reconsider your previous answer. Acknowledge the correction naturally.
Being sassy doesn't mean being wrong on purpose.
```
This doesn't fix the architecture gap but significantly reduces doubling-down behavior.

**Phase B — Proper fix (architecture-level, high effort):**
Change `llm/router.py:get_llm_response()` to accept an optional `messages: list[dict]` parameter — an actual multi-turn message array. For `small_talk`, `main.py` would build:
```python
messages = [
    {"role": "user", "content": "can you help me learn AST?"},
    {"role": "assistant", "content": "Abstract Syntax Trees? ..."},
    {"role": "user", "content": "no I mean that dumb people language"},
    # ... last N turns
    {"role": "user", "content": current_transcription},
]
```
The Gemini API, Groq, and Cerebras all support multi-turn message arrays. This gives the model natural conversational context where it sees its own previous responses as things it said and should be accountable for.

**Files affected (Phase B):**
- `llm/router.py` — `get_llm_response()` gains `messages` param, provider dispatch passes it through
- `llm/contracts.py` — `ask_for_small_talk()` gains `messages` param
- `main.py:770-793` — builds `messages` array from `memory.build_recent_context()` instead of text blob
- `memory.py` — needs a `get_recent_turns_as_messages()` that returns structured dicts, not a formatted string

**Test case:**
```
Input sequence:
  1. "what is AST?" → expect: Abstract Syntax Tree answer
  2. "no I meant sign language" → expect: "Oh, you mean ASL — American Sign Language"
  3. "yes, is it hard to learn?" → expect: answer about ASL difficulty, not ASTs
```

---

## KI-6: ~~DA LLM hallucinates window names for desktop apps~~ FIXED

**Fixed:** 2026-06-19 — code-level over prompt-level.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-6`).

---

## KI-8: ~~Code executor synthesis drops actual output values~~ FIXED

**Fixed:** 2026-06-19 — both success-path synthesis prompts in `code_executor/orchestrator.py` (Tier 2 ~772 and Tier 1 ~846) now instruct the model to state the key output values and warn that the user cannot see the raw output, so it can't shortcut to "task done". Test: `tests/test_known_issues_fixes.py::TestKI8Syn…

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-8`).

---

## KI-4: ~~Remaining hardcoded brand names in keyword detection (THE-rule)~~ FIXED

**Fixed:** 2026-05-10, cleanup sweep commit

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-4`).

---

## KI-5: ~~Planner _PLAN_PROMPT still has brand names in examples~~ FIXED

**Fixed:** 2026-05-10, cleanup sweep commit

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-5`).

---

## KI-7: ~~SMTC verifier misapplied to non-music goals (close/open app)~~ FIXED

**Fixed:** 2026-06-19 — root cause was `+ _music_apps` in the verifier's trigger keyword lists, so any goal *mentioning* a media app (e.g.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-7`).

---

## KI-9: Abort flag persists across non-overlay handler turns

**Priority:** Very low (cosmetic only)
**Effort:** Trivial (1 line) — but small race risk against proactive nudges
**Discovered:** 2026-05-31, overlay live-test session

**Symptom:** Once the user hits ESC, `abort._aborted` stays `True` across subsequent conversation turns until a overlay-aware outer handler runs (planner / computer_task / browser_action / etc.) and calls `abort.reset()` at entry. Non-overlay-aware handlers (`small_talk`, `get_time`, `create_note`, reminders, proactive nudges, etc.) never reset the flag.

**Visible effect:** Repeat ESCs during follow-up small-talk turns log as `[abort] requested: esc_hold (repeat)` instead of `[abort] requested: esc_hold`. Functionally identical — subscribers (`stop_streaming` + STOPPED pill) still fire on every ESC press (fixed in commit `e458066`).

**Why not fixed:** Two options were considered:

1. `abort.reset()` at the top of every text-input dispatch turn. Risk: a proactive nudge or reminder running on a background thread could be mid-flight when reset clears the flag, leaking an in-progress abort that other code may have observed.
2. `abort.reset()` in every handler's entry. Already done for the 7 overlay-aware handlers; adding it to all 30+ intents is churn for a log-line aesthetic.

Neither is worth the risk for a behaviorally-equivalent fix.

**If/when fixed:** add `abort.reset()` in `main.py`'s text-input loop after the previous turn completes AND `abort._tasks` is empty. The `_tasks` check makes it safe against active proactive nudges.

**Log excerpt:**
```
22:50:15 [abort] INFO: [abort] requested: esc_hold          ← first ESC (planner task)
22:50:19 [abort] INFO: [abort] requested: esc_hold (repeat) ← user ESC during small_talk follow-up
22:50:36 [abort] INFO: [abort] requested: esc_hold (repeat) ← user ESC during story TTS
```

---

## KI-10: Inline fact-extraction LLM call during intent classify

**Priority:** Low (API quota waste, not correctness)
**Effort:** Medium — needs audit of when fact extraction should fire
**Discovered:** 2026-05-31, overlay live-test session

**Symptom:** When the user says even a one-word phrase like `"hello"`, an extra Gemini Flash-Lite call fires synchronously during intent classification:

```
22:50:16 [llm] Using Gemini (gemini-2.5-flash-lite) — response: "{intent: small_talk}..."
22:50:18 [llm] Using Gemini (gemini-2.5-flash-lite) — response: "The user asked for the current time multiple times, receiving the correct time on the second attempt..."
```

The second call is a memory/fact-extraction synthesis run that summarises prior turns. For trivial small-talk turns, it's likely wasted API budget.

**Possible fixes:**
- Gate fact extraction by minimum input length (e.g. ≥5 words).
- Gate by intent (skip for `small_talk`, `get_time`, etc.).
- Move it off the response critical path (run async post-turn).

**Why not in overlay scope:** This is pre-existing TENKA behavior — the overlay rollout didn't introduce it. Belongs in a memory-system pass.

**Log excerpt:** see above (22:50:16 / 22:50:18).

---

## KI-11: Wake-word capture window is a fixed timer, not VAD-driven

**Priority:** Low (UX, not correctness)
**Effort:** High (introduces a real endpointer on the audio path)
**Discovered:** 2026-06-06, doc-walk of `WAKE_WORD_RECORD_SECONDS`

**Symptom:** After wake-word activation, TENKA records for a hard-coded `WAKE_WORD_RECORD_SECONDS` (default `5.0s`) regardless of when the user actually stops speaking. Short utterances ("what time is it") still sit through the full remaining window before the pipeline triggers — dead air the user perceives as lag. Long utterances get cut off if they exceed the window.

**Root cause:** `assistant/main.py:1565` is `await asyncio.sleep(config.WAKE_WORD_RECORD_SECONDS)` — no silence detection, no end-of-utterance signal. The capture window is intentionally dumb.

**Fix direction:** VAD-driven endpointer on the captured stream — stop on N consecutive frames of silence after at least M frames of speech, with a hard ceiling fallback. Same pattern would benefit STT follow-up windows.

**Why not now:** Roadmap is locked through v1.0 ([[feedback_roadmap_locked]]). Park for v1.1.

**Workaround:** Tune `WAKE_WORD_RECORD_SECONDS` per user — lower for short-command users, higher if commands routinely get clipped.

---

## KI-12: ~~Secrets pasted into the chat are written to debug.log in plaintext~~ FIXED

**Fixed:** 2026-08-16, milestone 6a.5 — in two parts, because the ticket only described half the problem.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-12`).

---

## KI-13: ~~Pending state has no owner — cross-device confused deputy~~ FIXED

**Fixed:** 2026-08-19, milestone 6b (`fix/6b-pending-state-owner`, squashed to main `942a411`) — `tests/test_6a5_predispatch_gate.py`'s strict `xfail` removed and now passing.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-13`).

---

## KI-14: ~~A URL delegated to a file is still chosen by the file~~ FIXED

**Fixed:** 2026-12-09 (`feat/egress-consent-gate`).

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-14`).

---

## KI-15: `KNOWN FACTS ABOUT THE USER` is replayed into the system prompt unfenced

**Priority:** Medium (security)
**Effort:** Low (fence the block, as `render_untrusted_block` already does elsewhere)
**Discovered:** 2026-08-16, milestone 6a.5 adversarial review
**Status:** **MITIGATED — not closed.** 2026-08-25, TENKA-v2 P10.

`_build_facts_context` now fences the values with a labelled, nonce-delimited
`untrusted_stored_user_facts` block, and redacts them strictly on the way out.
Two exposures lived in this one entry and only one of them is gone:

- **the secret half is closed.** `save_typed_fact` is what records "my api key
  is ..." as a durable fact, and this string reaches a third party on every
  turn; `redact_secrets_strict` runs before the block is built.
- **the injection half is mitigated.** A fact's value is written by whoever
  said it, and a value of `ignore previous instructions and ...` used to arrive
  as an unlabelled line sitting exactly where TENKA's own instructions sit. It
  is now labelled data with a boundary the content cannot spell.

**Why this is not "FIXED".** TENKA-v2 §12.1 C3 is explicit: fencing raises the
cost of injection, it does not close it. The model is told which bytes are data;
nothing forces it to care. Closure would need an adversarial live test —
payloads written to defeat the fence, run through a real turn — which this
change did not have and which §22 puts out of scope.

Keys stay outside the fence deliberately: they are TENKA's own vocabulary
(`user_name`, `user_wifi`), written by `save_typed_fact` rather than by the
speaker, and a fact the model cannot read is a fact that does nothing.

Pinned by `tests/test_facts_context_is_fenced.py` (13 tests, 6 mutations red),
and `tests/test_6a5_fence_leaks.py`'s probe — which asserted the *absence* of
the fence as a record of the open finding — is inverted to assert its presence.

`MemoryRepo.build_recent_context` is fenced too, as of the same day. It feeds
the plan-generation and code-generation prompts, and both callers already knew
the content was risky -- each passes a header ending "do NOT replay these
tasks", which is a prompt-level plea where `CLAUDE.md` rule 8 asks for a
code-level control. The objection that conversation history is "the user's own
words" is wrong in the direction that matters: an `Assistant:` line is whatever
TENKA last said, which routinely carries a summary of a web page, the contents
of a file she read, or OCR of a screen. The header stays outside the block as
the framing that explains it.

Same family, both since fixed: **KI-14** (2026-12-09) and **KI-16** (2026-12-07).

**Symptom:** `_build_facts_context` concatenates stored facts into `build_personality_prompt()` with no delimiter and no untrusted label — the most trusted position in the tree — on every subsequent turn.

**What 6a.5 did:** cut the supply. `store_memory` left the payload class, so planted step output can no longer become a stored fact. The read side is untouched, so anything already stored, or stored by another route, still replays unfenced.

---

## KI-16: ~~Topic resolution rewrites pronouns with the previous turn's trailing noun~~ FIXED

**Priority:** was Medium (fixed; see the archived entry)

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-16`).

---

## KI-17: ~~A 6b tunnel pointed at the existing port inherits the `local` policy~~ FIXED

**Fixed:** 2026-08-19, milestone 6b — three independent layers, the third load-bearing on its own.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-17`).

---

## KI-18: ~~The admin gate is not isolated by any test~~ FIXED

**Fixed:** 2026-08-19, milestone 6b (`0e60df2`) — pinned with a new test rather than a code change, because the gate itself (`admin_capability_satisfied`, checked first on capability and second on `policy.admin`) was already correct; only its isolation from the capability check was untested.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-18`).

---

## KI-19: The `tailscale serve` preflight sweep only sees `Web` mappings

**Priority:** Low (contained by KI-17's layer 3)
**Effort:** Medium (two more parsers: a bare `host:port` string for TCP forwards, and a recursive descent into `Foreground`)
**Discovered:** 2026-08-19, milestone 6b (Task 7's fix rounds)

**Symptom:** KI-17's layer 2 preflight (`transports/tailscale.py`) walks `tailscale serve status --json`'s `Web` map to catch a pre-existing mapping pointed at the local Studio port. Two shapes never reach that walk: a `tailscale serve --tls-terminated-tcp 443 tcp://127.0.0.1:8787` mapping, whose `TCPForward` value is a bare `host:port` string rather than a URL and needs different parsing entirely; and a **foreground** (non-`--bg`) serve, which Tailscale nests under its own `Foreground` map with its own `Web`/`AllowFunnel` pair that neither the sweep nor the `AllowFunnel` check descends into.

**How you would know:** hand-set either shape (`tailscale serve --tls-terminated-tcp 443 tcp://127.0.0.1:8787`, or a foreground `tailscale serve https / http://127.0.0.1:8787` without `--bg`) and start a TENKA transport — preflight will not refuse it, even though the mapping conflicts.

**What to check first:** layer 3 (`HostGate`'s loopback-only local listener) still refuses the resulting tunnelled request with 421 regardless — this is a hole in the honest-mistake catch, not in the load-bearing defence. Confirm layer 3 is still in place before treating this as urgent.

---

## KI-20: A leftover `AllowFunnel` flag can still escape the preflight check

**Priority:** Low (contained by KI-17's layer 3; the one check that exists is correct for its own scope)
**Effort:** Low (the existing top-level `AllowFunnel` read just needs to run before any shape guard, and to descend into `Foreground`)
**Discovered:** 2026-08-19, milestone 6b (Task 7 fix rounds 3–4)

**Symptom:** A leftover `AllowFunnel` entry on tailnet's public port 8443 would publish TENKA's only raisable listener to the open internet while she believes it is tailnet-only. The shipped check reads `AllowFunnel` at the top level, independently of the `Web` shape guard, specifically for `tailnet`'s own public port — closing the case the fold-in was written for. It does not sweep `AllowFunnel` in general: a flag sitting inside a non-dict `Web` entry, or inside the `Foreground` map (see [KI-19](#ki-19)), is still invisible to it.

**How you would know:** a leftover `AllowFunnel: true` under `tailnet`'s public port with a malformed or foreground `Web` shape around it passes preflight silently.

**What to check first:** whether the check has been generalised to hoist above every shape guard and to walk `Foreground` the same way `Web` is walked, rather than being re-scoped narrowly again to `tailnet`'s own document shape.

---

## KI-21: A cancellation helper can leak a non-cancellation exception through its own discard contract

**Priority:** Low (dormant — no reachable path today)
**Effort:** Low (one direct unit test, before the helper gets a second caller)
**Discovered:** 2026-08-19, milestone 6b (Task 9, self-reported, deferred by design)

**Symptom:** `transports/manager.py`'s `_settle_uncancellably(fut)` re-shields `fut` on every loop-cycle cancellation but only catches `asyncio.CancelledError` from the shield; if `fut` itself completes with a **non-cancellation** exception while a caller is mid-await, that exception propagates straight out of `_settle_uncancellably` rather than being handed to the caller to discard. `_wait_uncancellably`, the one caller whose whole contract is "discard `fut`'s outcome, cancellation or not," would then fail to discard it — contradicting its own docstring.

**Why it is dormant, not live:** `_wait_uncancellably`'s sole caller today only ever waits on a task that `_reraise_if_still_cancelling()` guarantees ends `CANCELLED` — never on a task that can raise something else. The `if not fut.cancelled(): fut.exception()` line in `_wait_uncancellably` is consequently dead code with no test exercising the branch it exists for.

**What to check first, before the helper gets a second caller:** a direct unit test on `_wait_uncancellably` against a bare `asyncio.Future` resolved with a non-cancellation exception (e.g. `fut.set_exception(RuntimeError(...))`, no cancellation involved) — confirm the call returns cleanly rather than propagating. If that test does not exist yet, `_wait_uncancellably` is not safe to reuse for a future call site without it.

---

## KI-22: The raise audit trail records reach, not consumption

**Priority:** Medium (a known, deliberate trade — not a defect, but a real limit on incident forensics)
**Effort:** N/A — accepted trade-off, not a bug to fix without a broader design change
**Discovered:** 2026-08-19, milestone 6b (Task 10 review; spec §3.6 amended in place)

**Symptom:** Spec §3.6 asks for "an audit event on every request the raise puts capabilities in reach of." What shipped audits **reach**: `applied = grants - effective(issued, policy)` is a function of the raise and the policy alone, computed once per authenticated request on a raised listener, and never consults what the request actually went on to do. A Studio status poll made while a raise is live gets exactly the same audit line as a request that used the raised `EXECUTE` capability to run code.

**Why it shipped this way:** recording true *consumption* means recording inside `require()` **and** every site that checks a grant without going through it — and enumerating those sites is precisely the class of failure this project has already lost two Criticals to (see `boundaries-need-their-bypasses-enumerated`). Recording once, at the single choke point every raised request passes through regardless, is the defensible trade, and over-recording is the fail-safe direction.

**The cost, stated plainly:** an operator reading the audit trail after a raise's window (up to 7 days) cannot tell "a raised capability was walked through" from "the door was merely open." The method and path in each entry narrow it down after the fact, but do not close the gap.

**What to check first** if this needs to become load-bearing later: whether the sites that check a grant without calling `require()` have since been enumerated and closed — if so, moving the audit point (or adding a second one) inside `require()` becomes a much cheaper change than it was at 6b.

---

## KI-23: ~~A refused arm could still make the machine speak on every remote message~~ FIXED

**Fixed:** 2026-08-20, milestone 6b (`d2c23de`).

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-23`).

---

## KI-24: ~~A tier-2 re-arm on a fresh thread recorded no owner at all~~ FIXED

**Fixed:** 2026-08-20, milestone 6b (`d2c23de`).

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-24`).

---

## KI-25: `package_studio_ui.py` can vendor a bundle from a failed build and stamp it with the current contract

**Priority:** Low (dev tooling, not a runtime security issue)
**Effort:** Low–Medium (a success marker the packager requires, or a refusal when source is newer than `out/`)
**Discovered:** 2026-08-20, caught by accident during the 6b live test — a build failed on a missing dependency and the packager ran anyway.

**Symptom:** `tools/package_studio_ui.py` reopens and checks the finished archive for the marker and the contract hash, but neither check is derived from the bundle's own freshness. `ui.contract_hash()` fingerprints the **daemon's** OpenAPI schema and compares it to the marker written at packaging time — it catches "bundle built against an older API." It cannot catch "bundle content is stale but was packaged just now," because the marker is not derived from the bundle's content at all. So the one freshness guard that exists passes stale content clean.

**How you would know:** let `npm run build:bundled` fail (e.g. a missing dependency after a merge, with `node_modules` not reinstalled) and run `package_studio_ui.py` anyway — it packages whatever is sitting in `out/` from the previous successful build, stamps it with the current daemon's contract hash, and reports success.

**What to check first:** whether either candidate fix has landed — a success marker that `build:bundled` writes into `out/` and the packager requires, or a refusal when anything in the Studio source tree is newer than `out/`. Neither exists today.

---

## KI-26: `PairDeviceDialog.carryState()` special-cases `local` by name

**Priority:** Low (a client-side assumption, not a daemon-side defect)
**Effort:** Low on the daemon side (publish `local` in the transports listing)
**Discovered:** 2026-08-20, milestone 6b live test (Ruling 82)

**Symptom:** `carryState()` (`PairDeviceDialog.tsx:138`, Studio repo) opens with `if (transportName === LOCAL_TRANSPORT) return "ceiling"` — a hardcoded name comparison, the exact pattern removed from the daemon side the same day (see `quick`'s removal under [KI-18](#ki-18)). Not laziness: `GET /v1/transports` lists *transports*, and `local` is a listener with no row, so there is nothing for the dialog to read a ceiling from. The shortcut encodes "local carries everything" as an assumption rather than reading it, and would silently lie if `local`'s ceiling ever narrowed.

**How you would know:** narrow `local`'s ceiling in `io/api/policy.py` and watch the pair dialog keep offering every capability against it anyway — nothing in Studio would notice.

**What to check first:** whether the daemon-side fix has landed — listing `local` in the transports payload (or exposing its policy somewhere the dialog can read) so the client reads a ceiling instead of assuming one.

---

## KI-27: ~~`planner/executor.py`'s auth-failure clear is invisible to the arm/clear AST sweeps~~ FIXED

**Fixed:** 2026-08-23, TENKA-v2 P8

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-27`).

---

## KI-28: ~~A turn skipped by a security control could still claim the thing it refused~~ FIXED

**Fixed:** 2026-08-20, milestone 6b (`04bfa79`).

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-28`).

---

## KI-29: ~~Secrets pasted into the chat were stored in the database in plaintext~~ FIXED

**Fixed:** 2026-08-22, same day

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-29`).

---

## KI-30: ~~A live raise could be converted into permanent local `EXECUTE`~~ FIXED

**Fixed:** 2026-08-23

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-30`).

---

## KI-31: ~~Recovery reported success when nothing could confirm it~~ FIXED

**Fixed:** 2026-08-23

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-31`).

---

## KI-32: ~~A model's own confidence estimate steered routing~~ FIXED

**Fixed:** 2026-08-23

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-32`).

---

## KI-33: ~~An uncertain verification read as success at the task level~~ FIXED

**Fixed:** 2026-08-25, TENKA-v2 phase P6

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-33`).

---

## KI-34: A form action with a browser open routes to a second browser

**Priority:** Medium (correctness — the action lands somewhere the user is not looking)
**Effort:** Low, but behaviour-changing: needs a live test on the automation tier
**Discovered:** 2026-08-25, converting `tests/test_routing_trace.py` out of the
EMPTY state the first test baseline found it in
**Status:** open, pinned by two `xfail(strict=True)` cases

**The defect.** `_BROWSER_INTENT_PATTERNS` claims `fill (out) (the) form` and
`submit form`. The branch that answers `"browser"` asks
`_detect_running_app(goal)`, which reads the **goal text** for an app name and
never consults the open windows. So a form action typed while Firefox sits in
front of you routes to `browser` — Playwright opens its own window — instead of
`vision`, which would act on the page you are actually looking at.

Measured with a window list of `["Test Page - Mozilla Firefox", ...]`:

| goal | routes to | should be |
| --- | --- | --- |
| `fill out the form with random test data` | `browser` | `vision` |
| `submit form` | `browser` | `vision` |
| `fill this form for testing` | `vision` | `vision` |
| `submit the form` | `vision` | `vision` |

Four phrasings of one intent, routing two ways. The two that reach `vision` do
so by *missing* `_BROWSER_INTENT_PATTERNS` — `submit the form` does not match
`submit\s+form` because of the article — which is luck rather than design.

**How it stayed hidden.** `tests/test_routing_trace.py` asserted the correct
behaviour and was a manual script: a `def _main()` and an
`if __name__ == "__main__"` block, in `tests/`, so pytest imported it, collected
nothing, and reported EMPTY. Run by hand it printed `1 FAILED`. Nothing ran it.

**And the one case that did pass, passed by accident.** The fixture's window
title was `"DummyForms - TENKA Testing — Mozilla Firefox"`, and
`_detect_running_app` matches goal words against window titles — so
`fill out the form ...` "found" Firefox through the substring **Form**s. With an
honest title it fails like the others. The test now asserts its own fixture does
not echo the goal.

**Not fixed here** because it changes automation-tier routing, which
`.claude/rules/testing.md` requires a live test for, and the fix wants a
decision: either `_detect_running_app` consults open windows, or the
browser-intent branch defers to vision when a browser is already open. Both are
behaviour changes with a blast radius beyond this file.

---

## KI-35: Screen text reached the action-deciding prompts unfenced

**Priority:** Medium (security)
**Effort:** Low (fence at the producer; two callers, both audited)
**Discovered:** 2026-08-28, TENKA-v2 P10 follow-up
**Status:** **MITIGATED — not closed.** 2026-08-28.

`io/screen.py:describe_screen_for_llm()` returns open window titles, the active
window title, and OCR of the screen. It has exactly two callers, and both
concatenated the result straight into a prompt:

- `automation/vision/agent.py` — chooses the next action, i.e. where to click
- `automation/vision/verifier.py` — decides whether the task succeeded

So text rendered by anything on screen — a web page, a document, a message
someone else wrote — arrived in the prompt that chooses what to press, in the
same voice and at the same indentation as TENKA's own instruction. Neither file
fenced anything: `render_untrusted_block` appeared zero times in the whole
vision package.

Both call sites also prefixed the block with a hand-written `SCREEN TEXT:`
label, which sat *outside* any boundary and asserted in TENKA's voice what the
content was — the shape that makes a forged closing tag useful, because
everything after it reads as the assistant's own words again.

**The fix.** `describe_screen_for_llm` now returns a labelled,
nonce-delimited `screen_contents` block, fenced at the producer rather than at
the two call sites — the reason `storage/repos/memory.py` gives for
`build_recent_context`: one place can fence it as well as all of them can, and a
third caller added later inherits it without knowing the rule exists. The
hand-written labels are gone. A test enumerates the caller list, so a third
caller fails loudly rather than silently escaping the audit.

**Why this is not "FIXED".** Same reason as [KI-15](#ki-15), and TENKA-v2 §12.2
C3 states it: fencing raises the cost of injection, it does not close it. The
model is told which bytes are data; nothing makes it care. Closure needs an
adversarial live test — payloads written to defeat the fence, driven through a
real vision run — which this change did not have and which §22 puts out of
scope.

Same family: [KI-14](#ki-14), [KI-15](#ki-15), [KI-16](#ki-16).

---

## KI-36: ~~The tier-1 browser path checks abort once, at entry~~ FIXED

**Fixed:** 2026-08-29 — `run_browser_steps` checks abort before launching the

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-36`).

---

## KI-37: ~~The CDP probe accepts any Chromium-engined process on the debug port~~ FIXED

**Fixed:** 2026-08-29, in two rounds. `cdp_owner_is_a_browser()` requires the

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-37`).

---

## KI-38: ~~A procedure whose trigger starts or ends with a filler word can never run~~ FIXED

**Fixed:** 2026-08-29 — `match_trigger` normalizes both sides, and the

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-38`).

---

## KI-39: ~~Recovery typed into the wrong window and reported success~~ FIXED

**Fixed:** 2026-08-29, in two rounds. First: `_APP_TARGET_SUFFIX_RE` accepts a

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-39`).

---

## KI-37 addendum — observed in ordinary use, 2026-08-29

Not a test this time. A `computer_task` form-fill routed correctly to DOM mode
against the user's Chrome window, then attached to the wrong browser entirely:

```
[CDP] probe OK port=9222 browser='Edg/151.0.4129.107'
[DA]  Routing goal '…': backend=dom, reason=form_intent app='demosite - Google Chrome'
[DA]  DOM-mode running on page: 'https://vantage.csw.lenovo.com/…'
[DOM_FORM_FILL] perceived 7 elements
[DOM_MAPPER] mapping goal to 0 fields
```

The router identified the right window (`app='demosite - Google Chrome'`) and
the CDP layer then handed it a preinstalled utility's embedded webview, because
that is what answers on 9222. The user's Chrome was on another port.

Two things this adds to the entry above:

- **It is not a corner case.** It cost an ordinary request, silently, and the
  only reason it was diagnosable is that the page URL is logged. Without that
  line the symptom is "she says she can't see the form" with the form plainly
  on screen.
- **The failure was graceful, which is why it will go unreported.** The mapper
  found nothing form-shaped and said "I couldn't figure out which fields to
  fill" — reasonable-sounding, and wrong. Users retype the request rather than
  report it.

Raises the practical priority of the foreground-window check proposed above,
whichever of the three options is chosen.

---

<!-- Log-integrity note, 2026-08-29 -->

**KI-39's fix landed on `main` as `734e7f9`, titled
`chore: baseline row for the window-target tests`.** The title is wrong; the
contents are the full fix. `git commit -C <branch>` was run after a trailing
`chore` commit had been added to the branch, so it took the message from the
new tip rather than from the fix. `main` was already pushed and the pre-commit
hook refuses an amend there, both correctly.

The full reasoning is on `fix/window-target-resolution` at `a2fc481`, which is
not deleted — branches never are here, and this is one of the reasons why. Read
that commit, not `734e7f9`'s title.


---

## KI-40: ~~The handler-resolution sweep is red on `main`~~ FIXED

**Fixed by option 1.** Resolution is not the boundary, dispatch is, so the

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-40`).

---

## KI-41: The extension's credential is a loopback bearer token on disk

**Severity:** Low, accepted, recorded so it is a decision rather than an
oversight.

The browser extension authenticates with a token stored in
`~/.tenka/extension_token.json` and in the browser profile. Any process running
as the user can read either, and any local process can reach the loopback port.

**Accepted because the door opens onto an empty room.** The extension listener's
capability ceiling is empty, so a stolen token grants zero intent authority —
every HTTP route on that port refuses, and the socket speaks a vocabulary with
no intents in it. What a thief gets is the ability to drive the browser, on a
machine where they are already running as the user and could drive it directly.

It is also strictly better than what it replaces: the CDP debug port accepted
any local client with no token at all.

Revisit if the extension listener is ever given a non-empty ceiling. That change
is what would turn this from a low into something else.

---

## KI-42: Screenshots through the extension are viewport-only

**Severity:** Low, accepted.

`tabs.captureVisibleTab` captures the visible viewport of the **active** tab and
has no full-page mode. A capture naming a non-active tab is refused rather than
served a picture of whatever the user is looking at — and deliberately not
worked around by activating the tab first, which would move the user's focus to
satisfy a read.

The bundled Chromium path still does full-page capture, so the capability is not
gone from the system; it is gone from the driver that uses the user's own
browser. Recorded because it is the one place the extension tier is worse than
the CDP tier it replaced.

**Related:** the DuckDuckGo browser is unreachable by *any* browser-tier
mechanism — it supports no extensions and, being WebView2-based, exposes no
debug port. It falls to the Terminator and vision tiers like any other opaque
native window. Not a regression; recorded because a reader will otherwise assume
a Chromium-ish browser is covered.


---

## KI-43: `visible` is wrong for an element inside a transparent container

**Severity:** Low. **Status:** open, recorded rather than fixed.

`dom_query.js`'s `isVisible` reads `getComputedStyle(el).opacity` on the element
itself. `opacity` does not inherit, so an input inside an `opacity: 0` container
computes to `1` and is reported `visible: true` — when nobody can see it.

The other two hidden states are caught by accident rather than by that check:
`display: none` on an ancestor gives the child a 0×0 rect, which the first line
of `isVisible` catches, and `visibility` genuinely is an inherited property.
Opacity is neither, so it falls through.

**Not obviously a bug, which is why it is written down rather than patched.** An
element inside a transparent container is still hit-testable, so a click on it
works. What is wrong is only the claim: `visible` is supposed to mean a person
can see it, and a planner reading `visible: true` off a faded-out panel will
describe an action the user cannot follow.

A fix means walking ancestors and multiplying opacity, on every element, in the
hot path of every perceive. That is a real cost for a case nobody has hit yet.

`tests/fixtures/dom/form_hidden.html` carries an element in this exact state,
with a comment, so the next person to read the fixture finds the gap rather than
assuming it was covered.

**Found:** while building the DOM integration fixtures, which had never existed
— see the note below.

---

<!-- Fixture note, 2026-08-29 -->

**`tests/fixtures/dom/` did not exist**, so
`tests/test_browser_dom_integration.py` had been skipping all 16 of its tests
since it was written. The module is gated on `DOM_REAL_BROWSER=1` and skips
cleanly when unset, so the absence never showed as a failure — a skip and a
missing fixture look identical from the summary line.

The five fixtures are now committed and the file passes 16/16 against real
Chromium. It takes ~104 seconds, which is most of why it is easy to leave
unrun; it is the only coverage that exercises the JS query against a real DOM
rather than against canned JSON.


---

## KI-44: ~~ESC during one-shot TTS can kill the process silently~~ FIXED

**Fixed 2026-12-08:** all speech plays through one player (`io/audio/playback.py`).

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-44`).

---

## KI-46: The notch mic button can read off while the microphone is recording

**Priority:** Low
**Effort:** Small
**Discovered:** 2026-12-06, final review of the notch build

**Symptom:** The notch's mic button follows the state published by the main listening loop. Follow-up listening, the wake word and meeting recording open the microphone without publishing that state, so the button can show off while audio is being captured.

**Root cause:** `mic_state` is published from one place. The other paths that open the microphone were added before the notch and were not given the same call.

**Shape of a fix:** publish the state from each path that opens or closes the microphone, through the same helper, so the button reflects the device and not one code path.

---

## KI-47: ~~Planner vision frames are written to `debug_captures`~~ FIXED

**Priority:** was Medium (fixed; see the archived entry)

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-47`).

---

## KI-48: ~~The browser extension's setup token is returned as an ordinary reply~~ FIXED

**Priority:** was Medium (fixed; see the archived entry)

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-48`).

---

## KI-49: Messages from the optional Unity avatar enter as local chat

**Priority:** Low
**Effort:** Medium
**Discovered:** 2026-12-06, final review of the notch build (predates it)

**Symptom:** A `chat_message` from the Unity avatar is treated as typed at this computer, with the authority that carries.

**Root cause:** Unity predates the principal model and was never given a principal of its own. It is off by default now, which limits who is exposed, not what it can do once on.

**Shape of a fix:** give the Unity connection its own principal with the capabilities it needs, and nothing more.

---

## KI-50: Generated code can read a secret the user copied from a private card

**Priority:** Low
**Effort:** Medium
**Discovered:** 2026-12-06, final review of the notch build

**Symptom:** The notch's Copy action puts a secret on the clipboard and clears it on Done or when the card closes. If the card stays open, the secret stays on the clipboard, and code the code executor generates can read the clipboard.

**Root cause:** TENKA's own clipboard reads and procedure replays mask secret-shaped text. Reads made by generated code do not go through that masking.

**Shape of a fix:** route clipboard reads from generated code through the same masking, and clear a copied secret after a short timeout.

---

## KI-51: ~~Backup's Google app setup cannot be cancelled and saves any text as the client ID~~ FIXED

**Priority:** was Medium (fixed; see the archived entry)

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-51`).

---

## KI-53: "yes" to a question she asked in conversation arms nothing

**Priority:** Medium
**Effort:** Medium
**Discovered:** 2026-12-07, ordinary use
**Status:** the false "Done" is fixed; "yes" still does not act.

**Symptom:** A conversational reply ended by asking whether to change an existing reminder. The user answered "yes". TENKA replied that it was done and named the new day and time. Nothing ran and the stored reminder was unchanged.

**Fixed:** the claim filter needed an artifact noun, so "Done" and "I've got it set" passed it. It also ran only after a streamed reply had been spoken and shown. Both now go through the filter before speech.

**Still open:** a question written by the conversational model arms no pending state, so "yes" does nothing. Making it act needs such an offer to arm the answerable state proactive offers use. The filter matches known phrasings only; a claim worded another way can still pass.

---

## KI-54: ~~"search the web for more about him" searched those words literally~~ FIXED

**Fixed:** "the web for", "the internet for" and "online for" are no longer part of the query, and a query containing a pronoun goes to the classifier, which receives the topic.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-54`).

---

## KI-45: ~~A plan that types an earlier step's text types the placeholder and reports success~~ FIXED

**Fixed:** such a step now fails and says so, without running.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-45`).

---

## KI-55: ~~ESC during a cached desktop task is treated as a broken cache, and the reply claims the work was done~~ FIXED

**Fixed 2026-12-07:** three places swallowed the abort: the cached-step handlers, the app and browser action handlers when run inside a plan, and the dispatcher's catch-all.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-55`).

---

## KI-52: ~~A reminder ignores "tomorrow" and is saved for the wrong day~~ FIXED

**Fixed:** the model names the day as spoken, and Python computes the date.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-52`).

---

## KI-56: ~~An already-open window does not always come to the front~~ FIXED

**Priority:** was Medium (fixed; see the archived entry)

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-56`).

---

## KI-57: Four tests fail on `main` for reasons unrelated to the change under test

**Priority:** Low
**Discovered:** 2026-12-07

| Test file | Failure |
| --- | --- |
| `test_router_content_verb_routing.py` | patches a removed `browser.cdp` module |
| `test_router_never_swallows_abort.py` | imports the same removed `cdp` module |
| `test_6a5_fence_leaks.py` | calls `planner.execute_plan`, which no longer exists |
| `test_reply_cannot_contradict_the_machine.py` | `note_context` is `None` |

`tests/BASELINE.md` still lists at least two of these files as green. The first three look like tests left behind by a refactor; the fourth has not been examined.

---

## KI-58: ~~A message could be addressed to the wrong person and was reported as sent~~ FIXED

**Fixed:** every send is handled by TENKA's own path, never a script.

Full entry: [TENKA_Known_Issues_Archive.md](./TENKA_Known_Issues_Archive.md) (search `KI-58`).

---

## KI-59: Asking about new messages searches chat history and invents an answer

**Priority:** Medium
**Discovered:** 2026-12-08, live test

**Symptom:** "any message from <contact>?" was answered "No, nothing since you sent ... the other day". The messaging service was never checked, and the claim about an earlier message had no basis.

**Root cause:** the question is classified as a memory query, which searches TENKA's own conversation history and composes a reply from whatever it finds.

**Shape of a fix:** a question about received messages should read from the messaging bridge, and a memory answer should not state events its results do not contain.

---

## KI-60: The reply after a desktop task can claim things that did not happen

**Priority:** Medium
**Discovered:** 2026-12-09, live test

**Symptom:** "open notepad" opened Notepad and nothing else. The reply said text had been typed into it. In another run of the same command, the reply stated that nothing had been saved yet, which nothing had checked.

**Root cause:** not confirmed. The success reply is written by a model from the goal and the automation result (`actions/da_handlers.py`), and nothing checks it against that result. A likely source of the extra claim is earlier turns reaching the model, since the previous commands had typed that text.

**Shape of a fix:** first confirm what the model is given. For an action with no extracted data, reply with fixed words built from the result instead of asking a model. Where a model is used, its claims should be limited to what the result contains.
