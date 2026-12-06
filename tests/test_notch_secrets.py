"""Private notch cards: one-time secrets and hidden inputs.

Pinned here:

- the recovery phrase, the Studio token and the pairing codes reach a private
  card and the console, and no log record, handler return value, error
  message or conversation row;
- Done on the recovery card unlocks only after a save or a copy succeeded,
  and completes the same pending step as saying "saved it"; a failed or
  cancelled save leaves it locked; saving inside a TENKA folder is refused,
  links resolved;
- a card tied to a pending question closes when that question is cleared or
  expires, and Done then does nothing;
- unlock and restore ask through a hidden input; a loaded file yields the
  phrase; a malformed or huge file is refused with a plain message;
- a copy is marked to stay out of clipboard history;
- while TENKA is acting no card button works.

Nothing here touches the real clipboard, opens a dialog, or shows a window:
Qt runs offscreen, the clipboard writer and the dialogs are replaced by
direct calls, and no model or network is called.

Run with:  py -3.11 -m pytest tests/test_notch_secrets.py -v
"""
import os

os.environ["DEBUG_LOG"] = "false"
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QUICK_BACKEND"] = "software"
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import asyncio
import json
import logging
import pathlib
import queue
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
for p in (_ROOT, _ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import assistant.actions as _act  # noqa: E402
from assistant import notch_control  # noqa: E402
from assistant.core.principal import LOCAL_PRINCIPAL, current_principal  # noqa: E402
from assistant.io.backup import orchestrator  # noqa: E402
from assistant.io.overlay import secret_file  # noqa: E402
from assistant.io.ui_bus import ui_bus  # noqa: E402
from assistant.notch_control import NotchControl  # noqa: E402
from assistant.pending import pending_registry  # noqa: E402

from test_6a5_predispatch_gate import turn  # noqa: E402,F401

MARKER = "MARKER-secret-9q2w-body"
PHRASE = ("abandon ability able about above absent "
          "absorb abstract absurd abuse access accident")


# ─── Fixtures ────────────────────────────────────────────────────────────────

class FakeLoop:
    def __init__(self):
        self.pending = []

    def call_soon_threadsafe(self, fn, *args):
        self.pending.append((fn, args))

    def run(self):
        while self.pending:
            fn, args = self.pending.pop(0)
            fn(*args)


class Rig:
    def __init__(self):
        self.queue = queue.Queue()
        self.loop = FakeLoop()

        async def on_mic(on):
            pass

        class _Settings:
            def save(self, k, v):
                return {"saved": True}

            def rows(self):
                return []

        self.control = NotchControl(self.queue, self.loop, on_mic, _Settings(),
                                    send=lambda e: None)

    def handle(self, **message):
        self.control.handle(message)

    def queued(self):
        self.loop.run()
        out = []
        while not self.queue.empty():
            out.append(self.queue.get_nowait())
        return out


@pytest.fixture
def rig():
    return Rig()


@pytest.fixture(autouse=True)
def _clean():
    def reset():
        ui_bus._open.clear()
        ui_bus._awaiting.clear()
        ui_bus._outbox.clear()
        ui_bus._acting = 0
    reset()
    yield
    for state in (_act.pending_backup_confirm_phrase, _act.pending_backup_oauth,
                  _act.pending_backup_unlock_phrase,
                  _act.pending_backup_restore_phrase, _act.pending_device_auth):
        state.clear()
    orchestrator.set_unlocked_key(None)
    reset()


@pytest.fixture
def events():
    seen: list = []
    ui_bus.subscribe(seen.append)
    yield seen
    ui_bus.unsubscribe(seen.append)


@pytest.fixture
def local():
    token = current_principal.set(LOCAL_PRINCIPAL)
    yield
    current_principal.reset(token)


@pytest.fixture
def db_session():
    from assistant.storage.db import _reset_for_testing
    import assistant.storage.db as db_module

    _reset_for_testing()
    db_module.init_db(Path(tempfile.mkdtemp()) / "test.db")
    yield
    _reset_for_testing()


def _secrets(events, kind=None):
    return [e for e in events if e["type"] == "secret"
            and (kind is None or e["kind"] == kind)]


def _logged(caplog) -> str:
    return "\n".join(f"{r.getMessage()} {r.msg} {r.args} {r.exc_text}"
                     for r in caplog.records)


# ─── The recovery phrase ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_phrase_reaches_the_card_and_console_and_nothing_else(
        db_session, local, events, caplog, capsys):
    from assistant.actions.backup import handle_manage_backup
    from assistant import config

    caplog.set_level(logging.DEBUG)
    result = await handle_manage_backup({"goal": "enable backup"}, "")
    phrase = _act.pending_backup_confirm_phrase.payload["phrase"]

    (card,) = _secrets(events, "recovery_phrase")
    assert card["body"] == phrase
    assert card["card_id"] == _act.pending_backup_confirm_phrase.card_id
    assert card["done_text"] == "saved it"
    assert str(config.SANDBOX_DIR) in card["forbidden_dirs"]
    assert str(config.PROJECT_ROOT) in card["forbidden_dirs"]
    assert phrase in capsys.readouterr().out          # the console still prints it
    assert phrase not in result
    assert phrase not in _logged(caplog)
    # Only the card carries it: every other event is bodiless.
    others = [e for e in events if e is not card]
    assert phrase not in json.dumps(others)
    # And what main reads back about the card never includes it.
    assert phrase not in json.dumps(ui_bus.private_card(card["card_id"]))


@pytest.mark.asyncio
async def test_a_device_asking_gets_no_card_on_this_machine(db_session, events):
    from assistant.actions.backup import handle_manage_backup
    token = current_principal.set("device:probe")
    try:
        await handle_manage_backup({"goal": "enable backup"}, "")
        await handle_manage_backup({"goal": "unlock backup"}, "")
    finally:
        current_principal.reset(token)
    assert _act.pending_backup_confirm_phrase.active
    assert [e for e in events if e["type"] in ("secret", "ask_secret")] == []


@pytest.mark.asyncio
async def test_done_answers_saved_it_and_the_turn_records_no_phrase(
        db_session, local, events, rig, turn, caplog):
    """Done -> ("chat", "saved it") -> the real pending dispatch: the key is
    cached, the card closes, and no conversation row or log carries the
    phrase."""
    from assistant.actions.backup import handle_manage_backup
    from assistant.actions import LOCAL_GRANTS

    caplog.set_level(logging.DEBUG)
    await handle_manage_backup({"goal": "enable backup"}, "")
    phrase = _act.pending_backup_confirm_phrase.payload["phrase"]
    (card,) = _secrets(events, "recovery_phrase")

    rig.handle(type="card_done", card_id=card["card_id"])
    (item,) = rig.queued()
    assert item == ("chat", "saved it")

    await turn(item[1], LOCAL_GRANTS, source=item[0])
    assert orchestrator.is_unlocked(), "Done did not complete the step"
    assert not _act.pending_backup_confirm_phrase.active
    assert {"type": "close_card", "card_id": card["card_id"],
            "reason": "closed"} in events
    assert not ui_bus.is_open(card["card_id"])
    assert phrase not in json.dumps(turn.saved, default=str)
    assert phrase not in " ".join(map(str, turn.spoken))
    assert phrase not in _logged(caplog)


def test_an_expired_question_closes_its_card_and_done_then_does_nothing(
        local, events, rig):
    state = _act.pending_backup_confirm_phrase
    state.set({"phrase": PHRASE})
    ui_bus.secret(state.card_id, "recovery_phrase", "Key", PHRASE, [],
                  done_text="saved it")
    state._ts = time.time() - state.timeout - 1      # lapsed, not yet read

    assert pending_registry.close_expired_cards() >= 1
    assert {"type": "close_card", "card_id": state.card_id,
            "reason": "expired"} in events
    rig.handle(type="card_done", card_id=state.card_id)
    assert rig.queued() == []


def test_a_cleared_or_rearmed_question_closes_its_private_card(local, events):
    state = _act.pending_backup_unlock_phrase
    state.set({})
    first = state.card_id
    ui_bus.ask_secret(first, "Unlock")
    state.set({})                                      # asked again
    assert {"type": "close_card", "card_id": first, "reason": "replaced"} in events
    ui_bus.ask_secret(state.card_id, "Unlock")
    state.clear()
    assert not ui_bus.is_open(state.card_id)


# ─── Unlock and restore ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_unlock_asks_through_a_hidden_input(db_session, local, events, rig):
    from assistant.actions.backup import handle_manage_backup
    await handle_manage_backup({"goal": "unlock backup"}, "")
    state = _act.pending_backup_unlock_phrase
    (ask,) = [e for e in events if e["type"] == "ask_secret"]
    assert ask["card_id"] == state.card_id

    rig.handle(type="secret_input", card_id=ask["card_id"], text=f"  {PHRASE} ")
    assert rig.queued() == [("chat", PHRASE)]
    # Not for a card that is not open, nor for a secret card.
    rig.handle(type="secret_input", card_id="pending:other:1", text=PHRASE)
    assert rig.queued() == []


@pytest.mark.asyncio
async def test_restore_asks_through_a_hidden_input(db_session, local, events,
                                                   monkeypatch):
    from assistant.actions import backup as backup_mod

    class _Provider:
        def is_connected(self):
            return True

    monkeypatch.setattr(backup_mod, "_get_settings_repo",
                        lambda: type("S", (), {"get": lambda s, k, d=None: d})())
    import assistant.io.backup as backup_pkg
    monkeypatch.setattr(backup_pkg.backup_provider_registry, "require",
                        lambda name: _Provider())
    await backup_mod.handle_manage_backup({"goal": "restore backup"}, "")
    (ask,) = [e for e in events if e["type"] == "ask_secret"]
    assert ask["card_id"] == _act.pending_backup_restore_phrase.card_id


# ─── Other secrets ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_studio_token_reaches_a_card_and_the_console_only(
        tmp_path, monkeypatch, events, caplog, rig):
    import assistant.config as config
    import assistant.main as m

    monkeypatch.setattr(config, "SANDBOX_DIR", tmp_path)

    async def _noop():
        return None

    monkeypatch.setattr("assistant.io.api.server.serve",
                        lambda *a, **k: asyncio.create_task(_noop()))
    printed: list = []
    monkeypatch.setattr("builtins.print",
                        lambda *a, **k: printed.append(" ".join(map(str, a))))
    caplog.set_level(logging.DEBUG)
    task = await m._start_studio_daemon()
    await task

    line = next(p for p in printed if "TENKA Studio token" in p)
    token = line.rsplit(":", 1)[-1].strip()
    (card,) = _secrets(events, "studio_token")
    assert card["body"] == token and card["card_id"] == m.STUDIO_TOKEN_CARD
    assert token not in _logged(caplog)
    # Done on it closes it; nothing is said for it.
    rig.handle(type="card_done", card_id=card["card_id"])
    assert rig.queued() == []
    assert not ui_bus.is_open(card["card_id"])


@pytest.mark.asyncio
async def test_a_phone_pairing_code_is_a_card_not_a_reply(local, events, caplog,
                                                          capsys, monkeypatch):
    from assistant.actions.pending_handlers import handle_pending_device_auth
    from assistant.io import messaging_bridge

    code = "K7Q2-M9XZ"
    monkeypatch.setattr(messaging_bridge, "is_client_outdated", lambda s: False)
    monkeypatch.setattr(messaging_bridge, "pair_phone", lambda s, p: code)
    caplog.set_level(logging.DEBUG)
    _act.pending_device_auth.set({"service": "whatsapp", "original_goal": ""})

    reply = await handle_pending_device_auth("my number is +91 98765 43210")
    assert code not in reply
    (card,) = _secrets(events, "pairing")
    assert card["body"] == code
    assert card["card_id"] == _act.pending_device_auth.card_id
    assert code in capsys.readouterr().out
    assert code not in _logged(caplog)
    _act.pending_device_auth.clear()
    assert not ui_bus.is_open(card["card_id"])


def test_a_studio_pair_code_is_a_card_and_not_notch_chat(monkeypatch, events):
    from assistant import slash_commands
    from assistant.io.api.pairing import PairCodeStore

    main_mod = slash_commands._resolve_running_main()
    monkeypatch.setattr(main_mod, "_studio_pair_store", PairCodeStore())
    monkeypatch.setattr(main_mod, "_studio_transports", None, raising=False)
    response = slash_commands._studio_pair("phone")
    try:
        (card,) = _secrets(events, "pairing")
        code = card["body"]
        assert code and code in str(response)              # console copy
        assert code not in slash_commands.notch_text(response)
        assert card["qr"].endswith("#" + code)
    finally:
        if slash_commands._pair_card_timer is not None:
            slash_commands._pair_card_timer.cancel()


def test_the_whatsapp_qr_is_drawn_on_a_card_and_closes_on_connect(
        events, caplog, capsys):
    from assistant.io.adapters.whatsapp import Adapter

    caplog.set_level(logging.DEBUG)
    adapter = Adapter()
    adapter._on_qr(None, MARKER.encode())
    (card,) = _secrets(events, "pairing")
    assert card["qr"] == MARKER and card["card_id"] == adapter.qr_card_id
    assert capsys.readouterr().out.strip(), "the console no longer shows a QR"
    assert MARKER not in _logged(caplog)
    adapter._close_qr_card("done")
    assert not ui_bus.is_open(card["card_id"])


def test_the_adapter_registers_its_qr_handler_with_the_library():
    src = (_ROOT / "assistant" / "io" / "adapters" / "whatsapp.py").read_text(
        encoding="utf-8")
    assert "self._client.qr(self._on_qr)" in src
    from neonize.client import NewClient
    assert callable(getattr(NewClient, "__init__"))  # library present


# ─── Main side: what the notch sends back ────────────────────────────────────

def test_card_buttons_do_nothing_while_acting(rig):
    ui_bus.secret("s:1", "recovery_phrase", "Key", PHRASE, [], done_text="saved it")
    ui_bus.ask_secret("a:1", "Unlock")
    with ui_bus.acting():
        rig.handle(type="card_done", card_id="s:1")
        rig.handle(type="secret_input", card_id="a:1", text=PHRASE)
        assert rig.queued() == []
    # The lock coming on after arrival is checked again on the loop.
    rig.handle(type="card_done", card_id="s:1")
    with ui_bus.acting():
        assert rig.queued() == []
    assert ui_bus.is_open("s:1")


def test_an_answer_the_full_queue_cannot_take_is_refused_to_the_card(rig):
    sent = []
    rig.control._send = sent.append
    ui_bus.secret("s:1", "recovery_phrase", "Key", PHRASE, [], done_text="saved it")
    ui_bus.ask_secret("a:1", "Unlock")
    for i in range(notch_control.MAX_QUEUED_TURNS):
        rig.queue.put(("stt", f"q{i}"))
    rig.handle(type="card_done", card_id="s:1")
    rig.handle(type="secret_input", card_id="a:1", text=PHRASE)
    assert ("chat", "saved it") not in rig.queued()
    assert sent == [{"type": "card_refused", "card_id": "s:1"},
                    {"type": "card_refused", "card_id": "a:1"}]
    # Room again: taken, and nothing refused.
    sent.clear()
    rig.handle(type="secret_input", card_id="a:1", text=PHRASE)
    assert rig.queued() == [("chat", PHRASE)] and sent == []


def test_done_on_a_confirm_card_or_unknown_card_does_nothing(rig):
    ui_bus.confirm("pending:destructive:1", "Delete?", ["confirm", "cancel"])
    rig.handle(type="card_done", card_id="pending:destructive:1")
    rig.handle(type="card_done", card_id="nope")
    rig.handle(type="secret_input", card_id="pending:destructive:1", text="confirm")
    assert rig.queued() == []
    assert ui_bus.is_open("pending:destructive:1")


def test_no_secret_body_is_logged_on_the_main_side(rig, caplog):
    caplog.set_level(logging.DEBUG)
    ui_bus.secret("s:1", "recovery_phrase", "Key", MARKER, [], done_text="saved it")
    ui_bus.ask_secret("a:1", "Unlock")
    for message in (
            {"type": "secret_input", "card_id": "a:1", "text": MARKER},
            {"type": "secret_input", "card_id": "zz", "text": MARKER},
            {"type": "secret_input", "card_id": "a:1", "text": MARKER * 2000},
            {"type": "secret_input", "card_id": MARKER, "text": MARKER},
            {"type": "card_done", "card_id": MARKER},
            {"type": "card_done", "card_id": "s:1"}):
        rig.control.handle(message)
    rig.queued()
    with ui_bus.acting():
        rig.control.handle({"type": "secret_input", "card_id": "a:1", "text": MARKER})
    assert caplog.records, "nothing was logged, so nothing was checked"
    assert MARKER not in _logged(caplog)


# ─── Recovery files ──────────────────────────────────────────────────────────

def test_a_saved_recovery_file_reads_back_and_says_who_can_open_it(tmp_path):
    path = tmp_path / "key.txt"
    path.write_text(secret_file.recovery_file_text(PHRASE), encoding="utf-8")
    text = path.read_text(encoding="utf-8")
    assert "Anyone holding this file and your backup can open" in text
    assert secret_file.read_recovery_file(path) == PHRASE


@pytest.mark.parametrize("content, message", [
    ("hello there", "doesn't hold a recovery key"),
    (PHRASE + "\n" + PHRASE.replace("abandon", "zoo"), "more than one"),
    ("\xff\xfe\x00garbage", "doesn't hold a recovery key"),
])
def test_a_malformed_recovery_file_is_refused_plainly(tmp_path, content, message):
    path = tmp_path / "x.txt"
    path.write_bytes(content.encode("latin-1") if "\xff" in content
                     else content.encode("utf-8"))
    with pytest.raises(secret_file.FileRefused) as e:
        secret_file.read_recovery_file(path)
    assert message in str(e.value) and str(tmp_path) not in str(e.value)


def test_a_huge_file_is_refused_unread(tmp_path, monkeypatch):
    path = tmp_path / "big.txt"
    path.write_text(PHRASE + "\n" + "x" * (secret_file.MAX_FILE_BYTES + 1))
    opened = []
    monkeypatch.setattr(secret_file, "open",
                        lambda *a, **k: opened.append(a) or (_ for _ in ()).throw(AssertionError),
                        raising=False)
    with pytest.raises(secret_file.FileRefused, match="too large"):
        secret_file.read_recovery_file(path)
    assert opened == []


def test_bare_words_without_the_header_are_accepted(tmp_path):
    path = tmp_path / "typed.txt"
    path.write_text("\n".join(PHRASE.split()), encoding="utf-8")
    assert secret_file.read_recovery_file(path) == PHRASE


# ─── The notch side (offscreen Qt) ───────────────────────────────────────────

qt = pytest.importorskip("PySide6")
from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402

from assistant.io.overlay import bridge as bridge_mod  # noqa: E402
from assistant.io.overlay.bridge import NotchBridge  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QGuiApplication.instance() or QGuiApplication([])


def pump(ms=20):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


class FakeClipboard:
    def __init__(self, ok=True):
        self.ok = ok
        self.writes = []

    def __call__(self, text):
        self.writes.append(text)
        return self.ok


@pytest.fixture
def bridge(app):
    b = NotchBridge()
    b.sent = []
    b.outbound.connect(b.sent.append)
    b.write_clipboard = FakeClipboard()
    return b


@pytest.fixture
def forbidden(tmp_path):
    d = tmp_path / "TENKA"
    d.mkdir()
    return d


def key_card(b, forbidden, card_id="pending:backup_confirm_phrase:1"):
    b.apply({"type": "secret", "card_id": card_id, "kind": "recovery_phrase",
             "title": "Your recovery key", "body": PHRASE,
             "forbidden_dirs": [str(forbidden)], "done_text": "saved it"})
    return card_id


def test_done_is_locked_until_a_save_succeeds(bridge, forbidden, tmp_path):
    cid = key_card(bridge, forbidden)
    assert bridge.tabs == ["chat", "settings", "private"] and bridge.privateLabel == "Key"
    assert not bridge.privateCard["canDone"]
    bridge.finish(cid)
    assert bridge.sent == []

    # Cancelled: the dialog never calls back. Failed: a folder that is not there.
    bridge.saveTo(cid, str(tmp_path / "missing" / "key.txt"))
    assert not bridge.privateCard["canDone"] and not bridge.privateCard["saved"]
    assert str(tmp_path) not in bridge.privateCard["message"]

    out = tmp_path / "key.txt"
    bridge.saveTo(cid, out.as_uri())                      # as the dialog sends it
    assert secret_file.read_recovery_file(out) == PHRASE
    assert bridge.privateCard["canDone"]
    bridge.finish(cid)
    bridge.finish(cid)                                    # once only
    assert bridge.sent == [{"type": "card_done", "card_id": cid}]


def test_a_refused_done_can_be_pressed_again_at_once(bridge, forbidden, tmp_path):
    cid = key_card(bridge, forbidden)
    bridge.saveTo(cid, (tmp_path / "key.txt").as_uri())
    bridge.finish(cid)
    assert not bridge.privateCard["canDone"], "control: sent, waiting"
    bridge.apply({"type": "card_refused", "card_id": "someone-else"})
    assert not bridge.privateCard["canDone"]
    bridge.apply({"type": "card_refused", "card_id": cid})
    assert bridge.privateCard["canDone"]
    assert bridge.privateCard["message"] == bridge_mod.REFUSED_NOTE
    bridge.finish(cid)
    assert bridge.sent == [{"type": "card_done", "card_id": cid}] * 2


def test_a_successful_copy_unlocks_done_and_is_marked_private(bridge, forbidden):
    cid = key_card(bridge, forbidden)
    bridge.write_clipboard = FakeClipboard(ok=False)
    bridge.copySecret(cid)
    assert not bridge.privateCard["canDone"]
    bridge.write_clipboard = clip = FakeClipboard()
    bridge.copySecret(cid)
    assert clip.writes == [PHRASE] and bridge.privateCard["canDone"]

    mime = bridge_mod.private_mime(PHRASE)
    formats = set(mime.formats())
    for name, value in bridge_mod._CLIPBOARD_PRIVATE.items():
        fmt = bridge_mod._WIN_MIME % name
        assert fmt in formats, name
        assert bytes(mime.data(fmt)) == value
    assert bytes(mime.data(bridge_mod._WIN_MIME % "CanIncludeInClipboardHistory")) == b"\0\0\0\0"


def test_saving_inside_a_tenka_folder_is_refused(bridge, forbidden):
    cid = key_card(bridge, forbidden)
    for target in (forbidden / "key.txt", forbidden / "sub" / "key.txt"):
        bridge.saveTo(cid, str(target))
        assert "belongs to TENKA" in bridge.privateCard["message"]
        assert not target.exists() and not bridge.privateCard["canDone"]


def test_a_link_into_a_tenka_folder_counts_as_inside(bridge, forbidden, tmp_path):
    import _winapi
    link = tmp_path / "innocent"
    _winapi.CreateJunction(str(forbidden), str(link))
    try:
        cid = key_card(bridge, forbidden)
        bridge.saveTo(cid, str(link / "key.txt"))
        assert "belongs to TENKA" in bridge.privateCard["message"]
        assert not (forbidden / "key.txt").exists()
    finally:
        os.rmdir(link)


def test_a_loaded_file_goes_out_as_secret_input(bridge, tmp_path):
    bridge.apply({"type": "ask_secret", "card_id": "pending:backup_unlock_phrase:3",
                  "title": "Unlock backup"})
    assert bridge.privateCard["type"] == "ask_secret"
    good = tmp_path / "k.txt"
    good.write_text(secret_file.recovery_file_text(PHRASE), encoding="utf-8")
    bad = tmp_path / "b.txt"
    bad.write_text("x" * (secret_file.MAX_FILE_BYTES + 5))

    bridge.loadFrom("pending:backup_unlock_phrase:3", str(bad))
    assert bridge.sent == [] and "too large" in bridge.privateCard["message"]
    bridge.loadFrom("pending:backup_unlock_phrase:3", good.as_uri())
    assert bridge.sent == [{"type": "secret_input",
                            "card_id": "pending:backup_unlock_phrase:3",
                            "text": PHRASE}]
    bridge.submitSecret("pending:backup_unlock_phrase:3", f" {PHRASE}  ")
    assert bridge.sent[-1]["text"] == PHRASE


def test_nothing_on_a_card_works_while_locked(bridge, forbidden, tmp_path):
    cid = key_card(bridge, forbidden)
    bridge.apply({"type": "ask_secret", "card_id": "a:1", "title": "Unlock"})
    good = tmp_path / "k.txt"
    good.write_text(PHRASE)
    bridge.apply({"type": "lock", "locked": True})
    out = tmp_path / "saved.txt"
    bridge.saveTo(cid, str(out))
    bridge.copySecret(cid)
    bridge.finish(cid)
    bridge.submitSecret("a:1", PHRASE)
    bridge.loadFrom("a:1", str(good))
    bridge.openPrivate()
    assert bridge.sent == [] and not out.exists()
    assert bridge.write_clipboard.writes == []
    assert bridge.mode == "pill"
    bridge.apply({"type": "lock", "locked": False})
    bridge.openPrivate()
    assert bridge.mode == "expanded" and bridge.tab == "private"


def test_the_private_tab_exists_only_while_a_card_is_open(bridge, forbidden):
    assert bridge.tabs == ["chat", "settings"]
    cid = key_card(bridge, forbidden)
    bridge.openPrivate()
    assert bridge.tab == "private"
    bridge.apply({"type": "close_card", "card_id": cid, "reason": "expired"})
    assert bridge.tabs == ["chat", "settings"] and bridge.tab == "chat"
    assert bridge.privateCard == {} and bridge.cards == []


def test_the_secret_stays_out_of_chat_and_the_activity_card(bridge, forbidden):
    key_card(bridge, forbidden)
    bridge.apply({"type": "secret", "card_id": "studio_token", "kind": "studio_token",
                  "title": "Studio device token", "body": MARKER,
                  "forbidden_dirs": []})
    state = json.dumps({"rows": bridge.chat_rows(), "cards": bridge.cards,
                        "card": bridge.card, "reply": bridge.replyText})
    assert MARKER not in state and PHRASE not in state
    assert bridge.card["kind"] == "private"
    assert bridge.privateCard["body"] == MARKER       # the private tab only


# ─── Drawn (offscreen) ───────────────────────────────────────────────────────

SHOTS = Path(os.environ.get("TENKA_SHOTS", "")) if os.environ.get("TENKA_SHOTS") else None


@pytest.fixture
def notch(app):
    from assistant.io.overlay import host as host_mod
    from assistant.io.overlay.host import NotchHost, load

    class _Fg:
        def get_foreground(self): return None
        def is_window(self, h): return False
        def set_foreground(self, h): return True
        def deactivate(self, own): pass

    b = NotchBridge()
    b.sent = []
    b.outbound.connect(b.sent.append)
    b.write_clipboard = FakeClipboard()
    engine, win, warnings = load(b)
    assert win is not None, warnings
    host = NotchHost(host_mod.QGuiApplication.instance(), b, win, foreground=_Fg())
    b.reducedMotion = True
    host.start()
    pump()
    yield b, win, warnings
    win.close()
    host.stop_win.close()
    del host, engine
    pump()


def _shot(win, name):
    if SHOTS is not None:
        SHOTS.mkdir(parents=True, exist_ok=True)
        win.grabWindow().save(str(SHOTS / f"{name}.png"))


def test_every_private_card_draws_without_qml_warnings(notch, tmp_path):
    b, win, warnings = notch
    forbidden = tmp_path / "TENKA"
    forbidden.mkdir()
    cid = key_card(b, forbidden)
    pump()
    _shot(win, "1-activity-hint")
    b.openPrivate()
    pump(60)
    _shot(win, "2-key-tab")
    b.saveTo(cid, str(tmp_path / "key.txt"))
    pump(30)
    _shot(win, "3-key-saved")
    b.apply({"type": "close_card", "card_id": cid, "reason": "closed"})
    b.apply({"type": "ask_secret", "card_id": "a:1", "title": "Unlock backup",
             "note": "Type the 12 words, or load your recovery file."})
    b.openPrivate()
    pump(60)
    _shot(win, "4-unlock")
    b.apply({"type": "close_card", "card_id": "a:1", "reason": "closed"})
    b.apply({"type": "secret", "card_id": "pairing:studio", "kind": "pairing",
             "title": "Pair a device", "body": "AB12CD34E",
             "note": "Scan the code with the new device.",
             "qr": "http://127.0.0.1:8765/pair#AB12CD34E", "forbidden_dirs": []})
    b.openPrivate()
    pump(60)
    _shot(win, "5-pairing-qr")
    assert b.privateCard["qr"], "no QR rows"
    b.apply({"type": "close_card", "card_id": "pairing:studio", "reason": "done"})
    b.apply({"type": "secret", "card_id": "studio_token", "kind": "studio_token",
             "title": "Studio device token", "body": "tk_" + "x" * 40,
             "note": "Shown once.", "forbidden_dirs": []})
    b.openPrivate()
    pump(60)
    _shot(win, "6-token")
    b.apply({"type": "lock", "locked": True})
    pump(30)
    assert warnings == [], warnings


# ─── Review round 1 ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_device_cannot_get_a_phone_pairing_code(events, monkeypatch):
    """A code would only appear at this machine: a device asking gets an
    honest refusal, and no code is ever requested."""
    from assistant.actions.pending_handlers import handle_pending_device_auth
    from assistant.io import messaging_bridge

    called = []
    monkeypatch.setattr(messaging_bridge, "is_client_outdated", lambda s: False)
    monkeypatch.setattr(messaging_bridge, "is_connected", lambda s: False)
    monkeypatch.setattr(messaging_bridge, "pair_phone",
                        lambda s, p: called.append(p) or "K7Q2-M9XZ")
    _act.pending_device_auth.set({"service": "whatsapp", "original_goal": ""},
                                 principal="device:probe")
    token = current_principal.set("device:probe")
    try:
        reply = await handle_pending_device_auth("+91 98765 43210")
    finally:
        current_principal.reset(token)
    assert called == []
    assert "K7Q2-M9XZ" not in reply and "at the computer" in reply
    assert _secrets(events) == []


def test_clipboard_text_that_is_a_secret_is_masked():
    from assistant.core import sensitive_input
    from assistant.io.api import token_shape  # noqa: F401 -- registers
    from assistant.io.backup import phrase_shape  # noqa: F401 -- registers
    import secrets as _secrets_mod

    token = _secrets_mod.token_urlsafe(32)
    while token.lower() == token or token.upper() == token:
        token = _secrets_mod.token_urlsafe(32)
    assert sensitive_input.masked(token) == sensitive_input.PLACEHOLDER
    assert sensitive_input.masked(f"  {token}\n") == sensitive_input.PLACEHOLDER
    assert sensitive_input.masked(PHRASE) == sensitive_input.PLACEHOLDER
    for ordinary in ("meeting at 5pm", "https://example.com/a?b=c", "", "x" * 43):
        assert sensitive_input.masked(ordinary) == ordinary


def test_a_procedures_clipboard_variable_is_masked(monkeypatch):
    """`{clipboard}` reads through a stub here -- the real clipboard is never
    touched -- and a token on it comes back as the placeholder."""
    import types
    from assistant import procedure_executor
    from assistant.core import sensitive_input
    from assistant.io.api import token_shape  # noqa: F401

    token = "Ab" + "c1" * 20 + "z"
    monkeypatch.setitem(sys.modules, "pyperclip",
                        types.SimpleNamespace(paste=lambda: token))
    assert procedure_executor._get_clipboard() == sensitive_input.PLACEHOLDER
    monkeypatch.setitem(sys.modules, "pyperclip",
                        types.SimpleNamespace(paste=lambda: "plain words"))
    assert procedure_executor._get_clipboard() == "plain words"


def test_the_agents_clipboard_read_masks_before_logging_and_returning():
    """Checked in the source, not run: the agent module belongs to desktop
    automation. `masked(...)` must wrap the paste, so the log line and the
    return value both see only the masked text."""
    import ast
    src = (_ROOT / "assistant" / "automation" / "vision" / "agent.py").read_text(
        encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "clipboard_read")
    body = ast.unparse(fn)
    assert "content = masked(pyperclip.paste()" in body
    assert body.index("masked(") < body.index("logger.info") < body.index("return content")
    main_src = (_ROOT / "assistant" / "main.py").read_text(encoding="utf-8")
    assert "from .io.api import token_shape" in main_src


def test_a_second_name_for_a_tenka_folder_is_refused_by_identity(tmp_path):
    forbidden = tmp_path / "TENKA"
    forbidden.mkdir()
    long_name = "\\\\?\\" + str(forbidden)
    assert secret_file.inside_any(forbidden / "new" / "key.txt", [long_name])
    assert not secret_file.inside_any(tmp_path / "key.txt", [long_name])


def test_a_folder_or_device_is_not_read_as_a_recovery_file(tmp_path):
    with pytest.raises(secret_file.FileRefused, match="isn't a file"):
        secret_file.read_recovery_file(tmp_path)


def test_saving_onto_something_that_is_not_a_file_is_refused(bridge, forbidden,
                                                             tmp_path):
    cid = key_card(bridge, forbidden)
    folder = tmp_path / "looks_like_a_file.txt"
    folder.mkdir()
    bridge.saveTo(cid, str(folder))
    assert "isn't a file" in bridge.privateCard["message"]
    assert not bridge.privateCard["canDone"]


class FakeClear:
    def __init__(self):
        self.calls = []

    def __call__(self, text):
        self.calls.append(text)
        return True


def test_a_copied_secret_is_cleared_when_done_or_closed(bridge, forbidden):
    bridge.clear_clipboard = clear = FakeClear()
    cid = key_card(bridge, forbidden)
    bridge.apply({"type": "close_card", "card_id": cid, "reason": "expired"})
    assert clear.calls == [], "nothing was copied, so nothing to clear"

    cid = key_card(bridge, forbidden, "pending:backup_confirm_phrase:2")
    bridge.copySecret(cid)
    bridge.finish(cid)
    assert clear.calls == [PHRASE]
    bridge.apply({"type": "close_card", "card_id": cid, "reason": "closed"})
    assert clear.calls == [PHRASE, PHRASE]


def test_the_default_clear_leaves_someone_elses_clipboard_alone(monkeypatch):
    """The real clipboard is replaced by a fake object."""
    class _Clip:
        def __init__(self, text):
            self._text, self.cleared = text, False

        def text(self):
            return self._text

        def clear(self):
            self.cleared = True

    clip = _Clip("something the person copied since")
    import PySide6.QtGui as qtgui
    monkeypatch.setattr(qtgui.QGuiApplication, "clipboard", staticmethod(lambda: clip))
    assert not bridge_mod.clear_clipboard_if_holding(PHRASE) and not clip.cleared
    clip._text = PHRASE
    assert bridge_mod.clear_clipboard_if_holding(PHRASE) and clip.cleared


def test_a_token_card_can_always_be_closed(bridge):
    bridge.write_clipboard = FakeClipboard(ok=False)
    bridge.apply({"type": "secret", "card_id": "studio_token", "kind": "studio_token",
                  "title": "Studio device token", "body": MARKER, "forbidden_dirs": []})
    bridge.copySecret("studio_token")                 # copy failed
    assert bridge.privateCard["canDone"] and bridge.privateCard["doneLabel"] == "Close"
    bridge.finish("studio_token")
    assert bridge.sent == [{"type": "card_done", "card_id": "studio_token"}]


def test_an_unanswered_done_can_be_pressed_again(bridge, forbidden, monkeypatch):
    monkeypatch.setattr(bridge_mod, "DONE_RETRY_MS", 30)
    cid = key_card(bridge, forbidden)
    bridge.write_clipboard = FakeClipboard()
    bridge.clear_clipboard = FakeClear()
    bridge.copySecret(cid)
    bridge.finish(cid)
    assert not bridge.privateCard["canDone"]
    pump(120)
    assert bridge.privateCard["canDone"]
    bridge.finish(cid)
    assert [e["type"] for e in bridge.sent] == ["card_done", "card_done"]


def test_the_qr_has_the_standard_quiet_zone():
    rows = secret_file.qr_rows("http://127.0.0.1:1/pair#ABC")
    q = secret_file.QR_QUIET_ZONE
    assert q == 4
    assert all(set(r) == {"0"} for r in rows[:q] + rows[-q:])
    assert all(set(r[:q] + r[-q:]) == {"0"} for r in rows)


def test_the_hidden_input_and_dialogs_are_dropped_on_change_and_lock(notch):
    from PySide6.QtCore import QMetaObject, QObject
    b, win, warnings = notch
    b.apply({"type": "ask_secret", "card_id": "a:1", "title": "Unlock backup"})
    b.openPrivate()
    pump(40)
    entry = win.findChild(QObject, "secretEntry")
    entry.setProperty("text", "typed but not sent")
    b.apply({"type": "close_card", "card_id": "a:1", "reason": "expired"})
    b.apply({"type": "ask_secret", "card_id": "a:2", "title": "Unlock backup"})
    b.openPrivate()
    pump(40)
    assert entry.property("text") == ""

    dialog = win.findChild(QObject, "openDialog")
    QMetaObject.invokeMethod(dialog, "open")          # offscreen: nothing on screen
    pump(40)
    assert dialog.property("visible")
    b.apply({"type": "lock", "locked": True})
    pump(40)
    assert not dialog.property("visible")
    assert warnings == [], warnings
