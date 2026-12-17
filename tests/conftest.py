"""Shared test setup. Puts the project root on sys.path so `from assistant import X` works."""
import atexit
import os
import re
import shutil
import socket
import sys
import tempfile
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ─── Isolation ───────────────────────────────────────────────────────────
# One missed patch used to be enough to write the real database or spend real
# API quota. This runs at import, before any `assistant` module can read the
# home folder or the keys.

# Kept in the environment: this file can be imported twice (as `conftest` and as
# `tests.conftest`), and the second time `Path.home()` is already redirected.
REAL_HOME = Path(os.environ.setdefault("TENKA_TEST_REAL_HOME", str(Path.home())))

_SECRET_NAME_RE = re.compile(r"(API_KEY|TOKEN|SECRET|PASSWORD)(_\d+)?$")


def _isolate_environment() -> None:
    # Downloaded models stay where they are; re-fetching them needs a network.
    os.environ.setdefault("HF_HOME", str(REAL_HOME / ".cache" / "huggingface"))
    # With the home folder redirected, pip would put its cache in the repo.
    os.environ.setdefault("PIP_CACHE_DIR", str(REAL_HOME / "AppData" / "Local" / "pip" / "cache"))

    # Reading controls would reach the real windows, and pressing one would act
    # on them. A test that wants the feature turns it on and fakes the driver.
    os.environ["VISION_ELEMENT_LIST_ENABLED"] = "0"

    # Playing a fake sound would turn down the real programs of whoever is
    # running the tests. A test of that sets its own level and fakes them.
    os.environ["DUCK_LEVEL"] = "1"

    home = tempfile.mkdtemp(prefix="tenka-test-home-")
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    os.environ["USERPROFILE"] = home
    os.environ["HOME"] = home

    # Blank rather than delete: config.py fills in from .env only the names
    # that are absent.
    names = set(os.environ)
    env_file = PROJECT_ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                names.add(line.partition("=")[0].strip())
    for name in names:
        if _SECRET_NAME_RE.search(name):
            os.environ[name] = ""


_isolate_environment()

_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost", "0.0.0.0", "::", ""})
_real_connect = socket.socket.connect
_real_getaddrinfo = socket.getaddrinfo


def _refuse_remote(host) -> None:
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if host is not None and host not in _LOOPBACK and not host.startswith("127."):
        raise OSError(f"network access to {host!r} is blocked in tests")


def _guarded_connect(sock, address):
    if sock.family in (socket.AF_INET, socket.AF_INET6):
        _refuse_remote(address[0])
    return _real_connect(sock, address)


def _guarded_getaddrinfo(host, *args, **kwargs):
    _refuse_remote(host)
    return _real_getaddrinfo(host, *args, **kwargs)


socket.socket.connect = _guarded_connect
socket.getaddrinfo = _guarded_getaddrinfo


# ─── Script runtime ──────────────────────────────────────────────────────
# Building it installs packages, so sandbox tests share one copy between runs.
# It rebuilds itself when the package list changes.

@pytest.fixture(scope="session")
def sandbox_runtime():
    from assistant.code_executor import script_runtime

    shared = Path(tempfile.gettempdir()) / "tenka-test-runtime"
    patch = pytest.MonkeyPatch()
    patch.setattr(script_runtime, "runtime_dir", lambda: shared)
    yield script_runtime.ensure_runtime()
    patch.undo()


# ─── Import-unsafe modules ───────────────────────────────────────────────
# A `live_automation` marker cannot protect these: pytest imports a module to
# read its markers, and these do their work at import time. test_pw_standalone
# ends in a bare `asyncio.run(main())` with no __main__ guard, so collecting it
# launches a browser. Ignoring them at collection is the only thing that stops
# that.
collect_ignore = [
    "test_pw_standalone.py",
]


_GUARDED_MODULES = [
    "assistant.io.screen",
    "assistant.llm",
    "assistant.intent",
    "assistant.automation.browser.automation",
    "assistant.automation.browser.handle",
    "assistant.automation.browser.dom_orchestrator",
    "assistant.automation.native",
    "assistant.automation.router",
    "assistant.automation.vision",
    "assistant.automation.vision.agent",
    "assistant.automation.vision.verifier",
    "assistant.automation.vision.todo_classifier",
    "assistant.automation.vision._parsing",
    "playwright.async_api",
    "pyautogui",
]

_SENTINEL = object()


@pytest.fixture(autouse=True)
def _restore_sys_modules():
    """Prevent test-installed sys.modules stubs from leaking across test files."""
    saved = {k: sys.modules.get(k, _SENTINEL) for k in _GUARDED_MODULES}
    yield
    for k, original in saved.items():
        if original is _SENTINEL:
            sys.modules.pop(k, None)
        else:
            sys.modules[k] = original


class FakeTerminator:
    """Minimal seam mirroring the real terminator API surface manifest-based uses.

    Elements can be registered under their automation_id (lookup-by-id, the
    classic path) AND/OR under their accessible name (lookup-by-name, the
    F8 path for apps that don't expose automation_id). The find_element
    contract: prefer automation_id when non-empty; otherwise fall back to
    name. At least one must be non-empty.
    """

    def __init__(self):
        self.last_call = None
        self.elements: dict[str, dict] = {}        # by automation_id
        self.elements_by_name: dict[str, dict] = {}  # by accessible name
        self.fail_on: set[str] = set()              # keys (id or name) to force-miss

    def send_key(self, key: str) -> None:
        self.last_call = ("send_key", key)

    def find_element(
        self, *, automation_id: str = "", name: str = "",
        control_type: str = "", window: str = "",
    ):
        if automation_id:
            if automation_id in self.fail_on or automation_id not in self.elements:
                raise LookupError(f"NoSuchElement: automation_id={automation_id!r}")
            return self.elements[automation_id]
        if name:
            if name in self.fail_on or name not in self.elements_by_name:
                raise LookupError(f"NoSuchElement: name={name!r}")
            return self.elements_by_name[name]
        raise LookupError("NoSuchElement: both automation_id and name are empty")

    def click(self, element) -> None:
        self.last_call = ("click", element.get("automation_id") or element.get("name") or "?")


@pytest.fixture
def fake_terminator():
    """Reusable FakeTerminator instance for manifest-based primitive/dispatcher tests."""
    return FakeTerminator()


# ─── Capability grants (Milestone 6a.5) ──────────────────────────────────
@pytest.fixture
def full_grants():
    """Run the test as a caller sitting at this machine.

    `actions.execute()` refuses when `current_grants` is unset -- the absence
    of a decision is not a decision to allow -- so a test that drives a real
    intent through dispatch has to say who is driving it. This says "the
    operator", which is what every pre-6a.5 test implicitly assumed.

    **Deliberately not autouse.** An autouse version would hand every test in
    the suite full privileges, including the ones in
    `tests/test_6a5_stream_a.py` whose entire job is to prove that an unset
    grant set refuses. The fail-closed default has to stay observable from
    inside the test suite, or the test that guards it guards nothing.
    """
    from assistant import actions
    token = actions.set_grants(actions.LOCAL_GRANTS)
    try:
        yield actions.LOCAL_GRANTS
    finally:
        actions.current_grants.reset(token)
