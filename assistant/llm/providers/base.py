"""
llm/providers/base.py — Provider protocol and shared result type.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from typing import NamedTuple, Protocol, runtime_checkable


# ─── Sensitive calls ─────────────────────────────────────────────────────────
# Inside `sensitive_call()` a provider logs neither the reply nor an exception's
# message: both can repeat the prompt.

_sensitive: ContextVar[bool] = ContextVar("llm_sensitive", default=False)


@contextmanager
def sensitive_call():
    token = _sensitive.set(True)
    try:
        yield
    finally:
        _sensitive.reset(token)


def is_sensitive() -> bool:
    return _sensitive.get()


def safe_error(error: Exception) -> str:
    return type(error).__name__ if is_sensitive() else str(error)


# ─── Streams ─────────────────────────────────────────────────────────────────

async def iterate_off_loop(blocking_iterable):
    """Walk a stream that blocks for each item, without holding up the loop."""
    iterator = iter(blocking_iterable)
    done = object()
    while True:
        item = await asyncio.to_thread(next, iterator, done)
        if item is done:
            return
        yield item


# ─── Result Type ─────────────────────────────────────────────────────────────

class ProviderResult(NamedTuple):
    text: str
    tokens_in: int | None = None
    tokens_out: int | None = None


# ─── Provider Protocol ───────────────────────────────────────────────────────

@runtime_checkable
class Provider(Protocol):
    name: str

    def chat(
        self,
        user_message: str,
        system_prompt: str,
        max_tokens: int = 256,
        model: str | None = None,
        temperature: float | None = None,
        messages: list[dict] | None = None,
        **kwargs,
    ) -> ProviderResult | None: ...

    def is_available(self) -> bool: ...
