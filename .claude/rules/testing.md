---
paths:
  - "tests/**"
  - "pyproject.toml"
---

# Testing

Tests live in `tests/`. Never at repo root, never inside `assistant/`. Name them
`tests/test_<feature>.py`.

## Never run the whole suite

```bash
py -3.11 -m pytest tests/test_<feature>.py -v     # per file
```

`pyproject.toml` sets `addopts = "-m 'not live_automation'"`, which protects only tests that
**carry the marker**. An unmarked desktop-driving test is still collected — on 2026-08-08 a
bare `pytest tests/` typed into someone's foreground window while they were working. The
suite is also too slow to run whole, which is how a route-completeness sweep sat red on
`main` for days.

Any new test that drives the desktop or launches a real browser gets
`@pytest.mark.live_automation`, and is run only on a machine nobody is using.

**The marker is a courtesy, not a guarantee.** `-m 'not live_automation'` filters *after*
collection, so a module's import-time side effects run whatever its markers say, and a file
can reach the desktop through something no signal list mentions. On 2026-08-23 a run of all
271 files -- serially, from a script written to be the safe way to do this -- seized the
mouse and keyboard while the operator was working. The marker audit had flagged one file
that day, and it was not the one that did it.

So the rule is not "audit, then run". It is: **run only files you have read, one at a time,
and never while someone is using the machine.** `scripts/baseline.py` now refuses a
whole-suite run unless given `--all-i-know-what-this-does`.

## GitHub runs the whole suite

`.github/workflows/tests.yml` runs every file on a throwaway Windows machine on each push,
and fails only when a file does worse than `tests/CI_BASELINE.md` records. That is the one
place a whole-suite run is safe. `live_automation` tests are skipped there too.

After fixing a red file, or adding one that cannot pass there, replace `CI_BASELINE.md` with
the `ci-baseline` artifact from that run.

## The baseline

`tests/BASELINE.md` records the status of every test file, one pytest invocation each,
written by `scripts/baseline.py`. It exists so a failure during a change can be told apart
from one that was already there.

    py -3.11 scripts/baseline.py            # run everything, rewrite the ledger
    py -3.11 scripts/baseline.py --check    # compare, write nothing (exit 1 on a regression)
    py -3.11 scripts/baseline.py --files test_foo.py test_bar.py

Not theoretical: three changes in two days hit pre-existing failures
(`test_schema_versioning`, `test_verification_vision`, `test_repo_preference`) and each cost
a revert-and-rerun to attribute. **Check the ledger before assuming a red file is yours.**

It classifies six states, and the four unobvious ones are all shapes this project has been
bitten by: `HUNG` (a test that stalls on a mutant never goes red), `EMPTY` (a file that
collects nothing passes every assertion it does not contain), `SKIPPED` (not coverage), and
`UNKNOWN` (no parseable summary — fail closed, exactly as the `import-linter` hook does).

**Per-file is a safety requirement, not an equivalence claim.** Process-wide singletons —
one SQLite connection, `pending_registry`, `abort`, the contextvars — mean it cannot see a
test that only fails when another file ran first. `test_repo_preference` shows 1 failure
alone and 12 in company. A change that touches singleton lifetime must also run its own
affected files together in one pass, and say so.

It also audits markers: a file that imports something able to move the real mouse, without
`live_automation` and without mocking or a skip guard, is listed. `addopts` only protects
tests that carry the marker.

## A test that does not fail when its mechanism is removed is not a test

Before claiming a test covers something: **delete or invert the thing it is supposed to
catch and confirm it goes red.** Report which tests you checked this way and what you
deleted. Milestone 6b caught six tests passing vacuously — three were security tests, and
four had been authored in a plan rather than by an implementer.

Three failure shapes to watch for:

1. **Sibling refusal.** A test can pass because some *other* check happens to refuse the
   same input. Isolate the mechanism under test — assert the specific refusal's wording, or
   remove whatever else could answer. 6b's KI-17 containment test asserted a `Host` the
   pre-change code already refused: green before the feature existed, green after.
2. **A walk over nothing.** A structural test whose target set is empty passes forever. The
   route-completeness sweep iterated `app.routes`, which in this FastAPI version yields
   wrapper nodes with no paths, so `actual` was the empty set. Every AST or registry sweep
   needs an explicit `assert <collection>, "walked nothing"`.
3. **A hang is not a failure.** A test that stalls on a mutant never goes red. Bound
   anything that waits with `asyncio.wait_for`.

**A green mutant is investigated, not accepted.**

## A stub that does not intercept

**Patch where the importing module will look, not where the name lives.** This has now
cost five separate places, and twice the failure was a test reaching the real desktop
rather than a red assertion.

| Code does | Patch this | `patch.dict(sys.modules)` works? |
| --- | --- | --- |
| `import pyautogui` | `sys.modules["pyautogui"]` | **always** — a plain import consults it first |
| `from ..io import screen` | the attribute: `assistant.io.screen` | **only while the attribute is unbound** |
| `from ..llm.contracts import f` | `contracts.f` on the real module | needs `llm` to stay a real *package* |

The middle row is the trap. `from X import Y` tries `getattr(X, "Y")` first, and a submodule
is bound as an attribute of its parent the moment anything imports it — so the stub works
when the file runs alone and silently stops working once something else imports the real
module first. Safe alone, wrong in company, and "wrong" means `open_app` launching an
application on the live desktop.

Two consequences worth stating separately:

- **`patch.object(package, name)` is not `patch.object(module, name)`.** A function resolves
  a global in the namespace where *it* was compiled.
  `test_planner_integration.py` patched `_run_computer_task_inner` on
  `assistant.automation.vision` while the entry point resolves it inside `agent.py`, so the
  patch bound a name nothing reads and the real vision agent ran.
- **Import before you overwrite.** `import a.b.c` *rebinds* `a.b` on the parent as a side
  effect, so an import placed after `pkg.b = fake` silently reinstates the real module. One
  such line put a live Gemini call inside a unit test.

Two shapes of fix, both in the tree: bind the fake on the attribute
(`test_planner_integration.py:_install_screen_llm`), or unbind the attribute so `sys.modules`
is consulted (`test_procedure_executor.py:_native_unbound`). Either way, **add a test that
asserts the interception happened**, in both directions — the assertion that the stub won is
vacuous on its own, since it passes just as well if patching were reliable.

**A unit test has no business reading the screen or calling a model.** Where a failure path
reaches one — `procedure_executor._self_heal` takes a screenshot and calls a model after the
retries are exhausted — make it inert for the whole file rather than per test. Enumerating
which tests happen to trip it is how one gets missed. It may be proof the test measures the
wrong thing. 6b's transport work found a test pinning the wrong depth of a cancellation
hazard exactly this way — chasing the green mutant found more than any review round.

## When to live-test — decide, do not ask

Stating the decision is part of the report: either "live-test this, here are the steps" or
"proceeding". Asking after every change costs the operator time; skipping it when it was
needed cascades. Wrong in the cautious direction is the cheaper mistake.

**Live-test when any of these holds:**

- **the tests exercise a fake of the thing that changed.** The strongest signal, and it has
  already bitten: `ceiling` was added to `ChatRuntime.send`, the route and
  `FakeChatRuntime` — but not `LiveChatRuntime` — and every `POST /v1/chat` 500'd while 201
  tests passed. A `Protocol` is not a contract, and `isinstance` against a
  `runtime_checkable` one checks method *names* only.
  `tests/test_runtime_signature_conformance.py` now pins impl-vs-protocol and
  fake-vs-impl for the chat chain; extend it rather than relying on noticing.
- a **turn entry point**, the grants/principal/raise-context plumbing, or anything reachable
  only through a real turn — STT, TTS, the Unity bridge, an automation tier
- a **schema migration** against the live database, or the first write to a new column
- a change whose **failure mode is silent**: it degrades rather than raises, so nothing goes
  red and no exception appears
- **low confidence.** Say so rather than shipping and hoping

**Proceed without one for:** docs, tests, a pure function with mutation-proven tests, a
layering change `lint-imports` verifies, or anything whose *real* object is exercised.

**Batch them**, at a natural boundary, as numbered steps with what each should show. Always
include the step that proves the permitted path still works — a control that refuses
correctly while corrupting what it permits passes every red-green check there is.

**Never run one yourself.** Hand the operator the commands and read `assistant/debug.log`
afterwards.

## Unit tests are not feature tests

Type checks and unit tests verify code correctness, not feature correctness. Live-test
before claiming a feature is done — and live-test **the answer, not the refusal.** A control
that refuses correctly while silently corrupting what it permits passes every red-green
check there is.

## The routing differential harness

`tools/routing_differential.py` replays recorded regex-routed turns through the
classifier and prints the disagreements. `pre_route`'s failure mode is claiming too
much, and a fast path never asks a second opinion -- this asks it in bulk, after the
fact. About $0.002 for the whole local history on Flash-Lite; free on the free tier.

    py -3.11 tools/routing_differential.py            # cost estimate only
    py -3.11 tools/routing_differential.py --all --run

Three things it taught on its first run (2026-08-22), all of them still true:

- **It found a real over-claim.** `do you know who created you?` routed to
  `memory_query`, because `do you know` claims all of ordinary English.
- **The classifier is not an oracle.** It called `shut down` and `exit`
  `computer_task`. Acting on that would have broken the shutdown fast path.
  Disagreements get triaged; pairs where the regex is right go in `KNOWN_GOOD`.
- **Compare what the pipeline dispatches, not what resolved.** `main.py` overrides
  any intent to `planner` for a multi-step utterance, so two of the first seven
  "disagreements" were convergent paths.

It reads the local database and **never writes a file.** Its first version was a
committed fixture generated from real history, which pulled three live OAuth
credentials out of `interaction_events` and came within one `git add` of a public
repo -- KI-29. A case worth keeping is hand-copied, with inert content, into
`tests/test_routing_overclaim.py`.

## Existing structural sweeps

Do not break these, and move them if you move their target:

| Test | Walks |
| --- | --- |
| `test_6a5_predispatch_gate.py` | `main.py`'s pre-dispatch region — fails on a new unguarded `return` |
| `test_6b_principal.py` | every pending arming site in `main.py` — fails on one with no principal |
| `test_layering.py`, `test_api_layering.py` | import boundaries |
| `test_s5_config_no_sqlite.py` | `config.py` never reaches SQLite |

Both AST sweeps are bound to `main.py` by path and to their function by name. Renaming the
function errors loudly; **splitting** it shrinks the walked region and passes while
measuring almost nothing (KI-32). If you move that code, move the sweep and add a count
assertion.
