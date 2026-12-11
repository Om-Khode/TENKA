"""runner.py — The one way a generated script gets run.

Gives each run a fresh scratch folder and only what its kind allows, runs it
inside the wall, and turns the outcome into the strings the rest of the code
executor understands. If the wall cannot be set up, the script does not run.
"""

import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from ..core import private_output
from ..core.abort import UserAborted, abort
from . import facts, script_channel, script_runtime, shared_folders, win_acl, win_sandbox
from .run_kinds import KINDS, LOCAL, ONLINE
from .sandbox import (
    _ENV_WITHHELD_MESSAGE,
    _TIER2_ENV_PASSTHROUGH,
    _ast_scan,
    _script_output_is_data,
    _withheld_env_names,
)

logger = logging.getLogger("code_executor")

_SCRIPT = "script.py"
_FACTS = "facts.json"
_HELPER = Path(__file__).with_name("tenka_host.py")
# What TENKA itself puts in a scratch folder; anything else the script made.
_OURS = frozenset({_SCRIPT, _FACTS, _HELPER.name})
_KEEP_SECONDS = 7 * 24 * 3600

_NO_WALL = "BLOCKED: I couldn't set up the sandbox, so I didn't run it."
_STOPPED = {
    "output": "BLOCKED: it printed too much, so I stopped it.",
    "disk": "BLOCKED: it filled too much disk space, so I stopped it.",
}


_cleaned_up = False


# ─── Scratch folders ─────────────────────────────────────────────────────────

_SAVED = "Saved in: "


def _scratch_root() -> Path:
    from .. import config
    return config.SANDBOX_DIR / "scratch"


def _remove_old_scratch() -> None:
    try:
        folders = list(_scratch_root().iterdir())
    except OSError:
        return
    oldest_kept = time.time() - _KEEP_SECONDS
    for folder in folders:
        try:
            if folder.stat().st_mtime < oldest_kept:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


def _clean_up_once() -> None:
    """Remove what a previous session left behind if it was killed mid-run."""
    global _cleaned_up
    if _cleaned_up:
        return
    _cleaned_up = True
    try:
        win_sandbox.cleanup_leftovers()
    except Exception as e:
        logger.debug(f"[CODE] Could not clear old sandbox identities: {e}")


def _new_scratch() -> Path:
    folder = _scratch_root() / uuid.uuid4().hex[:12]
    folder.mkdir(parents=True)
    return folder


def saved_folder(result: str) -> str | None:
    """The scratch folder a run kept, if `result` ends with the line naming it.

    The line shares the output with whatever the script printed, so only a
    folder of the shape made here counts.
    """
    last = result.rstrip().rsplit("\n", 1)[-1]
    if not last.startswith(_SAVED):
        return None
    folder = Path(last[len(_SAVED):])
    if folder.parent != _scratch_root() or not re.fullmatch(r"[0-9a-f]{12}", folder.name):
        return None
    return str(folder)


def _made_something(scratch: Path) -> bool:
    for current, folders, files in os.walk(scratch):
        folders[:] = [f for f in folders if f != "__pycache__"]
        if any(Path(current) != scratch or name not in _OURS for name in files):
            return True
    return False


# ─── Running ─────────────────────────────────────────────────────────────────

def _run_unwalled(script: Path, scratch: Path, env_vars: dict[str, str], timeout: float,
                  handles: tuple[int, ...]) -> win_sandbox.RunResult:
    """Power mode: the user's explicit choice to run without the wall.

    Even then the script starts from an allow-list, never TENKA's environment.
    """
    env = {k: v for k, v in os.environ.items() if k.upper() in _TIER2_ENV_PASSTHROUGH}
    env.update(env_vars)
    for handle in handles:
        os.set_handle_inheritable(handle, True)
    abort.raise_if_aborted()
    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", str(script)], cwd=scratch, env=env,
        startupinfo=subprocess.STARTUPINFO(lpAttributeList={"handle_list": list(handles)}),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=0.1)
                return win_sandbox.RunResult(proc.returncode, stdout, stderr, None)
            except subprocess.TimeoutExpired:
                pass
            if abort.is_aborted():
                logger.info("[CODE] Script stopped by user")
                raise UserAborted(abort.reason or "esc_hold")
            if time.monotonic() >= deadline:
                return win_sandbox.RunResult(1, "", "", "timeout")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()


def _describe(run: win_sandbox.RunResult, code: str, env: dict) -> tuple[str, bool]:
    """The result string, and whether the run succeeded."""
    if run.killed == "timeout":
        return "TIMEOUT", False
    if run.killed:
        return _STOPPED[run.killed], False
    stdout, stderr = run.stdout.strip(), run.stderr.strip()
    for line in stdout.splitlines():
        if line.strip().startswith(("NEEDS_OAUTH|", "NEEDS_DEVICE_AUTH|")):
            return line.strip(), False
    if run.returncode != 0:
        if stderr:
            return f"ERROR: {stderr}", False
        return stdout or "(no output)", False
    if "Traceback (most recent call last)" in stderr:
        # A thread that died prints this and the script still exits cleanly,
        # leaving half an answer that must not be reported as one.
        return f"ERROR: {stderr}", False
    if not stdout and _withheld_env_names(code, env):
        # It read a hidden variable, got nothing, and exited cleanly.
        return _ENV_WITHHELD_MESSAGE, False
    return stdout or "(completed successfully)", True


@_script_output_is_data
def run_script(code: str, kind: str, *, env_vars: dict[str, str] | None = None,
               timeout: int = 30, service: str | None = None) -> str:
    """Run `code` as a run of `kind` and return what happened, as text.

    `env_vars` are the only secrets the script receives. `service` names the
    messaging service a messaging run may ask about.
    """
    from .. import config

    if kind not in KINDS:
        raise ValueError(f"unknown kind of run: {kind!r}")
    block = _ast_scan(code, tier=2)
    if block:
        return block
    abort.raise_if_aborted()
    if kind != ONLINE:
        # Marked before it runs: a run that fails has still read.
        private_output.mark_private()

    scratch = None
    keep = False
    try:
        _clean_up_once()
        _remove_old_scratch()
        scratch = _new_scratch()
        script = scratch / _SCRIPT
        script.write_text(code, encoding="utf-8")
        shutil.copyfile(_HELPER, scratch / _HELPER.name)
        env = {str(k): str(v) for k, v in (env_vars or {}).items()}
        env["SANDBOX_DIR"] = str(scratch)
        if not config.CODE_EXECUTOR_POWER_MODE:
            # Libraries ask for the home folder; the scratch folder is all there is.
            env["USERPROFILE"] = str(scratch)
        capabilities: tuple[str, ...] = ()
        if kind == LOCAL:
            env["SHARED_FOLDERS"] = ";".join(str(f) for f in shared_folders.refresh())
            facts.write_facts(scratch / _FACTS)
            capabilities = (win_acl.CAP_FILES,)

        logger.info(f"[CODE] Running a {kind} script ({len(code)} chars, {timeout}s)")
        with script_channel.Channel(kind, service) as channel:
            env.update(channel.env)
            if config.CODE_EXECUTOR_POWER_MODE:
                run = _run_unwalled(script, scratch, env, timeout, channel.child_handles)
            else:
                run = win_sandbox.run_contained(
                    script, scratch=scratch, env=env, capabilities=capabilities,
                    internet=kind == ONLINE,
                    limits=win_sandbox.Limits(timeout_s=timeout),
                    inherit_handles=channel.child_handles)

        result, succeeded = _describe(run, code, env)
        if succeeded and _made_something(scratch):
            keep = True
            result = f"{result}\n{_SAVED}{scratch}"
        return result
    except UserAborted:
        raise
    except (win_sandbox.WallError, script_runtime.RuntimeBuildError, OSError) as e:
        logger.warning(f"[CODE] Sandbox setup failed, nothing ran: {e}")
        return _NO_WALL
    except Exception as e:
        logger.warning(f"[CODE] Running the script failed: {e}")
        return f"Error: {e}"
    finally:
        if scratch is not None and not keep:
            shutil.rmtree(scratch, ignore_errors=True)
