"""The boundary record: local, capped, versioned, and never holding content."""
import json
from datetime import datetime

from assistant.core import boundary_log as log


def rec(kind="returned", at=0.0, closed=(), **extra):
    return {"kind": kind, "at": at, "samples": [{"after": 0, "closed": list(closed)}], **extra}


def test_round_trip_stamps_the_schema(tmp_path):
    p = tmp_path / "sub" / "b.jsonl"
    log.append(p, rec(away_secs=5))
    assert log.read(p) == [{**rec(away_secs=5), "schema": log.SCHEMA}]


def test_unknown_keys_never_reach_disk(tmp_path):
    p = tmp_path / "b.jsonl"
    log.append(p, rec(title="a secret title", topic="private"))
    text = p.read_text(encoding="utf-8")
    assert "secret" not in text and "private" not in text


def test_over_the_cap_the_oldest_go(tmp_path):
    p = tmp_path / "b.jsonl"
    for i in range(60):
        log.append(p, rec(at=float(i)), max_bytes=1000)
    kept = [r["at"] for r in log.read(p)]
    assert p.stat().st_size <= 1000 and kept[-1] == 59.0 and kept[0] > 0


def test_corrupt_lines_and_other_schemas_are_skipped(tmp_path):
    p = tmp_path / "b.jsonl"
    log.append(p, rec(at=1.0))
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"schema": 0, "kind": "returned"}) + "\n[1]\n{\"schema\": 1, \"ki")
    assert [r["at"] for r in log.read(p)] == [1.0]


def test_unwritable_path_does_not_raise(tmp_path):
    log.append(tmp_path, rec())          # a directory
    assert log.read(tmp_path / "missing") == []


def test_summary_counts_per_day_and_open_moments():
    at = datetime(2026, 1, 2, 12).timestamp()
    out = log.summarise([rec("media_ended", at), rec("media_ended", at, closed=["typing"])])
    assert "2026-01-02  media_ended  total=2  could_speak=1" in out
