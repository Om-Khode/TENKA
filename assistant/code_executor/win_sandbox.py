"""win_sandbox.py — Run a script inside a wall that Windows enforces.

Each run gets:
- its own identity (a less-privileged AppContainer), so it can read only what
  that identity or its capabilities were granted;
- its own hidden desktop, so it cannot see or touch the user's;
- no child processes, a one-process Job Object, and a memory cap;
- an environment built from nothing;
- limits on time, output and disk, enforced from outside.

If any part cannot be set up, nothing runs. All parts are needed: each closes
something the others leave open.
"""

import ctypes
import ctypes.wintypes as wintypes
import logging
import msvcrt
import os
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..core.abort import UserAborted, abort
from . import script_runtime, win_acl

logger = logging.getLogger("code_executor")

_PREFIX = "tenka.run."
_INTERNET_CAPABILITY_SID = "S-1-15-3-1"
# Needed by Python and COM inside a less-privileged container.
_BASE_CAPABILITIES = (win_acl.CAP_RUNTIME, "registryRead", "lpacCom")

_ATTR_HANDLE_LIST = 0x00020002
_ATTR_SECURITY_CAPABILITIES = 0x00020009
_ATTR_CHILD_PROCESS_POLICY = 0x0002000E
_ATTR_ALL_APP_PACKAGES_POLICY = 0x0002000F

_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x400
_CREATE_SUSPENDED = 0x4
# Not CREATE_NO_WINDOW: a console needs a helper process, which is forbidden.
_DETACHED_PROCESS = 0x8
_STARTF_USESTDHANDLES = 0x100

_JOB_KILL_ON_CLOSE = 0x2000
_JOB_ACTIVE_PROCESS = 0x8
_JOB_PROCESS_MEMORY = 0x100
_JOB_CLASS_UI = 4
_JOB_CLASS_EXTENDED = 9
_ALL_UI_RESTRICTIONS = 0xFF

_WAIT_TIMEOUT = 0x102
_POLL_MS = 100
_DISK_CHECK_S = 0.5

_live: set[str] = set()
_live_lock = threading.Lock()


# ─── Public types ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Limits:
    timeout_s: float = 30.0
    output_chars: int = 200_000
    scratch_bytes: int = 500 * 1024 * 1024
    memory_bytes: int = 1024 ** 3


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str
    stderr: str
    killed: str | None  # None, "timeout", "output" or "disk"


class WallError(RuntimeError):
    """The wall could not be set up, so nothing ran."""


# ─── Windows structures ──────────────────────────────────────────────────────

class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [("AppContainerSid", ctypes.c_void_p),
                ("Capabilities", ctypes.POINTER(_SID_AND_ATTRIBUTES)),
                ("CapabilityCount", wintypes.DWORD),
                ("Reserved", wintypes.DWORD)]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]


class _STARTUPINFO(ctypes.Structure):
    _fields_ = (
        [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
         ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR)]
        + [(name, wintypes.DWORD) for name in (
            "dwX", "dwY", "dwXSize", "dwYSize", "dwXCountChars", "dwYCountChars",
            "dwFillAttribute", "dwFlags")]
        + [("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
           ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
           ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]
    )


class _STARTUPINFOEX(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFO), ("lpAttributeList", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


class _BASIC_LIMITS(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD)]


class _EXTENDED_LIMITS(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BASIC_LIMITS),
                ("IoInfo", ctypes.c_ulonglong * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


# ─── Windows functions ───────────────────────────────────────────────────────

def _declare(dll, name, restype, *argtypes):
    function = getattr(dll, name)
    function.restype = restype
    function.argtypes = list(argtypes)
    return function


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_userenv = ctypes.WinDLL("userenv", use_last_error=True)

_H, _D, _B, _P, _S = (wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL,
                      ctypes.c_void_p, wintypes.LPCWSTR)

_InitAttributes = _declare(_kernel32, "InitializeProcThreadAttributeList", _B,
                           _P, _D, _D, ctypes.POINTER(ctypes.c_size_t))
_UpdateAttribute = _declare(_kernel32, "UpdateProcThreadAttribute", _B,
                            _P, _D, ctypes.c_size_t, _P, ctypes.c_size_t, _P, _P)
_DeleteAttributes = _declare(_kernel32, "DeleteProcThreadAttributeList", None, _P)
_CreateProcess = _declare(_kernel32, "CreateProcessW", _B,
                          _S, wintypes.LPWSTR, _P, _P, _B, _D, _P, _S, _P,
                          ctypes.POINTER(_PROCESS_INFORMATION))
_CreateJob = _declare(_kernel32, "CreateJobObjectW", _H, _P, _S)
_SetJob = _declare(_kernel32, "SetInformationJobObject", _B, _H, ctypes.c_int, _P, _D)
_AssignJob = _declare(_kernel32, "AssignProcessToJobObject", _B, _H, _H)
_ResumeThread = _declare(_kernel32, "ResumeThread", _D, _H)
_Wait = _declare(_kernel32, "WaitForSingleObject", _D, _H, _D)
_Terminate = _declare(_kernel32, "TerminateProcess", _B, _H, wintypes.UINT)
_ExitCode = _declare(_kernel32, "GetExitCodeProcess", _B, _H, ctypes.POINTER(_D))
_CloseHandle = _declare(_kernel32, "CloseHandle", _B, _H)
_CurrentProcess = _declare(_kernel32, "GetCurrentProcess", _H)
_LocalFree = _declare(_kernel32, "LocalFree", _P, _P)

_OpenToken = _declare(_advapi32, "OpenProcessToken", _B, _H, _D, ctypes.POINTER(_H))
_TokenInfo = _declare(_advapi32, "GetTokenInformation", _B,
                      _H, ctypes.c_int, _P, _D, ctypes.POINTER(_D))
_SidToText = _declare(_advapi32, "ConvertSidToStringSidW", _B,
                      _P, ctypes.POINTER(wintypes.LPWSTR))
_TextToSid = _declare(_advapi32, "ConvertStringSidToSidW", _B, _S, ctypes.POINTER(_P))
_TextToDescriptor = _declare(_advapi32, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                             _B, _S, _D, ctypes.POINTER(_P), _P)
_FreeSid = _declare(_advapi32, "FreeSid", _P, _P)

_CreateDesktop = _declare(_user32, "CreateDesktopW", _H, _S, _P, _P, _D, _D, _P)
_CloseDesktop = _declare(_user32, "CloseDesktop", _B, _H)

_CreateProfile = _declare(_userenv, "CreateAppContainerProfile", ctypes.c_long,
                          _S, _S, _S, _P, _D, ctypes.POINTER(_P))
_DeleteProfile = _declare(_userenv, "DeleteAppContainerProfile", ctypes.c_long, _S)


def _check(ok, what: str):
    if not ok:
        error = ctypes.get_last_error()
        raise OSError(f"{what} failed (Windows error {error})")
    return ok


# ─── Identity ────────────────────────────────────────────────────────────────

def _create_profile(name: str):
    """A new AppContainer identity. Returns its SID; free it with `_free_sid`."""
    sid = ctypes.c_void_p()
    result = _CreateProfile(name, name, name, None, 0, ctypes.byref(sid))
    if result != 0:
        raise OSError(f"creating the sandbox identity failed (0x{result & 0xFFFFFFFF:08X})")
    return sid


def _free_sid(sid) -> None:
    _FreeSid(sid)


def _sid_text(sid) -> str:
    text = wintypes.LPWSTR()
    _check(_SidToText(sid, ctypes.byref(text)), "reading a security identifier")
    value = text.value
    _LocalFree(text)
    return value


def _current_user_sid() -> str:
    token = wintypes.HANDLE()
    _check(_OpenToken(_CurrentProcess(), 0x8, ctypes.byref(token)), "opening the process token")
    try:
        size = wintypes.DWORD()
        _TokenInfo(token, 1, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        _check(_TokenInfo(token, 1, buffer, size, ctypes.byref(size)), "reading the user")
        return _sid_text(ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0])
    finally:
        _CloseHandle(token)


def _leftover_profiles() -> list[str]:
    packages = Path(os.environ["LOCALAPPDATA"]) / "Packages"
    with _live_lock:
        live = set(_live)
    try:
        names = [entry.name.lower() for entry in packages.iterdir()]
    except OSError:
        return []
    return [n for n in names if n.startswith(_PREFIX) and n not in live]


def cleanup_leftovers() -> None:
    """Remove identities left by a run that was killed along with TENKA."""
    for name in _leftover_profiles():
        _DeleteProfile(name)
        logger.info(f"[CODE] Removed a leftover sandbox identity: {name}")


# ─── Desktop ─────────────────────────────────────────────────────────────────

def _create_desktop(name: str, package_sid: str):
    """A desktop that is never shown, open to the user and to this one run."""
    descriptor = ctypes.c_void_p()
    sddl = f"D:(A;;GA;;;{_current_user_sid()})(A;;GA;;;{package_sid})S:(ML;;NW;;;LW)"
    _check(_TextToDescriptor(sddl, 1, ctypes.byref(descriptor), None), "describing the desktop")
    try:
        attributes = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False)
        desktop = _CreateDesktop(name, None, None, 0, 0x10000000, ctypes.byref(attributes))
        return _check(desktop, "creating the hidden desktop")
    finally:
        _LocalFree(descriptor)


# ─── Process setup ───────────────────────────────────────────────────────────

def _attribute_list(attributes):
    """A process attribute list holding each (id, ctypes value) pair."""
    size = ctypes.c_size_t()
    _InitAttributes(None, len(attributes), 0, ctypes.byref(size))
    buffer = ctypes.create_string_buffer(size.value)
    _check(_InitAttributes(buffer, len(attributes), 0, ctypes.byref(size)),
           "preparing process settings")
    for identifier, value in attributes:
        _check(_UpdateAttribute(buffer, 0, identifier, ctypes.byref(value),
                                ctypes.sizeof(value), None, None),
               f"applying process setting 0x{identifier:X}")
    return buffer


def _attach_job(process, limits: Limits):
    job = _check(_CreateJob(None, None), "creating the job")
    try:
        extended = _EXTENDED_LIMITS()
        basic = extended.BasicLimitInformation
        basic.LimitFlags = _JOB_KILL_ON_CLOSE | _JOB_ACTIVE_PROCESS | _JOB_PROCESS_MEMORY
        basic.ActiveProcessLimit = 1
        extended.ProcessMemoryLimit = limits.memory_bytes
        _check(_SetJob(job, _JOB_CLASS_EXTENDED, ctypes.byref(extended),
                       ctypes.sizeof(extended)), "limiting the job")
        ui = wintypes.DWORD(_ALL_UI_RESTRICTIONS)
        _check(_SetJob(job, _JOB_CLASS_UI, ctypes.byref(ui), ctypes.sizeof(ui)),
               "restricting the job")
        _check(_AssignJob(job, process), "putting the script in the job")
    except OSError:
        _CloseHandle(job)
        raise
    return job


def _environment_block(env: dict[str, str], scratch: Path, runtime: Path):
    base = {
        "SystemRoot": os.environ["SystemRoot"],
        "SystemDrive": os.environ.get("SystemDrive", "C:"),
        "LOCALAPPDATA": os.environ["LOCALAPPDATA"],  # Windows will not start without it
        "TEMP": str(scratch),
        "TMP": str(scratch),
        "PATH": str(runtime),
    }
    reserved = {name.upper() for name in base}
    given = {k: v for k, v in env.items() if k.upper() not in reserved}
    for name, value in given.items():
        if not name or "=" in name or "\0" in name or "\0" in value:
            raise OSError(f"unusable environment variable: {name!r}")
    block = {**given, **base}
    text = "".join(f"{k}={v}\0" for k, v in sorted(block.items(), key=lambda kv: kv[0].upper()))
    return ctypes.create_unicode_buffer(text + "\0")


@contextmanager
def _binary_sids(texts):
    pointers = []
    try:
        for text in texts:
            pointer = ctypes.c_void_p()
            _check(_TextToSid(text, ctypes.byref(pointer)), "reading a capability")
            pointers.append(pointer)
        yield pointers
    finally:
        for pointer in pointers:
            _LocalFree(pointer)


# ─── Output ──────────────────────────────────────────────────────────────────

class _Output:
    """Collects both pipes, and stops keeping bytes once the limit is passed."""

    def __init__(self, limit: int):
        self.limit = limit
        self.total = 0
        self.over = False
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []

    def collect(self, descriptor: int) -> list[bytes]:
        chunks: list[bytes] = []

        def read():
            try:
                while True:
                    chunk = os.read(descriptor, 65536)
                    if not chunk:
                        return
                    with self._lock:
                        room = self.limit - self.total
                        self.total += len(chunk)
                        if self.total > self.limit:
                            self.over = True
                        if room > 0:
                            chunks.append(chunk[:room])
            except OSError:
                return
            finally:
                os.close(descriptor)

        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        self._threads.append(thread)
        return chunks

    def finish(self) -> None:
        for thread in self._threads:
            thread.join(5)

    def text(self, chunks: list[bytes]) -> str:
        return b"".join(chunks).decode("utf-8", "replace").replace("\r\n", "\n")[:self.limit]


def _folder_size(folder: Path) -> int:
    total, pending = 0, [str(folder)]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _watch(process, scratch: Path, output: _Output, limits: Limits) -> str | None:
    """Wait for the script to end. Returns which limit stopped it, if one did."""
    started = time.monotonic()
    next_disk_check = started
    while _Wait(process, _POLL_MS) == _WAIT_TIMEOUT:
        if abort.is_aborted():
            logger.info("[CODE] Script stopped by user")
            _Terminate(process, 1)
            raise UserAborted(abort.reason or "esc_hold")
        now = time.monotonic()
        if output.over:
            return "output"
        if now - started >= limits.timeout_s:
            return "timeout"
        if now >= next_disk_check:
            next_disk_check = now + _DISK_CHECK_S
            if _folder_size(scratch) > limits.scratch_bytes:
                return "disk"
    return None


# ─── Run ─────────────────────────────────────────────────────────────────────

def run_contained(script: Path, *, scratch: Path, env: dict[str, str],
                  capabilities: tuple[str, ...], internet: bool,
                  limits: Limits, inherit_handles: tuple[int, ...] = ()) -> RunResult:
    """Run `script` inside the wall, with `scratch` as the only writable folder.

    `capabilities` are names granting extra read access (see `win_acl`);
    `internet` allows outbound connections. Raises `WallError` if the wall
    cannot be set up and `UserAborted` if the user stops it.
    """
    abort.raise_if_aborted()
    try:
        python = script_runtime.ensure_runtime()
    except script_runtime.RuntimeBuildError as e:
        raise WallError(str(e)) from e

    name = f"{_PREFIX}{uuid.uuid4().hex[:12]}"
    with _live_lock:
        _live.add(name)
    package_sid = desktop = job = attributes = None
    process = _PROCESS_INFORMATION()
    open_fds: set[int] = set()
    try:
        package_sid = _create_profile(name)
        package_text = _sid_text(package_sid)
        win_acl.grant(scratch, package_text, "modify", "all")
        desktop_name = name.replace(".", "-")
        desktop = _create_desktop(desktop_name, package_text)

        out_read, out_write = os.pipe()
        err_read, err_write = os.pipe()
        no_input = os.open(os.devnull, os.O_RDONLY)
        open_fds.update((out_read, out_write, err_read, err_write, no_input))
        std = [msvcrt.get_osfhandle(fd) for fd in (no_input, out_write, err_write)]
        inherited = [*std, *inherit_handles]
        for handle in inherited:
            os.set_handle_inheritable(handle, True)

        wanted = [win_acl.capability_sid(n)
                  for n in dict.fromkeys((*_BASE_CAPABILITIES, *capabilities))]
        if internet:
            wanted.append(_INTERNET_CAPABILITY_SID)

        with _binary_sids(wanted) as sids:
            granted = (_SID_AND_ATTRIBUTES * len(sids))(
                *[_SID_AND_ATTRIBUTES(s, 0x4) for s in sids])
            security = _SECURITY_CAPABILITIES(package_sid, granted, len(sids), 0)
            handle_array = (wintypes.HANDLE * len(inherited))(*inherited)
            no_children = wintypes.DWORD(1)
            opt_out = wintypes.DWORD(1)  # drop what "any app" may reach
            attributes = _attribute_list([
                (_ATTR_SECURITY_CAPABILITIES, security),
                (_ATTR_HANDLE_LIST, handle_array),
                (_ATTR_CHILD_PROCESS_POLICY, no_children),
                (_ATTR_ALL_APP_PACKAGES_POLICY, opt_out),
            ])

            startup = _STARTUPINFOEX()
            startup.StartupInfo.cb = ctypes.sizeof(startup)
            startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
            startup.StartupInfo.hStdInput = std[0]
            startup.StartupInfo.hStdOutput = std[1]
            startup.StartupInfo.hStdError = std[2]
            startup.StartupInfo.lpDesktop = desktop_name
            startup.lpAttributeList = ctypes.cast(attributes, ctypes.c_void_p)

            # -E -s, not -I: the script's own folder must stay importable.
            command = ctypes.create_unicode_buffer(subprocess.list2cmdline(
                [str(python), "-E", "-s", "-X", "utf8", "-u", str(script)]))
            environment = _environment_block(env, scratch, python.parent)
            _check(_CreateProcess(
                None, command, None, None, True,
                _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT
                | _CREATE_SUSPENDED | _DETACHED_PROCESS,
                environment, str(scratch), ctypes.byref(startup), ctypes.byref(process)),
                "starting the sandboxed script")

        job = _attach_job(process.hProcess, limits)
        for fd in (out_write, err_write, no_input):
            os.close(fd)
            open_fds.discard(fd)

        output = _Output(limits.output_chars)
        out_chunks = output.collect(out_read)
        err_chunks = output.collect(err_read)
        open_fds.difference_update((out_read, err_read))  # the readers close these

        abort.raise_if_aborted()  # last chance before any of it runs
        _check(_ResumeThread(process.hThread) != 0xFFFFFFFF, "starting the script")
        killed = _watch(process.hProcess, scratch, output, limits)
        if killed:
            _Terminate(process.hProcess, 1)
        _Wait(process.hProcess, 5000)
        output.finish()
        if not killed:  # a quick script can overshoot and exit between checks
            if output.over:
                killed = "output"
            elif _folder_size(scratch) > limits.scratch_bytes:
                killed = "disk"
        code = wintypes.DWORD()
        _ExitCode(process.hProcess, ctypes.byref(code))
        return RunResult(code.value, output.text(out_chunks), output.text(err_chunks), killed)
    except OSError as e:
        raise WallError(str(e)) from e
    finally:
        if process.hProcess:
            _Terminate(process.hProcess, 1)  # no effect once it has exited
            _Wait(process.hProcess, 5000)
            _CloseHandle(process.hThread)
            _CloseHandle(process.hProcess)
        if job:
            _CloseHandle(job)
        for fd in open_fds:
            os.close(fd)
        if attributes is not None:
            _DeleteAttributes(attributes)
        if desktop:
            _CloseDesktop(desktop)
        if package_sid is not None:
            _free_sid(package_sid)
            _DeleteProfile(name)
        with _live_lock:
            _live.discard(name)
