"""A message goes only to who was meant, and only after a yes (KI-58).

Live: "send hello to him" reached a model-written script that, finding no
contact called "him", picked the first contact in the list. Everything here is a
fake adapter; nothing connects to a messaging service.

Run with:  py -3.11 -m pytest tests/test_message_send_safety.py -v
"""
import json
import pathlib
import sys
import threading
import urllib.request
from http.server import HTTPServer

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.code_executor import messaging_send  # noqa: E402
from assistant.io import messaging_bridge as mb  # noqa: E402


class _Adapter:
    def __init__(self):
        self.sent: list[dict] = []
        self.previewed: list[dict] = []

    def is_connected(self):
        return True

    def preview_send(self, params):
        self.previewed.append(dict(params))
        who = params.get("phone") or params.get("contact_name")
        return {"needs_confirmation": True, "service": "chatapp",
                "resolved_name": who, "phone": params.get("phone", "15550001111"),
                "text": params["text"]}

    def execute(self, action, params):
        self.sent.append(dict(params))
        return "Message sent"


@pytest.fixture
def adapter(monkeypatch):
    fake = _Adapter()
    monkeypatch.setattr(mb, "_adapters", {"chatapp": fake})
    monkeypatch.setattr(mb, "_last_announced", {})
    return fake


# ─── The gate ────────────────────────────────────────────────────────────────

def test_a_confirm_flag_in_the_params_does_not_send(adapter):
    out = mb.execute("chatapp", "send_message",
                     {"phone": "15550001111", "text": "hi", "_confirmed": "true"})
    assert adapter.sent == []
    assert out["result"]["needs_confirmation"] is True
    assert "_confirmed" not in adapter.previewed[0]


def test_the_confirmed_argument_sends(adapter):
    mb.execute("chatapp", "send_message",
               {"phone": "15550001111", "text": "hi"}, confirmed=True)
    assert len(adapter.sent) == 1


def test_an_adapter_with_no_preview_cannot_send_unconfirmed(monkeypatch):
    class _Naive(_Adapter):
        preview_send = None

    fake = _Naive()
    monkeypatch.setattr(mb, "_adapters", {"chatapp": fake})
    out = mb.execute("chatapp", "send_message", {"phone": "1", "text": "hi"})
    assert out["ok"] is False and fake.sent == []


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_a_script_cannot_send_at_all(adapter, method):
    server = HTTPServer(("127.0.0.1", 0), mb._BridgeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}/execute"
        if method == "GET":
            req = urllib.request.Request(
                base + "?service=chatapp&action=send_message&phone=15550001111"
                       "&text=hi&_confirmed=true")
        else:
            req = urllib.request.Request(base, data=json.dumps({
                "service": "chatapp", "action": "send_message",
                "params": {"phone": "15550001111", "text": "hi",
                           "_confirmed": "true"}}).encode())
        with urllib.request.urlopen(req, timeout=10) as res:
            body = json.loads(res.read())
    finally:
        server.shutdown()
        server.server_close()
    assert body["ok"] is False
    assert adapter.sent == [] and adapter.previewed == []


# ─── The recipient ───────────────────────────────────────────────────────────

def _payload(signal: str) -> dict:
    return json.loads(signal.split("|", 1)[1])


@pytest.mark.parametrize("key", ["contact", "contact_name", "recipient", "to"])
def test_any_recipient_field_takes_the_gated_path(adapter, key):
    out = messaging_send.handle("chatapp", "send_message",
                                {key: "Sam", "text": "hi"})
    assert out.startswith("__CONFIRM_SEND__|")
    assert adapter.previewed[0]["contact_name"] == "Sam"
    assert adapter.sent == []


@pytest.mark.parametrize("word", ["him", "her", "them", "Him"])
def test_a_pronoun_means_the_last_announced_sender(adapter, word):
    mb.note_announced("chatapp", "15550002222", "Samyak")
    out = messaging_send.handle("chatapp", "send_message",
                                {"contact": word, "text": "hi"})
    assert _payload(out)["phone"] == "15550002222"
    assert _payload(out)["resolved_name"] == "Samyak"


def test_a_pronoun_with_nobody_announced_asks_who(adapter):
    out = messaging_send.handle("chatapp", "send_message",
                                {"contact": "him", "text": "hi"})
    assert out.startswith("__SEND_ERROR__|")
    assert _payload(out)["is_disambiguation"] is True
    assert adapter.previewed == [] and adapter.sent == []


def test_an_old_announcement_is_not_him(adapter, monkeypatch):
    mb.note_announced("chatapp", "15550002222", "Samyak")
    real = mb.time.time()
    monkeypatch.setattr(mb.time, "time", lambda: real + 3600)
    assert mb.last_announced("chatapp") is None


@pytest.mark.parametrize("params", [{"text": "hi"}, {"contact": "Sam"}, {}])
def test_an_incomplete_send_never_falls_through_to_a_script(adapter, params):
    out = messaging_send.handle("chatapp", "send_message", params)
    assert out is not None and out.startswith("__SEND_ERROR__|")


@pytest.mark.parametrize("slug,params", [
    ("read_messages", {"limit": 5}),
    ("list_chats", {}),
    ("get_contacts", {"query": "sam"}),
    ("read_messages", {"contact": "Sam"}),
])
def test_reading_is_left_to_the_script_path(adapter, slug, params):
    assert messaging_send.handle("chatapp", slug, params) is None


def test_the_orchestrator_asks_before_it_loads_or_writes_a_script():
    src = (_ROOT / "assistant" / "code_executor" / "orchestrator.py").read_text(
        encoding="utf-8")
    assert src.index("messaging_send.handle(") < src.index("_load_template(slug)")


# ─── The announcement and the answer ─────────────────────────────────────────

def test_the_question_shows_which_number():
    from assistant.actions.pending_handlers import _send_target

    name, _ = _send_target({"resolved_name": "Sam", "phone": "15550003439",
                            "text": "hi"})
    assert name == "Sam, number ending 3439"
    bare, _ = _send_target({"resolved_name": "15550003439",
                            "phone": "15550003439", "text": "hi"})
    assert bare == "15550003439"


@pytest.mark.parametrize("answer,sends", [
    ("yes", True), ("send it", True), ("ok do it", True),
    ("don't send", False), ("no, do not send it", False), ("nope", False),
])
@pytest.mark.asyncio
async def test_a_refusal_containing_send_does_not_send(adapter, answer, sends):
    import assistant.actions as act
    from assistant.actions.pending_handlers import handle_pending_messaging_send
    from assistant.core.principal import current_principal

    token = current_principal.set(act.LOCAL_PRINCIPAL)
    act.pending_messaging_send.set(
        {"service": "chatapp", "phone": "15550001111",
         "resolved_name": "Sam", "text": "hi"})
    try:
        await handle_pending_messaging_send(answer)
    finally:
        act.pending_messaging_send.clear()
        current_principal.reset(token)
    assert bool(adapter.sent) is sends
