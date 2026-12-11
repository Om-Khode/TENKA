"""A generated script gets the short-lived access token and nothing that could
get it another one. Nothing here runs a script, calls a model or reaches a
service.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from assistant import config, memory, service_registry
from assistant.code_executor import orchestrator

SERVICES = sorted(set(service_registry.OAUTH_PACKAGE_MAP.values()))


def test_there_are_services_to_check():
    assert SERVICES


@pytest.mark.parametrize("service", SERVICES)
def test_no_run_receives_a_refresh_token_or_client_secret(service, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_DIR", tmp_path)
    monkeypatch.setattr(memory, "build_recent_context", lambda **_: "")
    stored = {
        "access_token": "fake-access-1111",
        "refresh_token": "fake-refresh-2222",
        "client_id": "fake-client-id-3333",
        "client_secret": "fake-client-secret-4444",
        "token_expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    }
    route = {
        "tier": 2, "template_slug": None, "params": {}, "verification_needed": False,
        "requires": [p for p, s in service_registry.OAUTH_PACKAGE_MAP.items() if s == service],
        "needs_files": False, "needs_internet": True,
    }
    environments = []

    def run_script(code, kind, env_vars=None, **_):
        environments.append(dict(env_vars or {}))
        return "42"

    async def model(_prompt, **_kwargs):
        return "print('hello world')"

    with patch("assistant.credentials.get_credential",
               side_effect=lambda _service, key: stored.get(key)), \
         patch.object(orchestrator, "_route_goal", new=AsyncMock(return_value=route)), \
         patch.object(orchestrator, "_ensure_packages", return_value=(True, "")), \
         patch.object(orchestrator, "_pre_gen_search", new=AsyncMock(return_value="")), \
         patch.object(orchestrator, "_looks_truncated", return_value=False), \
         patch.object(orchestrator, "run_script", run_script):
        asyncio.run(orchestrator._execute_code_task("count them", model, _from_planner=True))

    assert environments, "nothing ran"
    for env in environments:
        assert env[f"{service.upper()}_ACCESS_TOKEN"] == stored["access_token"]
        given = " ".join(env.values())
        for secret in ("refresh_token", "client_secret", "client_id"):
            assert stored[secret] not in given, f"a script was given the {secret}"
