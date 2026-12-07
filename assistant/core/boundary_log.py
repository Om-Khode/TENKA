"""
The boundary record: one JSON line per detected boundary, kept locally.

Only the keys in `_KEYS` are ever written, so titles, topics and typed text
cannot reach the file by accident. `python -m assistant.core.boundary_log
<path>` prints a summary.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime
from pathlib import Path

logger = logging.getLogger("boundary_log")

SCHEMA = 1
_KEYS = ("kind", "at", "source_app", "front_app", "duration_secs", "away_secs",
         "had_snapshot", "media_playing", "same_app", "samples")


def append(path: Path, record: dict, *, max_bytes: int = 1_000_000) -> None:
    """Add one record, dropping the oldest over the cap. Never raises."""
    try:
        line = json.dumps({"schema": SCHEMA,
                           **{k: record[k] for k in _KEYS if k in record}}) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        old = path.read_bytes() if path.exists() else b""
        data = old + line.encode("utf-8")
        if len(data) > max_bytes:
            tail = data[-max_bytes // 2:]
            data = tail[tail.index(b"\n") + 1:]
        path.write_bytes(data)
    except (OSError, TypeError, ValueError) as e:
        logger.warning("[BOUNDARY] record not written: %s", type(e).__name__)


def read(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("schema") == SCHEMA:
            out.append(item)
    return out


def summarise(records: list[dict]) -> str:
    counts: dict[tuple[str, str], list[int]] = {}
    for r in records:
        day = datetime.fromtimestamp(r.get("at", 0)).strftime("%Y-%m-%d")
        row = counts.setdefault((day, str(r.get("kind"))), [0, 0])
        row[0] += 1
        row[1] += any(not s.get("closed") for s in r.get("samples", []))
    return "\n".join(
        f"{day}  {kind}  total={total}  could_speak={open_}"
        for (day, kind), (total, open_) in sorted(counts.items())) or "no records"


if __name__ == "__main__":
    print(summarise(read(Path(sys.argv[1]))))
