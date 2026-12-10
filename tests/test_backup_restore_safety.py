"""A backup holds every database, and a restore happens completely or not at all."""

import ast
import json
import os
import sqlite3
import tarfile
from pathlib import Path

import pytest

from assistant.io.backup import backup_provider_registry, crypto, orchestrator
from assistant.storage.db import _reset_for_testing, get_db, init_db


class _Provider:
    name = "google_drive"

    def __init__(self):
        self.uploads: dict[str, bytes] = {}

    def is_connected(self): return True
    def upload(self, blob, label): self.uploads[label] = blob
    def list_versions(self): return sorted(self.uploads, reverse=True)
    def download(self, label): return self.uploads[label]
    def delete(self, label): del self.uploads[label]


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    from assistant import config

    _reset_for_testing()
    root = tmp_path / "TENKA"
    (root / "memory").mkdir(parents=True)
    (root / "Notes").mkdir()
    (root / "Notes" / "a.md").write_text("a backed up")
    (root / "Notes" / "b.md").write_text("b backed up")
    monkeypatch.setattr(config, "SANDBOX_DIR", root)
    init_db(root / "memory" / "tenka.db")
    yield root
    _reset_for_testing()
    orchestrator.set_unlocked_key(None)


@pytest.fixture
def other_db(sandbox):
    """Another program's database, left open with its rows still in the WAL."""
    path = sandbox / "service_data" / "svc" / "session.db"
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE login (token TEXT)")
    conn.execute("INSERT INTO login VALUES ('paired')")
    conn.commit()
    assert path.with_name("session.db-wal").stat().st_size > 0
    yield path
    conn.close()


def _backup_then_change(sandbox, monkeypatch) -> str:
    """Take a backup, then change the live files. Returns the phrase."""
    phrase = crypto.generate_recovery_phrase()
    orchestrator.set_unlocked_key(crypto.derive_key(phrase))
    monkeypatch.setattr(backup_provider_registry, "_entries",
                        {"google_drive": _Provider()})
    orchestrator.run_backup()
    (sandbox / "Notes" / "a.md").write_text("a live")
    (sandbox / "Notes" / "b.md").write_text("b live")
    return phrase


def _notes(sandbox):
    return [(sandbox / "Notes" / n).read_text() for n in ("a.md", "b.md")]


# ─── what goes into a backup ─────────────────────────────────────────────────

def test_other_databases_are_backed_up_with_their_latest_rows(sandbox, other_db, tmp_path):
    archive = tmp_path / "backup.tar"
    orchestrator._build_archive(archive)

    with tarfile.open(archive) as tar:
        names = tar.getnames()
        tar.extractall(tmp_path / "out", filter="data")

    assert names.count("memory/tenka.db") == 1
    assert not [n for n in names if n.endswith(("-wal", "-shm", "-journal"))]
    conn = sqlite3.connect(str(tmp_path / "out" / "service_data" / "svc" / "session.db"))
    assert conn.execute("SELECT token FROM login").fetchall() == [("paired",)]
    conn.close()


def test_an_unreadable_database_does_not_stop_the_backup(sandbox, tmp_path):
    broken = sandbox / "service_data" / "svc" / "session.db"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"this is not a database" * 100)

    archive = tmp_path / "backup.tar"
    orchestrator._build_archive(archive)

    with tarfile.open(archive) as tar:
        assert "Notes/a.md" in tar.getnames()


# ─── restoring ───────────────────────────────────────────────────────────────

def test_nothing_live_changes_until_the_next_start(sandbox, monkeypatch):
    phrase = _backup_then_change(sandbox, monkeypatch)

    orchestrator.run_restore(phrase)

    assert _notes(sandbox) == ["a live", "b live"]
    assert get_db() is not None


def test_the_next_start_swaps_the_backup_in(sandbox, monkeypatch):
    phrase = _backup_then_change(sandbox, monkeypatch)
    (sandbox / "Notes" / "made_later.md").write_text("keep")
    orchestrator.run_restore(phrase)
    _reset_for_testing()  # the process has exited

    assert orchestrator.apply_pending_restore() is True

    assert _notes(sandbox) == ["a backed up", "b backed up"]
    assert (sandbox / "Notes" / "made_later.md").read_text() == "keep"
    assert not (sandbox / ".restore").exists()
    assert orchestrator.apply_pending_restore() is False


def test_a_file_that_cannot_be_replaced_leaves_everything_as_it_was(sandbox, monkeypatch):
    phrase = _backup_then_change(sandbox, monkeypatch)
    orchestrator.run_restore(phrase)
    _reset_for_testing()
    db_before = (sandbox / "memory" / "tenka.db").read_bytes()
    real_replace = os.replace

    def locked(src, dst):
        if Path(dst) == sandbox / "Notes" / "b.md" and "new" in Path(src).parts:
            raise PermissionError("[WinError 32] file in use")
        return real_replace(src, dst)

    monkeypatch.setattr(orchestrator.os, "replace", locked)

    assert orchestrator.apply_pending_restore() is False

    assert _notes(sandbox) == ["a live", "b live"]
    assert (sandbox / "memory" / "tenka.db").read_bytes() == db_before
    assert not (sandbox / ".restore").exists()


def test_a_failed_download_to_disk_changes_nothing(sandbox, monkeypatch):
    phrase = _backup_then_change(sandbox, monkeypatch)

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(orchestrator.shutil, "copytree", full)

    with pytest.raises(OSError):
        orchestrator.run_restore(phrase)

    assert _notes(sandbox) == ["a live", "b live"]
    assert not (sandbox / ".restore").exists()
    assert get_db() is not None


@pytest.mark.parametrize("marker", [None, "not json", json.dumps({"version": 0})])
def test_an_unfinished_or_outdated_restore_is_never_applied(sandbox, marker):
    pending = sandbox / ".restore"
    (pending / "new" / "Notes").mkdir(parents=True)
    (pending / "new" / "Notes" / "a.md").write_text("half")
    if marker is not None:
        (pending / "ready.json").write_text(marker)

    assert orchestrator.apply_pending_restore() is False

    assert (sandbox / "Notes" / "a.md").read_text() == "a backed up"
    assert not pending.exists()


def test_startup_applies_a_pending_restore_before_the_assistant_runs():
    source = Path(__file__).resolve().parents[1] / "assistant" / "main.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    main = next(n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "main")
    calls = {}
    for node in ast.walk(main):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            calls.setdefault(name, node.lineno)
    assert "apply_pending_restore" in calls
    assert calls["apply_pending_restore"] < calls["async_main"]
