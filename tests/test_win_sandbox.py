"""The wall around generated scripts. These start real sandboxed processes.

None of them can move the mouse, type, or open anything: that is what they check.
The microphone test opens and closes it without recording; the volume test sets
the volume to what it already is.

The first run builds the script runtime, which downloads packages once.
"""

import itertools
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from assistant.code_executor import win_sandbox
from assistant.code_executor.win_sandbox import Limits, WallError, run_contained
from assistant.core.abort import UserAborted, abort

_ids = itertools.count()

pytestmark = pytest.mark.usefixtures("sandbox_runtime")


@pytest.fixture
def new_scratch(tmp_path):
    def make():
        folder = tmp_path / f"scratch{next(_ids)}"
        folder.mkdir()
        return folder
    return make


@pytest.fixture
def run(new_scratch):
    def go(code, *, scratch=None, internet=False, env=None, limits=Limits()):
        scratch = scratch or new_scratch()
        script = scratch / "script.py"
        script.write_text(code, encoding="utf-8")
        return run_contained(script, scratch=scratch, env=env or {}, capabilities=(),
                             internet=internet, limits=limits)
    return go


def attempt(body: str) -> str:
    """A script that prints ALLOWED if `body` runs, BLOCKED if it raises."""
    indented = "\n".join("    " + line for line in body.strip().splitlines())
    return (f"try:\n{indented}\nexcept BaseException as e:\n"
            f"    print('BLOCKED', type(e).__name__)\n"
            f"else:\n    print('ALLOWED')\n")


def assert_blocked(result):
    assert result.stdout.startswith("BLOCKED"), (result.stdout, result.stderr)


def _host_is_online() -> bool:
    # In a child process: the test run itself is barred from the network.
    probe = "import socket; socket.create_connection(('1.1.1.1', 443), timeout=5)"
    return subprocess.run([sys.executable, "-c", probe], capture_output=True).returncode == 0


# ─── The permitted path ──────────────────────────────────────────────────────

def test_ordinary_script_runs(run):
    result = run("print(2 + 2)")
    assert (result.returncode, result.stdout.strip(), result.killed) == (0, "4", None)


def test_script_can_write_in_its_own_folder(run):
    result = run("open('made.txt', 'w').write('hi'); print(open('made.txt').read())")
    assert result.stdout.strip() == "hi", result.stderr


def test_offline_libraries_import(run):
    result = run("import requests, numpy, pandas, cv2, bs4, httpx, openpyxl, docx, psutil\n"
                 "print('ok')")
    assert result.stdout.strip() == "ok", result.stderr


def test_online_libraries_import(run):
    result = run("import spotipy, googleapiclient.discovery, google_auth_oauthlib\nprint('ok')",
                 internet=True)
    assert result.stdout.strip() == "ok", result.stderr


# ─── Files ───────────────────────────────────────────────────────────────────

def test_reads_nothing_outside_scratch(run, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("private")
    assert_blocked(run(attempt(f"open({str(secret)!r}).read()")))


def test_cannot_read_another_runs_scratch(run, new_scratch):
    first = new_scratch()
    held = threading.Thread(target=run, args=(
        "import time; open('mine.txt', 'w').write('result'); time.sleep(6)",),
        kwargs={"scratch": first})
    held.start()
    try:
        deadline = time.time() + 30
        while not (first / "mine.txt").exists():
            assert time.time() < deadline, "the first run never wrote its file"
            time.sleep(0.1)
        assert_blocked(run(attempt(f"open({str(first / 'mine.txt')!r}).read()")))
    finally:
        held.join(60)


# ─── Network ─────────────────────────────────────────────────────────────────

@pytest.mark.skipif(not _host_is_online(), reason="this machine is offline")
@pytest.mark.parametrize("body", [
    "import socket; socket.create_connection(('1.1.1.1', 443), timeout=5)",
    "import socket; socket.getaddrinfo('example.com', 443)",
], ids=["connect", "name_lookup"])
def test_offline_has_no_network(run, body):
    assert_blocked(run(attempt(body)))


@pytest.mark.skipif(not _host_is_online(), reason="this machine is offline")
def test_internet_run_can_connect(run):
    result = run(attempt("import socket; socket.create_connection(('1.1.1.1', 443), timeout=10)"),
                 internet=True)
    assert result.stdout.strip() == "ALLOWED", result.stderr


# ─── The rest of the PC ──────────────────────────────────────────────────────

def test_cannot_start_a_process(run):
    assert_blocked(run(attempt(
        "import os, subprocess\n"
        "cmd = os.path.join(os.environ['SystemRoot'], 'System32', 'cmd.exe')\n"
        "subprocess.run([cmd, '/c', 'ver'], capture_output=True, check=True)")))


def test_cannot_copy_screen(run):
    assert_blocked(run(attempt("""
import ctypes
from ctypes import wintypes
u, g = ctypes.windll.user32, ctypes.windll.gdi32
u.GetDC.restype = wintypes.HDC
g.CreateCompatibleDC.restype = wintypes.HDC
g.CreateCompatibleDC.argtypes = [wintypes.HDC]
g.CreateCompatibleBitmap.restype = wintypes.HBITMAP
g.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
g.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
g.BitBlt.argtypes = [wintypes.HDC] + [ctypes.c_int] * 4 + [wintypes.HDC, ctypes.c_int,
                     ctypes.c_int, wintypes.DWORD]
screen = u.GetDC(None)
assert screen
memory = g.CreateCompatibleDC(screen)
g.SelectObject(memory, g.CreateCompatibleBitmap(screen, 8, 8))
assert g.BitBlt(memory, 0, 0, 8, 8, screen, 0, 0, 0x00CC0020)
""")))


def test_cannot_open_microphone(run):
    assert_blocked(run(attempt("""
import ctypes
from ctypes import wintypes
class FORMAT(ctypes.Structure):
    _fields_ = [('tag', wintypes.WORD), ('channels', wintypes.WORD), ('rate', wintypes.DWORD),
                ('bytes', wintypes.DWORD), ('align', wintypes.WORD), ('bits', wintypes.WORD),
                ('extra', wintypes.WORD)]
fmt = FORMAT(1, 1, 16000, 32000, 2, 16, 0)
handle = ctypes.c_void_p()
code = ctypes.windll.winmm.waveInOpen(ctypes.byref(handle), 0xFFFFFFFF, ctypes.byref(fmt), 0, 0, 0)
assert code == 0
ctypes.windll.winmm.waveInClose(handle)
""")))


def test_cannot_set_volume(run):
    assert_blocked(run(attempt("""
from pycaw.pycaw import AudioUtilities
endpoint = AudioUtilities.GetSpeakers().EndpointVolume
endpoint.SetMasterVolumeLevelScalar(endpoint.GetMasterVolumeLevelScalar(), None)
""")))


def test_cannot_open_clipboard(run):
    assert_blocked(run(attempt(
        "import ctypes\nassert ctypes.windll.user32.OpenClipboard(None)\n"
        "ctypes.windll.user32.CloseClipboard()")))


def test_environment_holds_only_what_was_given(run, monkeypatch):
    monkeypatch.setenv("TENKA_TEST_SECRET", "not for scripts")
    result = run("import os; print(os.environ.get('GIVEN'), 'TENKA_TEST_SECRET' in os.environ)",
                 env={"GIVEN": "yes"})
    assert result.stdout.strip() == "yes False", result.stderr


# ─── Fail closed ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("step", [
    "_create_profile", "_create_desktop", "_attribute_list", "_attach_job",
])
def test_setup_failure_runs_nothing(run, new_scratch, monkeypatch, step):
    def fail(*_args, **_kwargs):
        raise OSError(f"forced failure in {step}")

    monkeypatch.setattr(win_sandbox, step, fail)
    scratch = new_scratch()
    with pytest.raises(WallError):
        run("open('ran.txt', 'w').write('x')", scratch=scratch)
    time.sleep(1)
    assert not (scratch / "ran.txt").exists()


def test_unusable_environment_runs_nothing(run, new_scratch):
    scratch = new_scratch()
    with pytest.raises(WallError):
        run("open('ran.txt', 'w').write('x')", scratch=scratch, env={"BAD=NAME": "x"})
    assert not (scratch / "ran.txt").exists()


# ─── Limits ──────────────────────────────────────────────────────────────────

def test_timeout_kills(run):
    started = time.time()
    result = run("while True: pass", limits=Limits(timeout_s=3))
    assert result.killed == "timeout"
    assert time.time() - started < 30


def test_too_much_output_kills(run):
    result = run("while True: print('x' * 1000)", limits=Limits(output_chars=10_000))
    assert result.killed == "output"
    assert len(result.stdout) <= 10_000


def test_too_much_disk_kills(run):
    result = run(
        "import itertools, time\n"
        "for n in itertools.count():\n"
        "    open(f'f{n}', 'wb').write(b'x' * 1_000_000); time.sleep(0.05)\n",
        limits=Limits(scratch_bytes=5_000_000))
    assert result.killed == "disk"


def test_abort_kills_and_raises(run, new_scratch):
    scratch = new_scratch()
    beat = scratch / "beat.txt"

    def press_stop():
        deadline = time.time() + 30
        while not beat.exists() and time.time() < deadline:
            time.sleep(0.1)
        abort.request_abort("test")

    abort.reset()
    stopper = threading.Thread(target=press_stop)
    stopper.start()
    try:
        with pytest.raises(UserAborted):
            run("import time, itertools\n"
                "for n in itertools.count():\n"
                "    open('beat.txt', 'w').write(str(n)); time.sleep(0.1)\n",
                scratch=scratch, limits=Limits(timeout_s=60))
    finally:
        stopper.join(40)
        abort.reset()
    after = beat.read_text()
    time.sleep(1)
    assert beat.read_text() == after, "the script was still running"


def test_odd_output_is_survived(run):
    result = run("import sys\n"
                 "print('snow ☃ 🎉', flush=True)\n"
                 "sys.stdout.buffer.write(b'\\xff\\xfe\\n'); sys.stdout.flush()\n"
                 "print('a' * 5_000_000)\n")
    assert "snow ☃ 🎉" in result.stdout
    assert len(result.stdout) <= Limits().output_chars


# ─── Leftovers ───────────────────────────────────────────────────────────────

def _profile_folder(name: str) -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "Packages" / name


def test_a_finished_run_leaves_no_identity_behind(run):
    before = set(win_sandbox._leftover_profiles())
    run("print(1)")
    assert set(win_sandbox._leftover_profiles()) == before


def test_leftover_profile_is_cleaned():
    name = "tenka.run.testleftover"
    win_sandbox._free_sid(win_sandbox._create_profile(name))
    assert _profile_folder(name).exists()
    win_sandbox.cleanup_leftovers()
    assert not _profile_folder(name).exists()
