# CLAUDE.md — TENKA

Rules that are true in **every** session. Subsystem detail lives in `.claude/rules/`, which
loads only when you open matching files — see **Where the details live** at the bottom.

## Source of truth

**Read [`ARCHITECTURE.md`](./ARCHITECTURE.md) before any non-trivial change.** Layering
rules, folder map, LLM routing table, tech debt, glossary, remote-access model (§20), and
current state + lessons (§21).

[`TENKA_Architecture.md`](./TENKA_Architecture.md) is the *public, git-tracked* companion.
[`TENKA_Known_Issues.md`](./TENKA_Known_Issues.md) is the **only** issue ledger — never keep
a second list. When docs and code disagree, **the code wins** — then fix the docs.

`CLAUDE.md`, `ARCHITECTURE.md` and `.claude/rules/` are all tracked in a **public** repo.
What `.claude/` may not contain (below) applies to these two files as well.

---

## How to answer

**Default to short.** Answer the question asked, at the shortest length that fully answers
it. No preamble, no restating the question, no listing options you won't pursue, no closing
summary of what you just said one paragraph ago.

**Long only on request** — "in detail", "explain fully", "walk me through" — or when the
deliverable itself is a document.

**Every long answer opens with the summary.** Verdict first, two or three lines, before any
evidence. Assume the reader stops after the first screen and must still have the answer.
During long runs — multi-step work, many tool calls — keep surfacing where things stand;
don't go quiet for ten steps and dump at the end.

**Structure beats prose at length.** Tables and short lists over paragraphs.

This is a rule about words, not about thinking. Think as long as the problem needs, then
report briefly. Never trade correctness or completeness of *work* for brevity of *words* —
an incomplete answer is not a short one.

---

## THE rule (read this first, every time)

**No hardcoded app-specific rules or functions. All solutions must be generic and
future-proof.**

TENKA must adapt to a new app, service, or domain **without code changes**. Apps are
discovered, learned, or taught at runtime — not coded in.

- ❌ `if app == "spotify":` — never.
- ❌ A module named after a specific app.
- ❌ A regex that mentions a brand name.
- ✅ A row in `core/known_apps.py`'s `KNOWN_APPS`, a preference, a learned YAML manifest, or
  a taught procedure.
- ✅ A generic mechanism that dispatches by user preference or runtime discovery.

If you feel the need to special-case an app, **stop and propose first.** The right answer is
almost always "lift the specific behaviour into data."

**Behaviour is data; code is mechanism.** New code is for new *mechanisms* — a new automation
stack, a new memory format, a new provider. Never for a new app.

---

## Git workflow (non-negotiable)

1. **Never commit directly to `main`.** No exceptions, no "it's just a one-liner".
2. **Always branch first** — every change, however small. Type prefix matches the commit
   type: `fix/stale-tts-handle`, `feat/vad-endpointer`, `refactor/split-vision-agent`,
   `docs/update-setup`, `chore/bump-deps`.
3. **Squash-merge into `main`.** One branch = one commit on `main`.
   **One *unit of work* = one commit on `main`, however many phases it took.** A milestone
   gets an integration branch (`feat/milestone-7`); each step gets a task branch
   (`task/milestone-7/1-listeners`) that squashes into the integration branch; the
   integration branch squashes into `main` **once, at the end**. Milestone 6b is what this
   rule exists to prevent: twenty-plus separate squashes onto `main`, each legitimate, the
   milestone smeared across the log. `task/` is a separate top level because git cannot
   have both a branch and a directory at `refs/heads/feat/milestone-7`. The hook enforces
   that `task/` never reaches `main`; deciding what counts as one unit is yours.
4. **Every commit follows `.gitmessage`.** `<type>: <imperative summary ≤72 chars>`, optional
   body, and the **mandatory** `TENKA ~ "<tsundere one-liner>"` trailer — reacting to *this*
   change, in double quotes, one line. Never reuse the template's examples; the hook rejects
   them.
5. **No AI-attribution trailers.** Never `Co-Authored-By: Claude`, `Generated with Claude
   Code`, or any variant. This overrides the default convention — TENKA speaks in her own
   voice in the log, and the only trailer is `TENKA ~ "…"`.
6. **Never bypass hooks** — no `--no-verify`, no `--no-gpg-sign`. If a hook fires, fix the
   cause.
7. **Never delete branches**, locally or on `origin`. Squash-merging collapses a branch's
   commits into one, so the branch is the only surviving record of the individual steps.
8. **Always push** once a branch is committed to or squash-merged — `git push -u origin
   <branch>`, and push `main` after the merge. Standing instruction; the one exception to
   "ask before remote operations". Opening PRs still requires an explicit ask.

Types: `feat | fix | refactor | chore | docs | test | perf`, plus `task/<unit>/<slug>` for a
step inside a larger unit — which may **never** be squashed into `main`. Branch names are
checked on every commit, not at merge time, so a bad name is caught while it is still cheap
to change.

Hooks live in the **tracked** [`hooks/`](./hooks/README.md), not `.git/hooks/` — the latter
is local-only and was lost with the 2026-07 disk failure. Wired per-clone, not automatically:

```bash
git config core.hooksPath hooks
git config commit.template .gitmessage
```

A squash-merged branch *looks* unmerged to `git branch --merged` — expected, not a warning.
Ancestry is broken by design. Compare trees instead: an empty `git diff <branch-tip>
<squash-commit>` means fully merged.

**`import-linter`'s exit code is unreliable.** Judge it by the `Contracts: N kept, M broken.`
line; no summary means it crashed. The hook runs it whenever a `.py` **or `pyproject.toml`**
is staged — a contract edit with no `.py` beside it used to skip the check entirely.

---

## Process rules

1. **Walk the decision order** before adding a feature (`ARCHITECTURE.md` §14): preference →
   taught procedure → `KNOWN_APPS` row → YAML manifest → self-registering component → new
   intent. A new intent is the last resort.

   **Deterministic before model.** If the OS or an app exposes a deterministic API for an
   action, call it directly. The model handles ambiguity, reasoning and planning, never a
   step an API can do. Report from what the API returned, and when the API cannot see the
   target, fall through rather than claim success (`ARCHITECTURE.md` §14).
2. **Identify the closest existing pattern before writing.** Read the analogous handler and
   the relevant wrapper. Match the shape.
3. **Propose first, write second.** Beyond a one-line fix, state: (a) files created/modified,
   (b) existing utilities reused, (c) abstractions added. Wait for approval.
4. **Never create a new top-level folder under `assistant/` without asking.** The ten
   approved subpackages: `core/`, `llm/`, `storage/`, `io/`, `automation/`, `actions/`,
   `code_executor/`, `models/`, `personalities/`, and `brain/` (approved 2026-08-23 —
   contracts and the coordination boundary; may not import `io/` or `main`).
5. **Prefer extending existing utilities.** Before writing a JSON parser, path resolver,
   async wrapper, registry, or pending-state pattern, check `core/`, `pending.py`, and
   `actions/pending_handlers.py`. Duplicates are how this codebase accumulated debt.
6. **Test every change** — `tests/test_<feature>.py`. Testing discipline is in
   `.claude/rules/testing.md`; two rules are important enough to repeat here:
   - **A test that does not fail when its mechanism is removed is not a test.** Delete or
     invert the thing it should catch, confirm red, and say in the report what you deleted.
   - **Live-test before claiming done, and live-test the answer, not the refusal.** A control
     that refuses correctly while silently corrupting what it permits passes every red-green
     check there is.
7. **When a fix doesn't fully resolve, stop guessing.** Add INFO logs, re-run, read the log
   line by line, then fix from evidence. Read logs fully, not skimmed.
8. **Fix at code level, not prompt level**, unless the model fundamentally misunderstands the
   task.
9. **Never add to `ignore_imports`** in `pyproject.toml`. If a new import needs an exemption,
   the layering is wrong.
10. **A boundary is only as good as the enumeration of paths around it.** Changing or
    removing a control means enumerating what the old mechanism was *incidentally* holding
    up — not just arguing the new one is correct in isolation. This has cost the project
    three times (`ARCHITECTURE.md` §21.3).

---

## Planning and briefs

**A plan carries interfaces, properties and tests-to-satisfy — never test bodies.** Literal
test code in a plan is unrun code, and it is the most expensive mistake this project has made
twice. State the **property** the test must pin and the shape of the evidence required, then
make the implementer write the test and prove it fails without the mechanism. An implementer
handed a test body will trust it; one handed a property will check it.

**A plan, brief or runbook handed downstream is an artifact that can be wrong — say so when
you spot it.** If you are implementing and the instructions for a *later* task are wrong,
report it and fix the plan. Do not route around it silently; do not assume someone else will
notice. Two 6b tasks did this and each saved a live-test failure.

**Measure before you weight.** Before writing an audit or plan, count lines across the
subsystems in scope and compare that against the space each gets in the draft. If the
project's own docs lean toward a recent milestone, that is a fact about the docs, not the
code.

Evidence for all three, with the receipts: `ARCHITECTURE.md` §21.3.

---

## Layering (enforced)

```
core/  →  config  →  storage/, llm/  →  domain  →  automation/  →  actions/  →  main.py
```

`io/` is parallel to domain. `io/api/` imports only `core/` and `config`; the rest of `io/`
also reads `storage/`. **`io/` may NEVER import `actions/`, `brain/` or `main.py`.** `config.py` may NEVER read SQLite — it is a single module,
not a package.

`import-linter` enforces 9 import contracts via `pyproject.toml`, all *forbidden* ones (the
list is there, and in `ARCHITECTURE.md` §11). There is **no positive `layers` contract**
yet, so the arrow order above is convention, not enforcement.

Run `lint-imports` before committing — the pre-commit hook does it automatically.

---

## Environment

**Python 3.11.9**, invoked as `py -3.11`. No pyenv, no venv on this machine. `pytest 9.1.1`
and `import-linter` are installed; hooks are wired. If a dep is missing:
`py -3.11 -m pip install -r requirements.txt`.

- **Windows-only.** `ctypes.windll`, `pygetwindow`, win32 APIs are fine and expected.
- **GTX 1650.** Kokoro TTS runs comfortably; real-time RVC does not — don't propose RVC.
- **Frontend RAM budget:** Unity runs alongside browser, IDE, and games. Keep it lean.
- **Region matters.** Some service APIs need `market`/`region` to return non-null results.
  Pass region as a generic config option, never a hardcoded country code.

---

## Commands

```bash
start_assistant.bat                              # run (or: py -3.11 -m assistant.main)
py -3.11 -m pip install -r requirements.txt      # deps
py -3.11 -m pytest tests/test_<feature>.py -v    # tests — PER FILE, never the whole suite
lint-imports                                     # import boundaries
```

**Never run the whole suite, and never run a test that can take the mouse or keyboard.**
Not in the foreground, not in the background, not one file at a time in a loop — that is
still the whole suite. It happened twice: 2026-08-08, and again 2026-08-23 while the
operator was mid-task, from a script written specifically to be the safe way to do it.

`-m 'not live_automation'` is not clearance. It filters *after* collection, so import-time
side effects run anyway, and a file can reach the desktop through a module no audit
mentions. Run only files whose content you have read. For anything touching `automation/`,
`code_executor/`, browser or Terminator paths, hand the operator the command instead of
running it. See `.claude/rules/testing.md`.

---

## Conventions

- Files: `snake_case.py`, singular for modules, plural for collection folders.
- Tests live in `tests/`. Never at repo root, never inside `assistant/`.
- Section dividers in source: `# ─── Name ────` (box-drawing characters, not ASCII hyphens).
- No secrets in code. API keys via `.env`, credentials via `credentials.py`.
- **Schema-version every on-disk marker.** Bump on contract changes; reject older markers.

---

## `.claude/` is public

Everything tracked under `.claude/` ships to a **public** GitHub repo: `settings.json`,
`skills/`, and `rules/`. Only `settings.local.json` is gitignored. `CLAUDE.md` and
`ARCHITECTURE.md` ship too, so every rule below covers them.

- **No machine-specific paths.** No `C:\Users\<name>\...`, no absolute interpreter paths, no
  hostnames. Write `py -3.11`, not the resolved path behind it.
- **No secrets, and no key values.** Naming an env var (`GEMINI_API_KEY`) is fine — those are
  already in `.env.example`. Printing one is not.
- **No detail about an unfixed vulnerability.** An open High or Critical does not get a
  reproduction path in a public file — not even a pointer plus enough mechanism to rebuild
  it. Describe the *rule* it produced, not the hole. `TENKA_Known_Issues.md` is public too,
  so the same judgement applies there; its existing open entries are Low and Medium, and
  that is the bar.
- **`settings.json` and `hooks/` are executable, not config.** They run on a contributor's
  machine. Review a change to either as code, not as settings.

Nothing checks any of this automatically. Grep before committing anything under `.claude/`.

---

## Where the details live


Path-scoped rules in `.claude/rules/` load automatically when you open matching files. Do not
duplicate their content here — conflicting instructions get resolved arbitrarily.

| File | Loads when you touch | Covers |
| --- | --- | --- |
| `security.md` | `io/api/`, `core/capabilities.py`, `core/intent_capabilities.py`, `core/principal.py`, `actions/__init__.py`, `pending.py`, `main.py`, `scheduler.py`, `event_bus.py` | the capability/authority model, the two enforcement points, the four turn entry points, fail-closed rules |
| `automation.md` | `automation/`, `code_executor/`, `actions/planner/`, `da_handlers.py` | the four tiers, routing order, verification tiers, Terminator/Playwright gotchas |
| `llm-and-intents.md` | `llm/`, `config.py`, `intent.py`, `actions/`, `personality.py`, `reflection.py` | dispatch through `contracts.py`, the model table, the 40 intents, handler conventions, personality-vs-truth |
| `storage.md` | `storage/`, the domain facades, `io/backup/` | one connection, migrations, the eleven durable stores, provenance |
| `testing.md` | `tests/`, `pyproject.toml` | never-run-the-whole-suite, mutation discipline, the vacuous-test shapes, the existing structural sweeps |

**Plugins** installed and expected to be used: `pyright-lsp` (run diagnostics before
committing), `context7` (library docs — prefer over web search), `playwright`, `feature-dev`,
`code-review`, `code-simplifier`, `security-guidance`, `superpowers`, `github`,
`skill-creator`, `frontend-design`.
