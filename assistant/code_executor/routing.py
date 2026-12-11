"""routing.py — Goal routing, service detection, and package management."""

import importlib.util
import logging
import subprocess
import sys

import json as _json

logger = logging.getLogger("code_executor")

from .. import service_registry as _sr
from ..core.json_utils import extract_json_object as _extract_json
from . import script_runtime
from .prompts import get_router_system_prompt
from .packages import (
    TIER2_ALLOWED_PACKAGES,
    _PACKAGE_IMPORT_NAMES,
    _IMPORT_TO_PACKAGE,
)


def detect_service_from_packages(requires: list[str]) -> str | None:
    """Detect which OAuth service a task needs from its required packages."""
    for pkg in requires:
        if pkg in _sr.OAUTH_PACKAGE_MAP:
            return _sr.OAUTH_PACKAGE_MAP[pkg]
    return None


def get_oauth_env_map(service: str) -> dict[str, str]:
    """
    The env var a script gets for a service: the short-lived access token only.
    Renewing it is `oauth_helper`'s job, inside TENKA, so what could mint a new
    one is never handed to a script. Pure convention, no per-service config.
    """
    return {"access_token": f"{service.upper()}_ACCESS_TOKEN"}


def detect_messaging_service(requires: list[str]) -> str | None:
    """Detect if a task needs a messaging bridge service."""
    for pkg in requires:
        if pkg in _sr.DEVICE_AUTH_PACKAGE_MAP:
            return _sr.DEVICE_AUTH_PACKAGE_MAP[pkg]
    return None


def add_messaging_package(requires: list[str], slug: str | None) -> list[str]:
    """`requires`, plus a messaging service's package when the task is named
    for that service but the router left the package out.

    Without it a script gets no bridge, and reports that the service was never
    paired. A slug is `<service>_<action>` or `<verb>_<service>_...`, so only
    its first two words count.
    """
    if not slug or detect_messaging_service(requires):
        return requires
    words = slug.lower().split("_")[:2]
    for package, service in _sr.DEVICE_AUTH_PACKAGE_MAP.items():
        if service in words:
            return requires + [package]
    return requires


def _check_service_blocklist(code: str, service: str | None) -> str | None:
    """
    Check if generated code contains blocked actions for the detected service.
    Returns a BLOCKED message if found, None if clean.
    """
    if not service or service not in _sr.SERVICE_BLOCKED_ACTIONS:
        return None

    for pattern, reason in _sr.SERVICE_BLOCKED_ACTIONS[service]:
        if pattern in code:
            return f"BLOCKED: {reason}"
    return None


def _install_for_tenka(pkg: str) -> tuple[bool, str]:
    """Install `pkg` into TENKA's own Python if it is missing."""
    import_name = _PACKAGE_IMPORT_NAMES.get(pkg, pkg).replace("-", "_")
    if importlib.util.find_spec(import_name) is not None:
        return True, ""
    logger.info(f"[CODE] Installing '{pkg}'...")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", pkg, "--quiet"],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60,
        )
        if result.returncode != 0:
            return False, f"Failed to install '{pkg}': {result.stderr.strip()[:200]}"
    except subprocess.TimeoutExpired:
        return False, f"Installation of '{pkg}' timed out."
    except Exception as e:
        return False, f"Installation error for '{pkg}': {e}"
    return True, ""


def _ensure_packages(packages: list[str]) -> tuple[bool, str]:
    """Make approved packages available to whoever will import them.

    A messaging SDK is used by TENKA itself. Everything else is for scripts,
    which have their own Python — except in power mode, where they share ours.
    """
    from .. import config

    for_scripts = []
    for pkg in packages:
        if pkg not in TIER2_ALLOWED_PACKAGES:
            return False, f"Package '{pkg}' is not on the approved list."
        if pkg in _sr.DEVICE_AUTH_PACKAGE_MAP or config.CODE_EXECUTOR_POWER_MODE:
            ok, err = _install_for_tenka(pkg)
            if not ok:
                return False, err
        else:
            for_scripts.append(pkg)
    if for_scripts:
        return script_runtime.ensure_packages(for_scripts)
    return True, ""


def _said_yes(value) -> bool:
    """A router flag. Models sometimes answer with the word instead."""
    return str(value).strip().lower() == "true"


async def _route_goal(goal: str, llm_func, preference_hints: str = "") -> dict:
    """
    Route a user goal to tier/slug/requires/params, and what it needs to
    reach (the user's files, the internet), via LLM.
    """
    nothing = {"tier": 1, "template_slug": None, "requires": [], "params": {},
               "verification_needed": False, "needs_files": False, "needs_internet": False}
    # Preferences ride in the system prompt (native Gemini behavior).
    system_prompt = get_router_system_prompt()
    if preference_hints:
        system_prompt = (
            system_prompt
            + "\n\nUser preferences (apply these when picking a service):\n"
            + preference_hints
        )

    from ..core.datetime_utils import date_context_line
    raw = await llm_func(f"{date_context_line()}\nGoal: {goal}", system_prompt=system_prompt,
                         task_type="intent", json_mode=True, max_tokens=200, temperature=0)
    if raw == "__LLM_UNAVAILABLE__":
        return nothing
    try:
        clean = _extract_json(raw, sanitize=True, repair=True) or "{}"
        data = _json.loads(clean)
        tier = data.get("tier", 1)
        if tier not in (1, 2, "gui"):
            tier = 1
        return {"tier": tier, "template_slug": data.get("template_slug") or None,
                # Package names are not case-sensitive; the lists are lower case.
                "requires": [str(p).lower() for p in data.get("requires") or []],
                "params": data.get("params", {}),
                "verification_needed": bool(data.get("verification_needed", False)),
                "needs_files": _said_yes(data.get("needs_files")),
                "needs_internet": _said_yes(data.get("needs_internet"))}
    except Exception as e:
        logger.warning(f"[CODE] Router parse failed: {e}")
        return nothing
