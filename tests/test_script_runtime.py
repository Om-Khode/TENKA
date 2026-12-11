"""The separate Python that generated scripts run on.

Interpreter copying and pip are stubbed; permissions are real, on temp folders.
"""

import json
import os
import subprocess

import pytest

from assistant import service_registry
from assistant.code_executor import script_runtime, win_acl
from assistant.code_executor.packages import TIER2_ALLOWED_PACKAGES


class _Build:
    """Stand-ins for the two slow steps, recording what they were asked."""

    def __init__(self):
        self.copies = 0
        self.installs = 0

    def copy(self, target):
        self.copies += 1
        target.mkdir(parents=True, exist_ok=True)
        (target / "python.exe").write_bytes(b"stub")

    def install(self, site_packages):
        self.installs += 1


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    folder = tmp_path / "runtime"
    monkeypatch.setattr(script_runtime, "runtime_dir", lambda: folder)
    return folder


@pytest.fixture
def build(monkeypatch):
    stub = _Build()
    monkeypatch.setattr(script_runtime, "_copy_interpreter", stub.copy)
    monkeypatch.setattr(script_runtime, "_install_packages", stub.install)
    return stub


def _marker(folder):
    return folder / script_runtime._MARKER


def test_a_finished_runtime_is_not_rebuilt(runtime, build):
    first = script_runtime.ensure_runtime()
    second = script_runtime.ensure_runtime()
    assert first == second == runtime / "python.exe"
    assert (build.copies, build.installs) == (1, 1)


def test_missing_marker_rebuilds(runtime, build):
    runtime.mkdir()
    (runtime / "python.exe").write_bytes(b"half built")
    (runtime / "leftover.txt").write_text("from the interrupted build")
    script_runtime.ensure_runtime()
    assert build.copies == 1
    assert not (runtime / "leftover.txt").exists()
    assert _marker(runtime).exists()


@pytest.mark.parametrize("field, value", [
    ("schema_version", 0),
    ("packages_hash", "an older package list"),
    ("python", "3.9.0"),
])
def test_old_marker_rebuilds(runtime, build, field, value):
    script_runtime.ensure_runtime()
    marker = json.loads(_marker(runtime).read_text(encoding="utf-8"))
    marker[field] = value
    _marker(runtime).write_text(json.dumps(marker), encoding="utf-8")
    script_runtime.ensure_runtime()
    assert build.copies == 2


@pytest.mark.parametrize("step", ["_copy_interpreter", "_install_packages"])
def test_failed_build_leaves_no_marker(runtime, build, monkeypatch, step):
    def fail(_path):
        raise OSError("disk full")

    monkeypatch.setattr(script_runtime, step, fail)
    with pytest.raises(script_runtime.RuntimeBuildError):
        script_runtime.ensure_runtime()
    assert not _marker(runtime).exists()


@pytest.mark.parametrize("name", ["leftpad", "neonize"])
def test_package_off_the_list_is_refused(runtime, build, name):
    ok, message = script_runtime.ensure_packages(["requests", name])
    assert not ok
    assert name in message
    assert (build.copies, build.installs) == (0, 0)


def test_listed_packages_are_accepted(runtime, build):
    assert script_runtime.ensure_packages(["requests", "numpy"]) == (True, "")
    assert build.installs == 1


def test_install_is_pinned_and_wheels_only(runtime, monkeypatch):
    commands = []

    def record(command, **_kwargs):
        commands.append([str(part) for part in command])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(script_runtime.subprocess, "run", record)
    script_runtime._install_packages(runtime / "Lib" / "site-packages")
    (command,) = commands
    assert "--only-binary=:all:" in command
    pins = script_runtime._pinned_packages()
    assert pins
    for name, version in pins.items():
        assert f"{name}=={version}" in command


def test_failed_install_is_an_error(runtime, monkeypatch):
    monkeypatch.setattr(
        script_runtime.subprocess, "run",
        lambda command, **_k: subprocess.CompletedProcess(command, 1, "", "no wheel"))
    with pytest.raises(OSError, match="no wheel"):
        script_runtime._install_packages(runtime / "Lib" / "site-packages")


def test_every_script_package_is_pinned():
    # Messaging SDKs run inside TENKA, never in a script. kociemba ships no
    # ready-built package, and building one would run its setup code unwalled.
    expected = (TIER2_ALLOWED_PACKAGES
                - set(service_registry.DEVICE_AUTH_PACKAGE_MAP) - {"kociemba"})
    assert set(script_runtime._pinned_packages()) == expected


def test_grant_applies_to_files_moved_in(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    sid = win_acl.capability_sid(win_acl.CAP_RUNTIME)
    win_acl.grant(tree, sid, "read", "all")
    outside = tmp_path / "built-elsewhere"
    outside.mkdir()
    (outside / "module.py").write_text("x = 1")
    moved = tree / "module.py"
    os.rename(outside / "module.py", moved)
    assert not win_acl.has_access(moved, sid, "read"), "a moved file kept the grant"

    script_runtime._share_with_scripts(tree)

    assert win_acl.has_access(moved, sid, "read")


def test_grant_and_revoke(tmp_path):
    target = tmp_path / "file.txt"
    target.write_text("x")
    sid = win_acl.capability_sid(win_acl.CAP_FILES)
    assert not win_acl.has_access(target, sid, "read")
    win_acl.grant(target, sid, "read", "none")
    assert win_acl.has_access(target, sid, "read")
    assert not win_acl.has_access(target, sid, "modify")
    win_acl.revoke(target, sid)
    assert not win_acl.has_access(target, sid, "read")


def test_folders_only_grant_reaches_subfolders_but_not_files(tmp_path):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "file.txt").write_text("x")
    sid = win_acl.capability_sid(win_acl.CAP_FILES)
    win_acl.grant(root, sid, "read", "folders")
    assert win_acl.has_access(root / "sub", sid, "read")
    assert not win_acl.has_access(root / "file.txt", sid, "read")


def test_the_two_capabilities_differ():
    runtime_sid = win_acl.capability_sid(win_acl.CAP_RUNTIME)
    files_sid = win_acl.capability_sid(win_acl.CAP_FILES)
    assert runtime_sid.startswith("S-1-15-3-")
    assert runtime_sid != files_sid
