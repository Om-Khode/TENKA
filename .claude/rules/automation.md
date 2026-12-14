---
paths:
  - "assistant/automation/**"
  - "assistant/actions/da_handlers.py"
  - "assistant/actions/manifest_dispatch.py"
  - "assistant/actions/planner/**"
  - "assistant/procedure_executor.py"
  - "assistant/code_executor/**"
---

# Automation

Architecture: `ARCHITECTURE.md` §6. THE rule applies here harder than anywhere else — this
is the layer most tempted to special-case an app.

## The tiers, cheapest first

| Tier | Mechanism | Vision cost |
| --- | --- | --- |
| 0. manifest | learned YAML selector chain (`manifest_dispatcher`) | 0 |
| 1. `browser_action` | browser extension (any browser) + DOM → websites; bundled Chromium as fallback | 0 |
| 2. `app_action` | Terminator → native Windows apps | 0 |
| 3. `computer_task` | vision loop → **fallback only** | 3–10 calls |

Use the most reliable mechanism available. Arbitrary software cannot be assumed to be
perfectly automatable — `unsupported` and `uncertain` are valid outcomes and must stay
distinguishable from `failed`.

## Routing

Zero-LLM-cost, in `automation/router.py:detect_backend`, in this order:

```
preference → URL regex → running process → launch keyword → app context → fallback
```

**No app-specific routing logic.** No brand name in a regex — that is THE rule, not a
preference. Known violations to fix rather than extend: `_CANVAS_APP_RE` (figma, miro,
excalidraw, tldraw, google slides/docs) and `_BROWSER_PLAN_PROMPT`'s `bbc.com` /
`example.com` worked examples.

Manifests are **learned**: `promoter.py` clusters successful cached steps into YAML under
`~/TENKA/manifests/`; `healer.py` repairs broken selectors (fingerprint first, vision
re-ground second).

## Verification

`automation/verification.py` — three tiers, escalating only when the cheaper one is
inconclusive: tier 0 pre-check (code, ~30ms), tier 1 post-verify (code, ~30ms), tier 2
vision (~600ms, only on ambiguity). A FAILED vision verdict is looked at once more after
`VERIFY_VISION_SETTLE_SECS` (default 1.5): the screenshot is taken the instant a step returns,
before a dialog it opened has drawn.

**`VerifyResult.ambiguous()` and `.skip()` both return `ok=True`.** A caller that reads
`.ok` without checking `tier == "ambiguous"` treats "code cannot decide" as success.
Escalate it to the vision tier, then require positive evidence, as `recovery.py` does.
`vision_verify` returns the ambiguous result unchanged when it cannot look (no
screenshot, an LLM error, quota gone), so ambiguity can survive escalation — do not add a
new `.ok` reader without handling it.

Never equate *no exception* with *success*.

**A reply is written from what happened, not from what was asked.** `automation/outcome.py`
shows the model the list of what a step run did, drops the runner's bookkeeping, and
replaces any sentence claiming an effect (`EFFECT_EVIDENCE`) the list does not show. Do not
hand a model the goal beside a result and ask it to "summarise": it completes the goal. Two
prompt variants that asked it to list what was *not* done made it deny things that had
happened; the check that holds is the one in code.

**Keys pressed are not an effect finished.** A run that ends with a modal dialog in front
(`foreground.waiting_dialog`: the owner window is disabled) is waiting on an answer. It is
reported as that, never as done, and is not cached. It is also not a failure to work around:
no retry, no fallback tier, no recovery step, since each of those acts on an unanswered question.

## Gotchas

- **Terminator SDK (PyO3) is sync.** Wrap in `asyncio.to_thread()`. `Locator.get_text()`
  works only on resolved element chains, not intermediate `Locator` objects.
- **Playwright is not thread-safe.** All calls on the same event loop.
- **The browser tier is a `PageAdapter`, not a Playwright `Page`.** Three members
  (`url`, `evaluate`, `locator`) and nine locator methods; that is the whole surface the
  DOM tier touches, and it is what a second driver has to satisfy. `automation.py`'s
  `get_page`/`extract_*`/`browse_url` family is deliberately **outside** the seam — it owns a
  page lifecycle (`new_context`, `context.close`) a browser extension has no equivalent for.
- **`dom_query.js` is byte-shared with the extension** and compared by SHA-256 at handshake.
  Editing it means re-pinning the digest in both repos, and `.gitattributes` must mark it
  `binary` on both sides or `autocrlf` changes the hash with no code change involved.
- **The extension is a target, not a principal.** Its listener's ceiling is empty, so a
  stolen extension token carries zero intent authority. Nothing it sends is a request to run
  an intent, and nothing on that port answers.
- **Step-planning prompts must NOT include examples that match test cases.** Examples teach
  patterns; matching examples make tests prove nothing. Same shape, different content.
- **User-pinned values are HARD constraints.** "mobile as 99999" is never silently
  substituted. If the form rejects it, bail with a summary.
- **Never swallow `UserAborted` into a string error.** Re-raise so the planner stops cleanly
  (`core/abort.py`). **A sentinel counts as a string, and is worse than an error one.**
  `router._execute_dom_task` turned an abort into `"__FALLBACK__"`, which is not a failure
  report but an instruction to escalate a tier — so ESC re-triggered TTS, minimized the
  user's terminals and spent a vision call. Check every bare `except Exception` that can
  return a sentinel, not just the ones that return prose.
- **Schema-version every on-disk marker.** Bump on contract changes; reject older markers.
- Several independent execute/retry/replan loops exist (`vision/agent.py`,
  `browser/dom_orchestrator.py`, `procedure_executor.py`, `code_executor/orchestrator.py`,
  `automation/recovery.py`; the planner's became `brain/plan_runner.py`). Do not add
  another. **Each keeps its own step generation, retry strategy and budget — what they
  share is the state machine**, `core/verdict.py`'s `Outcome`/`Verdict`. A loop that
  invents a new status vocabulary is the thing to reject; a loop that needs a different
  escalation is fine. `recovery.py` and `browser/dom_orchestrator.py` have adopted it.

## Generated scripts

Sandboxed, one runner, three kinds of run. The rules are in `security.md`. Anything a
script needs from the machine is either a fact TENKA writes into its folder (`facts.py`) or
a fixed request over its private channel (`script_channel.py`) — never a wider sandbox.

## Live automation tests

`pytest tests/` excludes them by default via `addopts = "-m 'not live_automation'"`. They
drive the real desktop. On 2026-08-08 a bare `pytest tests/` typed into someone's
foreground window. Any new desktop-driving test **must** carry the marker.
