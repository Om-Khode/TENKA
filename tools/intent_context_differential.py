"""Replay recorded turns with and without the previous exchange; diff the intent.

`intent.pick_last_exchange` gives the classifier the previous exchange for a
short reply. The risk is not that corrections stay misrouted; it is that a
command which classified fine now classifies differently. This measures that on
real history: for every recorded turn that would receive the context, classify
it both ways and print each change.

    py -3.11 tools/intent_context_differential.py            # estimate only
    py -3.11 tools/intent_context_differential.py --run      # 30 turns
    py -3.11 tools/intent_context_differential.py --run --all

Reads the local database and **never writes a file** (see KI-29). A change worth
keeping is hand-copied, with inert content, into tests/test_intent_last_exchange.py.
Read the output as: a change to small_talk after a correction is the point;
any other change is a regression until shown otherwise.
"""
from __future__ import annotations

import argparse
import asyncio
import pathlib
import sqlite3
import sys
from datetime import datetime

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.core.redact import redact_secrets  # noqa: E402

_TOKENS_PER_CALL = 2800


def _load(db: pathlib.Path, limit: int | None):
    """(previous turn, this utterance) pairs that would receive the context."""
    from assistant import intent as intent_mod

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT timestamp, user_input, intent, response, session_id, "
        "COALESCE(security_skip, 0) AS security_skip "
        "FROM conversations ORDER BY id")]
    conn.close()

    out = []
    for prev, cur in zip(rows, rows[1:]):
        if prev["session_id"] != cur["session_id"]:
            continue
        utter = (cur["user_input"] or "").strip()
        try:
            now = datetime.fromisoformat(cur["timestamp"])
        except (TypeError, ValueError):
            continue
        picked = intent_mod.pick_last_exchange(prev, utter, now)
        if picked:
            out.append((utter, picked, cur["intent"]))
    out.reverse()
    return out[:limit] if limit else out


async def _classify(text, exchange):
    from assistant import intent as intent_mod
    try:
        return (await intent_mod.detect_intent(
            text, last_exchange=exchange)).intent
    except Exception as e:  # noqa: BLE001 -- a provider failure is a skip
        return f"<error: {type(e).__name__}>"


async def _run(cases) -> None:
    same, changed, skipped = 0, [], 0
    for i, (text, exchange, recorded) in enumerate(cases, 1):
        alone = await _classify(text, None)
        withx = await _classify(text, exchange)
        print(f"  [{i}/{len(cases)}] {redact_secrets(text)[:60]}")
        if alone.startswith("<error") or withx.startswith("<error"):
            skipped += 1
            continue
        if alone == withx:
            same += 1
        else:
            changed.append((text, alone, withx, recorded))
            print(f"        alone={alone}  with-context={withx}   <-- CHANGED")
    print(f"\nsame {same}   changed {len(changed)}   skipped {skipped}")
    for text, a, w, rec in changed:
        print(f"  {redact_secrets(text)}\n      {a!r} -> {w!r}  (recorded: {rec!r})")
    if changed:
        print("\nOnly a move toward small_talk on a correction is intended."
              "\nAnything else: tighten pick_last_exchange before shipping.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", type=pathlib.Path,
                    default=pathlib.Path.home() / "TENKA" / "memory" / "tenka.db")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--sample", type=int, default=30)
    args = ap.parse_args()
    if not args.db.exists():
        print(f"no database at {args.db}")
        return 1
    cases = _load(args.db, None if args.all else args.sample)
    print(f"{len(cases)} turn(s) would receive the context; "
          f"~{len(cases) * 2 * _TOKENS_PER_CALL:,} input tokens to replay both ways")
    if not args.run:
        print("(estimate only; pass --run to call the classifier)")
        return 0
    asyncio.run(_run(cases))
    return 0


if __name__ == "__main__":
    sys.exit(main())
