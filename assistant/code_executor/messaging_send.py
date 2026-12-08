"""Sending a message never goes through a generated script (KI-58).

Generic over every messaging service: it reads the router's parameters, picks
the recipient, and asks the bridge for a preview the user then confirms.
"""
import json
import logging
from typing import Optional

logger = logging.getLogger("code_executor")

# The router is a model and names these fields as it likes.
_NAME_KEYS = ("contact_name", "contact", "recipient", "to", "name")
_PHONE_KEYS = ("phone", "number", "phone_number")
_TEXT_KEYS = ("text", "message", "body")
_SEND_VERBS = ("send", "reply")
# Words that point back at someone instead of naming them.
_BACK_REFERENCES = frozenset({
    "him", "her", "them", "that person", "that guy", "the sender",
    "same person",
})


def _first(params: dict, keys: tuple) -> str:
    for key in keys:
        value = str(params.get(key) or "").strip()
        if value:
            return value
    return ""


def _error(service: str, text: str, message: str, ask_who: bool) -> str:
    return "__SEND_ERROR__|" + json.dumps({
        "service": service, "text": text, "error": message,
        "is_disambiguation": ask_who,
    })


def handle(service: str, slug: str, params: dict) -> Optional[str]:
    """The signal for a send, or None when this is not a send at all."""
    from ..io import messaging_bridge

    text = _first(params, _TEXT_KEYS)
    name = _first(params, _NAME_KEYS)
    phone = _first(params, _PHONE_KEYS)
    verb = (slug or "").split("_")[0].lower()
    if not (verb in _SEND_VERBS or (text and (name or phone))):
        return None

    if not text:
        return _error(service, "", "What should the message say?", False)

    announced_name = ""
    if not phone and (name.lower() in _BACK_REFERENCES
                      or (verb == "reply" and not name)):
        last = messaging_bridge.last_announced(service)
        if last is None:
            return _error(service, text, "Who should I send it to?", True)
        phone, announced_name = last
        name = ""
    if not phone and not name:
        return _error(service, text, "Who should I send it to?", True)

    logger.info("[CODE] Messaging send handled by the bridge")
    request = {"text": text}
    request.update({"phone": phone} if phone else {"contact_name": name})
    try:
        result = messaging_bridge.execute(service, "send_message", request)
    except Exception as e:
        logger.error(f"[CODE] Messaging send failed: {e}")
        return _error(service, text, str(e), False)

    if not result.get("ok"):
        message = result.get("error", "Unknown error")
        return _error(service, text, message,
                      "multiple contacts" in message.lower())
    preview = result["result"]
    if not (isinstance(preview, dict) and preview.get("needs_confirmation")):
        return _error(service, text, "I could not prepare that message.", False)
    if announced_name:
        preview = {**preview, "resolved_name": announced_name}
    return "__CONFIRM_SEND__|" + json.dumps(preview)
