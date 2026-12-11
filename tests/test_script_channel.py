"""The few things a sandboxed script may ask TENKA to do for it.

Real sandboxed scripts. The speakers, the browser and the messaging service are
all faked: no test here changes the volume, opens a page or reads a message.
"""

import ipaddress
import json
import threading
import time

import pytest

from assistant import config
from assistant.code_executor import facts, runner, script_channel
from assistant.code_executor.run_kinds import LOCAL, MESSAGING, ONLINE
from assistant.io import messaging_bridge

pytestmark = pytest.mark.usefixtures("sandbox_runtime")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_DIR", tmp_path / "tenka-data")
    monkeypatch.setattr(config, "CODE_EXECUTOR_POWER_MODE", False)
    monkeypatch.setattr(config, "CODE_SHARED_FOLDERS", [])


class Speakers:
    def __init__(self, calls):
        self.calls = calls

    def SetMasterVolumeLevelScalar(self, level, _context):
        self.calls.append(("volume", round(level, 2)))

    def SetMute(self, muted, _context):
        self.calls.append(("mute", muted))

    def GetMasterVolumeLevelScalar(self):
        return 0.2


@pytest.fixture(autouse=True)
def calls(monkeypatch):
    """Everything TENKA was made to do, in order."""
    done: list = []

    def execute(service, action, params=None, *, confirmed=False):
        done.append(("messaging", service, action, params))
        return {"ok": True, "result": [{"from": "someone", "text": "hi ☃"}]}

    monkeypatch.setattr(messaging_bridge, "execute", execute)
    monkeypatch.setattr(facts, "speakers", lambda: Speakers(done))
    monkeypatch.setattr(script_channel.webbrowser, "open",
                        lambda url: done.append(("open", url)) or True)
    return done


PUBLIC = "93.184.216.34"
NAMES = {
    "example.com": {PUBLIC},
    "localhost": {"127.0.0.1", "::1"},
    "router.lan": {"192.168.1.1"},
    "half-private.example": {PUBLIC, "127.0.0.1"},
}


@pytest.fixture(autouse=True)
def name_lookup(monkeypatch):
    def addresses(host):
        if host in NAMES:
            return NAMES[host]
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise OSError("unknown name") from None
        return {host}

    monkeypatch.setattr(script_channel, "_addresses", addresses)


def ask(body: str, kind: str, service: str | None = "whatsapp"):
    """Run a script that builds `out`, and return it."""
    code = f"import json, tenka_host\n{body}\nprint(json.dumps(out))"
    result = runner.run_script(code, kind, service=service)
    try:
        return json.loads(result)
    except ValueError:
        pytest.fail(result)


# ─── Messages ────────────────────────────────────────────────────────────────

def test_allowed_read_reaches_the_bridge(calls):
    out = ask("out = tenka_host.messaging('read_messages', contact='Mum', limit=3)", MESSAGING)
    assert out == {"ok": True, "result": [{"from": "someone", "text": "hi ☃"}]}
    assert calls == [("messaging", "whatsapp", "read_messages", {"contact": "Mum", "limit": 3})]


def test_send_is_refused(calls):
    out = ask("out = tenka_host.messaging('send_message', contact='x', message='y')", MESSAGING)
    assert out["ok"] is False
    assert calls == []


def test_unlisted_action_is_refused(calls):
    out = ask("out = tenka_host.messaging('delete_chat', contact='x')", MESSAGING)
    assert out["ok"] is False
    assert calls == []


def test_another_service_is_refused(calls):
    out = ask("out = tenka_host._ask({'verb': 'messaging', 'service': 'telegram',"
              " 'action': 'read_messages'})", MESSAGING)
    assert out["ok"] is False
    assert calls == []


def test_a_service_with_no_script_actions_gets_nothing(calls):
    out = ask("out = tenka_host.messaging('read_messages')", MESSAGING, service="unlisted")
    assert out["ok"] is False
    assert calls == []


# ─── Who may ask what ────────────────────────────────────────────────────────

EVERYTHING = """
out = {
    'messaging': tenka_host.messaging('list_chats')['ok'],
    'set_volume': tenka_host.set_volume(35)['ok'],
    'set_mute': tenka_host.set_mute(True)['ok'],
    'open_url': tenka_host.open_url('https://example.com/a?b=1')['ok'],
}
"""


@pytest.mark.parametrize("kind, allowed, done", [
    (MESSAGING, {"messaging"},
     [("messaging", "whatsapp", "list_chats", {})]),
    (LOCAL, {"set_volume", "set_mute"},
     [("volume", 0.35), ("mute", 1)]),
    (ONLINE, {"open_url"},
     [("open", "https://example.com/a?b=1")]),
], ids=["messaging", "local", "online"])
def test_each_kind_gets_only_its_own_verbs(calls, kind, allowed, done):
    out = ask(EVERYTHING, kind)
    assert {verb for verb, ok in out.items() if ok} == allowed
    assert calls == done


@pytest.mark.parametrize("request_", [
    "set_volume(101)", "set_volume(-1)", "set_volume('50')", "set_volume(True)",
    "set_mute('yes')",
])
def test_volume_requests_are_checked(calls, request_):
    assert ask(f"out = tenka_host.{request_}", LOCAL)["ok"] is False
    assert calls == []


@pytest.mark.parametrize("url", [
    "file:///C:/Windows/win.ini", r"C:\Windows\System32\calc.exe", "ms-settings:display",
    "javascript:alert(1)", "http:calc.exe", "", " https://example.com", "https://exa mple.com",
])
def test_open_url_refuses_other_schemes(calls, url):
    assert ask(f"out = tenka_host.open_url({url!r})", ONLINE)["ok"] is False
    assert calls == []


@pytest.mark.parametrize("url", [
    "http://localhost:8080/", "http://127.0.0.1/", "http://[::1]/", "http://0.0.0.0/",
    "http://[::ffff:127.0.0.1]/", "http://192.168.1.1/reboot", "http://10.0.0.1/",
    "http://169.254.169.254/", "http://router.lan/", "http://half-private.example/",
    "http://no-such-name.invalid/", "https://someone@example.com/",
    "https://127.0.0.1\\@example.com/", "http://:80/",
])
def test_open_url_refuses_this_pc_and_the_home_network(calls, url):
    assert ask(f"out = tenka_host.open_url({url!r})", ONLINE)["ok"] is False
    assert calls == []


# ─── A badly behaved script ──────────────────────────────────────────────────

def test_bad_or_oversized_request_gets_an_error_and_the_run_survives(calls):
    out = ask("""
replies, requests = tenka_host._connect()
def raw(data):
    requests.write(data + b'\\n'); requests.flush()
    return json.loads(replies.readline())['ok']
out = [raw(b'not json'), raw(b'[1, 2]'), raw(b'{"verb": ["x"]}'), raw(b'x' * 300_000),
       tenka_host.set_volume(10)['ok']]
""", LOCAL)
    assert out == [False, False, False, False, True]
    assert calls == [("volume", 0.1)]


def test_a_failing_request_is_an_error_not_a_crash(monkeypatch):
    def broken():
        raise OSError("no speakers")

    monkeypatch.setattr(facts, "speakers", broken)
    out = ask("out = tenka_host.set_volume(10)", LOCAL)
    assert out["ok"] is False and "no speakers" in out["error"]


def test_the_line_is_closed_after_each_run():
    for _ in range(3):
        assert runner.run_script("print(1)", ONLINE) == "1"
    deadline = time.time() + 5
    while any(t.name == "tenka-channel" for t in threading.enumerate()):
        assert time.time() < deadline, "a listener was left running"
        time.sleep(0.05)


def test_power_mode_has_the_same_line(calls, monkeypatch):
    monkeypatch.setattr(config, "CODE_EXECUTOR_POWER_MODE", True)
    assert ask("out = tenka_host.set_volume(40)", LOCAL)["ok"] is True
    assert calls == [("volume", 0.4)]
