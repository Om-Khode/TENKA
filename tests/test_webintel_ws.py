"""
test_webintel_ws.py -- the socket the Web Intelligence add-on dials in on.

The add-on records one tab read-only and TENKA asks it questions. It is a
second extension socket beside Drover's, with its own port, its own token and
its own vocabulary, so what is pinned here is mostly separation:

  - `Origin` is judged before the token is looked at;
  - a wrong version, no minted token, a wrong token and a second live client
    all refuse;
  - `/webintel` answers on the `webintel` port and nowhere else, and `/drover`
    still answers on `extension` and nowhere else;
  - neither token opens the other socket;
  - the vocabulary holds no message that approves, enables or changes a rule.

Every test runs against a temporary home directory.

Run: py -3.11 -m pytest tests/test_webintel_ws.py -v
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from assistant.core import drover_protocol  # noqa: E402
from assistant.core import webintel_protocol as proto  # noqa: E402
from assistant.io.api import extension_ws  # noqa: E402
from assistant.io.api import webintel_ws as ws  # noqa: E402

GOOD_TOKEN = "tok-correct-horse"
GOOD_ORIGIN = "moz-extension://11111111-2222-3333-4444-555555555555"
DIGEST = "a" * 64

LISTENERS = {
    8787: "local", 8788: "tailnet", 8789: "funnel",
    8790: "extension", 8791: "webintel",
}


@pytest.fixture(autouse=True)
def _temp_home_and_clean_registries(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    ws.reset_state_for_test()
    extension_ws.reset_state_for_test()
    extension_ws._reset_refusal_log()
    yield home
    ws.reset_state_for_test()
    extension_ws.reset_state_for_test()
    extension_ws._reset_refusal_log()


def hello(**overrides):
    frame = {
        "type": proto.Frame.HELLO,
        "protocolVersion": proto.PROTOCOL_VERSION,
        "token": GOOD_TOKEN,
        "browser": "firefox",
        "extensionVersion": "0.1.0",
    }
    frame.update(overrides)
    return frame


_DEFAULT = object()


def evaluate(frame=_DEFAULT, *, origin=GOOD_ORIGIN, token=GOOD_TOKEN,
             occupied=False):
    return ws.evaluate_handshake(
        hello() if frame is _DEFAULT else frame,
        origin=origin, expected_token=token, occupied=occupied,
    )


# ─── Handshake ───────────────────────────────────────────────────────────


def test_a_good_handshake_is_accepted():
    assert evaluate().ok is True
    assert evaluate(origin="chrome-extension://abc").ok is True


@pytest.mark.parametrize("origin", [
    None, "", "http://localhost:3000", "https://example.invalid", "null",
    "moz-extension", "https://moz-extension://spoof",
])
def test_a_non_extension_origin_is_refused(origin):
    verdict = evaluate(origin=origin)
    assert verdict.ok is False
    assert verdict.code == proto.Err.UNAUTHORIZED
    assert "origin" in verdict.reason.lower()


def test_the_token_is_not_even_read_for_a_non_extension_origin():
    looked_at: list[str] = []

    class Watched(dict):
        def get(self, key, default=None):
            looked_at.append(key)
            return super().get(key, default)

    assert evaluate(Watched(hello()), origin="https://example.invalid").ok is False
    assert "type" in looked_at, "walked nothing: the frame was never read"
    assert "token" not in looked_at
    assert (evaluate(origin="https://example.invalid")
            == evaluate(hello(token="wrong"), origin="https://example.invalid"))


@pytest.mark.parametrize("version", [None, 0, 2, "1"])
def test_a_wrong_protocol_version_refuses(version):
    verdict = evaluate(hello(protocolVersion=version))
    assert verdict.ok is False
    assert verdict.code == proto.Err.PROTOCOL_MISMATCH


@pytest.mark.parametrize("minted", [None, ""])
def test_no_minted_token_refuses_even_an_empty_one(minted):
    for presented in (GOOD_TOKEN, "", None):
        verdict = evaluate(hello(token=presented), token=minted)
        assert verdict.ok is False
        assert verdict.code == proto.Err.UNAUTHORIZED
        assert "minted" in verdict.reason


@pytest.mark.parametrize("presented", ["nope", "", None, 7, ["x"], "tök-ñ"])
def test_a_wrong_token_refuses(presented):
    verdict = evaluate(hello(token=presented))
    assert verdict.ok is False
    assert verdict.code == proto.Err.UNAUTHORIZED
    assert verdict.reason == "bad token"


def test_a_second_client_refuses():
    verdict = evaluate(occupied=True)
    assert verdict.ok is False
    assert "already connected" in verdict.reason


@pytest.mark.parametrize("frame", [
    {"type": proto.Frame.RESPONSE, "id": 1}, {}, [], "hello", None, 7,
])
def test_a_first_frame_that_is_not_hello_refuses(frame):
    verdict = evaluate(frame)
    assert verdict.ok is False
    assert verdict.code == proto.Err.PROTOCOL_MISMATCH


# ─── Vocabulary ──────────────────────────────────────────────────────────


def _constants(cls) -> dict[str, object]:
    return {k: v for k, v in vars(cls).items() if k.isupper()}


def test_the_vocabulary_is_exactly_the_read_only_set_and_the_stop():
    """No message approves, enables or changes anything. Pinned as an exact
    set, so that adding a method is a deliberate edit here."""
    assert _constants(proto.Rpc) == {
        "WATCH_STATUS": "watch.status",
        "WATCH_STOP": "watch.stop",
        "REQUESTS_LIST": "requests.list",
        "REQUESTS_FAILURES": "requests.failures",
        "SEARCH": "search",
    }


def test_the_frame_types_match_the_ones_the_shared_connection_parses():
    """`DroverConnection` is reused, and it routes frames by Drover's
    constants. A value that drifted here would be dropped as unexpected."""
    assert proto.PROTOCOL_VERSION == 1
    assert _constants(proto.Frame), "walked nothing"
    assert _constants(proto.Frame) == _constants(drover_protocol.Frame)


# ─── The token store ─────────────────────────────────────────────────────


def test_mint_read_clear_round_trip_in_its_own_file(_temp_home_and_clean_registries):
    home = _temp_home_and_clean_registries
    path = home / ".tenka" / "webintel_token.json"

    assert ws.read_token() is None
    minted = ws.mint_token()
    assert len(minted) >= 32
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "schema_version": 1, "token": minted,
    }
    assert ws.read_token() == minted
    assert extension_ws.read_token() is None, "the Drover store was written too"

    second = ws.mint_token()
    assert second != minted and ws.read_token() == second
    assert ws.clear_token() is True
    assert ws.read_token() is None
    assert ws.clear_token() is False


@pytest.mark.parametrize("content", [
    "{not json", "[]",
    json.dumps({"schema_version": 0, "token": "old"}),
    json.dumps({"token": "unversioned"}),
    json.dumps({"schema_version": 1, "token": ""}),
    json.dumps({"schema_version": 1, "token": 5}),
])
def test_an_unusable_store_reads_as_none(tmp_path, content):
    path = ws.token_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    assert ws.read_token(tmp_path) is None


# ─── The registry ────────────────────────────────────────────────────────


async def _noop(_frame):
    return None


def _connection(send=_noop) -> ws.DroverConnection:
    return ws.DroverConnection(send_json=send, browser_name="firefox")


def test_register_and_unregister():
    assert ws.current_connection() is None
    conn = _connection()
    ws.register(conn)
    assert ws.current_connection() is conn
    assert extension_ws.current_connection() is None, "it took Drover's slot"
    ws.unregister(conn, "test")
    assert ws.current_connection() is None
    assert conn.connected is False


def test_unregistering_a_stale_connection_leaves_the_newer_one():
    old, new = _connection(), _connection()
    ws.register(old)
    ws.register(new)
    ws.unregister(old, "late")
    assert ws.current_connection() is new


def test_a_connection_that_closed_without_unregistering_is_not_current():
    """A socket that closed is not a connection, whatever the slot still
    holds: no question is sent to it, and a newcomer is not refused for it."""
    conn = _connection()
    ws.register(conn)
    try:
        assert ws.current_connection() is conn and ws.is_occupied(), "control"
        conn.close("socket dropped")
        assert conn.connected is False
        assert ws.current_connection() is None
        assert ws.is_occupied() is False
    finally:
        ws.unregister(conn, "cleanup")


def test_a_dead_incumbent_is_evicted():
    async def scenario():
        ws.register(_connection())
        return await ws.evict_if_dead(timeout=0.05), ws.current_connection()

    evicted, remaining = asyncio.run(scenario())
    assert evicted is True
    assert remaining is None


@pytest.mark.parametrize("reply", [
    {"ok": True, "result": {}},
    {"ok": False, "code": proto.Err.UNKNOWN_METHOD, "message": "not yet"},
], ids=["answers", "answers-with-an-error"])
def test_an_incumbent_that_replies_is_not_evicted(reply):
    """An error frame is still a reply: something is there to send it."""
    async def scenario():
        sent: list[dict] = []

        async def send(frame):
            sent.append(frame)
            asyncio.get_running_loop().call_soon(conn.handle_frame, {
                "type": proto.Frame.RESPONSE, "id": frame["id"], **reply,
            })

        conn = _connection(send)
        ws.register(conn)
        evicted = await ws.evict_if_dead(timeout=1.0)
        return evicted, ws.current_connection() is conn, sent

    evicted, still_there, sent = asyncio.run(scenario())
    assert evicted is False
    assert still_there
    assert [f["method"] for f in sent] == [proto.Rpc.WATCH_STATUS]


def test_evicting_an_empty_slot_is_not_an_error():
    assert asyncio.run(ws.evict_if_dead(timeout=0.05)) is False


# ─── The routes, on a real app ───────────────────────────────────────────


def _app(tmp_path):
    from assistant.io.api.app import create_app
    from assistant.io.api.vault import TokenVault
    from tests.fakes.studio_runtime import build_fake_runtime

    return create_app(
        build_fake_runtime(), TokenVault(tmp_path / "vault"),
        origins=["http://localhost:3000"],
        listener_policies=dict(LISTENERS),
        extension_digest=DIGEST,
    )


def _client(app, port):
    from tests.fakes.api_client import ApiTestClient

    return ApiTestClient(app, base_url=f"http://127.0.0.1:{port}")


def _handshake(app, port, path, frame) -> dict | None:
    """The reply to a hello, or `None` if the socket was refused outright."""
    try:
        with _client(app, port).websocket_connect(
            path, headers={"origin": GOOD_ORIGIN}
        ) as sock:
            sock.send_text(json.dumps(frame))
            return json.loads(sock.receive_text())
    except WebSocketDisconnect:
        return None


def _drover_hello(token):
    return {
        "type": drover_protocol.Frame.HELLO,
        "protocolVersion": drover_protocol.PROTOCOL_VERSION,
        "domQuerySha256": DIGEST,
        "token": token,
    }


@pytest.mark.parametrize("path,owner", [
    ("/webintel", "webintel"), ("/drover", "extension"),
])
def test_each_socket_is_served_on_its_own_listener_only(tmp_path, path, owner):
    mine, drovers = ws.mint_token(), extension_ws.mint_token()
    frame = hello(token=mine) if path == "/webintel" else _drover_hello(drovers)
    app = _app(tmp_path)

    welcomed = []
    for port, name in LISTENERS.items():
        reply = _handshake(app, port, path, frame)
        if reply is not None:
            assert reply == {"type": proto.Frame.WELCOME}, (name, reply)
            welcomed.append(name)

    assert welcomed == [owner]


def test_neither_token_opens_the_other_socket(tmp_path):
    mine, drovers = ws.mint_token(), extension_ws.mint_token()
    assert mine != drovers
    app = _app(tmp_path)

    for port, path, frame in (
        (8791, "/webintel", hello(token=drovers)),
        (8790, "/drover", _drover_hello(mine)),
    ):
        reply = _handshake(app, port, path, frame)
        assert reply is not None, f"{path} did not answer on its own port"
        assert reply["type"] == proto.Frame.REJECT, (path, reply)
        assert reply["code"] == proto.Err.UNAUTHORIZED
        assert reply["reason"] == "bad token"


def test_a_refusal_carries_its_code(tmp_path):
    token = ws.mint_token()
    reply = _handshake(_app(tmp_path), 8791, "/webintel",
                       hello(token=token, protocolVersion=99))
    assert reply["type"] == proto.Frame.REJECT
    assert reply["code"] == proto.Err.PROTOCOL_MISMATCH


@pytest.mark.parametrize("frame", [[], 7, "text"])
def test_a_hello_that_is_not_an_object_is_refused_not_crashed(tmp_path, frame):
    ws.mint_token()
    reply = _handshake(_app(tmp_path), 8791, "/webintel", frame)
    assert reply is not None
    assert reply["type"] == proto.Frame.REJECT


def test_the_slot_is_held_while_connected_and_freed_on_close(tmp_path):
    token = ws.mint_token()
    app = _app(tmp_path)
    for _ in range(3):
        with _client(app, 8791).websocket_connect(
            "/webintel", headers={"origin": GOOD_ORIGIN}
        ) as sock:
            sock.send_text(json.dumps(hello(token=token)))
            assert json.loads(sock.receive_text())["type"] == proto.Frame.WELCOME
            live = ws.current_connection()
            assert live is not None
            assert live.browser_name == "firefox"
            assert live.extension_version == "0.1.0"
        assert ws.current_connection() is None, "the slot survived the socket"


def test_a_repeated_refusal_is_loud_once(tmp_path, caplog):
    ws.mint_token()
    app = _app(tmp_path)
    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            _handshake(app, 8791, "/webintel", hello(token="stale"))
    refused = [r for r in caplog.records
               if "[WEBINTEL] refused" in r.getMessage()]
    assert len(refused) == 3, "walked nothing"
    assert len([r for r in refused if r.levelno >= logging.WARNING]) == 1
