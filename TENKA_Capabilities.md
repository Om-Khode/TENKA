# TENKA Capabilities

The full list of intents TENKA can dispatch on, grouped by what they're for. Each row is one entry in `assistant/regex_router.py` + a handler under `assistant/actions/`. Most intents have a regex fast-path (zero LLM cost) and fall back to the LLM classifier when the wording is ambiguous.

If you find yourself wanting to add a new intent, read [Adding capabilities](#adding-capabilities) at the bottom first. Most "new intent" ideas are better expressed as preferences, taught procedures, or app manifests — TENKA is designed to grow as data, not as code.

> **This file is documentation, not a source of truth.** `config.INTENTS` is,
> and `tests/test_capabilities_doc.py` fails if the two disagree. It matters
> more since `self_knowledge` landed: when TENKA is asked what she can do, she
> answers from the affordance registry and the live handler table, *not* from
> this page. A capability described here and absent from the code is a page
> that lies about her; one present in the code and missing here is a page that
> is merely incomplete. The test catches both.

---

## Voice & interaction

| Intent | What it does |
| --- | --- |
| `small_talk` | Free-form conversation with personality. The default fallback when nothing else matches. |
| `get_time` | "What time is it?" — answered in Python, never by the LLM. |
| `hide_avatar` | Hide the Unity avatar (if a frontend is connected). |
| `show_avatar` | Show the Unity avatar again. |
| `shutdown` | "Shut down" / "go to sleep" — graceful exit, snapshots the session first. |

While you talk, and while she does, other programs' sound is turned down and comes back afterwards. The "Lower other sounds" setting picks when (or never); `DUCK_LEVEL` picks how far.

---

## Memory & knowledge

| Intent | What it does |
| --- | --- |
| `memory_query` | "What did I tell you about X?" — hybrid retrieval over the knowledge graph + FAISS semantic memory. |
| `store_memory` | "Remember that I prefer dark mode" — explicit fact insertion. |
| `forget_memory` | "Forget what I said about X" — soft-deletes the matching facts. |
| `create_note` | "Take a note: …" — writes a Markdown file to `~/TENKA/Notes/`. |

---

## Web & search

| Intent | What it does |
| --- | --- |
| `web_search` | Tavily-backed search. Returns a short synthesized answer with citations. |
| `browse_url` | Fetch and summarise a specific URL. |
| `open_browser` | Just open a URL in your real browser (no automation). |

---

## Productivity

| Intent | What it does |
| --- | --- |
| `set_reminder` | "Remind me to call mom at 6 pm" — stored in SQLite, polled every 10 s. |
| `cancel_reminder` | "Cancel my 6 pm reminder." |
| `manage_shortcut` | Add, list, or delete voice shortcuts ("when I say X, do Y"). |
| `manage_procedure` | Add, list, edit, or delete taught procedures. Multi-step recipes TENKA learns from you. |
| `manage_schedule` | Cron-style recurring tasks with optional conditions — "every weekday at 8 am, if I have a meeting today, remind me." Create, list, cancel, or toggle. |
| `manage_monitor` | Subscribe to real-time desktop events — "tell me when my media player changes track" or "ping me when this window appears." Backed by event sources (SMTC media, WinEventHook, etc.). |
| `manage_backup` | Enable, disable, unlock, check status of, run, or restore TENKA's own encrypted cloud backup — "enable cloud backup", "unlock backup" (after a restart), "back up now", "when was my last backup", "restore from backup". |

---

## Recording & summarisation

| Intent | What it does |
| --- | --- |
| `start_recording` | Begin a long-form recording session (meeting, lecture, conversation). |
| `stop_recording` | End the current session. |
| `get_recording` | List or read back a past session. |
| `summarize_recording` | LLM-summarise a session into key points, decisions, and action items. |

---

## Desktop & automation

These are the three-tier automation system plus the supporting tools. Tier escalation is automatic — TENKA picks the cheapest route that can do the job.

| Intent | What it does |
| --- | --- |
| `planner` | Multi-step goals — "book movie tickets for Saturday" — decomposed into a step graph and executed. Composes the other tools below. |
| `code_executor` | Writes and runs Python for anything solvable with code: music control, weather, system info, math, messaging, calendar, work on your files. Runs in a Windows sandbox (see below). Rewind and forward by seconds move the player through Windows, with no script. Plain transport commands (pause, play, next, previous, stop, "pause <known app>") skip the script and go straight to the Windows media sessions. |
| `browser_action` (via planner) | Playwright-driven website automation — fill forms, click buttons, scrape pages. Used internally by the planner. |
| `app_action` (via planner) | Terminator-driven native Windows app automation — click buttons, type text, read UI elements via Accessibility Tree. Faster than `computer_task` when an app exposes good UIA. |
| `computer_task` | Vision-loop fallback for desktop UI when no cheaper tier applies. A few LLM-vision calls per task. One plain key command (scroll down, next tab, go back, press enter) is pressed directly, with no vision loop. The front window's named buttons and fields are read from Windows and clicked by number. |
| `read_screen` | "What's on my screen?" — captures the screen and describes it. With text highlighted, "translate this", "summarize this", "explain this" or "what does this mean" work on just that text. |
| `find_and_click` | "Click the submit button" — finds and clicks a named UI element. A control Windows can name is pressed directly, with no model; other text is read off the screen. |
| `file_task` | Find, read, list, or open files. Write/move/delete require confirmation. |

### What a generated script can reach

Each script gets either your shared folders or the internet, never both.

| Asked for | The script can | It cannot |
| --- | --- | --- |
| Something about your files or computer | read the shared folders (Downloads unless you change `CODE_SHARED_FOLDERS`), read battery, memory and disk facts, set the volume | use the internet, or change your files |
| Something online | use the internet and the one signed-in service the task needs, open a web link | see any of your files |
| Reading your messages | ask TENKA for them | use the internet or see your files |

Files a script creates stay in its own working folder, and TENKA tells you where. What it read from your files or messages is not searched on the web, opened as a link, or handed to an online script. It is sent to the language model that writes your answer.

---

## Identity & recognition

| Intent | What it does |
| --- | --- |
| `enroll_voice` | Train TENKA on your voice for speaker verification. |
| `forget_voice` | Delete the stored voiceprint. |
| `meet_face` | "This is Aarav, my brother" — adds a face to the recognition store. |
| `recognize_face` | "Who is this?" — identifies the person in front of the camera. |
| `forget_face` | Remove a face from the recognition store. |
| `camera_look` | Look through the webcam and describe what's seen. |

---

## System

| Intent | What it does |
| --- | --- |
| `browser_extension_setup` | Mints the credential the browser extension needs, so TENKA can drive whichever browser you already have open — Firefox, Chrome, Edge or Brave — in the profile you are already signed into. |
| `browser_tabs` | See and steer the tabs already open in your browser — list them, close one, switch to one. Tabs are matched on what they call themselves, so "close the mail tab" works without TENKA knowing what any site is. Opening a *new* URL is `open_browser`. |
| `web_intelligence` | Questions about one browser tab you chose to watch, through the separate Web Intelligence add-on: set it up (showing the token you already have; a new one only when you ask for it), is it watching, which requests failed, what it recorded, stop watching. Answered from what the add-on recorded, never guessed — the counts are said aloud and the addresses go on a private card, because they can say what you were doing. Only for you, asking at this computer: a paired phone, a schedule, a monitor or a plan step is refused. It only reads; there is nothing to undo. "Why does this page do X?" or "where is X set?": a model picks words to search for, the add-on searches the files it recorded, and she explains from what it found, naming the file and line (a file that isn't public is named only on the private card, never aloud). The add-on and TENKA prove to each other on every connection that they hold the token; the token itself is never sent. Pieces of files that aren't public, or that may hold a secret, go on a private card first and reach a model only if you say yes at this computer; that explanation stays on the card. The card scrolls, so every piece can be read first, and "See card" on that yes/no card in the notch opens it — that card only, while it is the one in front. A yes sends only while that card is the one the notch shows: if another private card has covered it, or you closed it, nothing is sent. Unanswered for a minute, the question and its card both go. "Yes?" is a question, not a yes: nothing is sent. Private cards live in the notch: with the notch off or not running she asks nothing, sends nothing that needs your yes, and says to turn it on, and she never says something is on a card that isn't. Replies built from a page are kept out of what later conversations show a model, and Studio shows them only at this computer, not on a paired phone. "Show me what you sent" puts exactly what the last explanation sent to a model on a private card -- your question, each piece, and which needed your yes; "forget what you sent" drops TENKA's copy (it can't unsend anything). That copy is kept in memory only and also goes with Stop, ten minutes, or a restart, and with a new or ended watch once she next checks the add-on (asking whether it's watching, what failed, what it recorded, why the page does something, or what she sent all check; setting up, a new token, undo and forget don't). While the watch has stopped recording but still holds its data, the copy stays. When files weren't searched because the watch ran out of room, she says so. Setup needs the Studio daemon, which is off by default; if it is off, "set up web intelligence" says how to turn it on. While a tab is watched, a why, how or "where is it worked out" question that says "on this page", "in this game" (or site, tab, web app), or names Web Intelligence, goes here without the classifier; other wordings are left to the classifier and may not. With nothing watched, the page, site and tab wordings are told so; a watch is kept for 10 minutes. |
| `self_knowledge` | Questions about TENKA herself — "what can you do", "which model are you using", "what personality are you". Answered from her **running state**: the affordance registry, `llm/router.py`'s resolved chain, the loaded personality. Never from this document, and never from the model's own idea of what TENKA is. When the fact is not available she says so rather than guessing. |
| `unknown` | Sentinel — the classifier explicitly said "no idea what this is." Triggers a polite "I didn't catch that, can you rephrase?". |

---

## Routing model

Intents are detected in three layers, in order of cost:

1. **Regex fast-path** (`assistant/regex_router.py`) — zero LLM cost. Catches `~70%` of utterances by pattern alone.
2. **Manifest pre-route** — if the user's phrase matches a learned per-app manifest, dispatch goes straight to `manifest_dispatch` (still zero LLM cost).
3. **LLM intent classifier** — Gemini Flash-Lite (fallback: Groq llama-3.1-8b-instant). Returns a JSON `{intent, params}` object scoped to currently-relevant intents only (I6 scope detection).

After classification, the matched intent's handler runs. Some handlers can suspend mid-flow and resume after user input — credential prompts, confirmations, multi-turn clarifications — without losing context.

---

## Remote access — what each transport carries

Everything above is the voice/text intent catalogue TENKA dispatches on locally. Since
milestone 6, she can also be reached over HTTP from a companion app ("Studio"), and that
surface is governed by a separate, coarser permission model — not by `INTENTS`. No new
intent was added to reach it; a remote request still ends up calling the same handlers
above, gated by whichever of the following it is permitted to reach.

A paired device is issued a set of **capabilities** (`OBSERVE`, `RECALL`, `CHAT_SEND`,
`SCREEN`, `FILES`, `SYSTEM_CONTROL`, `EXECUTE`) describing what it may ask for at all. What
it can actually do on a given connection is narrowed further by **which transport it
connected over** — a device holding every capability still can't do more than the
transport it is using permits:

| Transport | Reachable by | Carries | Can be raised to |
| --- | --- | --- | --- |
| `local` | this machine only | everything | — (already holds everything) |
| `tailnet` (Tailscale) | devices on the operator's own tailnet | observe, recall (transcripts/knowledge), send a chat message, screen, files | temporarily, deliberately: run code / change settings |
| `funnel` (Tailscale, public) | anyone with the URL | same as `tailnet` | nothing — no raise, ever |

A "raise" is a temporary, expiring widening of what `tailnet` alone may carry — minted
only by the operator at the keyboard, never remotely, and never able to hand a device a
capability it wasn't already issued. See
[`TENKA_Known_Issues.md`](./TENKA_Known_Issues.md) for the defences around tunnelled
traffic and the pending-confirmation ownership fix that came with this.

A fourth transport, `quick` (a Cloudflare tunnel), was removed after shipping in the same
milestone: Cloudflare terminates the connection's encryption, so pairing was refused on
it outright, and with no bearer header accepted either, no device could ever obtain or
present a credential over it at all. `funnel` is the transport for "a public URL, nothing
installed on the phone."

---

## Adding capabilities

The right way to extend TENKA almost never involves adding a new intent. In order of preference:

1. **A new preference row** — for one-off behavior knobs ("default music app is X").
2. **A new taught procedure (TP-1)** — for multi-step recipes specific to your workflow. Tell TENKA: "here's how I check the weather."
3. **A new app manifest** — for UI automation on a specific app. Auto-learned from your behavior after N=2 successful runs, or you can write a YAML manifest by hand at `~/TENKA/manifests/`.
4. **A new known-app row** — for the dispatch router to recognise a new browser/app.
5. **A new intent** — only when none of the above fit and the capability is genuinely orthogonal to everything that exists.

See [CONFIGURATION.md](./CONFIGURATION.md) for the runtime knobs around each of these.
