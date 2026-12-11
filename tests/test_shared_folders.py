"""Folders scripts may read. Temp folders only; reads are checked from inside a
real sandboxed script.
"""

import _winapi
import itertools
import json
import os
from pathlib import Path

import pytest

from assistant import config
from assistant.code_executor import shared_folders, win_acl
from assistant.code_executor.win_sandbox import Limits, run_contained

_ids = itertools.count()

pytestmark = pytest.mark.usefixtures("sandbox_runtime")


@pytest.fixture(autouse=True)
def data_folder(tmp_path, monkeypatch):
    folder = tmp_path / "tenka-data"
    folder.mkdir()
    monkeypatch.setattr(config, "SANDBOX_DIR", folder)
    return folder


@pytest.fixture
def shared(tmp_path, monkeypatch):
    folder = tmp_path / "shared"
    (folder / "sub").mkdir(parents=True)
    (folder / "note.txt").write_text("hello")
    (folder / "sub" / "deep.txt").write_text("deeper")
    share(monkeypatch, folder)
    return folder


@pytest.fixture
def private(tmp_path):
    folder = tmp_path / "private"
    folder.mkdir()
    (folder / "secret.txt").write_text("private")
    return folder


def share(monkeypatch, *folders):
    monkeypatch.setattr(config, "CODE_SHARED_FOLDERS", [str(f) for f in folders])


@pytest.fixture
def sandboxed(tmp_path):
    def run(code, *, capabilities=(win_acl.CAP_FILES,)):
        scratch = tmp_path / f"scratch{next(_ids)}"
        scratch.mkdir()
        script = scratch / "script.py"
        script.write_text(code, encoding="utf-8")
        result = run_contained(script, scratch=scratch, env={}, capabilities=capabilities,
                               internet=False, limits=Limits())
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    return run


@pytest.fixture
def can_read(sandboxed):
    def check(*paths, **kwargs):
        return sandboxed(
            "import json\n"
            "out = []\n"
            f"for path in {[str(p) for p in paths]!r}:\n"
            "    try:\n"
            "        open(path, 'rb').close(); out.append(True)\n"
            "    except OSError:\n"
            "        out.append(False)\n"
            "print(json.dumps(out))\n", **kwargs)
    return check


# ─── What gets shared ────────────────────────────────────────────────────────

def test_shared_file_and_subfolder_are_readable(shared, can_read):
    assert shared_folders.refresh() == [shared.resolve()]
    assert can_read(shared / "note.txt", shared / "sub" / "deep.txt") == [True, True]


def test_only_a_run_with_the_capability_can_read(shared, can_read):
    shared_folders.refresh()
    assert can_read(shared / "note.txt", capabilities=()) == [False]


def test_shared_file_cannot_be_written_renamed_or_deleted(shared, sandboxed):
    shared_folders.refresh()
    note = str(shared / "note.txt")
    results = sandboxed(
        "import json, os\n"
        f"note = {note!r}\n"
        f"folder = {str(shared)!r}\n"
        "out = {}\n"
        "for name, action in {\n"
        "    'write': lambda: open(note, 'a').close(),\n"
        "    'rename': lambda: os.rename(note, note + '.moved'),\n"
        "    'delete': lambda: os.remove(note),\n"
        "    'create': lambda: open(os.path.join(folder, 'new.txt'), 'w').close(),\n"
        "}.items():\n"
        "    try:\n"
        "        action(); out[name] = 'done'\n"
        "    except OSError:\n"
        "        out[name] = 'refused'\n"
        "print(json.dumps(out))\n")
    assert results == dict.fromkeys(["write", "rename", "delete", "create"], "refused")
    assert (shared / "note.txt").read_text() == "hello"


def test_hard_linked_file_is_not_shared(shared, private, can_read):
    os.link(private / "secret.txt", shared / "innocent.txt")
    shared_folders.refresh()
    assert can_read(shared / "note.txt", shared / "innocent.txt",
                    private / "secret.txt") == [True, False, False]


def test_junction_exposes_nothing(shared, private, can_read):
    _winapi.CreateJunction(str(private), str(shared / "shortcut"))
    shared_folders.refresh()
    assert can_read(shared / "note.txt", shared / "shortcut" / "secret.txt",
                    private / "secret.txt") == [True, False, False]


def test_file_moved_in_later_is_readable_after_refresh(shared, private, can_read):
    shared_folders.refresh()
    (private / "album").mkdir()
    (private / "album" / "photo.txt").write_text("x")
    os.rename(private / "secret.txt", shared / "moved.txt")
    os.rename(private / "album", shared / "album")
    paths = (shared / "moved.txt", shared / "album" / "photo.txt")
    assert can_read(*paths) == [False, False], "moved files already had the permission"
    shared_folders.refresh()
    assert can_read(*paths) == [True, True]


def test_removed_folder_is_revoked(shared, can_read, monkeypatch):
    shared_folders.refresh()
    paths = (shared / "note.txt", shared / "sub" / "deep.txt")
    assert can_read(*paths) == [True, True]
    share(monkeypatch)
    assert shared_folders.refresh() == []
    assert can_read(*paths) == [False, False]


def test_empty_setting_shares_nothing(monkeypatch):
    share(monkeypatch)
    assert shared_folders.refresh() == []


# ─── Folders that are never shared ───────────────────────────────────────────

def _repo() -> Path:
    return Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("pick", [
    lambda data: Path(data.anchor),
    lambda data: Path.home(),
    lambda data: Path.home().parent,
    lambda data: data,
    lambda data: data / "memory",
    lambda data: data.parent,
    lambda data: Path(str(data).upper()),
    lambda data: _repo(),
    lambda data: _repo() / "assistant",
], ids=["drive", "user_folder", "above_user_folder", "data", "inside_data",
        "above_data", "data_in_capitals", "source", "inside_source"])
def test_dangerous_folders_are_refused(pick, data_folder):
    (data_folder / "memory").mkdir()
    Path.home().mkdir(parents=True, exist_ok=True)
    assert shared_folders.refusal_reason(pick(data_folder))


def test_an_ordinary_folder_is_not_refused(shared):
    assert shared_folders.refusal_reason(shared) is None


def test_refused_folder_is_not_granted(shared, data_folder, monkeypatch):
    share(monkeypatch, data_folder, shared)
    assert shared_folders.refresh() == [shared.resolve()]
    sid = win_acl.capability_sid(win_acl.CAP_FILES)
    assert not win_acl.has_access(data_folder, sid, "read")


# ─── Awkward input ───────────────────────────────────────────────────────────

def test_missing_folder_is_skipped(shared, tmp_path, monkeypatch):
    share(monkeypatch, tmp_path / "not there", shared)
    assert shared_folders.refresh() == [shared.resolve()]


def test_unicode_and_spaces_work(tmp_path, monkeypatch, can_read):
    folder = tmp_path / "my photos ✓ फ़ोटो"
    folder.mkdir()
    (folder / "résumé 1.txt").write_text("x")
    share(monkeypatch, folder)
    shared_folders.refresh()
    assert can_read(folder / "résumé 1.txt") == [True]


def test_file_that_refuses_the_grant_is_skipped(shared, monkeypatch):
    real_grant = win_acl.grant

    def grant(path, *args):
        if Path(path).name == "note.txt":
            raise PermissionError("in use")
        real_grant(path, *args)

    monkeypatch.setattr(shared_folders.win_acl, "grant", grant)
    assert shared_folders.refresh() == [shared.resolve()]
    sid = win_acl.capability_sid(win_acl.CAP_FILES)
    assert win_acl.has_access(shared / "sub" / "deep.txt", sid, "read")
    assert not win_acl.has_access(shared / "note.txt", sid, "read")


@pytest.mark.parametrize("content", ["not json", '{"schema_version": 0, "folders": 5}'])
def test_unreadable_record_does_not_stop_sharing(shared, data_folder, content):
    record = data_folder / "sandbox" / "shared.json"
    record.parent.mkdir(parents=True)
    record.write_text(content, encoding="utf-8")
    assert shared_folders.refresh() == [shared.resolve()]
