# TENKA — Roadmap

One ordered list of what is open, so nothing is lost when plans change.
Last updated **2026-12-14**.

Issues live in [`TENKA_Known_Issues.md`](./TENKA_Known_Issues.md) and are referenced here by
number only. This file never keeps a second copy of them.

## Working agreement

1. **Finish "Now" before starting anything new.** At most three items live there.
2. **A new idea goes to "Parking lot", not to the front of the queue.**
3. **If work is interrupted, add a line under "Interrupted" first** — branch, what is done,
   what is left — then switch. That line is the whole point of this file.
4. A move between sections is a decision. Write the date next to it.

---

## Now

1. **Find out why no app has been learned.** After nine days of use the manifest folder was
   empty and the manifest index table had no rows (14 saved step lists, 9 reuses). The headline
   claim is that she learns apps, so verify it fires in real use. Start read-only: is the
   promotion gate too strict, is the folder somewhere else, or is it a bug?
2. **Settle one loose end in git.** `fix/ghost-phrase-on-wake-path` has a fix and a test
   that are not on `main`.
3. **Confirm what "same words, same result" already covers.** Shipped: read a request in full
   before acting; save steps only when the run left no doubt. Agreed but not started: replay a
   plan that worked without asking the model, forget it on failure, and send chat history only
   when the sentence points back.

## Next

- **Measure speed and cost, then set targets.** Baseline over 9 days: about 1.9 LLM calls per
  turn (1,483 over 764 turns), 78 vision calls, speech-to-text about 2 s per sentence, first
  spoken word about 3 s. No target exists yet.
- **Demo video for the README.** Ordinary tasks, no learning needed: open YouTube and play cat
  videos, open Notepad and save a file, stop with ESC, remember a person, a reminder. First a
  rehearsal pass: each scene must work 4 times out of 5, and failures become issues. Then record.
  See the notes at the bottom.
- **Review the task-boundary log (about 2026-12-14).** A silent week-long run records when
  media ended and when the user returned. Read it and decide, per kind, whether she may speak.
- **Open issues, in a suggested order.** Wrong or false claims first: KI-69, KI-59, then KI-68. Then
  browser form handling: KI-63, KI-66, KI-67. Then search and unlock: KI-61, KI-62, KI-64.
  The rest of the open ledger afterwards.
- **WhatsApp bridge.** It reported `Client outdated (405)` on 2026-12-08, and the updater never
  upgrades the library on startup. Re-check whether it still happens before fixing.
- **Seen live, not yet fixed.** "Forget" deletes the fact but recall can still answer from
  conversation history. A half-sent notch message produced an empty reply after an ESC abort.
- **CI.** Older test files still fail on GitHub; recount, then clear them in batches.
- **Optional cleanup.** Folder reorganisation and splitting `main.py`. Needs approval for new
  folders first, and the two structural security tests must move with the code.

## Later

- On-screen highlight showing where to click.
- Remembered activity, and offers at task boundaries (after the boundary review).
- Control from a phone on the same network. Its own design, separate from backup; follow the
  channel-adapter pattern.
- Chrome and Edge release of the Drover extension. A real Chromium page must be driven first;
  only Firefox has been. The Firefox listing was submitted and is awaiting review.
- Speech: integrate a stronger short-command recogniser (blocked by a library version clash).
- Studio: re-vendor the UI bundle on the next Studio release.

## Parking lot — ideas, not commitments

- **Ask about an app's popup.** When an app asks "replace it?", read the question and the
  buttons to the user and press the one they pick. Today she only says a window is waiting.
- **Calibrated "I'm sure."** A small classifier trained on known-answer checks, so that she says
  "not sure" instead of guessing. No LLM calls. Came out of the research experiments below.
- **Undo-restored check.** After a small visible local action, confirm the state really came
  back. Not for anything that writes to a network or has delayed effects.
- **Skill-decay log.** Record when a learned step breaks, to measure how fast apps change.
  Needs the first "Now" item solved.
- **Cost curve.** Chart LLM and vision calls per task over weeks.

Research notes: two pre-registered experiments on whether an agent can verify its own results
without labels both failed their kill rules. They live outside this repository; the surviving
pieces are the two ideas above.

## Interrupted

*(none right now)*

## Dated checks

| When | What |
| --- | --- |
| ~2026-12-14 | Read the task-boundary log and decide what may speak |
| After "Now" 1 | Run a month, then look at real data before choosing any research direction |
| Pending | Extension listing review result |

## Shipped recently

- 2026-12-14: "open an app, type, save as" works on Windows 11 Notepad with a new file name;
  replies follow what happened; an open popup is reported and not worked around.
- 2026-12-12: Whisper on the graphics card with a larger model; voice on the card; scripted
  "talked to anyone human" line removed; window-visibility logging.
- 2026-12-11: stale tests repaired, full suite on GitHub, app knowledge moved into one table,
  requests read in full, steps saved only when there was no doubt.
- Earlier December: script sandbox, ESC stops actions before they act, no false "done,"
  data kept whole through backup and restore, notch chat, attachments and area screenshot.

---

## Notes on the demo video

- **Scenes, most impressive first:** spoken "open YouTube and play cat videos"; "open Notepad,
  type hello, save it"; ESC stops an action mid-way, or a destructive request is questioned
  first; remember a person and recall them later; a reminder that speaks unprompted; one
  in-character line. Pick four or five for 60–90 seconds.
- **Rehearse first.** Keep only scenes that work 4 times in 5. Use Firefox for browser scenes,
  the only browser the extension has driven so far. Avoid form submission until KI-63, KI-66
  and KI-67 are fixed.
- **Hosting:** keep the repository light. Link a hosted video or upload through GitHub's editor;
  do not commit large video files.
- **Privacy:** record on a clean profile with made-up facts. No chat history, contacts, notes or
  keys on screen.
- **Later, a second video:** the "learn an app once, then instant and free" demo, after the
  first "Now" item is solved.
