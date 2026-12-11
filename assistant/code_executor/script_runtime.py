"""script_runtime.py — The separate Python that generated scripts run on.

A copy of the interpreter plus a fixed set of packages. Sandboxed scripts can
read it and cannot write it; only TENKA changes it.
"""

import hashlib
import json
import logging
import platform
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from . import win_acl

logger = logging.getLogger("code_executor")

_SCHEMA_VERSION = 1
_MARKER = "runtime.json"
_PACKAGES_FILE = Path(__file__).with_name("script_packages.json")
_SKIPPED_FOLDERS = ("site-packages", "test", "idlelib", "tkinter", "__pycache__")
_INSTALL_TIMEOUT_S = 900
_build_lock = threading.Lock()


class RuntimeBuildError(RuntimeError):
    """The script runtime could not be built, so no script can run."""


def runtime_dir() -> Path:
    from .. import config
    return config.SANDBOX_DIR / "runtime"


def _pinned_packages() -> dict[str, str]:
    return json.loads(_PACKAGES_FILE.read_text(encoding="utf-8"))["packages"]


def _wanted_marker() -> dict:
    return {
        "schema_version": _SCHEMA_VERSION,
        "python": platform.python_version(),
        "packages_hash": hashlib.sha256(_PACKAGES_FILE.read_bytes()).hexdigest(),
    }


def _is_current(folder: Path) -> bool:
    try:
        marker = json.loads((folder / _MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return marker == _wanted_marker() and (folder / "python.exe").is_file()


def _copy_interpreter(target: Path) -> None:
    source = Path(sys.base_prefix)
    target.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        if item.is_file() and item.suffix.lower() in (".exe", ".dll"):
            shutil.copy2(item, target / item.name)
    ignore = shutil.ignore_patterns(*_SKIPPED_FOLDERS)
    for folder in ("DLLs", "Lib"):
        shutil.copytree(source / folder, target / folder, ignore=ignore)


def _install_packages(site_packages: Path) -> None:
    # Wheels only: a source package would run its setup code outside the sandbox.
    command = [
        sys.executable, "-m", "pip", "install", "--quiet", "--only-binary=:all:",
        "--target", str(site_packages),
        *[f"{name}=={version}" for name, version in sorted(_pinned_packages().items())],
    ]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=_INSTALL_TIMEOUT_S)
    if result.returncode != 0:
        raise OSError(f"package install failed: {result.stderr.strip()[-300:]}")


def _share_with_scripts(folder: Path) -> None:
    """Let sandboxed scripts read everything under `folder`."""
    # pip moves files in from a temporary folder, and a moved file keeps the
    # permissions it had there. Reset first, then grant.
    subprocess.run(["icacls", str(folder), "/reset", "/T", "/Q"],
                   capture_output=True, check=True)
    win_acl.grant(folder, win_acl.capability_sid(win_acl.CAP_RUNTIME), "read", "all")


def ensure_runtime() -> Path:
    """The runtime's python.exe, building or rebuilding it if needed."""
    with _build_lock:
        folder = runtime_dir()
        if _is_current(folder):
            return folder / "python.exe"
        logger.info("[CODE] Building the script runtime (first time takes a few minutes)")
        try:
            if folder.exists():
                shutil.rmtree(folder)
            _copy_interpreter(folder)
            _install_packages(folder / "Lib" / "site-packages")
            _share_with_scripts(folder)
            # Written last: a build that stopped anywhere above has no marker.
            (folder / _MARKER).write_text(json.dumps(_wanted_marker()), encoding="utf-8")
        except (OSError, subprocess.SubprocessError, shutil.Error) as e:
            raise RuntimeBuildError(f"could not build the script runtime: {e}") from e
        logger.info("[CODE] Script runtime ready")
        return folder / "python.exe"


def ensure_packages(packages: list[str]) -> tuple[bool, str]:
    """Check that scripts may use `packages`, and that the runtime holds them."""
    pinned = _pinned_packages()
    for name in packages:
        if name not in pinned:
            return False, f"Package '{name}' is not available to scripts."
    try:
        ensure_runtime()
    except RuntimeBuildError as e:
        logger.warning(f"[CODE] {e}")
        return False, "I couldn't set up the script environment."
    return True, ""
