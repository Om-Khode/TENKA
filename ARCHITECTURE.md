# TENKA — Architecture (maintainers)

**Status:** current as of 2026-08-20, reconciled against commit `d2c23de` (milestone 6b, transports, live-tested end to end).

This is the **maintainer reference** — layering enforcement, tech debt, gotchas, and refactor targets. It is a working doc for development sessions in a public repo: describe rules here, never an unfixed security hole.

The **public** companion is [`TENKA_Architecture.md`](./TENKA_Architecture.md) (tracked in git). That doc explains what TENKA is and why it's shaped this way, for forkers and contributors. This doc assumes you've read it and goes deeper on the parts contributors don't need but maintainers do.

Rules of engagement for development sessions live in [`CLAUDE.md`](./CLAUDE.md).

---

## 1. What TENKA is

**T**ransformative **E**volving **N**eural **K**inetic **A**gent — a standalone Python voice agent for Windows. She listens, thinks, remembers, and acts on the desktop.

The name is the thesis: **she evolves without dependency.** Supporting a new app, service, or domain must not require code changes. TENKA discovers, learns, and adapts at runtime.

TENKA's own window is **the notch** (`io/overlay/`, a Qt Quick child process over a private stdin/stdout pipe, no port; `overlay_enabled` turns it off). The **Unity avatar is optional and not actively developed**: off by default (`unity_enabled`), it speaks the TCP protocol in `UNITY_PROTOCOL.md` (repo root). The upstream **Mate Engine** Unity project is the reference avatar, shipped and licensed separately. TENKA contains no Unity code. Nothing outside `assistant/` is part of TENKA's public surface.

| Port | Direction | Format | Purpose |
| --- | --- | --- | --- |
| 7777 | TENKA → frontend | length-prefixed JSON | expressions, animations, subtitles |
| 7778 | frontend → TENKA | length-prefixed JSON | listening triggers, chat input, clicks |
| 7780 | external → TENKA | HTTP | messaging-bridge adapter API |

Ports 7777/7778 open only with `unity_enabled` true (default false; a stored or env value wins). The notch never depends on the bridge: with it off, `NullBridge` drops avatar commands and the notch gets everything through `ui_bus` and `status`.

### Tech stack

| Layer | Technology |
| --- | --- |
| Language | Python 3.11.9 (asyncio-heavy, Windows-only) |
| LLM | Gemini (primary), Groq + Cerebras (cloud fallback), Ollama (local) |
| STT | faster-whisper or whisper.cpp |
| TTS | Kokoro + optional vocal post-processing (pitch shift, EQ, tremolo) |
| Wake word | openWakeWord (ONNX/TFLite) |
| Speaker verification | ECAPA-TDNN (SpeechBrain) |
| Storage | SQLite (single DB, current schema: v26) + FAISS |
| Browser automation | Drover browser extension (any browser) + Playwright (bundled Chromium) fallback |
| Native automation | Terminator (Rust/PyO3, Windows UI Automation tree) |
| Vision automation | pyautogui + LLM vision (fallback only) |

---

## 2. Core design principles

Load-bearing. Every architectural choice derives from these.

### 2.1 Generic over specific (THE-rule)

**No hardcoded app-specific rules or functions. All solutions must be generic and future-proof.**

If a user switches from Spotify to YouTube Music to a local player, TENKA adapts with **zero code changes**.

- ❌ `if app == "spotify": handle_spotify_play(...)`
- ❌ A module named `spotify_handler.py`
- ❌ A regex that mentions a brand name
- ✅ A generic `play_media(query, service=None)` dispatching by preference or runtime discovery
- ✅ A row in `core/known_apps.py`'s `KNOWN_APPS`
- ✅ A learned YAML manifest, or a user-taught procedure

**Behaviour is data; code is mechanism.** When a feature seems to need an app-specific branch, the answer is almost always: lift it into a data row, or fall through to a generic mechanism (browser DOM → native AT tree → vision agent).

New code is for new **mechanisms** — a new automation stack, a new memory format, a new provider. Never for a new app.

### 2.2 Regex-first before LLM

Anything reliably parsed structurally is parsed structurally. LLMs are for ambiguity, not for `(\d{1,2}):(\d{2})\s*(am|pm)`. Regex is free, deterministic, never rate-limited. See `regex_router.py`.

### 2.3 Code-level fixes over prompt-level

When behaviour is wrong, fix the code that *constructs* the prompt — not the prompt. Prompts drift; code is testable. Edit prompts only when the model fundamentally misunderstands the task and no input shaping helps.

### 2.4 The LLM never computes datetimes

All date math in Python (`core/datetime_utils.py`). Pass literal strings into prompts. LLMs hallucinate dates with high confidence; `datetime` does not.

### 2.5 Save API calls

Free-tier quotas are real and small. Cache, dedupe, and skip the LLM whenever a deterministic path exists. Vision calls are capped daily via `automation/vision_cap.py`.

### 2.6 Diagnostic over speculation

When a partial fix doesn't resolve the issue, don't iterate on guesses. Add INFO logs, re-run, read the log line by line, fix from evidence.

### 2.7 Quality over speed

Live-test before claiming "done". Type checks and unit tests verify code correctness, not feature correctness.

---

## 3. LLM provider strategy

**Gemini primary**, **Groq + Cerebras as defensive fallbacks**. The fallback chain exists so public forks stay functional without a Gemini key — degraded but usable.

| Provider | Role | Why |
| --- | --- | --- |
| **Gemini** | Primary (text + vision) | Unified API, generous free tier, Flash-Lite is the cheapest capable model. Handles vision without a separate provider. |
| **Groq** | Defensive fallback | Free tier is real and fast. Vision via `llama-4-scout` only (the only free vision model there). |
| **Cerebras** | Defensive fallback | Substantial free headroom for synthesis/default when Gemini and Groq are down. |
| **Ollama** | Local last resort | Offline survival. Quality drops, TENKA stays alive. |

**Excluded:** Together.ai (free tier removed), Cloudflare Workers AI for vision (quota too small).

### Task-to-model map

Authoritative source: `llm/router.py` → `TASK_MODEL_MAP`. Current shape:

| Task | Primary | Fallback chain |
| --- | --- | --- |
| `code_gen` | gemini-2.5-flash | groq kimi-k2 → llama-3.3-70b → qwen3-32b |
| `intent` | gemini-2.5-flash-lite | groq llama-3.1-8b-instant |
| `agent_plan` | gemini-2.5-flash | groq llama-3.3-70b-versatile |
| `personality_reflection` | gemini-2.5-flash | groq llama-3.3-70b-versatile |
| `agent_verify` | gemini-2.5-flash | groq llama-4-scout-17b |
| `small_talk` | gemini-2.5-flash | groq llama-3.3-70b-versatile |
| `synthesis` | gemini-2.5-flash-lite | cerebras gpt-oss-120b |
| `kg_extraction` | gemini-2.5-flash-lite | cerebras gpt-oss-120b → groq llama-3.1-8b-instant |
| `kg_followup` | gemini-2.5-flash-lite | cerebras gpt-oss-120b → groq llama-3.1-8b-instant |
| `default` | gemini-2.5-flash-lite | cerebras gpt-oss-120b |

**Flash vs Flash-Lite:** Flash (thinking disabled for speed) for tasks needing reasoning capacity — `code_gen`, `agent_plan`, `personality_reflection`, `small_talk`, `agent_verify`. Flash-Lite for `intent`, `synthesis`, `kg_*`, `default`.

**Vision bypasses `TASK_MODEL_MAP`** entirely — it uses a dedicated `get_vision_response()` in `llm/router.py` with its own provider chain. Don't look for a `"vision"` key in the map; there isn't one.

Deterministic tasks get `temperature=0`; creative tasks keep the 0.7 default.

### Dispatch discipline

All LLM calls go through `llm/contracts.py` task-shaped wrappers (`ask_for_intent`, `ask_for_plan`, `ask_for_synthesis`, …). **Handlers never call `llm.router.get_llm_response` directly.** Providers live in `llm/providers/` and self-register via `provider_registry`.

---

## 4. Layered architecture

```
core/  →  config  →  storage/, llm/  →  domain  →  automation/  →  actions/  →  main.py
```

`io/` sits parallel to domain. `io/api/` imports only `core/` and `config`; the rest of `io/` also reads `storage/`. None of it may import `actions/`, `brain/` or `main`.

```
┌──────────────────────────────────────────────────────────────┐
│  main.py — pipeline orchestrator (the only place that wires) │
└──────────────────────────────────────────────────────────────┘
       │
       ▼
┌─────────────┐   ┌──────────────┐   ┌────────────┐
│  actions/   │   │ automation/  │   │    io/     │
│  (handlers) │   │ (3 tiers +   │   │ (audio,TCP,│
│             │   │  manifests)  │   │  overlay)  │
└─────────────┘   └──────────────┘   └────────────┘
       │                  │                 │
       ▼                  ▼                 │
┌─────────────────────────────────┐         │
│ domain modules (top-level .py)  │         │
│ intent, policy, personality,    │         │
│ preferences, memory, knowledge_ │         │
│ graph, scheduler, telemetry     │         │
└─────────────────────────────────┘         │
       │                                    │
       ▼                                    │
┌──────────┐   ┌──────────┐                 │
│   llm/   │   │ storage/ │                 │
└──────────┘   └──────────┘                 │
       │           │                        │
       ▼           ▼                        ▼
┌───────────────────────────────────────────────┐
│            core/ + config (no deps)           │
└───────────────────────────────────────────────┘
```

### Pipeline (`main.py`)

```
audio / text input
    → shortcut check (zero-API trigger match)
    → regex router (structural fast paths, incl. manifest_dispatch)
    → speaker verification (listen toggle)
    → intent detection
    → pending-state handlers (multi-turn dialogs)
    → policy (allowed-intent gate)
    → action handler (actions/, via tool_registry)
        → optional: automation/ (manifest → browser → native → vision)
        → optional: llm/contracts (ask_for_*)
    → memory write + knowledge-graph extraction
    → personality event bumps
    → preference correction detection
    → TTS
```

ESC aborts at any point — `core/abort.py` holds the controller, `io/esc_monitor.py` is the key listener, and subscribers propagate the cancel.

---

## 5. Folder structure

Ten approved subpackages under `assistant/`. **Adding an eleventh requires explicit sign-off.**

```
assistant/
  main.py                    # Pipeline orchestrator. Only place that wires io/ to handlers.
  config.py                  # Static settings, INTENTS, intent system prompt, emotion profiles.
                             #   Single module, NOT a package. Never reads SQLite.

  core/                      # Cross-cutting utilities. Imports nothing else in the project.
    registry.py              #   RegistryBase[T] — generic thread-safe registry
    known_apps.py            #   KNOWN_APPS data table — THE-rule's primary extension point
    runtime_config.py        #   Three-tier setting resolution: DB → env → default
    abort.py                 #   AbortController + UserAborted — universal ESC abort
    asyncio_utils.py         #   call_maybe_async() and friends
    datetime_utils.py        #   Date parsing and math
    json_utils.py            #   extract_json_object / extract_json_array (+ truncation recovery)
    geolocation.py           #   Region resolution
    package_upgrade.py       #   Runtime dependency upgrades
    capabilities.py          #   Capability enum — what a device may ask for. §20.1
    intent_capabilities.py   #   intent → Capability table; unlisted intent defaults to EXECUTE
    principal.py             #   current_principal contextvar — who is driving the turn. §20.6

  llm/
    router.py                # get_llm_response + TASK_MODEL_MAP + get_vision_response
    contracts.py             # Task-shaped wrappers: ask_for_intent, ask_for_plan, …
    prompts.py               # System prompt templates
    providers/               # base, gemini, groq, cerebras, ollama — self-register on import

  storage/                   # Single SQLite connection + per-domain repos. 14 repos.
    db.py                    # Singleton, WAL mode, versioned migrations (current schema: v26)
    repos/                   # personality, preference, procedure, settings, shortcut, memory,
                             #   knowledge_graph, schedule, monitor, session, telemetry,
                             #   automation_cache, app_manifest_index

  io/                        # External boundaries. NEVER imports actions/ or main.py.
    unity_bridge.py          # Length-prefixed JSON over TCP (7777/7778)
    messaging_bridge.py      # HTTP server (7780)
    screen.py                # Screen capture (mss) + OCR (Windows reader, EasyOCR fallback)
    windows_ocr.py           # Read text with the OCR built into Windows
    camera.py                # Camera / face recognition interface
    chat_input.py            # Terminal chat input
    esc_monitor.py           # Universal abort key listener
    status_broadcaster.py    # Status phase fan-out (notch, Studio) + rotating detail labels
    audio/                   # stt, tts, wake_word, speaker_verify, streaming, sentence_buffer
    overlay/                 # The notch: ipc, __main__, host, bridge, secret_file, qml/. Hides over a full-screen window except while acting or a card waits. If Qt cannot start, says so and exits EXIT_UNAVAILABLE (no respawn).
    channels/                # Channel registry — adapters self-register
    adapters/                # whatsapp.py
    api/                     # Studio remote-control API. §20 covers this package in depth.
      app.py                 # create_app() — the one ASGI app, mounted on every listener
      server.py              # serve()/shutdown() — task lifecycle for the `local` listener
      listeners.py           # Fixed port map (one offset per policy) + current_listeners()
      policy.py              # ListenerPolicy / POLICIES + effective() — §20.2
      security.py            # HostGate, authenticate(), require_admin(), origin scoping
      vault.py                # TokenVault — device credentials; re-exports Capability
      raises.py              # RaiseStore — live ceiling-raise records — §20.4
      pairing.py, qr.py      # Pair-code mint/redeem, QR payload construction
      events.py               # Shared EventHub — the live /v1/events stream
      ui.py                   # Vendored Studio bundle serving + contract_hash()
      transports/             # Tunnel adapters — §20.5
        base.py                # TransportAdapter Protocol + TransportSession
        manager.py             # TransportManager — start/stop/teardown orchestration
        tailscale.py           # `tailnet` + `funnel` adapters — the only two registered
      routes/                  # One module per resource: devices, pairing, session, chat,
                               #   memory, files, settings, system, status, commands,
                               #   transports, listener (the one unauthenticated read — §20.8)

  automation/                # Automation tiers + shared layer.
    router.py                # Preference → URL regex → process → launch keyword → fallback
    manifest_dispatcher.py   # Learned per-app UI manifests — the "evolving" fast path
    manifest_runtime.py      # Singleton holder + Terminator adapter
    manifest_store.py        # YAML serde under ~/TENKA/manifests/
    manifest_schema.py       # Manifest shape + validation
    manifest_registry.py     # Manifest lookup
    manifest_primitives.py   # send-key / find-element / click primitives
    promoter.py              # Cold path: cluster successful caches → manifests
    healer.py                # Selector self-healing (fingerprint, then vision re-ground)
    at_fingerprint.py        # UI-tree fingerprint similarity
    step_cache.py            # Zero-cost automation step replay
    slot_extraction.py       # Extract parameters from goals
    vision_cap.py            # Daily vision-call cap counter
    recovery.py              # Shared recovery policy across tiers
    verification.py          # Shared verifier interface
    system_commands.py       # Safe shell / PowerShell execution
    native.py                # Terminator wrapper (Windows UI Automation tree)
    event_bus.py             # Event-driven monitor pump
    activity_watcher.py      # Typing-pause / window-switch triggers (§8)
    activity_policy.py       # Per-process off | local | cloud
    focus_reader.py          # Focused-control text, UI Automation
    event_sources/           # base, media (SMTC), window (WinEventHook)
    browser/                 # extension driver + Playwright: automation, drover, handle,
                             #   page_adapter, dom_query_vendor, dom, dom_executor,
                             #   dom_filler, dom_mapper, dom_orchestrator, dom_planner, setup
    vision/                  # Last-resort loop: agent, verifier, todo_classifier, _parsing
    web_intelligence/        # session: asks the Web Intelligence add-on about the one
                             #   watched tab, and checks every field of the answer;
                             #   gate: what of a found piece may reach a model unasked;
                             #   explain: search words, search, explanation (no tools)

  brain/                     # Coordination: turns, tasks, running plans.
    turn.py                  # The one place a turn's authority is installed
    plan_runner.py           # Runs plans; the planner only writes them
    task.py                  # What TENKA committed to doing, and what came of it
    task_store.py            # A task's life inside one turn
    authority.py             # On whose authority a task may still run
    affordance.py            # What she can do, as data
    selfknowledge.py         # What she knows about herself, read from live state
    world.py                 # What is going on around the user
    development.py           # What changed recently, read from git
    executor.py, resolver.py # Step running and lookup; not yet used in production

  actions/                   # Intent handlers. Self-register via @tool_registry.decorator().
    __init__.py              # Imports handler modules (triggers registration); dispatch at ~L262
    registry.py              # tool_registry = RegistryBase[Handler]("tool")
    responses.py             # Personality-consistent reply pool
    simple.py                # small_talk, unknown, get_time, create_note, open_browser,
                             #   hide/show_avatar, set/cancel_reminder
    da_handlers.py           # computer_task, read_screen, find_and_click, code_executor,
                             #   planner dispatch, browser_action / app_action routing
    web.py                   # web_search, browse_url
    file_ops.py              # file_task (sandbox-safe)
    camera.py                # camera_look, meet_face, recognize_face, forget_face
    voice.py                 # enroll_voice, forget_voice
    memory_search.py         # memory_query, store_memory, forget_memory
    recording.py             # start/stop/get/summarize_recording
    schedule.py              # manage_schedule (cron-style)
    monitors.py              # manage_monitor (event subscriptions)
    procedures.py            # manage_procedure
    shortcuts.py             # manage_shortcut
    teaching.py              # Interactive teaching sessions
    manifest_dispatch.py     # Synthetic handler for manifest-routed phrases
    pending_handlers.py      # Multi-turn confirmations (OAuth, device auth, destructive)
    browser_extension_setup.py # browser_extension_setup
    planner/                 # planner, executor, pseudo_tools

  code_executor/             # Sandboxed Python execution pipeline (§22)
                             #   orchestrator, routing, router_examples, templates, retry,
                             #   discovery, packages, prompts, _utils
                             #   runner, run_kinds, win_sandbox, win_acl, script_runtime,
                             #   shared_folders, facts, script_channel, tenka_host,
                             #   sandbox (static pre-scan only)

  personalities/             # Swappable bases: warm_honest (default), tsundere, minimal
    __init__.py              # PersonalityLoader
    sycophancy.py            # Zero-LLM sycophantic-opener filter

  models/                    # ONNX/TFLite wake-word models. Read-only at runtime.

  # Top-level domain modules — small, cohesive, no folder needed
  intent.py policy.py personality.py preferences.py memory.py knowledge.py
  knowledge_graph.py procedures.py procedure_executor.py reminders.py recording.py
  settings.py shortcuts.py pending.py proactive.py reflection.py regex_router.py
  slash_commands.py credentials.py oauth_helper.py faces.py file_manager.py
  service_registry.py session.py scheduler.py event_monitoring.py telemetry.py
  topic_tracker.py overlay_manager.py intent_scopes.py dev_harness.py

tests/                       # All tests here. None at repo root, none in assistant/.
scripts/                     # kg_check, kg_probe_cosine, kg_wipe, setup, signal_server
```

---

## 6. Automation tiers + manifest learning

The most distinctive piece of TENKA. Escalation is by cost.

| Tier | Mechanism | Vision cost | When |
| --- | --- | --- | --- |
| **0. manifest** | Learned YAML selector chain via `manifest_dispatcher` | 0 | App already learned |
| **1. `browser_action`** | Drover extension (any browser) + DOM; bundled Chromium fallback | 0 | Websites |
| **2. `app_action`** | Terminator (Windows UI Automation tree) | 0 | Native apps with good accessibility |
| **3. `computer_task`** | pyautogui + LLM vision loop | 3–10 calls | Last resort |

**Routing is zero-LLM-cost** (`automation/router.py`): preferences → URL regex → running process → launch keyword → app context → fallback. No regex anywhere mentions an app name.

### The learning loop (the "evolves" part)

When tier 2 successfully drives an app N times (configurable promotion gate), `promoter.py` clusters the cached steps into a YAML manifest under `~/TENKA/manifests/`. From then on the manifest dispatcher is the fast path for that app — zero LLM, zero vision.

Manifests self-heal via `healer.py`:
1. **Tier-1 heal** — UI-tree fingerprint similarity (`at_fingerprint.py`).
2. **Tier-2 heal** — on miss, LLM-vision re-ground, then re-resolve a stable selector.

When manifests don't cover the goal or the dispatcher escalates, control falls through to `computer_task`. The user still gets a result.

`manifest_dispatch` is a **synthetic intent** — fired by `regex_router.py`, not produced by the intent LLM. It appears in `config.INTENTS` so the policy gate accepts it.

---

## 7. Knowledge graph

TENKA's memory is more than vector similarity. `knowledge_graph.py` + `storage/repos/knowledge_graph.py` hold:

- **Entities** — people, places, things mentioned in conversation
- **Facts** — typed assertions ("X is my brother", "Y costs $50")
- **Relationships** — typed edges between entities
- **Commitments** — promises with optional due times
- **Temporal grounding** — `event_at` (when the fact's event happened) and `invalid_at` (when it stopped being true), both nullable; legacy facts have neither
- **Provenance** — which turn asserted each fact, preserved for audit

Retrieval is **hybrid** (FAISS semantic + SQLite FTS5, fused with RRF) and **multi-hop** (chain-of-thought expansion, iteration-capped so cost is bounded).

Extraction runs after every meaningful turn, gated by noise filters (path/URL-shaped entities and low-confidence extractions are dropped) so trivial turns don't burn quota. Contradiction handling is structural: a new fact that conflicts with an old one **invalidates** the old rather than overwriting it.

Schema history: `event_at` + `invalid_at` landed in **v16**; provenance in **v17**;
`kg_commitments` in **v18**; a facts/conversations FTS trigger fix in **v19**; the
`security_skip` marker (§20.7) in **v20**; who installed anything that runs later in
**v21**; tasks in **v22**; telemetry columns in **v23**–**v25**; the `page_derived` marker
(§20.6b) in **v26**. Migrations are sequential in `storage/db.py` — `_migrate_v1` …
`_migrate_v26`.

Helper scripts: `scripts/kg_check.py`, `scripts/kg_probe_cosine.py`, `scripts/kg_wipe.py`.

---

## 8. Scheduling, monitors, and events

Two distinct mechanisms, easy to confuse:

| | `manage_schedule` | `manage_monitor` |
| --- | --- | --- |
| Trigger | **Time-based** (cron-style) | **Event-driven** |
| Example | "every morning search AI news" | "skip Japanese songs", "notify me when…" |
| Backing | `scheduler.py` + `repos/schedule.py` | `event_monitoring.py` + `repos/monitor.py` |
| Source | Timer | `automation/event_bus.py` ← `event_sources/` |

`set_reminder` is a third thing: a **one-time** alert, not recurring.

Event sources self-register into `source_registry`: `media.py` (SMTC media-change) and `window.py` (WinEventHook focus/title).

### Activity awareness (off by default)

A silent, in-memory summary of what you are doing, shown by `/activity`. It never speaks
first and nothing about it is written to disk.

- **Triggers:** a pause after typing, or a window switch. Keys are counted, never read;
  synthesised input is ignored. No timer calls a model,
  at most one call per gap, and unchanged text is not sent again.
- **Read:** `automation/focus_reader.py` reads the focused control only (UI Automation),
  nothing from password fields.
- **Policy:** `activity_app_policies` maps a process name to `off`, `local` (default) or
  `cloud`. Both the field's process and the window's must allow it; the stricter wins.
  There is no fallback from `local` to a cloud model.
- **Local only:** `activity_*` settings cannot be changed from Studio.
- `brain/world.py` `snapshot()` returns the summary or `None`.

---

## 9. Registry system

All pluggable components self-register via `RegistryBase[T]` from `core/registry.py`. New component = one file + one `register()` call. No central file edits.

| Registry | Location | Type | Components |
| --- | --- | --- | --- |
| `tool_registry` | `actions/registry.py` | Handler | Intent handlers |
| `provider_registry` | `llm/providers/__init__.py` | Provider | Gemini, Groq, Cerebras, Ollama |
| `channel_registry` | `io/channels/__init__.py` | Channel | WhatsApp (+ future) |
| `source_registry` | `automation/event_sources/__init__.py` | EventSource | SMTC media, Window events |

```python
# Example: adding a Telegram adapter — io/adapters/telegram.py
from ..channels import channel_registry

class TelegramAdapter:
    name = "telegram"
    async def send(self, message, recipient=None): ...
    async def start(self): ...
    async def stop(self): ...
    def execute(self, action, params): ...

channel_registry.register("telegram", TelegramAdapter())
# Done. No other files need editing.
```

---

## 10. Intents

`config.INTENTS` is the single source of truth (41 intents). `ALLOWED_INTENTS = set(INTENTS)` is the policy whitelist — anything not listed is denied.

```
small_talk, unknown, create_note, open_browser, get_time, computer_task, read_screen,
find_and_click, code_executor, memory_query, start_recording, stop_recording,
get_recording, summarize_recording, web_search, browse_url, file_task, set_reminder,
cancel_reminder, hide_avatar, show_avatar, meet_face, recognize_face, forget_face,
camera_look, planner, manage_shortcut, manage_procedure, manage_schedule,
manage_monitor, manage_backup, enroll_voice, forget_voice, browser_extension_setup,
browser_tabs, web_intelligence, store_memory, forget_memory, shutdown,
manifest_dispatch, self_knowledge
```

Two additional handlers are registered but are **internal routing targets**, not user-facing intents, and correctly absent from `INTENTS`: `browser_action`, `app_action` (dispatched by `automation/router.py`).

The intent system prompt lives in `config.py` alongside the list. It carries 13 numbered priority rules and a few-shot block — keep the catalogue, the rules, and `INTENTS` in sync when adding an intent.

---

## 11. Layering and import boundaries

```
core/        ← imports nothing else in the project
config       ← may import core/                      (config.py — single module)
storage/     ← may import core/, config
llm/         ← may import core/, config
domain       ← may import core/, config, storage/, llm/
automation/  ← may import core/, config, storage/, llm/, domain
io/          ← may import core/, config, storage/ (io/api/: no storage/)  ←  NEVER actions/, brain/ or main.py
actions/     ← may import everything except main.py
main.py      ← may import everything (the only wirer)
```

### Hard rules

1. **`config.py` cannot read SQLite.** Static values only. Runtime state resolves lazily through `core/runtime_config.py` (`get_db()`), or via `llm/contracts.py` / repos.
2. **`io/` cannot import `actions/` or `main.py`.** Bridges and audio push events; they never call handlers.
3. **`storage/` exposes repos, not raw connections.** All 14 repos share one `Database` from `storage/db.py`. Never open a second SQLite connection.
4. **No circular imports.** If two modules need each other, one is in the wrong layer.

### Enforcement

`import-linter`, configured in `pyproject.toml` with 9 import contracts, all *forbidden*
ones:

1. `assistant.io` ↛ `assistant.actions`
2. `assistant.io` ↛ `assistant.main`
3. `assistant.io` ↛ `assistant.brain`
4. `assistant.io.overlay` ↛ `assistant.actions`, `assistant.automation`
5. `assistant.io.api` ↛ `storage`, `actions`, `automation`, `llm`, `main`
6. `assistant.config` ↛ `assistant.storage`
7. `assistant.brain` ↛ `assistant.io` (direct imports only)
8. `assistant.brain` ↛ `assistant.main`
9. `assistant.automation` ↛ `assistant.actions`, `assistant.brain` (direct imports only)

Run `lint-imports` before committing; the pre-commit hook runs it automatically.

### Known debt: the `ignore_imports` list

Contract 3 carries a **2-entry `ignore_imports` allowlist**. `config.py` itself never imports storage — the violations are transitive, reached through lazy function-level imports. Two root causes, both tracked in §14:

1. `core/runtime_config.py` uses function-level lazy storage imports.
2. Domain facades (`personality`, `preferences`, `memory`, `reminders`, `shortcuts`, `settings`, `procedures`, `proactive`) import storage at module top level and are lazy-imported by `llm/prompts.py`, which `config` re-exports for backward compatibility.

**Do not add entries to this list.** If a new import needs an exemption, the layering is wrong.

---

## 12. Conventions

### Files

- `snake_case.py`. Singular for modules (`intent.py`), plural only for collection folders (`actions/`, `repos/`).
- One responsibility per file. Past ~600 LOC, or two clearly different concerns, split it.
- Tests mirror source: `tests/test_<feature>.py`. Never at repo root, never inside `assistant/`.
- Section dividers in source: `# ─── Name ────` (box-drawing characters, not ASCII hyphens).

### Functions

- Module-private: leading underscore.
- Tool handlers: **`handle_<intent_name>`**, self-registered via `@tool_registry.decorator("intent")`. Registry keys equal intent strings exactly. Pending-state handlers: `handle_pending_<state>`. No `_tool_*`, no `_handle_*` — the prefixes were unified.
- LLM task wrappers: `ask_for_<task>` in `llm/contracts.py`.

### Where logic lives

| Concern | Lives in |
| --- | --- |
| Pipeline composition | `main.py` only |
| Per-intent handler | `actions/` (grouped by concern, not one file per intent) |
| Cross-intent reasoning | `intent.py`, `policy.py` |
| Trait math, preference learning | `personality.py`, `preferences.py` |
| Screen automation | `automation/` |
| LLM prompt construction | `llm/contracts.py`, `llm/prompts.py` |
| Persistence | `storage/repos/` |
| External I/O | `io/` |

### Commits

Conventional commits, lowercase imperative after the type prefix: `feat: add X`, `fix: resolve Y`, `refactor: improve Z`. Types: `feat | fix | refactor | chore | docs | test | perf`.

Every commit must carry the mandatory `TENKA ~ "<tsundere one-liner>"` trailer from `.gitmessage`, reacting to that specific change.

Branching and merge policy — never commit to `main`, always branch, always squash-merge — is in [`CLAUDE.md`](./CLAUDE.md) § Git workflow, enforced by the tracked hooks in [`hooks/`](./hooks/README.md).

### Tests

Integration tests use **real SQLite in tmp dirs** — mocked DBs have masked migration failures here before. Mocking is fine for unit tests, never for the multi-step automation stacks.

---

## 13. Anti-patterns

### THE-rule violations

- **App-specific branches.** No `if app == "spotify"`, no `_handle_youtube(...)`, no `spotify.py`.
- **App-specific regexes.** A regex naming a brand is wrong. Match the *shape* of the phrase, not the brand.
- **Silently special-casing one provider.** If one service needs a `market` param and another doesn't, that's a per-service config row, not handler code.
- **A new module per new app.** New code is for new mechanisms only.

### Project-specific

- **Module-level `from ..io.audio import tts` inside `actions/`.** TTS imports go *inside* handler functions. See §15.
- **Letting the LLM compute datetimes.**
- **Examples in step-planning prompts that match test cases.** Examples teach patterns; a matching example makes the test prove nothing. Same *shape*, different content.
- **Schema-less on-disk markers.** Every cache/setup marker carries `version: N`. Bump on contract changes; reject older markers and force re-setup.
- **Substituting user-pinned values.** An explicit value in a goal ("mobile as 99999") is a hard constraint. If the form rejects it, bail with a summary — never silently substitute.
- **Long TTS error strings.** Keep spoken messages under ~120 chars, no paths, no error codes.

### Generic

- Opening a second SQLite connection → use `storage/db.py`.
- Calling `llm.router.get_llm_response` from a handler → use `llm/contracts.py`.
- Adding a `_pending_*` global → use `PendingState` in `pending.py`.
- Inline JSON-extract regex → use `core.json_utils`.
- Registering a handler without `@tool_registry.decorator(...)`.
- `io/` calling action handlers → push events through the queue.
- `asyncio.get_event_loop()` → use `asyncio.get_running_loop()` or `asyncio.run()`.

---

## 14. Adding a feature — the decision order

Ask in this order. The bias is strongly toward 1–5; the architecture is shaped to make 6 rare.

1. **A preference?** `/set <key> <value>` or a preference repo row.
2. **A taught procedure?** Walk TENKA through it once; the recipe becomes data.
3. **A `KNOWN_APPS` row?** One row in `core/known_apps.py`.
4. **A YAML manifest?** Hand-write at `~/TENKA/manifests/<app>.yaml` (schema in `automation/manifest_schema.py`), or let the promoter learn it.
5. **A new event source / channel / provider?** Drop a file in `event_sources/`, `io/adapters/`, or `llm/providers/`. Self-register. No central edits.
6. **A new intent** — only if none of the above fit:
   - Find the closest existing handler in `actions/` and match its shape.
   - Append to `config.INTENTS` **and** the intent system prompt's catalogue.
   - Write `handle_<name>` with `@tool_registry.decorator("<name>")`.
   - Add a `regex_router.py` fast path if the phrasing is structural.
   - Reuse: `file_manager.py` for paths, `llm.contracts.ask_for_*` for LLM, `core.json_utils` for JSON, `PendingState` for follow-up dialogs, `from ..io.audio import tts` *inside* the function.
   - Persist via an existing `storage/repos/` module.
   - List it in `TENKA_Capabilities.md`.
   - Add `tests/test_<feature>.py`.
   - Run `lint-imports`.

**Deterministic before model.** TENKA should not need intelligence to operate a button when
Windows already exposes a deterministic API for that button. The model is for ambiguity,
reasoning and planning; a step an API can do takes the shortest reliable path.

- Call the API directly; let the model at most *choose* which call, never perform it.
- The reply is built from what the API returned. A model does not rewrite it.
- When the API cannot see the target (no media session, no accessibility node), fall through to
  the next tier and log that it did. Never claim a success it cannot see.
- A generic mechanism is not an app special-case: SMTC works for any player, so THE rule holds.

Worked example: a plain "pause this video" went to the vision loop, took about 35 s and ended in a
false failure, although the video had paused on the first click. It now goes to
`media_control.transport()` through `handle_code_executor`'s fast path: milliseconds, no model, and a
reply taken from what Windows reported. `regex_router.transport_command` is the single definition of
a transport phrase and claims too little on purpose.

---

## 15. Gotchas

- **`tts` imports go inside handler functions**, as `from ..io.audio import tts`. Historically this was a cycle in a legacy flat `actions.py`; that file is gone, but the deferred-import convention is still what the codebase does everywhere (`da_handlers.py`, `pending_handlers.py`). Follow it.
- **Groq's 8b intent router ignores system prompts.** Intent's *primary* is now Gemini Flash-Lite, so this only bites on the Groq fallback path. Critical hints still go in the user message with an `IMPORTANT:` prefix.
- **`core/runtime_config.py` lazily reads SQLite** via `get_db()`. `config.py` itself never imports `sqlite3` or `storage`.
- **DB path:** `~/TENKA/memory/tenka.db`, initialized in `main.py` via `init_db(config.SANDBOX_DIR / "memory" / "tenka.db")`. `SANDBOX_DIR = Path.home() / "TENKA"`. A legacy `assistant_memory.db` beside it is auto-migrated once.
- **The memory repo** keeps its own FAISS index + ID-map files alongside the SQLite DB.
- **Terminator SDK (PyO3) is sync.** Wrap in `asyncio.to_thread()` for async callers. `Locator.get_text()` only works on resolved element chains, not intermediate `Locator` objects.
- **Playwright is not thread-safe.** All Playwright calls on the same event loop.
- **SpeechBrain on Windows:** symlinks fail. Monkey-patch `os.symlink` → `shutil.copy2` during model load, or use the HF cache path as `savedir`.
- **Region matters.** Some service APIs return null without a `market`/`region` param. Pass region as generic config, never a hardcoded country code.
- **GPU is a GTX 1650.** Kokoro TTS is comfortable; real-time RVC is not — don't propose it.
- **Frontend RAM budget is tight** — Unity runs alongside browser, IDE, and games.

---

## 16. Known structural debt

Not blocking, but address when working in these areas.

### Oversized modules (all grew since last measured)

| File | Lines | Note |
| --- | --- | --- |
| `automation/vision/agent.py` | 3282 | Task state, ESC monitoring, OCR localization, mouse/keyboard, clipboard, main loop |
| `main.py` | 4721 | Was 1211 — still growing |
| `automation/router.py` | 2211 | Was 1206 — grew |
| `io/api/transports/manager.py` | ~1400 | New in 6b. Start/stop/teardown orchestration for two tunnel adapters (`tailnet`, `funnel` — a third, `quick`, shipped and was removed in the same milestone), plus three near-identical cancellation helpers (`_settle_uncancellably`, `_await_uncancellably`, `_wait_uncancellably`) that exist because a plain `asyncio.shield` only survives one caller cancellation. Flagged by 6b's own adversarial round as correct in every part and hard to reason about as a unit — four fix rounds, each fixing a concurrency case the previous round didn't enumerate. See §20.5 and [KI-21](./TENKA_Known_Issues.md#ki-21). |

Proposed splits (**none have landed**):

- `vision/agent.py` → `task_state.py`, `abort_monitor.py`, `vision_localization.py`, `vision_actions.py`, `agent.py` (loop only)
- `main.py` → `pipeline.py`, `listeners.py`, `context_builders.py`, `server_lifecycle.py`, thin `main.py`
- `automation/router.py` → `routing_detection.py`, `browser_router.py`, `native_router.py`, thin `router.py`
- `transports/manager.py` → not yet proposed in detail; a first cut would separate the three cancellation helpers into their own module from the start/stop/teardown orchestration, since the former is generic asyncio hygiene and the latter is where the transport-specific bookkeeping lives.

### Relocate `core/runtime_config.py`

It imports `storage` (function-level) for three-tier setting resolution, violating "core imports nothing". Move it to the domain layer, then add an import-linter contract enforcing `core/` isolation. Two `ignore_imports` entries disappear with it.

### Open known issues

Tracked only in [`TENKA_Known_Issues.md`](./TENKA_Known_Issues.md). No copy is kept
here: the one that was went stale.

---

## 17. Glossary

Tags appear throughout source comments. The original design docs they referenced (`MateEngineX_*`, `AR-1_*`, `TP-1_*`, `REFACTOR_PLAYBOOK.md`) **no longer exist** — these definitions are now the canonical record.

| Tag | Meaning |
| --- | --- |
| **TENKA** | Transformative Evolving Neural Kinetic Agent. The Python brain. |
| **THE-rule** | No app-specific code. §2.1. Non-negotiable. |
| **Manifest** | Learned YAML under `~/TENKA/manifests/` describing how to drive an app via UI Automation. |
| **Promoter** | Cold-path job clustering cached automation steps into manifests. |
| **Healer** | Recovers broken selectors via fingerprint similarity, then vision re-grounding. |
| **DA-1 / DA-2** | Desktop Automation tier 1 (vision loop) / tier 2. |
| **PV-N** | Preference Vault revisions (store + corrections). PV-5 = current. |
| **SV-1d** | Speaker Verification listen toggle, revision d. |
| **PE-1g** | Plan-and-Execute orchestration revision. |
| **AR-1** | Adaptive Recovery — cross-stack recovery policy (`automation/recovery.py`). |
| **TP-1** | Teachable Procedures — multi-step user-taught flows. |
| **VL-1** | Verification Layer — runtime verifier abstraction (`automation/verification.py`). |
| **CE-N** | Code Executor revisions. |
| **WA-2** | WhatsApp adapter / messaging-bridge revisions. |
| **RG-1** | Registry refactor — `RegistryBase[T]`, replaced hand-maintained dicts like `_TOOLS`. |
| **Drover** | The browser extension and its wire protocol (separate repo, host-agnostic). Drives whichever browser the user already has open, over a loopback WebSocket, in their signed-in profile. Replaced the CDP tier, which was Chromium-only and needed `--remote-debugging-port`. |
| **`PageAdapter`** | The seam the DOM tier runs against: three page members and nine locator methods. Playwright and Drover each satisfy it; nothing above it knows which. |
| **DOM mode** | Form-fill via DOM selectors, zero vision calls. |
| **Pending state** | Multi-turn dialog state with payload + timestamp + timeout. Subclass `PendingState`. |
| **Shortcut** | User-defined trigger phrase → intent + params, bypassing the LLM. |
| **Voiceprint** | ECAPA-TDNN embedding for speaker verification. |
| **Pinned value** | A user-supplied value in a goal that must never be silently substituted. |
| **KI-N** | Numbered entries in `TENKA_Known_Issues.md`. |
| **Capability** | What a device credential may ask for (`core/capabilities.py`). Granted per device, never implied. §20.1. |
| **Listener / `ListenerPolicy`** | One of `local`/`tailnet`/`funnel`; what the *transport* is trusted to carry, independent of a device's own grants. A fourth, `quick` (Cloudflare), shipped and was removed in the same milestone — §20.5. §20.2. |
| **Ceiling** | A `ListenerPolicy`'s hard cap — `effective()` intersects a device's grants with it and can only narrow. |
| **Raise / `raisable`** | A live, expiring, device-scoped widening of the transport side of `effective()`'s intersection, bounded by the fixed `raisable` literal on that policy. Only `tailnet` has a non-empty one. §20.4. |
| **Transport adapter** | A self-registering module under `io/api/transports/` declaring one tunnel provider's argv, hostname recognition, preflight and stop. §20.5. |
| **Principal** | Who is driving a turn (`core/principal.py`'s `current_principal`), as distinct from what they may do (`current_grants`). §20.6, KI-13. |

---

## 18. Where data lives

| Path | Purpose | Lifetime |
| --- | --- | --- |
| Repo root | Code, config templates, `.gitmessage`, `LICENSE`, docs | Tracked in git |
| `.env` | Local secrets — keys, region, model overrides | gitignored, per-machine |
| `.tenka_setup.json` | Setup wizard progress marker (schema-versioned) | gitignored, per-machine |
| `CLAUDE.md`, `ARCHITECTURE.md` | Development-session docs | Tracked in git |
| `~/TENKA/memory/tenka.db` | Single SQLite — facts, KG, settings, schedules, monitors, manifest index, automation cache | Persistent |
| `~/TENKA/memory/*.faiss` + `*.idmap.json` | FAISS indexes | Persistent |
| `~/TENKA/memory/voiceprint.npz` | Speaker enrollment | Persistent |
| `~/TENKA/manifests/` | Learned per-app UI manifests (YAML) | Persistent |
| `~/TENKA/Notes/` | `create_note` output (Markdown) | Persistent |
| `~/TENKA/Sessions/` | Session transcripts | Persistent |
| `~/TENKA/browser-cache/` | Playwright Chromium | Persistent |

Everything under `~/TENKA/` is safe to delete to start over.

---

## 19. Repo docs

**Public (tracked):**
- [`README.md`](./README.md) — what TENKA is, quickstart, headline capabilities
- [`TENKA_Architecture.md`](./TENKA_Architecture.md) — public architecture overview
- [`TENKA_Capabilities.md`](./TENKA_Capabilities.md) — full intent catalogue
- [`TENKA_Known_Issues.md`](./TENKA_Known_Issues.md) — current punch list
- [`SETUP.md`](./SETUP.md) — install walkthrough + troubleshooting
- [`CONFIGURATION.md`](./CONFIGURATION.md) — every runtime knob
- [`CONTRIBUTING.md`](./CONTRIBUTING.md) — how to change code without breaking things

**For development sessions (tracked):**
- [`CLAUDE.md`](./CLAUDE.md) — development-session operating rules
- `ARCHITECTURE.md` — this file

---

## 20. Remote access — capabilities, listeners, and transports

Milestone **5a** introduced the Studio remote-control API (`io/api/`) as a loopback-only
daemon (`docs/superpowers/plans/2026-08-08-milestone5a-tenka-daemon.md`). **6a** added
pairing, capability ceilings, and serving Studio from the daemon on top of it — 6a.5's own
spec records that as 6a's contribution. 6a.5 then built the `Capability` model that gates
what a device may do through it.
6b opened three more sockets so that API is reachable off-machine — one, `quick`, was
removed in the same milestone (§20.5), leaving two, `tailnet` and `funnel` — and this
section is where all of it now lives, because none of it was documented here before.

### 20.1 Capabilities — what a device may ask for

`core/capabilities.py`'s `Capability` enum (`OBSERVE`, `RECALL`, `CHAT_SEND`, `SCREEN`,
`FILES`, `SYSTEM_CONTROL`, `EXECUTE`) is what a device's credential carries. It lives in
`core/`, not `io/api/vault.py` where it originated, because `actions/__init__.py` — the
single dispatch choke point — has to compare a turn's grants against the intent's
required capability, and `actions/ → io/api/` is not a legal edge; `actions/ → core/`
already is. `vault.py` re-exports the name so existing call sites are unchanged.

`core/intent_capabilities.py` maps each intent to the capability it needs.
**An intent absent from that table defaults to `EXECUTE`** — the strictest gate — so a
new intent works locally and is refused over every transport until someone classifies it
deliberately. This is enforced at exactly two sites, both load-bearing: `actions/__init__.py`
immediately before `tool_registry.get(intent)`, and every pre-dispatch branch in `main.py`
that can produce an effect and return before reaching dispatch (guarded by
`actions.capability_refusal()`; `test_6a5_predispatch_gate.py` AST-walks the region and
fails on any new unguarded `return`).

### 20.2 Listener topology — one app, many sockets

One ASGI application (`create_app()` in `io/api/app.py`); one `uvicorn.Server` per
listener, each serving a pre-bound socket (`Server.serve(sockets=[sock])`); one shared
`app.state.listener_policies: dict[int, str]` mapping the accepting port to a policy
name. Three listeners, all binding `127.0.0.1` — separation is by **port only, never by
host or peer address**, because a tunnel and a truly local caller are otherwise
indistinguishable (`policy.py`'s module docstring argues this at length: the client
address and the `Host` header are both attacker-influenced and were rejected). A fourth,
`quick` (a Cloudflare tunnel), shipped in 6b and was removed in the same milestone —
§20.5 has the full argument.

`io/api/policy.py`'s `ListenerPolicy` is what a transport is trusted to carry,
independent of what a device was issued; `effective()` intersects the two and can only
narrow:

```
effective(device_grants, policy, raised=frozenset()) ->
    device_grants & (policy.ceiling | (policy.raisable & raised))
```

| Listener | Port | Reachable by | Admin / bearer | Ceiling | Raisable | Pairable |
| --- | --- | --- | --- | --- | --- | --- |
| `local` | `STUDIO_API_PORT` (+0) | processes on this machine | yes / yes | all seven | — (already holds everything) | yes |
| `tailnet` | +1 | devices on the operator's tailnet | no / no | OBSERVE RECALL CHAT_SEND SCREEN FILES | **EXECUTE, SYSTEM_CONTROL** | yes |
| `funnel` | +2 | anyone with the URL (tailnet-terminated TLS) | no / no | same five as `tailnet` | nothing | yes |

A fourth listener, `quick` (offset +3, Cloudflare-terminated), held an OBSERVE-only
ceiling through 6b and was removed in the same milestone rather than narrowed further —
§20.5 has the full argument for why repair was never on the table.

Every ceiling, every `raisable` set, and `pairable` are **explicit literals** in
`POLICIES` — never `frozenset(Capability)`, never a subtraction. Two sites had the
derived spelling once and both silently widened when `EXECUTE` joined the enum; a test
(`I4`) pins the literal form for all three fields on all three policies. `pairable`
is the newest of the three: it replaced a hardcoded `policy.name == "quick"` check
(§20.5) for the identical reason `ceiling` and `raisable` are literals — a transport
added later must *declare* whether a credential may ever be minted over it, never
inherit "yes" by omission. `local` is spelled out in full even though it holds
everything today, so a reader compares all three the same way.

### 20.3 Fixed ports, and KI-17

`io/api/listeners.py` declares the port map as data — fixed offsets from
`config.STUDIO_API_PORT`, not kernel-assigned, because the operator's persisted
`tailscale serve --bg` configuration must survive a reboot. Fixed ports reopen the
landmine [KI-17](./TENKA_Known_Issues.md#ki-17) documents in full: a tunnel pointed at
the *existing* Studio port inherits `POLICIES["local"]` in its entirety. **Closed**, by
three independent layers — TENKA builds every tunnel's argv from the registry, a
preflight reconciliation refuses a conflicting pre-existing `tailscale serve` mapping,
and (load-bearing) the `local` listener's `HostGate` accepts loopback `Host` names only,
so a tunnelled request landing on the local port is refused 421 before authentication.
Read `TENKA_Known_Issues.md`'s KI-17 entry before touching any of `policy.py`,
`listeners.py`, `security.py`'s `HostGate`, or anything under `transports/` — the stated
gap (`cloudflared --http-host-header`) and two further recorded gaps
([KI-19](./TENKA_Known_Issues.md#ki-19), [KI-20](./TENKA_Known_Issues.md#ki-20)) live
there too.

### 20.4 The ceiling raise

A ceiling is a hard cap — `effective()` is an intersection, so it cannot be satisfied by
*granting* a device more. A raise instead widens the transport side of that intersection,
within a second, fixed literal: `ListenerPolicy.raisable`. Only `tailnet` has a non-empty
one (`{EXECUTE, SYSTEM_CONTROL}`), because it is the only transport gated by a second,
independent credential (a Tailscale login) before a TENKA device credential is even
presented.

**Redemption narrows to `ceiling | raisable`, not to the bare `ceiling` — a live-test
finding, and a load-bearing one.** `pair_device` (`routes/pairing.py`) used to narrow a
redeemed code with `effective(code.grants, policy)` at issue time, discarding anything
outside `policy.ceiling` from the device's own issued grants *permanently*. Composed with
the raise rule above — a raise widens only the transport side, never the device side, and
so can never hand a device a capability it was not issued — the two mechanisms cancelled
each other: no device paired over `tailnet` could ever hold `EXECUTE` in its stored grants,
so `raisable = {EXECUTE, SYSTEM_CONTROL}` was unreachable configuration and the entire raise
mechanism was dead on arrival. Both halves were individually correct and individually
reviewed; only pairing a real phone and ticking the box surfaced the composition. Fixed by
narrowing at redemption to `ceiling | raisable` instead —
`effective(pair_code.grants, policy, raised=policy.raisable)` — so a code redeemed over a
raisable transport keeps whatever of its issued grants that transport could *ever* carry
under a raise, while per-request narrowing in `authenticate()` is untouched: a tailnet
device holding `EXECUTE` in its stored grants is still refused it on every ordinary request
until a live raise makes it effective. `funnel` is unaffected (empty `raisable`); the
removed `quick` refused pairing outright regardless.

`io/api/raises.py`'s `RaiseStore` holds the live record: in-memory only, keyed on
`(device_id, policy_name)`, expiring on `time.monotonic()` (immune to a wall-clock change
and to laptop sleep), never serialised. Dropped on expiry-on-read, explicit revoke, device
revocation, `vault.reset()` (the kill switch), and the listener for that policy stopping.
Duration is caller-set in minutes, clamped to a 7-day hard cap.

`POST /v1/devices/{id}/raise` and `DELETE /v1/devices/{id}/raise` sit behind
`require_admin(Capability.SYSTEM_CONTROL)` — loopback-only, so **a raise is minted at the
keyboard, always**; there is no remote-initiated raise and no confirmation flow for a
remote device to hijack. See [KI-18](./TENKA_Known_Issues.md#ki-18) for why that admin
gate is not yet isolated by any test from the capability check beside it, and
[KI-22](./TENKA_Known_Issues.md#ki-22) for what the audit trail on a raised request does
and does not distinguish.

### 20.5 Transports as adapters

New package `io/api/transports/`, one module per provider (`tailscale.py` registers both
`tailnet` and `funnel`), self-registering into `transport_registry` on import — the same
shape `llm/providers/` and `tool_registry` use. A new provider is a new module and one
added import line in `transports/__init__.py`; there is no transport-specific branching
anywhere outside the package.

A third registered transport, `quick` (`cloudflare.py`, a Cloudflare quick tunnel),
shipped in 6b and was **removed** in the same milestone — not narrowed, deleted, module
and all. The chain: pairing over it was refused outright (Cloudflare terminates TLS and
would read the pair code and the resulting `Set-Cookie` alike), `allow_bearer=False`
meant a cookie was the only other door, and cookies are host-scoped — `*.trycloudflare.com`
is a different host from `127.0.0.1` and from `*.ts.net`, so no cookie minted anywhere
else was ever sent there. **No device could ever authenticate over `quick` at all**, so
its `OBSERVE` ceiling was decoration: every route it served demanded a capability nothing
could present, and its one permanently reachable surface was the static landing page —
which this project's public demo (`tenka-studio.vercel.app`) already serves better,
without a live tunnel into the machine. This is the third instance of the same milestone
pattern as the raise (§20.4) and the raise countdown (KI-22): components correct in
isolation, composition dead. `cloudflared` is no longer a TENKA dependency; it survives as
the test tool for KI-17's hand check (§20.3), and is arguably a better one for it — the
tunnel it drives is one TENKA never launched, knows nothing about, and cannot reconcile
against, which is exactly the KI-17 threat model. The hardcoded `policy.name == "quick"`
check this removal exposed (`pairing_denied_by_transport`) went with it, replaced by the
explicit `pairable: bool` literal described in §20.2.

`transports/base.py`'s `TransportAdapter` Protocol is the whole contract: `command(port)`
(the argv to spawn, built from registry data only — no caller-supplied string ever
reaches it), `hostname_from(line)` (recognise this provider's own public hostname in
process output), `preflight(port)` (KI-17 layer 2, or `None` if nothing to reconcile),
`stop_command(port)` (the argv to undo a detached tunnel, or `None` if reaping the
process is enough), and `status_command(port)` (how to re-read the provider's own state to
verify a stop actually stopped — **a returned `stop_command` obligates a caller to verify
it**, never to trust its exit code; `transports/tailscale.py`'s two adapters carry the
concrete reasoning for why).

`TransportSession` (frozen, `dataclasses.replace` for the hostname learned after start) is
the bookkeeping `transports/manager.py`'s `TransportManager` needs to unwind a start in
exact reverse: unpublish the owner, drop the registry entry, drop every raise scoped to
the policy, cancel the serve task, close the socket, reap the subprocess. **A tunnel that
starts but never announces a hostname does not serve** — torn down rather than left
half-open. `TransportManager` is ~1,360 lines and carries this milestone's most intricate
concurrency work — three cancellation helpers (`_settle_uncancellably`,
`_await_uncancellably`, `_wait_uncancellably`) exist because a plain `asyncio.shield`
only survives one cancellation of the caller, and anyio re-delivers a cancelled scope's
cancellation on every event-loop cycle. See [KI-21](./TENKA_Known_Issues.md#ki-21) for the
one dormant gap in that machinery, and §16 below for why the file itself is tracked as
oversized debt.

### 20.6 KI-13 — who is answering, not just what they may do, and the other two doors

`core/principal.py`'s `current_principal` contextvar answers "who is driving this turn,"
a genuinely different question from `current_grants`'s "what may they do" — a paired
device legitimately holding `FILES` is still not necessarily the one the operator asked to
confirm a deletion. Set alongside `current_grants` everywhere a turn's identity is known
(`LOCAL_PRINCIPAL` for voice/console/scheduler/event-bus; `f"device:{id}"`, built only from
the authenticating route's own data, for a device turn). `pending.py` records the
principal on `PendingState` at arm time and compares it at answer time, and `main.py`'s
dispatch loop skips a caller who does not own an active state before it ever reaches a
handler. **This is one of three doors into the same room, and it is the only one KI-13's
original fix guarded.**

The live test found the other two, both the identical denial-of-service spelled a
different way: a foreign caller correctly skipped as an *answer* falls through to
ordinary intent classification, reaches a handler that arms the very same state, and
`PendingState.set()` — which unconditionally replaces, by design, so a caller mid-flow can
always refine or restart its own question — hands that caller ownership. The operator's
own next "yes" then reads as a foreign answer against her own request. The third door is
symmetric: a foreign caller who cannot answer and cannot re-arm can still make the
operator's open question vanish outright.

Fixed by two free functions in `pending.py`, not by a check inside `PendingState.set()`
itself (deliberately kept an unconditional replace at the mechanism layer — several tests
pin that):

- **`try_arm(state, payload, principal=...)`** — arms unless that would replace another
  principal's still-active state. Same principal re-arming its own state passes and
  overwrites exactly as before; a different principal, or nobody, is refused, with the
  refusal parked via `note_foreign_attempt()` for the real owner to learn about on her own
  next answer (`take_foreign_attempts()`), the same channel a foreign answer already uses.
  18 arm sites across nine modules were swept — three were `teaching_session` sites a
  grep missed because the state is not `pending_*`-named, found only by a tree-wide AST
  sweep that is now a test.
- **`try_clear(state, principal=...)`** — clears unless that would discard another
  principal's still-active state, same shape. Most of the tree's `.clear()` call sites
  never needed it: they sit behind a check the dispatch loop or the handler's own
  `owned_by` check already performs, so by the time the body runs the only caller who
  could still be executing it is the owner. This exists for the one shape that reasoning
  cannot reach: a clear sitting inside an *ordinary* tool handler run for every caller,
  not just the one who was asked — `camera_look`'s tidy-up of a stale
  `pending_camera_settings` offer was the one real gap out of 44 clear sites swept across
  17 groups.

**The sweeps are name-based, and that is their limit — KI-27.**
`planner/executor.py:182` clears a *loop-local variable*, not a named module attribute, so
it is invisible to both AST sweeps despite being a real clear of a real pending state.
Reasoned safe today (same-request teardown of a state that same call armed), but a
refactor there would reopen the hole with nothing going red — recorded as its own known
issue rather than left as a reviewer's note, because the whole point of the sweeps is that
a new unguarded site cannot ship silently, and this is the case where that promise does
not hold.

**Closed** in 6b — see [KI-13](./TENKA_Known_Issues.md#ki-13) for the full detail on all
three doors and the ways the shipped fix differs from the originally recommended one (a
mismatch skips the row rather than refusing the turn; the notice lands on the owner's next
answer, not on the intruder).

### 20.7 A turn a security control skips answers from a fixed string, never the model

Closing KI-13's answer door left a gap §20 had no other home for. The dispatch loop's skip
(`main.py`, guarded by `state.active and not state.owned_by(principal)`) is correct about
*authority* — the caller's message drops through to ordinary intent classification and
reaches only what their own grants allow. It said nothing about *truthfulness*: the
fallback that used to run afterward built its reply from conversation history alone, with
no signal that an answer had just been refused, and the model narrated a state change that
never happened — "I've cancelled that deletion," spoken while the deletion was still
armed, then persisted verbatim into durable session memory by the summariser.

Fixed at the code level, not the prompt level, per rule 11: a turn a security control
skips now answers from `main.py`'s fixed `_SECURITY_SKIP_FALLBACK` string **without calling
the model at all**, so the false claim is unreachable rather than merely discouraged — no
prompt text was added anywhere. The sentence is deliberately identical to
`handle_unknown`'s own fallback rather than a bespoke one, because it has to satisfy two
properties at once: it must not claim a state change that did not happen, and it must not
disclose that anything is pending (an ordinary "I didn't understand that" is true whether
or not the message was really an answer attempt). Schema **v20** adds a `security_skip`
flag to a saved turn; `session.py`'s `_exclude_security_skips()` drops those turns from the
summariser by exclusion, deterministically, rather than asking a model to interpret a flag
correctly. Covers the capability-shortfall skip the same way — one code path, one
principal, both sides of the check.

### 20.6a Live-only intents — the person here, asking now

Grants say *what* a turn may do and the principal says *who* owns its questions. Neither
says whether a person asked for this dispatch at all: the scheduler and a fired monitor
run with `LOCAL_GRANTS` and `LOCAL_PRINCIPAL`, exactly as voice does. For an intent that
reads the person's own browsing (`web_intelligence`), that is not enough.

`core/intent_capabilities.LIVE_TURN_ONLY` lists such intents. `actions.execute()` refuses
one unless `core.principal.live_turn` reads `True` for that dispatch and it is not a planner
step — two independent conditions. The flag defaults to `False` (fail closed) and is set by
exactly one site: `main.py` wraps the turn's one direct dispatch in `live_dispatch(...)`,
`True` only when the queued item came from voice, the console, or Studio on the `local`
listener (read off the listener the request arrived on, never a header), and never for an
offer replay, whose words are the model's. It is a window around one call, not the whole
turn: `execute()` reads it and sets it `False` before its first `await`, so a nested
dispatch, a task or a thread started by a handler copies `False`. `brain/turn.run_turn`
starts every turn not live; planner steps, one-step plans and taught procedures run under
`not_live()` as well. The refusal sentence is one of `_REFUSAL_TEMPLATES`, so the planner
and the turn outcome read it as a refusal. `tests/test_web_intelligence_live_turn.py` pins
each path and that the window holds that one call.

`at_this_machine` grants nothing. It narrows; a device on the loopback listener has the same
trust here as everything else on that listener.

**A pending question can be live-only too.** `PendingState(live_only=True)` marks a question
only the person here may answer, now. A pending answer is not a dispatch, so `live_turn`
does not reach it: `main.py`'s pending loop skips such a row unless the turn is
`at_this_machine and not replayed` — the same expression the live dispatch is opened
with — before ownership is even asked, because a device keeps its principal on every
listener. `pending_web_snippet` is the first: its yes sends page text to a model.

### 20.6b Page text and model history

`web_intelligence` explain is the one place a watched page's content leaves the PC.
`automation/web_intelligence/gate.py` passes a piece unasked only when the add-on found the
file public and the strict secret check leaves the window *around* the piece unchanged;
anything else waits for the person's yes (`pending_web_snippet`, live-only, 60 s). Pieces
and questions pass an address scrub (`gate.without_addresses`) before any model sees them;
it is generic grammar, misses some shapes, and its known gaps are pinned in
`tests/test_web_intelligence_gate.py`. A public piece goes without a yes, so for it the
scrub is the only control on addresses: a change may add shapes, never lose one, and a test
compares it with the scrub it replaced. The
explaining model has no tools and its output is cleaned text, never parsed; file and line
in the reply come from the add-on. A reply built from a non-public piece carries no
explanation (it goes on a private card) and marks the session private.

The yes is the whole reply, from the same closed sets an offer is answered from; anything
else drops the question and is handled as an ordinary turn. A yes or no asked back as a
question ("Yes?") sends nothing and says so. The question is not asked
while another pending question is open.

**A yes is asked for only about what the person can see.** `UiBus.can_show_private()` says
whether a private card reaches a screen now: the notch's manager installs `is_ready` as the
check while it runs, so with the notch switched off, not yet ready, or given up for the run
(silent mode) it says no. Then nothing is armed and nothing that needs a yes is sent; the
reply says why and what to turn on. A yes that arrives once the notch is gone sends nothing.
No Web Intelligence reply says something is on a private card unless `_show` put it there.
The scrub's own floor is every earlier round, compared by position, not only the first. The
scrub is the **union** of its patterns' spans: each pattern runs alone, overlapping spans are
merged and each merged span is replaced once, so adding a pattern can only remove more. The
two code shapes it keeps (`Math.PI/scale`, `a?cfg.timeout:30`) are exempted only from the
patterns that would take them, never from another pattern's match, and only with nothing
address-like after them. A pattern whose match can take a stop character (an IPv6 `]`) is
also searched again from inside each of its matches, so it cannot hide its own next one.

**A yes sends only what is in front of the person.** The notch shows one private card, the
newest open one; `UiBus` keeps its cards in the same order (a card opened again moves to the
end, as the notch moves it). `UiBus.private_on_top(card_id, body)` asks whether the pieces
card, showing exactly those pieces, is that card. If a later private card covers it, the
person closed it, or it shows something else, a yes sends nothing and says so. A card under
another can still be read once that one closes. The pieces card lives exactly as long as its
question: `PendingState.attach_card` ties a card a handler opened under its own id to the
question, so it closes when the question is answered, cleared or replaced, and the sweeper
(`close_expired_cards`) closes it when the 60 s lapse with nobody looking. A private card
scrolls inside the fixed notch window, its buttons pinned below, so every piece on it can be
read before the yes, from the top on each new card or new text. The attached card is named
on the question's confirm event (`UiBus.link_private`, field `private`); only that question's
yes/no card offers "See card", only while that card is the one in front, and the bridge's
`openPrivateCard` opens nothing else. A question with no card of its own never offers one.

A reply that carries any page text is saved `page_derived` (schema v26,
`core.private_output.keep_out_of_history`) and dropped **whole**, question and reply, from
every model prompt, summary, memory search and index: one SQL condition,
`storage.repos.memory.MODEL_VISIBLE`, which `get_recent` applies unless a display of the
person's own transcript asks otherwise. It is never embedded, never ingested into the
knowledge graph, never used to resume a suspended plan, and never logged (spoken with
`private`, logged as a placeholder). `security_skip` keeps its own, older meaning (§20.7).
The reader list, and sweeps that fail on a new reader or an unfiltered
`FROM conversations`, are `tests/test_kept_out_of_history.py`.

**The Studio transcript shows page-derived turns only to the person at this machine.**
`GET /v1/chat/conversations` and `.../{id}` pass `at_this_machine` read off the listener,
as `POST /v1/chat` does: only the loopback `local` listener says True, and anything but
exactly True leaves the turns out of the transcript, the list's count and its title. A
paired device did not ask for them and cannot (`LIVE_TURN_ONLY`).

**What was sent is the person's to see.** Just before the one model call that carries page
text, `automation/web_intelligence/sent.py` records exactly what the prompt holds: the
question and each piece as sent, and which needed a yes. "Show me what you sent"
(`web_intelligence` mode `sent`) puts it on a private card; `forget_sent` drops it. It is
held in process memory only -- nothing is written, logged or printed to the console -- and
is also dropped by Stop, ten minutes after sending (refused on the next look and let go by a
timer), and when the watch it came from has ended or been replaced. That last one happens
when TENKA next asks the add-on about its watch -- status, failures, requests, explain, "what
did you send" and Stop do; setup, a new token, undo and forget do not; the
add-on pushes nothing, so until then the copy stays. A watch that stopped recording but still
holds its data (`held`) is the same watch, and the copy stays with it. Dropping the copy
does not unsend anything.

**Schema v26 is the floor for this feature's data.** The `page_derived` column is what
keeps those turns out of prompts. A build older than v26 does not know the column: it
would read every saved page-derived turn as an ordinary one and put it into model prompts.
Rolling back below v26 on a database that holds such turns is therefore not safe; delete
those turns first.

**The add-on's socket is served by the Studio daemon** (`io/api/server.py`), which is off by
default. Setup says so and gives the steps (`studio_api_enabled`, restart), the way the
notch's settings button does (`notch_control.studio_steps`); a port other than the default
is said too, since the add-on must be given it.

### 20.6c The add-on's socket: both sides prove the token

The Web Intelligence socket (`io/api/webintel_ws.py`, constants in
`core/webintel_protocol.py`, protocol 2) has its own token, and the token never goes on the
wire. On every connection each side picks a fresh 32-byte random nonce; TENKA proves first,
then the add-on, each with HMAC-SHA256 keyed by the token over a direction label and both
nonces. The labels differ by direction, so one side's proof cannot be sent back as the
other's, and both sides compare proofs in constant time. Until TENKA has proved, the add-on
sends nothing but a hello with its version and its nonce, and answers nothing. TENKA accepts
nothing but the proof until the add-on has proved, gives up on a proof that does not come in
time, and judges whether the one slot is taken only after a good proof. An add-on that
speaks protocol 1 is told to update. The Origin check, one connection at a time, and the
eviction of a dead incumbent are unchanged. The Drover socket and its protocol are separate
and untouched by this.

Questions about the watched tab and "forget what you sent" are claimed by the fast route
(`automation/web_intelligence/route.py`) only for a turn at this machine
(`at_this_machine`), and nothing is asked of the add-on or the record before that is known.
A reply may be spoken by an online voice, so it names only files the add-on found public;
the name of any other file is on the private card only.

### 20.8 Routes 6b adds

```
POST   /v1/devices/{device_id}/raise      require_admin(SYSTEM_CONTROL) — mint
DELETE /v1/devices/{device_id}/raise      require_admin(SYSTEM_CONTROL) — revoke all
GET    /v1/transports                     require_admin(SYSTEM_CONTROL) — list, running or not
POST   /v1/transports/{name}              require_admin(SYSTEM_CONTROL) — start
DELETE /v1/transports/{name}              require_admin(SYSTEM_CONTROL) — stop
```

All five are `admin`-gated and therefore loopback-only; none is reachable from any
tunnel. `tests/test_6b_listener_matrix.py` walks `app.openapi()` (not `app.routes` —
FastAPI wraps included routers, so a raw `app.routes` sweep sees zero paths and the
completeness assertion would hold vacuously) and fails if a route exists with no row
classifying it per listener. `GET /v1/devices` and `GET /v1/session` both grow raise
fields (a per-device summary on the former, issued/effective/raised/seconds-remaining on
the latter) without adding a route.

`GET /v1/listener` is the one unauthenticated read in this daemon, added because a client
has to know which policy answered *before* it can hold a credential — Studio's `/connect`
screen offers a bearer-token exchange only `local` accepts, and nothing in the DOM tells a
page which port served it. Returns exactly three fields (`policy`, `allowBearer`,
`canPair`) — no capability, transport ceiling, device, or hostname, since none of those is
safe to hand to a stranger pre-credential — and is rate-limited on the anonymous key like
every other unauthenticated call, so it cannot become an unmetered probe.

`POST /v1/chat` spends the existing per-device rate limiter (`routes/chat.py`'s
`throttle()`, 10/60s) rather than a new one — the one choke point every remote turn
crosses before it can reach dispatch or TTS, closing KI-23 (a remote device forcing
repeated ~13-18 second spoken confirmation challenges). The keyboard is unthrottled
structurally: local input never touches this HTTP route at all.

`devices.json` is schema **v2**: a device record grows `paired_on`, the listener policy
name a device redeemed over. `None` for a pre-v2 record — a genuinely lost fact, never
backfilled, because inventing one would be a lie the record never earned.

---

## 21. Current state and lessons

Moved here from `CLAUDE.md` on 2026-08-22. It had grown to 177 of that file's 469 lines —
38% of a file loaded into every session — and most of it duplicated §20 above. `CLAUDE.md`
is for rules that are true every session; a milestone record is not one.

### 21.1 Where the project stands

**Milestone 6b shipped and was live-tested end to end** (2026-08-19/20, real phone, real
tunnels). The Studio API is reachable off-machine over two tunnel transports — `tailnet` and
`funnel` — each on its own listener with its own capability ceiling, plus the loopback
`local` listener. Architecture in §20.

Every security assertion is verified against the running product, not just the suite: the
`Host` premise on both tunnel vendors, the capability ceilings, the raise (refused → minted
→ *permitted* → expired → refused again), per-transport raise scoping, the pairing refusal
on an untrusted transport, KI-17 by hand on both vendors, KI-13, and teardown leaving no
mapping behind.

**Live testing found eight defects that four rounds of review did not.** Three were the same
shape — two individually-correct, individually-reviewed mechanisms that cancelled each other
out — and one of those made the milestone's central control unreachable by construction.
See §21.3.

**`quick` was removed** (`7ef1870`). No device could ever authenticate over it: pairing was
refused, `allow_bearer` was false, and cookies are host-scoped, so no credential issued
elsewhere was ever sent to a `*.trycloudflare.com` URL. Its `OBSERVE` ceiling was unreachable
configuration. `funnel` already covers the audience it existed for — a public HTTPS URL
needing nothing installed on the phone. `cloudflared` is no longer a dependency; it survives
as the test tool for KI-17's hand check, which is *stronger* for it, since that tunnel is one
TENKA never launched and cannot reconcile against.

`pairable` replaced a hardcoded `policy.name == "quick"` check when quick was removed — for
the same reason `ceiling` and `raisable` are literals: a transport added later must *declare*
whether a credential may be minted over it rather than inheriting "yes".

**Three doors, one rule.** KI-13 guarded *answering* a pending state; 6b's live test found
*arming* unguarded (a foreign caller took the operator's confirmation slot, after which the
operator's own answer was refused as foreign against their own request) and then *clearing*
unguarded too. `pending.try_arm` and `pending.try_clear` now apply the same condition the
answer side uses, at 18 arm sites and every clear site that needed one, each with an AST
sweep that fails when an unguarded site appears.

KI-18 closed in `0e60df2` and the ledger never caught up — two mutations confirm it
(2026-08-20): removing `policy.admin` from the predicate reds
`test_ki18_the_admin_gate_holds_even_when_the_ceiling_carries_system_control`, and setting
`admin=True` on the tailnet policy reds
`test_a_raise_never_changes_admin_or_bearer_or_secure_cookie`. Both halves pinned, from two
directions.

### 21.2 Open items

[`TENKA_Known_Issues.md`](./TENKA_Known_Issues.md) is the ledger; no copy is kept here.
Structural debt is queued in §16: the oversized modules and the
`core/runtime_config.py` relocation.

### 21.3 Lessons worth more than the fixes

The compressed rules these produced live in `CLAUDE.md` (Process rules, Planning) and
`.claude/rules/testing.md`. The evidence is here, because the receipts are what make the
rules believable when someone is tempted to skip one.

- **Reviewing pieces in isolation systematically passes things that do not compose, and only
  running the product composes them.** 6b produced this four times. `EXECUTE` could never be
  issued to a tunnel-paired device, so `raisable` was unreachable and the whole raise
  mechanism was dead configuration — both halves correct, reviewed, documented. `quick` could
  never carry a credential, so its ceiling was decoration — three correct decisions, one dead
  transport. The raise countdown had nothing to clear it, because expiry is not an event.
  KI-13 guarded who may *answer* a confirmation and nothing guarded who may *arm* or *clear*
  one. Every one passed review; two were found only by a person using the product.
- **A control that refuses correctly can still let the reply lie about it.** She told the
  operator "I've cancelled that deletion" while it was still armed: the skip was correct, and
  the fallback that ran afterwards had no idea a refusal had happened, so it narrated from
  conversation text and asserted the exact state change the control had refused to make. Then
  the snapshot persisted that sentence verbatim into durable memory. This is why the rule is
  "live-test the answer, not the refusal" — and it still took a live run to see it.
- **A check can look like it covers a property while pointing one step to the side of it.**
  The UI contract hash guards the API/UI boundary and nothing guards build/package, so a
  failed build can be vendored and pass its own freshness check. The route-completeness sweep
  was red on `main` for days because the suite is too slow to run whole. Ask what a green
  check would *fail* on, not what it asserts.
- **Removing a mechanism means enumerating what it was incidentally holding up.** Deleting
  `quick` would have silently gutted six tests — it was the only OBSERVE-only ceiling and the
  only unpairable listener, so each of those assertions would have kept passing while
  measuring nothing. The enumeration was the most valuable output of the removal.
- **A boundary is only as good as the enumeration of paths around it.** True three times now:
  6a.5's two Criticals were correct boundaries with unguarded paths beside them; 6b lost the
  same lesson to its *own edits* — a relaxed refusal and a moved arming site each opened a
  path the original mechanism had been incidentally holding shut; and KI-29 is the first
  instance produced by the *interaction* of two milestones rather than by either alone.
- **A runbook is an artifact that can be wrong, in the same way a plan can be.** Three steps
  described things that did not exist: reading a `Host` header nothing logged, a transport
  selector nobody had built, and ticking a capability that was silently stripped. All three
  passed review; all three failed in the operator's first hour. Unlike a plan, nothing
  downstream runs to expose the error until a person does.
- **Verifying the wrong artifact and reporting "already fine" is its own failure mode**, and
  harder to notice than not checking. Studio's refusal copy was checked, the three-state model
  was found present, and the finding was reported as a misdiagnosis — while the sentence the
  operator had photographed came from the daemon, which had no such model at all.
- **A green mutant is not proof of a good fix — it can be proof the test measured the wrong
  thing.** 6b's transport-manager work hit this directly: an implementer's own mutation
  passed, and rather than accept it they dumped the mutant's state, read the interpreter's
  source, and found the test was pinning the wrong depth of a cancellation hazard. Chasing a
  green mutant that should not have been green found more than any single review round did.
- **Audit weight must come from the tree, not from the docs.** Writing `TENKA-v2.md`
  over-weighted the 6a.5/6b security surface — 17% of the tree's lines, but the majority of
  the document's attention — because `CLAUDE.md` was itself 38% milestone content and the
  emphasis was inherited rather than derived. Measure line counts before deciding how much
  of a plan a subsystem deserves.

---

## 22. The script sandbox

Generated Python runs behind a wall Windows enforces. Rules: `.claude/rules/security.md`.

### 22.1 Three kinds of run

| Kind | Shared folders | Internet | Channel to TENKA |
| --- | --- | --- | --- |
| `local` | read-only | no | facts file; `set_volume`, `set_mute` |
| `online` | none | yes | `open_url`, public `http`/`https` only |
| `messaging` | none | no | read actions of one service |

`run_kinds.choose_kind` decides once per task. Files plus internet is refused. A saved
script records its kind and is reused only under it.

### 22.2 The wall (`win_sandbox.py`)

All of these are needed; each closes something the others leave open:

- less-privileged AppContainer, a new profile per run (no run reads another's scratch);
- a hidden desktop per run (otherwise a script can copy the screen);
- child-process policy plus a one-process Job Object, memory cap, UI limits;
- environment built from nothing;
- time, output and disk limits enforced from outside; ESC kills it.

If any part fails, nothing runs.

### 22.3 What it runs on and what it reads

- `script_runtime.py`: a copy of the interpreter under `~/TENKA/runtime/`, read-only to
  scripts, filled from `script_packages.json` (pinned, wheels only). Built on first use,
  which takes minutes.
- `shared_folders.py`: `CODE_SHARED_FOLDERS`, granted file by file. Hard-linked files and
  reparse points are skipped, because granting a folder would also open a file that really
  lives elsewhere.
- Results stay in the run's scratch folder (kept 7 days).
- Messaging packages are the exception: they are installed into TENKA's own Python,
  because the bridge runs in TENKA.

### 22.4 Private output

`core/private_output.py` marks every `local` and `messaging` run. A plan step that ran one,
or refers to one that did, is `private`, as are recovery steps written after it. Private
steps cannot search, open an address or drive the screen, and a private code step gets no
internet. After the first private run, prompts that may use the internet see only the
user's own lines of recent conversation, until restart.

It **is** sent to the cloud model that answers and that fixes errors.

### 22.5 Logins

Scripts get a short-lived access token. Never a refresh token or client secret.

### 22.6 Limits worth knowing

- Google services were not live-tested (not set up on the development machine).
- `router_examples` checks TENKA's Python for packages, not the script runtime.
