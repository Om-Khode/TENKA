# Contributing to TENKA

Thanks for the interest. TENKA is currently a solo pre-release project — I'm the only person who's shipped code here so far — but the architecture was built with public contributions in mind from day one. This document tells you how to make a change that lands cleanly.

The short version: **read the README first, follow the THE-rule, write a test, follow the commit format, and open a PR.**

---

## Before you start

1. **Read [README.md](./README.md)** — the project's thesis and surface.
2. **Read [SETUP.md](./SETUP.md)** — get TENKA running locally.
3. **Read [TENKA_Architecture.md](./TENKA_Architecture.md)** — layering rules, registry system, three-tier automation, manifest learning. End-to-end, at least once.
4. **Skim [TENKA_Capabilities.md](./TENKA_Capabilities.md)** — know the intents and tiers before adding new ones.
5. **Glance at [TENKA_Known_Issues.md](./TENKA_Known_Issues.md)** — your bug might already be tracked, or your PR might close a known issue (good!).
6. **Get TENKA running and reproduce whatever you're about to change.** Don't write theoretical PRs.

---

## The non-negotiable rule (THE-rule)

> **No hardcoded app-specific rules or functions. All solutions must be generic and future-proof.**

TENKA must adapt to a new app, service, or domain **without code changes**. New apps are discovered at runtime, learned from observation, or taught by the user — they are never hardcoded.

- ❌ `if app == "spotify":` — never.
- ❌ A module or file named after a specific app.
- ❌ A regex that mentions a brand name.
- ✅ A preference row (`/set music_app spotify`).
- ✅ A `KNOWN_APPS` entry that anyone can extend with one row.
- ✅ A user-taught procedure or a learned per-app manifest under `~/TENKA/manifests/`.

If your feature *seems* to need an app-specific branch, stop and propose first in an issue. The right answer is almost always to lift the specific behavior into data, or to fall through to a generic mechanism (browser DOM, native accessibility tree, vision agent).

---

## Architecture conventions

### Layering

```
core/  →  config  →  storage/, llm/  →  domain  →  automation/  →  actions/  →  main.py
```

`io/` is parallel to domain code. `io/api/` imports only `core/` and `config`; the rest of `io/` also reads `storage/`. None of it may import `actions/`, `brain/` or `main`. `config` may NEVER read SQLite directly.

These boundaries are enforced by `import-linter` and run on every commit via the pre-commit hook. Run `lint-imports` before pushing to catch violations early.

### Folder structure

The nine approved packages under `assistant/` are:

```
core/  llm/  storage/  io/  automation/  actions/  code_executor/  models/  personalities/
```

**Never create a new top-level folder under `assistant/`** without raising an issue first.

### Reuse before creating

Before writing a JSON parser, path resolver, async wrapper, or pending-state pattern, **search `core/` and `actions/pending_handlers.py`**. Duplicates are how this codebase grew complicated in the first place — please don't add new ones.

### LLM dispatch

All LLM calls go through `llm/contracts.py` task-shaped wrappers (`ask_for_intent`, `ask_for_plan`, `ask_for_synthesis`, …). **Never call `llm.router.get_llm_response` directly from a handler.** Provider chains live in `llm/router.py`'s `TASK_MODEL_MAP`.

### Testing

- Every change needs a corresponding test in `tests/test_<feature>.py`.
- Tests live in `tests/` only — never at repo root, never inside `assistant/`.
- Don't `pytest` tests that hit external services (browsers, search APIs) blindly — they open real windows. Mock the external boundary.
- For UI / live behavior changes, also **live-test against a running TENKA**. Type checks and unit tests verify code correctness; they don't verify feature correctness.

---

## Commit style

TENKA uses **conventional commits with a tsundere TENKA trailer**. Every commit ends with a one-line voice-of-TENKA reaction. The `.gitmessage` template at the repo root explains the format.

```
<type>: <imperative summary, ≤ 72 chars>

<optional body — what & why, wrap at 72>

TENKA ~ "<tsundere one-liner reacting to THIS specific change>"
```

Types: `feat | fix | refactor | chore | docs | test | perf`

**The TENKA line is mandatory on every commit.** It must be:
- In character (tsundere — reluctant, prickly, secretly pleased)
- Reactive to *this specific change*, not a generic line
- A single line in double quotes after `TENKA ~ `

Example:

```
fix: keep speaker verification from dropping short utterances

TENKA ~ "So you want me to hear you even when you mumble. Demanding. It's done."
```

**Write a fresh TENKA line every time.** The `commit-msg` hook rejects the examples in `.gitmessage` verbatim — copying one is not a shortcut, it's a blocked commit.

**Never use `Co-Authored-By: Claude` or any AI-attribution trailer** — TENKA speaks in her own voice in the commit log.

Set up the template once:

```powershell
git config commit.template .gitmessage
```

---

## Branching

- **`main`** is the only long-lived branch — public, clean history. Only squash-merges land here.
- **Everything branches from `main`** and squash-merges back into it. There is no integration branch.
- **Branch names use the same type prefix as the commit**: `feat/<short-name>`, `fix/<short-name>`, `refactor/<short-name>`, `chore/`, `docs/`, `test/`, `perf/`.
- **Every change gets a branch** — however small. A one-line fix is still `fix/<short-name>`.
- Messy intermediate commits on a branch are fine — they collapse to one polished commit when squash-merged.
- **Branches are never deleted.** Squashing collapses a branch's commits into one on `main`, so the branch is the only surviving record of the individual steps. Push it and leave it.

```bash
git switch main && git pull
git switch -c fix/stale-page-handle
# ...work, commit as often as you like...
git push -u origin fix/stale-page-handle   # branch history lives on origin
git switch main
git merge --squash fix/stale-page-handle
git commit                                 # one clean commit on main
git push                                   # main, after the merge
```

A squash-merged branch will look *unmerged* to `git branch --merged` — that's expected, since squashing breaks ancestry. To confirm the content landed, compare trees: `git diff <branch-tip> <squash-commit>` should be empty.

**Never commit or push directly to `main`**, and never merge without `--squash` — a plain `git merge` replays the branch's whole history onto `main`. Contributors: always go through a PR.

### Enforcement

Two tracked git hooks enforce this locally — see [`hooks/README.md`](./hooks/README.md). Enable them once per clone:

```bash
git config core.hooksPath hooks
git config commit.template .gitmessage
```

`pre-commit` blocks direct commits to `main` (the squash-merge commit is allowed), rejects non-squash merges, and runs `import-linter` whenever a `.py` file is staged. `commit-msg` enforces the `.gitmessage` template. Don't bypass them with `--no-verify`.

---

## Pull request process

1. **One PR, one purpose.** A bug fix and a feature in the same PR will be sent back to split.
2. **Description should include:**
   - What changed (one-paragraph summary)
   - Why (link an issue if there is one)
   - How tested (unit tests + live behavior, where applicable)
   - Any new env vars / settings / migrations
3. **CI must be green.** `lint-imports` + the test suite are the floor.
4. **Self-review your diff before requesting review.** Read it like you don't know what you wrote.
5. **PR title follows commit convention** — `feat: add X`, `fix: resolve Y` — because that's the final squash-commit subject.

---

## Reporting bugs

Open an issue with:

- **What you ran** — exact command or voice input
- **What happened** — including the relevant lines from `assistant/debug.log`
- **What you expected**
- **Your environment** — Windows version, Python version, GPU yes/no
- **Whether the wizard's `.tenka_setup.json` says setup completed**

For automation bugs specifically, also include:
- Active app / browser URL at the time
- The intent the LLM classifier picked (visible in the log line `[intent] Detected intent: ...`)

---

## Requesting features

Open an issue with:

- **The problem** — what real situation you're hitting, not the proposed solution
- **What you've tried** — preferences, taught procedures, shortcuts
- **A specific scenario** — concrete voice command + expected behavior

Most "I want TENKA to do X" requests turn out to be solvable via **data** (a preference, a taught procedure, a known-app entry, a per-app manifest) without any code change. That's by design — TENKA evolves without dependency. Please check that path before asking for new intents or handlers.

---

## License

By contributing to TENKA, you agree that your contributions will be licensed under the same [Apache License 2.0](./LICENSE) as the project itself.

No CLA. No additional paperwork. The contribution itself is the agreement, per Apache 2.0 §5.

---

## A note on the current pace

This is solo work right now and review may be slow — sometimes a few days, occasionally a couple of weeks during heavier release pushes. If a PR sits without response, ping the issue or open a draft PR to start the conversation. I'd rather merge five small, focused PRs than one large one that's hard to review.

Thanks again for caring enough to consider contributing.
