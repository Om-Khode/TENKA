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


CLIENT_NONCE = "c" * 64
SERVER_NONCE = "5" * 64


def hello(**overrides):
    frame = {
        "type": proto.Frame.HELLO,
        "protocolVersion": proto.PROTOCOL_VERSION,
        "extensionVersion": "0.1.0",
        "nonce": CLIENT_NONCE,
    }
    frame.update(overrides)
    return frame


def hmac_hex(token: str, label: str, client_nonce: str, server_nonce: str) -> str:
    """The proof, computed here from the protocol's own words -- not by the
    code under test."""
    import hashlib
    import hmac as _hmac
    message = f"{label}\n{client_nonce}\n{server_nonce}".encode()
    return _hmac.new(token.encode(), message, hashlib.sha256).hexdigest()


def client_proof(token=GOOD_TOKEN, cn=CLIENT_NONCE, sn=SERVER_NONCE):
    return {"type": proto.Frame.PROOF,
            "proof": hmac_hex(token, proto.Proof.CLIENT_LABEL, cn, sn)}


_DEFAULT = object()


def evaluate(frame=_DEFAULT, *, origin=GOOD_ORIGIN, token=GOOD_TOKEN):
    return ws.evaluate_hello(
        hello() if frame is _DEFAULT else frame,
        origin=origin, expected_token=token,
    )


def evaluate_proof(frame=_DEFAULT, *, token=GOOD_TOKEN, occupied=False,
                   cn=CLIENT_NONCE, sn=SERVER_NONCE):
    return ws.evaluate_proof(
        client_proof() if frame is _DEFAULT else frame,
        expected_token=token, client_nonce=cn, server_nonce=sn,
        occupied=occupied,
    )


# ─── Handshake: the hello ────────────────────────────────────────────────


def test_a_good_hello_is_accepted():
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


def test_nothing_but_the_type_is_read_for_a_non_extension_origin():
    looked_at: list[str] = []

    class Watched(dict):
        def get(self, key, default=None):
            looked_at.append(key)
            return super().get(key, default)

    assert evaluate(Watched(hello()), origin="https://example.invalid").ok is False
    assert "type" in looked_at, "walked nothing: the frame was never read"
    assert looked_at == ["type"]


@pytest.mark.parametrize("version", [None, 0, 3, "2", True, 2.0])
def test_a_wrong_protocol_version_refuses(version):
    verdict = evaluate(hello(protocolVersion=version))
    assert verdict.ok is False
    assert verdict.code == proto.Err.PROTOCOL_MISMATCH


def test_a_version_1_add_on_is_told_to_update_not_crashed():
    """Version 1 sent its token in the hello. It is refused before anything
    else is looked at, with words the add-on shows the person."""
    v1 = {"type": proto.Frame.HELLO, "protocolVersion": 1, "token": GOOD_TOKEN,
          "browser": "firefox", "extensionVersion": "0.2.0"}
    verdict = evaluate(v1)
    assert verdict.ok is False
    assert verdict.code == proto.Err.PROTOCOL_MISMATCH
    assert "update the add-on" in verdict.reason.lower()
    assert GOOD_TOKEN not in verdict.reason


@pytest.mark.parametrize("version", [
    "x" * 10_000, 10 ** 300, ["a"] * 1000, {"a": "b" * 5000}, -(10 ** 50),
])
def test_an_echoed_protocol_version_is_capped(version):
    verdict = evaluate(hello(protocolVersion=version))
    assert verdict.ok is False
    assert len(verdict.reason) <= 120, verdict.reason


@pytest.mark.parametrize("minted", [None, ""])
def test_no_minted_token_refuses(minted):
    verdict = evaluate(token=minted)
    assert verdict.ok is False
    assert verdict.code == proto.Err.UNAUTHORIZED
    assert "minted" in verdict.reason


@pytest.mark.parametrize("nonce", [
    None, "", 7, ["c" * 64], "c" * 63, "c" * 65, "C" * 64, "g" * 64,
    "c" * 62 + "\n", " " + "c" * 63,
])
def test_a_client_nonce_that_is_not_32_random_bytes_in_hex_refuses(nonce):
    verdict = evaluate(hello(nonce=nonce))
    assert verdict.ok is False
    assert verdict.code == proto.Err.PROTOCOL_MISMATCH


@pytest.mark.parametrize("frame", [
    {"type": proto.Frame.RESPONSE, "id": 1}, {}, [], "hello", None, 7,
    {"type": proto.Frame.PROOF, "proof": "0" * 64},
])
def test_a_first_frame_that_is_not_hello_refuses(frame):
    verdict = evaluate(frame)
    assert verdict.ok is False
    assert verdict.code == proto.Err.PROTOCOL_MISMATCH


# ─── Handshake: the proofs ───────────────────────────────────────────────


def test_the_server_proof_is_the_keyed_hash_under_the_server_label():
    assert ws.prove(GOOD_TOKEN, proto.Proof.SERVER_LABEL, CLIENT_NONCE, SERVER_NONCE) \
        == hmac_hex(GOOD_TOKEN, proto.Proof.SERVER_LABEL, CLIENT_NONCE, SERVER_NONCE)
    assert proto.Proof.SERVER_LABEL != proto.Proof.CLIENT_LABEL


def test_a_good_proof_is_accepted():
    assert evaluate_proof().ok is True


@pytest.mark.parametrize("frame", [
    client_proof("not-the-token"),
    # The server's own proof sent back: the labels differ, so it is no use.
    {"type": proto.Frame.PROOF,
     "proof": hmac_hex(GOOD_TOKEN, proto.Proof.SERVER_LABEL, CLIENT_NONCE, SERVER_NONCE)},
    # A proof for another connection's nonces: a replay.
    client_proof(sn="6" * 64),
    client_proof(cn="d" * 64),
    # The token itself, as version 1 sent it.
    {"type": proto.Frame.PROOF, "proof": GOOD_TOKEN},
    {"type": proto.Frame.PROOF, "proof": None},
    {"type": proto.Frame.PROOF, "proof": 7},
    {"type": proto.Frame.PROOF, "proof": "tök-ñ"},
    {"type": proto.Frame.PROOF},
], ids=["wrong-token", "reflected", "replayed-server-nonce", "replayed-client-nonce",
        "the-token", "none", "int", "non-ascii", "missing"])
def test_a_wrong_proof_refuses(frame):
    verdict = evaluate_proof(frame)
    assert verdict.ok is False
    assert verdict.code == proto.Err.UNAUTHORIZED
    assert verdict.reason == "bad token"


@pytest.mark.parametrize("frame", [
    {"type": proto.Frame.RESPONSE, "id": 1, "ok": True, "result": {}},
    {"type": proto.Frame.HELLO, **hello()}, [], None, "proof",
])
def test_anything_but_a_proof_after_the_challenge_refuses(frame):
    verdict = evaluate_proof(frame)
    assert verdict.ok is False


def test_the_proof_is_compared_in_constant_time(monkeypatch):
    seen = []
    real = ws.hmac.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(ws.hmac, "compare_digest", spy)
    assert evaluate_proof().ok is True
    assert evaluate_proof(client_proof("nope")).ok is False
    assert len(seen) == 2, "the proof was not compared with compare_digest"


def test_a_second_client_refuses_only_after_proving():
    verdict = evaluate_proof(occupied=True)
    assert verdict.ok is False
    assert "already connected" in verdict.reason
    assert evaluate_proof(client_proof("nope"), occupied=True).reason == "bad token"


def test_nonces_are_fresh_and_the_right_shape():
    made = {ws.make_nonce() for _ in range(50)}
    assert len(made) == 50
    for nonce in made:
        assert len(nonce) == 2 * proto.Proof.NONCE_BYTES
        assert int(nonce, 16) >= 0 and nonce == nonce.lower()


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
    constants. A value that drifted here would be dropped as unexpected. The
    two handshake frames are this socket's own, and never reach it."""
    assert proto.PROTOCOL_VERSION == 2
    assert drover_protocol.PROTOCOL_VERSION == 1, "Drover's protocol is unchanged"
    mine, drovers = _constants(proto.Frame), _constants(drover_protocol.Frame)
    assert drovers, "walked nothing"
    assert {k: v for k, v in mine.items() if k in drovers} == drovers
    assert set(mine) - set(drovers) == {"CHALLENGE", "PROOF"}
    assert not ({"challenge", "proof"} & set(drovers.values()))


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


def test_an_evicted_socket_is_closed_not_only_forgotten():
    """The slot is freed, and the socket behind it is closed too: a ghost
    that came back would otherwise keep a session no one reads."""
    class Sock:
        closed_with = None

        async def close(self, code=1000):
            self.closed_with = code

    async def scenario():
        sock = Sock()
        ws.register(_connection(), sock)
        evicted = await ws.evict_if_dead(timeout=0.05)
        return evicted, sock

    evicted, sock = asyncio.run(scenario())
    assert evicted is True
    assert sock.closed_with is not None, "the evicted socket was left open"


def test_a_live_incumbent_s_socket_is_not_closed():
    class Sock:
        closed = False

        async def close(self, code=1000):
            self.closed = True

    async def scenario():
        async def send(frame):
            asyncio.get_running_loop().call_soon(conn.handle_frame, {
                "type": proto.Frame.RESPONSE, "id": frame["id"], "ok": True, "result": {}})

        conn = _connection(send)
        sock = Sock()
        ws.register(conn, sock)
        return await ws.evict_if_dead(timeout=1.0), sock

    evicted, sock = asyncio.run(scenario())
    assert evicted is False and sock.closed is False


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
    """The reply to a first frame, or `None` if the socket was refused
    outright."""
    try:
        with _client(app, port).websocket_connect(
            path, headers={"origin": GOOD_ORIGIN}
        ) as sock:
            sock.send_text(json.dumps(frame))
            return json.loads(sock.receive_text())
    except WebSocketDisconnect:
        return None


class Wire:
    """Every frame each way on one socket, as text."""

    def __init__(self):
        self.out: list[str] = []
        self.into: list[str] = []

    def send(self, sock, frame):
        text = json.dumps(frame)
        self.out.append(text)
        sock.send_text(text)

    def receive(self, sock):
        text = sock.receive_text()
        self.into.append(text)
        return json.loads(text)


def _prove(sock, wire: Wire, token: str, *, honest: bool = True) -> dict:
    """The add-on's side of a handshake, done by hand: hello, check the
    server's proof, then prove. An honest client says nothing more when the
    server's proof is wrong; `honest=False` sends its proof anyway."""
    cn = ws.make_nonce()
    wire.send(sock, hello(nonce=cn))
    challenge = wire.receive(sock)
    if challenge.get("type") != proto.Frame.CHALLENGE:
        return challenge
    sn = challenge["nonce"]
    expected = hmac_hex(token, proto.Proof.SERVER_LABEL, cn, sn)
    if challenge["proof"] != expected and honest:
        return {"unproven": True}
    wire.send(sock, client_proof(token, cn, sn))
    return wire.receive(sock)


def _webintel(app, port, token, *, honest=True, wire=None) -> dict | None:
    wire = wire or Wire()
    try:
        with _client(app, port).websocket_connect(
            "/webintel", headers={"origin": GOOD_ORIGIN}
        ) as sock:
            return _prove(sock, wire, token, honest=honest)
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
    app = _app(tmp_path)

    welcomed = []
    for port, name in LISTENERS.items():
        reply = (_webintel(app, port, mine) if path == "/webintel"
                 else _handshake(app, port, path, _drover_hello(drovers)))
        if reply is not None:
            assert reply == {"type": proto.Frame.WELCOME}, (name, reply)
            welcomed.append(name)

    assert welcomed == [owner]


@pytest.mark.parametrize("path", ["/v1/events", "/drover"])
def test_the_webintel_port_serves_no_other_socket(tmp_path, path):
    """The webintel listener answers `/webintel` and nothing else: the HTTP
    routes are pinned in `test_webintel_listener.py`; these are the sockets,
    which no HTTP sweep can reach."""
    ws.mint_token()
    drovers = extension_ws.mint_token()
    app = _app(tmp_path)
    frame = _drover_hello(drovers) if path == "/drover" else {"type": "hello"}
    assert _handshake(app, 8791, path, frame) is None
    assert extension_ws.current_connection() is None
    # Control: the same app does answer them where they belong.
    assert _handshake(app, 8790, "/drover", _drover_hello(drovers)) == {
        "type": drover_protocol.Frame.WELCOME}


def test_a_full_handshake_never_puts_the_token_on_the_wire(tmp_path):
    token = ws.mint_token()
    wire = Wire()
    assert _webintel(_app(tmp_path), 8791, token, wire=wire) == {
        "type": proto.Frame.WELCOME}
    assert len(wire.out) == 2 and len(wire.into) == 2, "walked nothing"
    for text in wire.out + wire.into:
        assert token not in text
        assert "token" not in json.loads(text)


def test_the_server_proves_first_and_a_client_without_the_token_learns_nothing(tmp_path):
    """The add-on with a stale token finds the server's proof wrong, and
    sends nothing more."""
    ws.mint_token()
    wire = Wire()
    assert _webintel(_app(tmp_path), 8791, "stale-token-0123456789", wire=wire) == {
        "unproven": True}
    assert len(wire.out) == 1, "the client said more than hello"
    assert ws.current_connection() is None


def test_server_nonces_are_fresh_per_connection(tmp_path):
    ws.mint_token()
    app = _app(tmp_path)
    seen = []
    for _ in range(3):
        challenge = _handshake(app, 8791, "/webintel", hello())
        assert challenge["type"] == proto.Frame.CHALLENGE
        seen.append(challenge["nonce"])
    assert len(set(seen)) == 3


def test_neither_token_opens_the_other_socket(tmp_path):
    mine, drovers = ws.mint_token(), extension_ws.mint_token()
    assert mine != drovers
    app = _app(tmp_path)

    assert _webintel(app, 8791, drovers) == {"unproven": True}
    reply = _webintel(app, 8791, drovers, honest=False)
    assert reply["type"] == proto.Frame.REJECT, reply
    assert reply["code"] == proto.Err.UNAUTHORIZED
    assert reply["reason"] == "bad token"

    reply = _handshake(app, 8790, "/drover", _drover_hello(mine))
    assert reply["type"] == proto.Frame.REJECT, reply
    assert reply["reason"] == "bad token"


def test_no_request_is_accepted_before_the_proof(tmp_path):
    """Between the challenge and a good proof the add-on holds no slot, and
    a frame that is not a proof ends the socket."""
    ws.mint_token()
    app = _app(tmp_path)
    with _client(app, 8791).websocket_connect(
        "/webintel", headers={"origin": GOOD_ORIGIN}
    ) as sock:
        sock.send_text(json.dumps(hello()))
        assert json.loads(sock.receive_text())["type"] == proto.Frame.CHALLENGE
        assert ws.current_connection() is None, "registered before proving"
        sock.send_text(json.dumps({"type": proto.Frame.RESPONSE, "id": 1,
                                   "ok": True, "result": {}}))
        reply = json.loads(sock.receive_text())
    assert reply["type"] == proto.Frame.REJECT
    assert ws.current_connection() is None


def test_a_client_that_never_proves_is_closed(monkeypatch):
    """Bounded: a hang here would be a mutant that never goes red."""
    ws.mint_token()
    monkeypatch.setattr(ws, "PROOF_TIMEOUT_S", 0.2)

    class Silent:
        headers = {"origin": GOOD_ORIGIN}

        def __init__(self):
            self.sent, self.closed, self.frames = [], False, [json.dumps(hello())]

        async def accept(self):
            pass

        async def receive_text(self):
            if self.frames:
                return self.frames.pop(0)
            await asyncio.Event().wait()

        async def send_text(self, text):
            self.sent.append(json.loads(text))

        async def close(self, code=1000):
            self.closed = True

    sock = Silent()
    asyncio.run(asyncio.wait_for(ws.serve_session(sock), 5))
    assert [f["type"] for f in sock.sent] == [proto.Frame.CHALLENGE, proto.Frame.REJECT]
    assert "proof" in sock.sent[-1]["reason"]
    assert sock.closed and ws.current_connection() is None


class _Scripted:
    """A socket that says `frames` in turn, then nothing, ever. Counts what
    json.loads was handed, so an oversized frame can be shown never parsed."""

    headers = {"origin": GOOD_ORIGIN}

    def __init__(self, frames):
        self.sent, self.closed, self.frames = [], False, list(frames)

    async def accept(self):
        pass

    async def receive_text(self):
        if self.frames:
            return self.frames.pop(0)
        await asyncio.Event().wait()

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    async def close(self, code=1000):
        self.closed = True


def _parsed_sizes(monkeypatch):
    seen = []
    real = ws.json.loads

    def loads(text, *a, **k):
        seen.append(len(text))
        return real(text, *a, **k)

    monkeypatch.setattr(ws.json, "loads", loads)
    return seen


def test_a_client_that_never_says_hello_is_closed(monkeypatch):
    """The first frame is waited for no longer than the proof is."""
    ws.mint_token()
    monkeypatch.setattr(ws, "PROOF_TIMEOUT_S", 0.2)
    sock = _Scripted([])
    asyncio.run(asyncio.wait_for(ws.serve_session(sock), 5))
    assert sock.closed and sock.sent == [] and ws.current_connection() is None


def test_an_oversized_hello_is_closed_unparsed(monkeypatch):
    ws.mint_token()
    seen = _parsed_sizes(monkeypatch)
    big = json.dumps({**hello(), "pad": "x" * (ws.PRE_AUTH_FRAME_BYTES + 1)})
    sock = _Scripted([big])
    asyncio.run(asyncio.wait_for(ws.serve_session(sock), 5))
    assert sock.closed and sock.sent == [], "a challenge went to an oversized hello"
    assert all(n <= ws.PRE_AUTH_FRAME_BYTES for n in seen), "it was parsed"


def test_an_oversized_proof_is_closed_unparsed(monkeypatch):
    token = ws.mint_token()
    seen = _parsed_sizes(monkeypatch)
    first = hello()
    big = json.dumps({"type": proto.Frame.PROOF, "proof": "0" * 64,
                      "pad": "x" * (ws.PRE_AUTH_FRAME_BYTES + 1)})
    sock = _Scripted([json.dumps(first), big])
    asyncio.run(asyncio.wait_for(ws.serve_session(sock), 5))
    assert [f["type"] for f in sock.sent][:1] == [proto.Frame.CHALLENGE]
    assert proto.Frame.WELCOME not in [f["type"] for f in sock.sent]
    assert sock.closed and ws.current_connection() is None
    assert all(n <= ws.PRE_AUTH_FRAME_BYTES for n in seen), "it was parsed"
    del token


def test_a_frame_of_many_byte_characters_is_measured_in_bytes(monkeypatch):
    ws.mint_token()
    seen = _parsed_sizes(monkeypatch)
    chars = ws.PRE_AUTH_FRAME_BYTES // 3 + 10  # under the limit in characters, over in bytes
    sock = _Scripted([json.dumps({**hello(), "pad": "\u20ac" * chars}, ensure_ascii=False)])
    asyncio.run(asyncio.wait_for(ws.serve_session(sock), 5))
    assert sock.closed and sock.sent == [] and seen == []


def test_a_hello_of_ordinary_size_is_still_answered(monkeypatch):
    ws.mint_token()
    monkeypatch.setattr(ws, "PROOF_TIMEOUT_S", 0.2)
    sock = _Scripted([json.dumps({**hello(), "extensionVersion": "x" * 500})])
    asyncio.run(asyncio.wait_for(ws.serve_session(sock), 5))
    assert [f["type"] for f in sock.sent][:1] == [proto.Frame.CHALLENGE]


def test_a_version_1_add_on_is_refused_over_the_socket(tmp_path):
    token = ws.mint_token()
    reply = _handshake(_app(tmp_path), 8791, "/webintel", {
        "type": proto.Frame.HELLO, "protocolVersion": 1, "token": token,
        "browser": "firefox", "extensionVersion": "0.2.0"})
    assert reply["type"] == proto.Frame.REJECT
    assert reply["code"] == proto.Err.PROTOCOL_MISMATCH
    assert "update the add-on" in reply["reason"].lower()


def test_a_non_extension_origin_gets_no_challenge(tmp_path):
    """No server proof is made for a client that is not an extension."""
    ws.mint_token()
    app = _app(tmp_path)
    with _client(app, 8791).websocket_connect(
        "/webintel", headers={"origin": "http://localhost:3000"}
    ) as sock:
        sock.send_text(json.dumps(hello()))
        reply = json.loads(sock.receive_text())
    assert reply["type"] == proto.Frame.REJECT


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
            assert _prove(sock, Wire(), token)["type"] == proto.Frame.WELCOME
            live = ws.current_connection()
            assert live is not None
            assert live.extension_version == "0.1.0"
        assert ws.current_connection() is None, "the slot survived the socket"


def test_a_repeated_refusal_is_loud_once(tmp_path, caplog):
    ws.mint_token()
    app = _app(tmp_path)
    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            _webintel(app, 8791, "stale-token-0123456789", honest=False)
    refused = [r for r in caplog.records
               if "[WEBINTEL] refused" in r.getMessage()]
    assert len(refused) == 3, "walked nothing"
    assert len([r for r in refused if r.levelno >= logging.WARNING]) == 1
