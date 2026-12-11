"""A messaging task gets the bridge even when the router forgets its package,
and a connected service is never asked to pair again.

No script runs and nothing connects: the router, the sandbox and the bridge
are all stubbed.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from assistant import service_registry
from assistant.code_executor import orchestrator, routing
from assistant.io import messaging_bridge


@pytest.fixture
def made_up_service(monkeypatch):
    """A service nothing in the code names, so only the registry can know it."""
    monkeypatch.setattr(service_registry, "DEVICE_AUTH_PACKAGE_MAP",
                        {"chatzaplib": "chatzap"})


@pytest.mark.parametrize("slug", [
    "chatzap_read_messages", "read_chatzap_messages", "Chatzap_unread",
])
def test_a_slug_naming_the_service_adds_its_package(made_up_service, slug):
    requires = routing.add_messaging_package(["requests"], slug)
    assert requires == ["requests", "chatzaplib"]
    assert routing.detect_messaging_service(requires) == "chatzap"


@pytest.mark.parametrize("slug", [
    None, "", "weather_current", "web_search_chatzap_pricing", "chatzapper_status",
])
def test_other_tasks_are_left_alone(made_up_service, slug):
    assert routing.add_messaging_package(["requests"], slug) == ["requests"]


def test_a_package_already_listed_is_not_added_twice(made_up_service):
    assert routing.add_messaging_package(["chatzaplib"], "chatzap_read") == ["chatzaplib"]


# ─── through the executor ────────────────────────────────────────────────────

def _run(output, connected=True):
    """Run a saved messaging script whose router result omits the package."""
    route = {"tier": 2, "template_slug": "whatsapp_read_messages",
             "requires": ["requests"], "params": {}}
    seen = {}

    def sandbox(code, env_vars=None, **_):
        seen.update(env_vars or {})
        return output

    with patch.object(orchestrator, "_route_goal", new=AsyncMock(return_value=route)), \
         patch.object(orchestrator, "_ensure_packages", return_value=(True, "")), \
         patch.object(orchestrator, "_load_template",
                      return_value=("print('x')", "read my messages")), \
         patch.object(orchestrator, "_goal_matches_template", return_value=True), \
         patch.object(orchestrator, "_save_template"), \
         patch.object(orchestrator, "_run_tier2", side_effect=sandbox), \
         patch.object(messaging_bridge, "is_connected", return_value=connected), \
         patch.object(messaging_bridge, "_connect_service", return_value=None):
        reply = asyncio.run(orchestrator._execute_code_task(
            "read my messages", AsyncMock(return_value="done"), _from_planner=True))
    return reply, seen


def test_the_script_is_given_the_bridge():
    _reply, env = _run("[]")
    assert env["MESSAGING_BRIDGE_PORT"] == str(messaging_bridge.get_port())
    assert env["MESSAGING_BRIDGE_TOKEN"] == messaging_bridge.get_token()
    assert env["MESSAGING_SERVICE"] == "whatsapp"


def test_a_connected_service_is_not_asked_to_pair_again():
    reply, _env = _run("NEEDS_DEVICE_AUTH|whatsapp|need_setup")
    assert "__NEEDS_DEVICE_AUTH__" not in reply
    assert "connected" in reply.lower()


def test_a_service_that_is_not_connected_can_still_pair():
    reply, _env = _run("NEEDS_DEVICE_AUTH|whatsapp|need_setup", connected=False)
    assert reply.startswith("__NEEDS_DEVICE_AUTH__|whatsapp|")
