"""run_kinds.py — What a generated script is allowed to reach.

A script gets the user's folders or the internet, never both: either alone
cannot carry a file off the machine.
"""

LOCAL = "local"          # shared folders, read-only; no internet
ONLINE = "online"        # internet; no folders
MESSAGING = "messaging"  # neither; asks TENKA for a service's messages
KINDS = (LOCAL, ONLINE, MESSAGING)

PRIVATE_REFUSAL = "That would send your private data online, so I won't."


class Refused(Exception):
    """The task asks for more than one run may have. The message is spoken."""


def choose_kind(*, needs_files: bool, needs_internet: bool, oauth_service: str | None,
                messaging_service: str | None, private_context: bool) -> str:
    """The kind of run for a task. Decided once, then used for every attempt.

    `private_context` means the task carries something read from the user's own
    files or messages, which must not reach the internet.
    """
    if messaging_service:
        return MESSAGING
    needs_internet = needs_internet or bool(oauth_service)
    if needs_files and needs_internet:
        raise Refused("I can't give one script your files and the internet at once.")
    if needs_internet and private_context:
        raise Refused(PRIVATE_REFUSAL)
    return ONLINE if needs_internet else LOCAL
