"""Does this text look like a Studio device token?

A token is shown once and then lives wherever the person copied it -- the
clipboard, a note. Wherever TENKA later reads text it did not ask for, the
shape is what can tell it is a token, so the shape is registered into
`core/sensitive_input` the same way `io/backup/phrase_shape.py` registers a
recovery phrase's.

The rule matches `TokenVault.issue`'s `secrets.token_urlsafe(32)`: one run of
43 URL-safe characters with both letter cases, alone apart from whitespace.
"""
import re

from ...core import sensitive_input

TOKEN_CHARS = 43
_TOKEN = re.compile(r"[A-Za-z0-9_-]{%d}" % TOKEN_CHARS)


def looks_like_device_token(text: str) -> bool:
    if not isinstance(text, str):
        return False
    t = text.strip()
    return (bool(_TOKEN.fullmatch(t))
            and any(c.islower() for c in t) and any(c.isupper() for c in t))


sensitive_input.register_detector(looks_like_device_token)
