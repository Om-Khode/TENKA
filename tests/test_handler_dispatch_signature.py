"""Every registered handler must accept the arguments the dispatcher passes.

`actions/__init__.py` calls an async handler as `handler(params, llm_response,
bridge)` and a sync one as `handler(params, llm_response)`. **A handler that
takes fewer fails at call time, for every user, on every turn of that intent**
-- and no handler's own unit test notices, because each calls its handler with
whatever arguments the author remembered. `handle_self_knowledge` was merged
taking two and answered "Sorry, I encountered an error" live.
"""
from __future__ import annotations

import asyncio
import inspect

import assistant.actions  # noqa: F401  (registers every handler)
from assistant.actions import tool_registry


def _bind(handler, *args) -> None:
    inspect.signature(handler).bind(*args)       # raises TypeError on mismatch


def test_every_handler_accepts_the_dispatchers_arguments():
    handlers = tool_registry.list_all()
    assert handlers, "walked nothing"
    assert len(handlers) > 20, f"only {len(handlers)} handlers registered"

    bad = []
    for intent, handler in handlers.items():
        args = ({}, "", None) if asyncio.iscoroutinefunction(handler) else ({}, "")
        try:
            _bind(handler, *args)
        except TypeError as e:
            bad.append(f"{intent}: {e}")
    assert not bad, "handlers the dispatcher cannot call: " + "; ".join(bad)


def test_self_knowledge_is_called_the_way_the_dispatcher_calls_it():
    """The live failure, through the call shape rather than the bind."""
    from assistant.actions.self_knowledge import UNAVAILABLE, set_reader
    import assistant.actions as A

    set_reader(lambda key, granted, query=None: UNAVAILABLE)
    token = A.set_grants(frozenset())
    try:
        handler = tool_registry.get("self_knowledge")
        out = asyncio.run(handler({"query": "what can you do"}, "what can you do", None))
    finally:
        A.current_grants.reset(token)
    assert out == UNAVAILABLE
