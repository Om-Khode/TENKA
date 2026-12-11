"""A short offline script is not mistaken for a cut-off one, and the common image
library is available to scripts.

Nothing here runs a script, installs a package or calls a model.
"""

import asyncio
from unittest.mock import patch

import pytest

from assistant.code_executor import orchestrator, routing, script_runtime
from assistant.code_executor.run_kinds import LOCAL, MESSAGING, ONLINE

WAIT = (
    "import sys\n"
    "import time\n"
    "sys.stdout.reconfigure(encoding='utf-8')\n"
    "time.sleep(20)\n"
    "print('done')"
)


def generate(code, kind):
    async def model(_prompt, **_kwargs):
        return code

    return asyncio.run(orchestrator._generate_code("goal", model, kind))


@pytest.mark.parametrize("kind", [LOCAL, MESSAGING])
def test_a_short_offline_script_is_accepted(kind):
    assert generate(WAIT, kind) == WAIT


def test_a_short_online_script_is_still_taken_as_cut_off():
    assert generate(WAIT, ONLINE) is None


@pytest.mark.parametrize("code", [
    "import time\ntime.sleep(20)",          # prints nothing
    "print('a')\nvalue = (",                # stops mid-line
])
def test_a_broken_offline_script_is_still_rejected(code):
    assert generate(code, LOCAL) is None


def test_the_image_library_is_available_however_it_is_spelled(monkeypatch):
    # Power mode would send this to pip in TENKA's own Python.
    monkeypatch.setattr("assistant.config.CODE_EXECUTOR_POWER_MODE", False)

    async def router(_prompt, **_kwargs):
        return '{"tier": 1, "requires": ["Pillow"], "needs_files": true}'

    routed = asyncio.run(routing._route_goal("resize my photo", router))
    with patch.object(script_runtime, "ensure_packages",
                      return_value=(True, "")) as ensure:
        assert routing._ensure_packages(routed["requires"]) == (True, "")
    ensure.assert_called_once_with(["pillow"])
    assert "pillow" in script_runtime._pinned_packages()
