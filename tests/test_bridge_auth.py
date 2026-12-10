"""The messaging bridge answers only the scripts TENKA starts.

A real server on a loopback port with a fake adapter behind it.
"""

import json
import threading
import urllib.error
import urllib.request
from http.server import HTTPServer

import pytest

from assistant.io import messaging_bridge as mb


class _Adapter:
    def __init__(self):
        self.calls = []

    def is_connected(self):
        return True

    def execute(self, action, params):
        self.calls.append(action)
        return ["a private message"]


@pytest.fixture
def adapter(monkeypatch):
    fake = _Adapter()
    monkeypatch.setattr(mb, "_adapters", {"chatapp": fake})
    return fake


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), mb._BridgeHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _call(server, path, headers, method="GET"):
    data = None
    if method == "POST":
        data = json.dumps({"service": "chatapp", "action": "read_messages"}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{server.server_port}{path}", data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status, res.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


_READ = "/execute?service=chatapp&action=read_messages"


@pytest.mark.parametrize("method,path", [
    ("GET", _READ), ("POST", "/execute"), ("GET", "/status"),
])
@pytest.mark.parametrize("headers", [
    {}, {"X-Bridge-Token": "wrong"}, {"X-Bridge-Token": ""},
])
def test_without_the_token_nothing_is_answered(adapter, server, method, path, headers):
    status, body = _call(server, path, headers, method)
    assert status == 401
    assert "private message" not in body and "chatapp" not in body
    assert adapter.calls == []


def test_a_foreign_host_name_is_refused_even_with_the_token(adapter, server):
    """A web page that rebinds its own name to 127.0.0.1 sends that name."""
    status, _ = _call(server, _READ, {
        "X-Bridge-Token": mb.get_token(),
        "Host": f"attacker.example:{server.server_port}",
    })
    assert status == 401
    assert adapter.calls == []


@pytest.mark.parametrize("method,path", [("GET", _READ), ("POST", "/execute")])
def test_with_the_token_it_answers(adapter, server, method, path):
    status, body = _call(server, path, {"X-Bridge-Token": mb.get_token()}, method)
    assert status == 200
    assert "a private message" in body


def test_the_token_is_long_and_random():
    assert len(mb.get_token()) >= 32


def test_a_saved_script_from_before_the_token_is_not_reused(tmp_path, monkeypatch):
    from assistant.code_executor import templates

    monkeypatch.setattr(templates, "_templates_dir", lambda: tmp_path)
    old = "port = os.environ.get('MESSAGING_BRIDGE_PORT')\n"
    new = old + "token = os.environ.get('MESSAGING_BRIDGE_TOKEN')\n"
    (tmp_path / "chat_old.py").write_text("# version: 2\n" + old, encoding="utf-8")
    (tmp_path / "chat_new.py").write_text("# version: 2\n" + new, encoding="utf-8")
    assert templates._load_template("chat_old") == (None, "")
    assert templates._load_template("chat_new")[0] == new
