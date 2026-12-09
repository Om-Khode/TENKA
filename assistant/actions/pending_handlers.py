"""Pending state handlers: device auth, OAuth, messaging, knowledge approval."""

import logging
import re

from .responses import personality_say

logger = logging.getLogger("actions")


async def _llm_text(prompt, **kwargs):
    """Thin adapter: call get_llm_response and return the plain text string.

    Downstream code_executor consumers expect an ``llm_func`` that returns
    ``str``.  Since ``get_llm_response`` now returns an ``LLMResult`` object
    we unwrap ``.text`` here so every ``llm_func=`` call site stays clean.
    """
    from .. import llm as llm_module
    result = await llm_module.get_llm_response(prompt, **kwargs)
    return result.text


def open_setup_page(url: str) -> None:
    """Open a setup page in the browser and put its address in the notch.

    The spoken reply says a page was opened but never reads the address out
    (no URLs in speech), so a person who closed the tab, or whose browser
    opened somewhere they cannot see, had only the console to find it in.
    """
    import webbrowser
    webbrowser.open(url)
    try:
        import uuid
        from ..io.ui_bus import ui_bus
        ui_bus.reply(f"Opened in your browser: {url}", uuid.uuid4().hex,
                     asks=False)
    except Exception as e:
        logger.warning(f"[ACTIONS] setup link not published: {type(e).__name__}")


def _show_pairing_code(state, service: str, code: str) -> None:
    """A phone pairing code, on the console and on a private card -- never in
    a reply, which is spoken, logged and saved. The card is the pending
    question's, so it closes when the question is answered or lapses."""
    print(f"\n  {service.title()} pairing code: {code}\n")
    try:
        from ..io.ui_bus import ui_bus
        ui_bus.secret(
            state.card_id, "pairing", f"Link {service.title()}", code, [],
            note=(f"On your phone, open {service.title()} → Settings → "
                  f"Linked Devices → Link with Phone Number, and enter this code."))
    except Exception as e:
        logger.warning(f"[DEVICE_AUTH] pairing card not shown: {type(e).__name__}")


async def handle_pending_device_auth(text: str, bridge=None) -> str | None:
    """
    Handle pending device auth (QR code pairing) for messaging services.

    Two modes:
    1. Auto-detect: If the adapter connected while the user was scanning,
       auto-retry the original goal immediately — no need to say "done".
    2. Manual: If user says "done" or "cancel", handle accordingly.
    """
    import assistant.actions as _act

    if not _act.pending_device_auth.active:
        return None

    from ..io import messaging_bridge
    from .. import llm as llm_module

    service = _act.pending_device_auth.payload["service"]
    original_goal = _act.pending_device_auth.payload.get("original_goal", "")

    # — CLIENT_OUTDATED check
    if messaging_bridge.is_client_outdated(service):
        _act.pending_device_auth.clear()
        return (
            f"{service.title()} rejected the connection as outdated. "
            f"The library needs an upgrade — check the terminal for the exact command, then restart."
        )

    # — Phone number pairing (say your number instead of scanning QR)
    import re as _re
    _phone_match = _re.search(r'\b(\+?[\d\s\-]{7,15})\b', text)
    if _phone_match and not any(w in text.lower() for w in ("done", "cancel", "scanned")):
        phone_raw = _re.sub(r'[\s\-]', '', _phone_match.group(1)).lstrip('+')
        _digits_only = _re.sub(r'[^\d]', '', _phone_match.group(1))
        if phone_raw.isdigit() and 7 <= len(phone_raw) <= 15 and len(_digits_only) >= 7:
            from ..pending import asked_here
            if not asked_here(_act.pending_device_auth):
                # The code would only be shown at this machine, so a device
                # cannot use it; no code is asked for.
                return (
                    f"Linking {service.title()} with a phone number has to be "
                    f"finished at the computer TENKA runs on. Ask from there, "
                    f"or say 'cancel'."
                )
            try:
                code = messaging_bridge.pair_phone(service, phone_raw)
            except Exception as _pe:
                # The type only: the message may carry the number or a code.
                logger.warning(f"[DEVICE_AUTH] PairPhone failed: {type(_pe).__name__}")
            else:
                _show_pairing_code(_act.pending_device_auth, service, str(code))
                return (
                    f"The pairing code is on screen. Enter it in {service.title()} "
                    f"→ Settings → Linked Devices → Link with Phone Number."
                )

    if messaging_bridge.is_connected(service):
        _act.pending_device_auth.clear()
        if original_goal:
            from .. import code_executor
            retry_result = await code_executor.execute_code_task(
                goal=original_goal,
                llm_func=_llm_text,
            )
            return f"{service.title()} is connected! {retry_result}"
        return f"{service.title()} is connected and ready!"

    text_low = text.strip().lower()

    is_done = any(w in text_low for w in (
        "done", "scanned", "linked", "connected", "ready", "did it",
        "ok", "okay", "all set", "finished", "yes", "yeah", "yep",
    ))
    is_cancel = any(w in text_low for w in (
        "cancel", "stop", "never mind", "forget it", "abort", "no", "nope",
    ))

    if is_done:
        import asyncio
        for _ in range(10):
            await asyncio.sleep(0.5)
            if messaging_bridge.is_connected(service):
                _act.pending_device_auth.clear()
                if original_goal:
                    from .. import code_executor
                    retry_result = await code_executor.execute_code_task(
                        goal=original_goal,
                        llm_func=_llm_text,
                    )
                    return f"{service.title()} is connected! {retry_result}"
                return f"{service.title()} is connected and ready!"

        return (
            f"I don't see the connection yet. Make sure you scanned the QR code "
            f"in {service.title()} under Settings, Linked Devices, Link a Device. "
            f"Say 'done' when you've scanned it, or 'cancel' to abort."
        )

    if is_cancel:
        _act.pending_device_auth.clear()
        return f"Alright, I'll skip the {service.title()} setup for now. Just ask me again when you're ready."

    if messaging_bridge.is_connected(service):
        _act.pending_device_auth.clear()
        if original_goal:
            from .. import code_executor
            retry_result = await code_executor.execute_code_task(
                goal=original_goal,
                llm_func=_llm_text,
            )
            return f"{service.title()} just connected! {retry_result}"
        return f"{service.title()} connected!"

    _act.pending_device_auth.clear()
    return None


async def handle_pending_oauth_setup(text: str, bridge=None) -> str | None:
    """
    Multi-step OAuth setup handler.
    Returns a response string if this pending state is active, None otherwise.
    """
    import assistant.actions as _act

    if not _act.pending_oauth_setup.active:
        return None

    from .. import credentials, oauth_helper
    from .. import llm as llm_module
    from ..io.audio import tts

    service  = _act.pending_oauth_setup.payload["service"]
    step     = _act.pending_oauth_setup.payload["step"]
    text_low = text.strip().lower()

    from .backup_pending import _is_cancel
    if _is_cancel(text):
        _act.pending_oauth_setup.clear()
        return f"Okay, {service.title()} setup is cancelled."

    # Every step below advances or re-asks, and either can take minutes.
    _act.pending_oauth_setup.touch()

    # Keys and codes hold no spaces, so a sentence is not one of them.
    wanted = {"client_id": "client ID", "client_secret": "client secret",
              "auth_code": "code"}.get(step)
    if wanted and len(text.split()) > 1:
        return (f"I'm still waiting for the {service.title()} {wanted}. "
                f"Paste it, or say cancel.")

    # — Step: has_app
    if step == "has_app":
        existing_cid = credentials.get_credential(service, "client_id")
        existing_cs  = credentials.get_credential(service, "client_secret")
        if existing_cid and existing_cs:
            auth_url     = _act.pending_oauth_setup.payload["auth_url"]
            scopes       = _act.pending_oauth_setup.payload["scopes"]
            redirect_uri = _act.pending_oauth_setup.payload["redirect_uri"]

            from ..service_registry import OAUTH_AUTH_EXTRAS
            extra_params = OAUTH_AUTH_EXTRAS.get(service)

            setup_url = oauth_helper.get_setup_url(service, auth_url, scopes, redirect_uri,
                                                    extra_params=extra_params)
            if setup_url:
                open_setup_page(setup_url)
                _act.pending_oauth_setup.payload["step"] = "auth_code"
                return (
                    f"Your {service.title()} app credentials are already saved. "
                    f"I've opened the authorization page — log in and approve access, "
                    f"then paste the 'code' parameter from the redirect URL."
                )

        is_yes = any(w in text_low for w in ("yes", "yeah", "yep", "yup", "i do", "already", "have"))
        is_no  = any(w in text_low for w in ("no", "nope", "don't", "dont", "haven't", "nah"))

        if is_yes:
            _act.pending_oauth_setup.payload["step"] = "client_id"
            return f"Great! Please paste your {service.title()} app's client ID."

        elif is_no:
            from ..service_registry import DEVELOPER_URLS
            dev_url = DEVELOPER_URLS.get(service, "")
            if dev_url:
                open_setup_page(dev_url)
            _act.pending_oauth_setup.payload["step"] = "client_id"
            redirect_uri = _act.pending_oauth_setup.payload["redirect_uri"]
            return (
                f"I've opened the {service.title()} developer dashboard. "
                f"Create a new app, add the redirect URI shown in the chat, "
                f"then paste your client ID here.\n\n```\n{redirect_uri}\n```"
            )
        else:
            return f"Sorry, do you already have a {service.title()} developer app? Please say yes or no."

    # — Step: client_id
    elif step == "client_id":
        client_id = text.strip()
        if len(client_id) < 8:
            return "That doesn't look like a valid client ID. Please paste it again."
        credentials.set_credential(service, "client_id", client_id)
        _act.pending_oauth_setup.payload["step"] = "client_secret"
        return f"Got it. Now paste your {service.title()} app's client secret."

    # — Step: client_secret
    elif step == "client_secret":
        client_secret = text.strip()
        if len(client_secret) < 8:
            return "That doesn't look like a valid client secret. Please paste it again."
        credentials.set_credential(service, "client_secret", client_secret)

        auth_url     = _act.pending_oauth_setup.payload["auth_url"]
        scopes       = _act.pending_oauth_setup.payload["scopes"]
        redirect_uri = _act.pending_oauth_setup.payload["redirect_uri"]

        from ..service_registry import OAUTH_AUTH_EXTRAS
        extra_params = OAUTH_AUTH_EXTRAS.get(service)

        setup_url = oauth_helper.get_setup_url(service, auth_url, scopes, redirect_uri,
                                                extra_params=extra_params)
        if setup_url:
            open_setup_page(setup_url)
            _act.pending_oauth_setup.payload["step"] = "auth_code"
            return (
                "I've opened the authorization page in your browser. "
                "Log in and approve access. After approving, your browser will redirect "
                "to a localhost URL. Copy the value of the 'code' parameter from that URL "
                "and paste it here."
            )
        else:
            _act.pending_oauth_setup.clear()
            return "Something went wrong building the authorization URL. Please try again."

    # — Step: auth_code
    elif step == "auth_code":
        auth_code = text.strip()
        if "code=" in auth_code:
            import urllib.parse
            try:
                parsed_url = urllib.parse.urlparse(auth_code)
                params = urllib.parse.parse_qs(parsed_url.query)
                auth_code = params.get("code", [auth_code])[0]
            except Exception:
                pass

        token_url    = _act.pending_oauth_setup.payload["token_url"]
        redirect_uri = _act.pending_oauth_setup.payload["redirect_uri"]
        original_goal = _act.pending_oauth_setup.payload["original_goal"]

        success, error_detail = oauth_helper.exchange_code_for_tokens(
            service, auth_code, token_url, redirect_uri,
            scopes=_act.pending_oauth_setup.payload.get("scopes", ""),
        )

        if success:
            _act.pending_oauth_setup.clear()
            from .. import code_executor
            retry_result = await code_executor.execute_code_task(
                goal=original_goal,
                llm_func=_llm_text,
            )
            if retry_result and ("NEEDS_OAUTH" in retry_result or "__NEEDS_OAUTH__" in retry_result):
                return f"[happy] {service.title()} is all set! Just say that again and I'll run it now."
            return f"[happy] {service.title()} is all set! {retry_result}"
        else:
            if error_detail == "redirect_uri_mismatch":
                _act.pending_oauth_setup.payload["step"] = "auth_code"
                return (
                    f"The redirect URI doesn't match your {service.title()} app settings. "
                    f"Go to your developer console, add the redirect URI shown in "
                    f"the chat, then paste a new code.\n\n```\n{redirect_uri}\n```"
                )
            elif error_detail == "invalid_client":
                _act.pending_oauth_setup.clear()
                from .. import credentials
                credentials.delete_credential(service)
                return (
                    f"The client ID or secret is invalid. I've cleared the saved credentials. "
                    f"Double-check them in your {service.title()} developer console, "
                    f"then say '{original_goal}' to start fresh."
                )
            else:
                _act.pending_oauth_setup.clear()
                return (
                    f"The authorization code didn't work. "
                    f"This sometimes happens if the code expired — they're only valid for a few minutes. "
                    f"Just ask me to {original_goal} again to restart the setup."
                )

    return None


async def handle_pending_messaging_disambig(text: str, bridge=None) -> str | None:
    """
    Handle disambiguation after a 'multiple contacts match' error.

    The user said "Sarvesh" and got multiple matches. Now they say "Sarvesh Koli".
    We retry the original send with the clarified name.

    Generic — works for any messaging service.
    """
    import assistant.actions as _act

    if not _act.pending_messaging_disambig.active:
        return None

    text_stripped = text.strip()

    if len(text_stripped.split()) > 5:
        _act.pending_messaging_disambig.clear()
        return None

    text_low = text_stripped.lower()
    if any(w in text_low for w in ("cancel", "never mind", "forget it", "stop", "abort")):
        _act.pending_messaging_disambig.clear()
        return personality_say("msg_cancelled")

    service = _act.pending_messaging_disambig.payload["service"]
    original_text = _act.pending_messaging_disambig.payload["text"]
    clarified_name = text_stripped
    _act.pending_messaging_disambig.clear()

    logger.info(f"[MESSAGING] Disambiguation: retrying with '{clarified_name}'")

    from ..io import messaging_bridge
    send_result = messaging_bridge.execute(service, "send_message", {
        "contact_name": clarified_name,
        "text": original_text,
    })

    if send_result.get("ok"):
        inner = send_result["result"]
        if isinstance(inner, dict) and inner.get("needs_confirmation"):
            from ..pending import try_arm
            try_arm(_act.pending_messaging_send, inner)
            resolved_name, text_preview = _send_target(inner)
            return (
                personality_say("msg_confirm") + f" (Send '{text_preview}' to {resolved_name}?)"
            )
        else:
            return str(inner)
    else:
        error_msg = send_result.get("error", "Unknown error")
        return error_msg


async def handle_pending_egress_confirm(text: str, bridge=None) -> str | None:
    """Yes/no to "that address came from a file -- open it?" (KI-14).

    "Yes" opens the address the planner already reduced and held; the plan
    resumes with the tool's result as that step's output. Anything that is not
    a yes ends the step: the result starts `BLOCKED:`, which the planner reads
    as a failure rather than carrying on. Never opens anything on an unclear
    answer.
    """
    import assistant.actions as _act

    payload = _act.pending_egress_confirm.payload
    if payload is None:
        return None

    lowered = text.strip().lower()
    # Whole words, and a refusal wins: "don't open it" contains "open".
    is_no = bool(re.search(
        r"\b(no|not|nope|nah|cancel|don'?t|stop|never ?mind|forget it)\b", lowered))
    is_yes = not is_no and bool(re.search(
        r"\b(yes|yeah|yep|sure|ok|okay|open|go ahead|do it)\b", lowered))

    if is_yes:
        tool = payload.get("tool", "")
        param_key = payload.get("param_key", "url")
        url = payload.get("url", "")
        _act.pending_egress_confirm.clear()
        logger.info(f"[EGRESS] Confirmed — [{tool}] {url[:120]}")
        # Back through `execute`, so the capability gate runs again for whoever
        # answered, exactly as it would for the step had it run unasked.
        return await _act.execute(
            intent=tool, params={param_key: url}, llm_response=url,
            bridge=bridge, _from_planner=True,
        )

    if is_no:
        _act.pending_egress_confirm.clear()
        logger.info("[EGRESS] Declined")
        return "BLOCKED: you said not to open it, so I didn't."

    if len(text.strip().split()) > 3:
        # Something else entirely: the question lapses, nothing is opened.
        _act.pending_egress_confirm.clear()
        return None

    from ..actions.planner.executor import egress_consent_question
    return egress_consent_question(payload.get("url", ""))


async def handle_pending_messaging_send(text: str, bridge=None) -> str | None:
    """
    Handle user yes/no response to a pending messaging send confirmation.
    Returns response string if handled, None if not applicable.
    """
    import assistant.actions as _act

    if _act.pending_messaging_send.payload is None:
        return None

    lowered = text.strip().lower()
    # Whole words, and a refusal wins: "don't send" contains "send".
    is_no = bool(re.search(
        r"\b(no|not|nope|nah|cancel|don'?t|stop|never ?mind|forget it)\b", lowered))
    is_yes = not is_no and bool(re.search(
        r"\b(yes|yeah|yep|sure|ok|okay|send|do it)\b", lowered))

    if is_yes:
        from ..io import messaging_bridge

        service = _act.pending_messaging_send.payload.get("service", "")
        phone = _act.pending_messaging_send.payload.get("phone", "")
        msg_text = _act.pending_messaging_send.payload.get("text", "")
        resolved_name = _act.pending_messaging_send.payload.get("resolved_name", phone)
        _act.pending_messaging_send.clear()

        logger.info(f"[MESSAGING] Confirmed — sending to {phone} via {service}")
        result = messaging_bridge.execute(service, "send_message", {
            "phone": phone,
            "text": msg_text,
        }, confirmed=True)

        if result.get("ok"):
            return personality_say("msg_sent", name=resolved_name)
        else:
            error = result.get("error", "Unknown error")
            return personality_say("msg_send_failed", name=resolved_name, error=error)

    if is_no:
        _act.pending_messaging_send.clear()
        return personality_say("msg_cancelled")

    if len(text.strip().split()) > 3:
        _act.pending_messaging_send.clear()
        return None

    # Re-asked, not replaced. "Yes" still sends, so the question has to say
    # what it sends and to whom -- the notch's card shows this sentence as the
    # question its buttons answer, and a generic "read it?" there would make
    # "yes" mean something the person was never asked.
    name, preview = _send_target(_act.pending_messaging_send.payload or {})
    return personality_say("msg_send_reprompt", name=name, preview=preview)


def _send_target(payload: dict) -> "tuple[str, str]":
    """Who a pending send goes to, and a short preview of what it says."""
    name = payload.get("resolved_name", payload.get("phone", "someone"))
    preview = payload.get("text", "")
    if len(preview) > 50:
        preview = preview[:47] + "..."
    # A name alone can be the wrong person's; show which number it is.
    phone = str(payload.get("phone", ""))
    if phone and name != phone:
        name = f"{name}, number ending {phone[-4:]}"
    return name, preview


async def handle_pending_incoming_message(text: str, bridge=None) -> str | None:
    """
    Handle user response after an incoming message notification.

    Triggers on: "read it", "what did they say", "read message", "tell me", etc.
    - 1-3 messages: read content directly
    - 4+ messages: LLM summarize via Cerebras synthesis

    Returns response string if handled, None if not applicable.
    """
    import assistant.actions as _act

    if not _act.pending_incoming_messages.active:
        return None

    text_low = text.strip().lower()

    # Whole words only ("now" is not "no"), and a refusal wins over "read".
    is_cancel = bool(re.search(
        r"\b(no|nope|nah|don'?t|ignore|skip|cancel|never ?mind|leave it|not now)\b",
        text_low))
    is_read = bool(re.search(
        r"\b(yes|yeah|yep|sure|ok|okay|go ahead|tell me|what is it|"
        r"read (it|them|that|the messages?|messages?)|"
        r"what (did|do) (he|she|they) say|what does it say|"
        r"what's (it say|the message))\b",
        text_low))
    if not is_read:
        words = set(text_low.rstrip("?.!").split())
        is_read = bool(
            words & {"message", "messages", "msg", "msgs", "text", "texts"}
            and words & {"say", "said", "read", "tell", "show", "hear"})

    if is_cancel:
        _act.pending_incoming_messages.clear()
        return personality_say("msg_ignore")

    if not is_read:
        # Something else was asked: it is a command, not an answer.
        _act.pending_incoming_messages.clear()
        return None

    # — Read or summarize the messages
    from .. import config as _config

    payload = _act.pending_incoming_messages.payload
    if not payload:
        _act.pending_incoming_messages.clear()
        return None
    batch = payload[-1]
    sender_name = batch.get("sender_name", "someone")
    messages = batch.get("messages", [])
    _act.pending_incoming_messages.clear()

    if not messages:
        return personality_say("msg_empty")

    threshold = getattr(_config, "INCOMING_READ_THRESHOLD", 3)

    if len(messages) <= threshold:
        if len(messages) == 1:
            return f"{sender_name} said: {messages[0]['text']}"
        else:
            parts = []
            for i, m in enumerate(messages, 1):
                parts.append(f"Message {i}: {m['text']}")
            joined = ". ".join(parts)
            return f"{sender_name} sent {len(messages)} messages. {joined}"
    else:
        from ..llm.contracts import ask_for_synthesis

        all_texts = "\n".join(f"- {m['text']}" for m in messages)
        summary_prompt = (
            f"The following are {len(messages)} messages from {sender_name}. "
            f"Summarize what they're saying in 1-2 natural sentences, as if you're "
            f"telling a friend what the messages are about:\n\n{all_texts}"
        )
        try:
            summary = await ask_for_synthesis(
                summary_prompt,
                system_prompt="You are a helpful assistant. Summarize the messages concisely in plain language.",
            )
            return f"{sender_name} sent {len(messages)} messages. {summary}"
        except Exception as e:
            logger.error(f"[INCOMING] Summary failed: {e}")
            parts = [f"Message {i+1}: {m['text']}" for i, m in enumerate(messages[:3])]
            joined = ". ".join(parts)
            return f"{sender_name} sent {len(messages)} messages. Here are the first few: {joined}"


async def handle_pending_knowledge_approval(text: str, bridge=None) -> str | None:
    """
    Handle user yes/no response to a knowledge proposal.
    The proposal was already spoken as part of the previous task response.
    Returns response string if handling approval, None if not active.
    """
    import assistant.actions as _act

    # ── Lazy arming, with the owner carried rather than assumed ─────────
    # This row arms its own state: the proposal is produced deep inside a
    # code_executor run and only becomes a *question* on a later turn. Arming
    # it at creation time was tried and reverted -- a pending state going
    # active is read by the planner as "this step is waiting on the user" and
    # by the notification flusher as "stay quiet", so it suspended plans
    # mid-flight and stalled announcements for 60s. See
    # `code_executor.retry._queue_knowledge_proposal`.
    #
    # What was actually wrong was never the timing. It was `set(entry)` with
    # no principal, which takes the *ambient* one -- whoever happened to speak
    # next. That is the confused deputy in KI-13: any caller reaching this row
    # became the owner of the operator's knowledge proposal by answering it,
    # and `main.py`'s loop could not stop it, because the loop tests
    # `state.active` and the state was inactive at exactly that instant.
    #
    # So the entry carries the principal of the run that learned the lesson,
    # and the state is armed with THAT. Passing it through explicitly matters
    # even when it is None: `set(payload, principal=None)` means "owned by
    # nobody", which is a different thing from omitting the argument, and it
    # is the fail-closed direction. A lesson learned by a turn with no
    # identity is a lesson nobody may approve -- not a lesson that belongs to
    # whoever speaks next.
    if _act.pending_knowledge_approval.payload is None:
        from ..code_executor import pop_pending_knowledge
        entry = pop_pending_knowledge()
        if entry is None:
            return None
        _act.pending_knowledge_approval.set(
            entry, principal=entry.get("principal"))

    # ── The owner check the dispatch loop cannot make for this row ──────
    # Every other row is checked by the loop before its handler is called.
    # This one arms inside the handler, so it has to ask the question itself,
    # and it answers it the same way the loop does: skip, returning None, so
    # the message takes an ordinary turn. The state stays armed with its real
    # owner, who can still answer it afterwards -- a foreign "yes" costs the
    # operator nothing but a note that somebody reached for her question.
    from ..core.principal import current_principal
    if not _act.pending_knowledge_approval.owned_by(current_principal.get()):
        logger.warning(
            "[KNOWLEDGE] Foreign answer skipped: proposal belongs to another "
            "principal")
        _act.pending_knowledge_approval.note_foreign_attempt()
        return None

    text_low = text.strip().lower()

    is_yes = any(w in text_low for w in (
        "yes", "yeah", "yep", "sure", "save", "ok", "go ahead",
        "do it", "confirm", "approve", "remember",
    ))
    is_no = any(w in text_low for w in (
        "no", "nope", "skip", "don't", "dont", "nah", "cancel",
        "forget", "never mind", "not now",
    ))

    if is_yes:
        from .. import knowledge
        entry = _act.pending_knowledge_approval.payload
        _act.pending_knowledge_approval.clear()
        added = knowledge.add_works_entry(
            entry["service"], entry["slug"],
            entry["pattern"], entry["reason"],
        )
        if added:
            return f"Got it, I'll remember that for {entry['service'].title()} tasks."
        else:
            return "I already know that one, no need to save it again."

    elif is_no:
        _act.pending_knowledge_approval.clear()
        return "Alright, I won't save that."

    else:
        _act.pending_knowledge_approval.clear()
        return None


# ─── Answering a proactive offer ─────────────────────────────────────────
# Whole-utterance sets, never a prefix or substring: an accept runs an action
# nobody typed, so "good morning", "right" or "sure, and also open my files"
# must not be one. Anything in neither set is an ignore.
_OFFER_ACCEPT = frozenset({
    "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "please do", "do it",
    "go ahead", "yes please", "sure do", "go for it",
    # Not "yeah sure": as often a sarcastic refusal as a yes.
    "ok do it", "okay do it",
})
_OFFER_DECLINE = frozenset({
    "no", "nope", "no thanks", "not now", "cancel", "never mind", "stop",
})


def _answer_words(text: str) -> str:
    """Lowercased, punctuation turned to spaces, whitespace collapsed:
    "Yes, please." -> "yes please". Speech-to-text punctuates inside an
    answer; the match against the sets stays whole-utterance."""
    return " ".join(re.sub(r"[,.!?;:]", " ", text.lower()).split())


async def handle_pending_offer(text: str):
    """Answer an unsolicited offer: "yes" replays its action as this turn.

    Accepting executes nothing here. It returns `Replay(action_text)` and the
    dispatch loop runs the turn again with that text, under the answerer's own
    grants and principal, so every check the action would meet if typed
    applies unchanged (spec section 3). `action_text` is model-written: it is
    an utterance for the router, never a handler or intent name.

    Every outcome ends the question. Yes is an accept; no is a decline, with a
    short reply; anything else is an ignore and returns None so the turn
    proceeds with its own text. A late answer is left to the ledger, which
    counts an offer unanswered past its TTL itself.
    """
    import time
    import assistant.actions as _act
    from .. import proactive
    from ..core.offer import Replay

    offer = _act.pending_offer.payload
    if offer is None:
        return None
    _act.pending_offer.clear()

    if time.time() - offer.composed_at > offer.ttl_secs:
        # Not recorded here: the ledger counts an offer unanswered past its
        # TTL itself (`OfferLedger._sweep_unanswered`), and may already have.
        logger.info(f"[OFFER] Late answer, ignored ({offer.kind})")
        return None

    words = _answer_words(text)

    if words in _OFFER_ACCEPT:
        logger.info(f"[OFFER] Accepted ({offer.kind})")
        proactive.ledger.record_outcome(offer.kind, True)
        return Replay(offer.action_text)
    if words in _OFFER_DECLINE:
        logger.info(f"[OFFER] Declined ({offer.kind})")
        proactive.ledger.record_outcome(offer.kind, False)
        return "Alright, I'll leave it."
    logger.info(f"[OFFER] Not an answer, counted as ignored ({offer.kind})")
    proactive.ledger.record_outcome(offer.kind, False)
    return None
