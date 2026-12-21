"""
test_webintel_listener.py -- the fifth listener, and the daemon binding it.

The `webintel` listener carries one websocket and nothing else: an empty
ceiling like `extension`, and no HTTP route at all. `serve()` binds it beside
the primary, lets the daemon run on if the port is taken, and closes it when
the primary stops.

The daemon tests use real loopback sockets on unused ports, a temporary home
directory and a fake runtime.

Run: py -3.11 -m pytest tests/test_webintel_listener.py -v
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest  # noqa: E402

from assistant.core import webintel_protocol as proto  # noqa: E402
from assistant.io.api import extension_ws, server  # noqa: E402
from assistant.io.api import webintel_ws as ws  # noqa: E402
from assistant.io.api.listeners import LISTENER_OFFSETS, port_for  # noqa: E402
from assistant.io.api.policy import POLICIES, effective  # noqa: E402
from assistant.io.api.vault import Capability, TokenVault  # noqa: E402
from tests.fakes.studio_runtime import build_fake_runtime  # noqa: E402

ORIGIN = "moz-extension://11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _temp_home_and_clean_state(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    server.clear_listeners()
    ws.reset_state_for_test()
    extension_ws._reset_refusal_log()
    yield
    server.clear_listeners()
    ws.reset_state_for_test()
    extension_ws._reset_refusal_log()


# ─── The policy and the port ─────────────────────────────────────────────


def test_the_policy_grants_and_mints_nothing():
    policy = POLICIES["webintel"]
    assert policy.name == "webintel"
    assert effective(frozenset(Capability), policy) == frozenset()
    assert effective(frozenset(Capability), policy,
                     frozenset(Capability)) == frozenset()
    assert policy.admin is False
    assert policy.allow_bearer is False
    assert policy.secure_cookie is False
    assert policy.pairable is False


def test_the_port_is_the_fifth_offset_and_shared_with_nobody():
    assert LISTENER_OFFSETS["webintel"] == 4
    assert port_for("webintel", 8787) == 8791
    assert list(LISTENER_OFFSETS.values()).count(4) == 1


# ─── No HTTP on this port ────────────────────────────────────────────────


def test_no_http_route_answers_on_the_webintel_port(tmp_path):
    from assistant.io.api.app import create_app
    from assistant.io.api.ui import UiBundle, contract_hash
    from tests.fakes.api_client import ApiTestClient
    from tests.fakes.studio_ui import write_ui_dir

    def build(ui_bundle):
        return create_app(
            build_fake_runtime(), TokenVault(tmp_path / "vault"), origins=[],
            listener_policies={8787: "local", 8791: "webintel"},
            ui_bundle=ui_bundle,
        )

    # A bundle built for another contract is served as 503, so build it for
    # this app's.
    export = write_ui_dir(tmp_path / "out", contract_hash(build(None)))
    app = build(UiBundle.open(zip_path=None, dir_path=export))
    local = ApiTestClient(app, base_url="http://127.0.0.1:8787")
    webintel = ApiTestClient(app, base_url="http://127.0.0.1:8791")

    # The permitted side first: these do answer, on the local listener.
    assert local.get("/v1/listener").status_code == 200
    assert local.get("/").status_code == 200

    calls = [(method.upper(), path.replace("{", "").replace("}", ""))
             for path, operations in app.openapi()["paths"].items()
             for method in operations]
    assert ("GET", "/v1/listener") in calls, "walked nothing"
    calls += [("GET", "/"), ("GET", "/connect"), ("GET", "/webintel"),
              ("OPTIONS", "/v1/status")]

    answered = []
    for method, path in calls:
        response = webintel.request(method, path)
        if response.status_code != 404 or response.content:
            answered.append((method, path, response.status_code))
    assert not answered


# ─── The daemon ──────────────────────────────────────────────────────────


def _serve(tmp_path, port: int) -> asyncio.Task:
    return server.serve(build_fake_runtime(), TokenVault(tmp_path / "vault"),
                        port=port, origins=[])


async def _stop(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)


def _is_free(port: int) -> bool:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _connect(port: int):
    from websockets.asyncio.client import connect

    return connect(f"ws://127.0.0.1:{port}/webintel", origin=ORIGIN,
                   proxy=None, open_timeout=5)


async def _say_hello(sock, token: str) -> None:
    """Hello, then the proof made with `token`, whether or not the server's
    proof checked out: what is pinned here is what the server does with it.
    The next frame received is the server's verdict."""
    import hashlib
    import hmac

    client_nonce = "ab" * proto.Proof.NONCE_BYTES
    await sock.send(json.dumps({
        "type": proto.Frame.HELLO,
        "protocolVersion": proto.PROTOCOL_VERSION,
        "extensionVersion": "0.1.0",
        "nonce": client_nonce,
    }))
    challenge = await _receive(sock)
    assert challenge["type"] == proto.Frame.CHALLENGE, challenge
    message = (f"{proto.Proof.CLIENT_LABEL}\n{client_nonce}\n"
               f"{challenge['nonce']}").encode()
    await sock.send(json.dumps({
        "type": proto.Frame.PROOF,
        "proof": hmac.new(token.encode(), message, hashlib.sha256).hexdigest(),
    }))


async def _receive(sock, timeout: float = 5.0) -> dict:
    return json.loads(await asyncio.wait_for(sock.recv(), timeout))


@pytest.mark.asyncio
async def test_the_daemon_serves_the_socket_and_answers_a_call(tmp_path):
    token = ws.mint_token()
    port = 19310
    task = _serve(tmp_path, port)
    try:
        handle = server.current_listeners()
        assert handle.app.state.listener_policies[port + 4] == "webintel"
        assert "webintel" in handle.tasks and "webintel" in handle.sockets
        await asyncio.sleep(0.3)
        async with _connect(port + 4) as sock:
            await _say_hello(sock, token)
            assert await _receive(sock) == {"type": proto.Frame.WELCOME}

            call = asyncio.create_task(
                ws.current_connection().call(proto.Rpc.SEARCH, {"q": "x"}))
            request = await _receive(sock)
            assert request["type"] == proto.Frame.REQUEST
            assert request["method"] == "search"
            await sock.send(json.dumps({
                "type": proto.Frame.RESPONSE, "id": request["id"],
                "ok": True, "result": {"hits": [1]},
            }))
            assert await asyncio.wait_for(call, 5) == {"hits": [1]}
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_a_second_client_is_refused_while_the_first_answers(tmp_path):
    token = ws.mint_token()
    port = 19320
    task = _serve(tmp_path, port)
    try:
        await asyncio.sleep(0.3)
        async with _connect(port + 4) as first:
            await _say_hello(first, token)
            assert (await _receive(first))["type"] == proto.Frame.WELCOME
            incumbent = ws.current_connection()

            # A newcomer that cannot authenticate must not reach the incumbent.
            async with _connect(port + 4) as intruder:
                await _say_hello(intruder, "not-the-token")
                assert (await _receive(intruder))["type"] == proto.Frame.REJECT
            with pytest.raises(TimeoutError):
                await _receive(first, timeout=0.3)

            async with _connect(port + 4) as second:
                await _say_hello(second, token)
                probe = await _receive(first)
                assert probe["method"] == proto.Rpc.WATCH_STATUS
                await first.send(json.dumps({
                    "type": proto.Frame.RESPONSE, "id": probe["id"],
                    "ok": True, "result": {},
                }))
                reply = await _receive(second)
            assert reply["type"] == proto.Frame.REJECT
            assert "already connected" in reply["reason"]
            assert ws.current_connection() is incumbent
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_a_silent_incumbent_gives_up_the_slot(tmp_path):
    token = ws.mint_token()
    port = 19330
    task = _serve(tmp_path, port)
    try:
        await asyncio.sleep(0.3)
        async with _connect(port + 4) as ghost:
            await _say_hello(ghost, token)
            assert (await _receive(ghost))["type"] == proto.Frame.WELCOME
            old = ws.current_connection()
            async with _connect(port + 4) as second:
                await _say_hello(second, token)
                assert (await _receive(second))["type"] == proto.Frame.WELCOME
                assert ws.current_connection() not in (None, old)
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_the_listener_stops_with_the_primary(tmp_path):
    port = 19340
    task = _serve(tmp_path, port)
    await asyncio.sleep(0.3)
    assert not _is_free(port + 4), "sanity: the webintel port was never bound"
    await _stop(task)
    assert _is_free(port + 4), "the socket outlived the daemon"

    again = _serve(tmp_path, port)
    await _stop(again)


@pytest.mark.asyncio
async def test_a_taken_port_leaves_the_daemon_running(tmp_path, caplog):
    import httpx

    port = 19350
    squatter = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    squatter.bind(("127.0.0.1", port + 4))
    squatter.listen(1)
    try:
        with caplog.at_level(logging.WARNING, logger="assistant.io.api.server"):
            task = _serve(tmp_path, port)
        try:
            handle = server.current_listeners()
            assert set(handle.tasks) == {"local", "extension"}
            assert set(handle.sockets) == {"local", "extension"}
            warnings = [r.getMessage() for r in caplog.records
                        if r.levelno == logging.WARNING]
            assert len(warnings) == 1, warnings
            assert str(port + 4) in warnings[0]
            await asyncio.sleep(0.3)
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as http:
                response = await http.get(f"http://127.0.0.1:{port}/v1/listener")
            assert response.status_code == 200
        finally:
            await _stop(task)
    finally:
        squatter.close()
