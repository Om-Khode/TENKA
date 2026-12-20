# assistant/io/api/routes/chat.py
"""Chat is another input source, not another brain.

POST /v1/chat hands text to the same pipeline voice uses. Tokens come back over
the WebSocket, not in this response, so a request never blocks on a full turn.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..payloads import (
    AbortPayload, ChatMessagePayload, ChatSendPayload, ConversationDetailPayload,
    ConversationRefPayload, ConversationsPayload,
)
from ..schemas import ChatRequest, Envelope
from ..security import require, throttle
from ..vault import Capability, Device

router = APIRouter()

# A message per second here is not an ordinary read: each one reaches
# `_StudioDispatch.submit()`, which either arms a pending confirmation or is
# refused by `try_arm` -- and a refusal returns exactly the same challenge
# text an ordinary first arm would (deliberate, for non-disclosure), which
# `main.py` then hands to TTS. That is 13-18 seconds of spoken audio per
# message, and the shared per-device budget `authenticate()` already checks
# (120/60s -- about two a second) never comes close to catching it. This is
# the tighter, route-specific budget `throttle()` exists for -- the same
# shape `routes/system.py`'s backup routes and `commands.py`'s
# `_RUN_MAX_PER_WINDOW` already use for their own expensive routes. 10/60s is
# generous to an operator holding a real back-and-forth (every genuine reply
# waits out at least one full turn -- intent, dispatch, TTS -- which is
# already seconds) and tight against a script sending as fast as the network
# allows.
#
# `throttle()` already wraps `require(capability)` (see its own docstring),
# so it replaces that dependency here rather than stacking beside it -- two
# separate `Depends(require(...))` closures would both resolve the same
# `Device`, just redundantly.
#
# Never reached by the person at the keyboard: local input ("stt"/"chat")
# goes straight onto `_input_queue` from `main.py`'s own audio/console loops
# and never touches this HTTP route at all -- `POST /v1/chat` is reachable
# only by a paired device. Rate-limiting it costs a device nothing the
# operator has, and costs the operator nothing at all.
_CHAT_MAX_PER_WINDOW = 10
_CHAT_WINDOW_SECONDS = 60.0


# ─── Sending a turn ──────────────────────────────────────────────────────
@router.post("/chat", status_code=status.HTTP_202_ACCEPTED)
async def send_chat(body: ChatRequest, request: Request,
                    device: Device = Depends(
                        throttle(Capability.CHAT_SEND, "chat_send",
                                 max_per_window=_CHAT_MAX_PER_WINDOW,
                                 window_seconds=_CHAT_WINDOW_SECONDS)),
                    ) -> Envelope[ChatSendPayload]:
    # `device.grants` is already `effective(issued, listener ceiling)` --
    # `authenticate()` narrows before `require()` hands the Device back -- so
    # this is the intersection the ceiling exists to enforce, not the device's
    # issued set. It is passed rather than recomputed: a second computation is
    # a second chance to compute it differently.
    #
    # CHAT_SEND alone used to reach every intent through this route, because
    # the pipeline behind it applied no further check. It is the entry
    # permission now, and what the turn may actually *do* travels with it.
    #
    # The principal is built here for the same reason the grants are passed
    # here: this is the only place that knows *which* device authenticated,
    # and by the time the turn runs the request is gone. The `device:` prefix
    # is added on this side, never taken from the caller, so a device cannot
    # name itself `"local"` and inherit the operator's own confirmations.
    # `device_id` is the vault's identifier for the pairing, not anything the
    # request supplied. See core/principal.py and KI-13.
    # `issued` and `raisable` travel alongside the effective grants so a
    # refusal deep in the pipeline can say whether a raise at the keyboard
    # would fix it -- `authenticate()` already stashed the first on
    # `request.state` and the second is the listener's own fixed policy, so
    # this is two more already-known facts, not a new read. Neither is new
    # information to the device that owns it: both are visible on its own
    # `GET /v1/session` response already.
    #
    # `at_this_machine` is read off the listener the request was accepted on,
    # which `authenticate()` resolved from the socket's own local port -- never
    # from a header. Only `local` is loopback-only (its HostGate accepts
    # loopback names alone, KI-17), so only it says the caller is at this
    # machine. It grants nothing; it lets the turn's one dispatch count as
    # asked for live (`core/principal.py:live_turn`).
    ref = await request.app.state.runtime.chat.send(
        body.text, device.grants, f"device:{device.device_id}",
        issued=request.state.issued_grants,
        raisable=request.state.policy.raisable,
        ceiling=request.state.policy.ceiling,
        at_this_machine=request.state.policy.name == "local")
    if not ref.accepted:
        # Deliberately generic: a caller that cannot authenticate any further
        # than "holds a read token" should not learn *what* she is doing --
        # only that she isn't free. `ref.reason` is never interpolated here.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="busy")
    return Envelope(data=ChatSendPayload(turn_id=ref.turn_id,
                                         conversation_id=ref.conversation_id))


# ─── Conversation history ────────────────────────────────────────────────
# RECALL, not OBSERVE. A transcript is what she was *told*, not what she is
# doing: it holds whatever the user typed or said, and -- because `read_screen`
# and `camera_look` are intents like any other -- her description of what was
# on the screen or in front of the camera. Watching her work must not carry it.
#
# A turn built from a web page's text (Web Intelligence) is shown only to the
# person at this machine: `at_this_machine` is read off the listener exactly
# as `send_chat` reads it, so only the loopback `local` listener says True.
@router.get("/chat/conversations")
async def list_conversations(request: Request,
                             _=Depends(require(Capability.RECALL))) -> Envelope[ConversationsPayload]:
    conversations = await request.app.state.runtime.chat.conversations(
        at_this_machine=request.state.policy.name == "local")
    return Envelope(data=ConversationsPayload(conversations=[
        ConversationRefPayload(
            conversation_id=c.conversation_id,
            title=c.title,
            updated_at=c.updated_at,
            message_count=c.message_count,
        )
        for c in conversations
    ]))


@router.get("/chat/conversations/{conversation_id}")
async def get_conversation(conversation_id: str, request: Request,
                           _=Depends(require(Capability.RECALL))) -> Envelope[ConversationDetailPayload]:
    detail = await request.app.state.runtime.chat.conversation(
        conversation_id, at_this_machine=request.state.policy.name == "local")
    if detail is None:
        raise HTTPException(status_code=404)  # detail is dead on a 404 -- see app.py's handler
    return Envelope(data=ConversationDetailPayload(
        conversation_id=detail.conversation_id,
        title=detail.title,
        messages=[
            ChatMessagePayload(
                message_id=m.message_id,
                role=m.role,
                text=m.text,
                created_at=m.created_at,
                intent=m.intent,
            )
            for m in detail.messages
        ],
    ))


# ─── Abort ────────────────────────────────────────────────────────────────
@router.post("/abort")
async def abort(request: Request,
                _=Depends(require(Capability.CHAT_SEND))) -> Envelope[AbortPayload]:
    stopped = await request.app.state.runtime.chat.abort()
    return Envelope(data=AbortPayload(aborted=stopped))
