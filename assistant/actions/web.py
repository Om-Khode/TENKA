"""Web search (Tavily) and URL browsing (Jina) handlers."""

import logging
import re
import itertools as _itertools

from .. import config
from .registry import tool_registry
from .responses import personality_say

logger = logging.getLogger("actions")

# --- Tavily key rotation ---

_tavily_key_cycle = None
_current_tavily_key: str | None = None


def _init_tavily_keys():
    """Initialize Tavily key rotation cycle from config."""
    global _tavily_key_cycle, _current_tavily_key
    keys = getattr(config, "TAVILY_API_KEYS", [])
    if keys:
        _tavily_key_cycle = _itertools.cycle(keys)
        _current_tavily_key = next(_tavily_key_cycle)
        logger.info(f"[WEB_SEARCH] Tavily initialized with {len(keys)} key(s)")
    else:
        logger.warning("[WEB_SEARCH] No Tavily API keys found — web search will fall back to LLM")

_init_tavily_keys()


# --- Handlers ---


@tool_registry.decorator("web_search")
async def handle_web_search(params: dict, llm_response: str, bridge=None,
                           _from_planner: bool = False) -> str:
    """
    Search the web using Tavily API with key rotation.
    Falls back to LLM knowledge if search fails or no keys available.
    """
    global _current_tavily_key, _tavily_key_cycle
    from ..llm.contracts import ask_for_synthesis, ask_for_default
    from ..core.abort import abort, UserAborted
    from ..io.status_broadcaster import status, StatusPhase
    import asyncio
    import uuid as _uuid
    import requests as req

    query = params.get("query", "").strip()
    if not query:
        return personality_say("need_query")

    _task_id = f"web_search:{_uuid.uuid4().hex[:8]}"
    if not _from_planner:
        abort.register_task(_task_id)
    status.set(StatusPhase.BROWSING, detail=query[:40], cursor_follows=False)

    try:
        if abort.is_aborted():
            raise UserAborted(abort.reason)
        return await _web_search_body(params, llm_response, bridge, _from_planner,
                                      query=query)
    except UserAborted:
        if _from_planner:
            raise  # let planner see the abort, not a "Stopped." string
        try:
            return personality_say("stopped", default="Stopped.")
        except Exception:
            return "Stopped."
    finally:
        if not _from_planner:
            abort.unregister_task(_task_id)
            status.set(StatusPhase.IDLE)


async def _web_search_body(params: dict, llm_response: str, bridge,
                            _from_planner: bool, query: str) -> str:
    """Original web_search body extracted so the wrapper can do try/finally cleanly."""
    global _current_tavily_key, _tavily_key_cycle
    from ..llm.contracts import ask_for_synthesis, ask_for_default
    from ..core.abort import abort, UserAborted
    from ..io.status_broadcaster import status, StatusPhase
    import asyncio
    import requests as req

    from ..core.datetime_utils import date_context_line
    _date_ctx = date_context_line()

    if not _current_tavily_key:
        logger.warning("[WEB_SEARCH] No Tavily key available — falling back to LLM")
        if abort.is_aborted():
            raise UserAborted(abort.reason)
        status.set(StatusPhase.THINKING, detail="LLM fallback", cursor_follows=False)
        return await ask_for_synthesis(
            f"{_date_ctx}\nAnswer this as best you can from your training knowledge, "
            f"noting if the info might be outdated: {query}",
        )

    # "today" means nothing to a search engine; the date a page carries does.
    # The synthesis prompt keeps the user's own words.
    from ..core.datetime_utils import (
        anchor_relative_day, names_another_day, relative_day, shows_year,
    )
    anchored = anchor_relative_day(query)
    asked_day = relative_day(query)
    search_query = anchored or query
    # A dated query is a freshness question, and the basic depth often ranks last
    # year's page for the same date first. Advanced costs two credits instead of
    # one, so only these pay it: top result right 7/7 against 4/7 on basic, over
    # seven phrasings of one question.
    search_depth = "advanced" if anchored else "basic"
    # What reaches the answering model. Tavily's own "answer" is a blend of its
    # results and mixed a 2025 page's solution into a 2026 date, so a dated
    # query reads the pages themselves. A page's answer can sit past the old
    # 400-character cut, and which pages come back varies run to run, so read
    # more of each and look at eight (a page that states the answer was in the
    # top five 0 times in 5, and in the top eight 5 times in 5).
    max_results = 8 if anchored else 3
    snippet_chars = 2000 if anchored else 400

    # — Step 1: Search via Tavily with key rotation —
    search_result = None
    last_error = None
    keys = getattr(config, "TAVILY_API_KEYS", [])
    attempts = min(len(keys), 3) if keys else 1

    for attempt in range(attempts):
        if abort.is_aborted():
            raise UserAborted(abort.reason)
        status.set(StatusPhase.BROWSING,
                   detail=f"search {attempt+1}/{attempts}", cursor_follows=False)
        current_key = _current_tavily_key
        try:
            def _do_search(api_key=current_key):
                response = req.post(
                    "https://api.tavily.com/search",
                    json={
                        "api_key": api_key,
                        "query": search_query,
                        "max_results": max_results,
                        "search_depth": search_depth,
                        "include_answer": not anchored,
                    },
                    timeout=10,
                )
                response.raise_for_status()
                return response.json()

            loop = asyncio.get_running_loop()
            search_result = await loop.run_in_executor(None, _do_search)
            logger.info(f"[WEB_SEARCH] Got results for: '{query}' (key #{attempt + 1})")
            break

        except Exception as e:
            last_error = e
            error_str = str(e).lower()
            if any(code in error_str for code in ("429", "401", "403", "rate")):
                if _tavily_key_cycle and len(keys) > 1:
                    _current_tavily_key = next(_tavily_key_cycle)
                    logger.warning(
                        f"[WEB_SEARCH] Tavily key rate limited, rotating to next key..."
                    )
                    continue
            logger.warning(f"[WEB_SEARCH] Search attempt {attempt + 1} failed: {e}")
            break

    if not search_result:
        logger.warning(f"[WEB_SEARCH] All attempts failed: {last_error} — falling back to LLM")
        return await ask_for_default(
            f"{_date_ctx}\nAnswer this as best you can from your training knowledge, "
            f"noting if the info might be outdated: {query}",
        )

    # — Step 2: Extract context from Tavily response —
    tavily_answer = "" if anchored else search_result.get("answer", "")
    results = search_result.get("results", [])[:max_results]
    returned = len(results)
    if asked_day:
        # Pages about another day or year come back for the same words, and a
        # model reads their undated snippet as today's (a 2024 page's answer
        # was given as today's). Drop them here, where the date is certain.
        kept = [r for r in results
                if not names_another_day(r.get("title", ""), r.get("url", ""),
                                         asked_day, r.get("content", ""))]
        if len(kept) != len(results):
            logger.info(f"[WEB_SEARCH] dropped {len(results) - len(kept)} result(s) "
                        f"about another day, kept {len(kept)}")
        # An undated page for "December 15" may be any year's. When some pages
        # state the year asked, trust those and leave the undated ones out.
        confirmed = [r for r in kept
                     if shows_year(r.get("title", ""), r.get("url", ""), asked_day)]
        results = confirmed or kept

    logger.info(f"[WEB_SEARCH] {returned} result(s) returned, {len(results)} used")
    if not results:
        # Nothing to read: a model handed an empty context answers from whatever
        # else it was told (an earlier turn's answer came back as this one's).
        return "I couldn't find anything for that search."

    context_parts = []
    if tavily_answer:
        context_parts.append(f"[Direct Answer]: {tavily_answer}")
    for i, r in enumerate(results, 1):
        title = r.get("title", "")
        snippet = r.get("content", "")[:snippet_chars]
        url = r.get("url", "")
        context_parts.append(f"[Result {i}] {title}\n{snippet}\nSource: {url}")

    search_context = "\n\n".join(context_parts)

    # — Step 3: Synthesize a spoken answer via LLM —
    if _from_planner:
        return search_context

    if abort.is_aborted():
        raise UserAborted(abort.reason)
    status.set(StatusPhase.THINKING, detail="synthesizing", cursor_follows=False)

    from ..core.written import written_turn
    written = written_turn.get()
    if written:
        shape = (
            "Your answer is read on screen. Answer as fully as the question "
            "needs, in markdown: lists, and a table when comparing things. Open "
            "with a plain sentence that sums it up. Do not write links or a "
            "list of sources; they are added for you. "
        )
    else:
        shape = (
            "Give a concise natural spoken answer in 2-3 sentences maximum. "
            "Do not say 'according to the search results' or mention sources — "
        )
    synthesis_prompt = (
        f"{_date_ctx}\nThe user asked: \"{params.get('query') or query}\"\n\n"
        f"Here are the web search results:\n\n"
        f"{search_context}\n\n"
        f"{shape}"
        + ("Results may be about other days or years; use only those that match "
           "the date asked, and ignore the rest. " if anchored else "")
        + f"just answer naturally and confidently. "
        f"If the results don't clearly answer the question, say so briefly."
    )

    answer = await ask_for_synthesis(synthesis_prompt,
                                     max_tokens=1500 if written else 200)

    if answer == "__LLM_UNAVAILABLE__":
        return tavily_answer or results[0].get("content", "I found results but couldn't summarize them.")

    return answer + _sources(results) if written else answer


def _sources(results: list) -> str:
    """The addresses that were really read, not ones a model remembers."""
    lines = []
    for r in results:
        url = str(r.get("url", ""))
        if not url.startswith(("http://", "https://")):
            continue
        url = url.replace("(", "%28").replace(")", "%29").replace(" ", "%20")
        title = re.sub(r"[\[\]\n]+", " ", str(r.get("title") or "")).strip()
        lines.append(f"- [{title or url}]({url})")
    return "\n\n**Sources**\n" + "\n".join(lines) if lines else ""


_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"']+")


def _single_url(value: str) -> str:
    """The address in `value`, or "" when there is not exactly one.

    A planned step hands over its instruction ("fetch and summarize https://…"),
    not a bare address. With two different links there is no telling which was
    meant, so neither is fetched.
    """
    value = value.strip()
    if len(value.split()) <= 1:
        return value
    found = {u.rstrip(".,;:!?)]}") for u in _URL_IN_TEXT.findall(value)}
    return found.pop() if len(found) == 1 else ""


@tool_registry.decorator("browse_url")
async def handle_browse_url(params: dict, llm_response: str, bridge=None,
                            _from_planner: bool = False) -> str:
    """
    Fetch and summarize a webpage using the Jina reader API.
    No API key required. Falls back to web_search if Jina fails.
    """
    from ..llm.contracts import ask_for_synthesis
    from ..core.abort import abort, UserAborted
    from ..io.status_broadcaster import status, StatusPhase
    import uuid as _uuid
    import requests as req

    url = _single_url(params.get("url", ""))
    if not url:
        return personality_say("need_browse_url")

    _task_id = f"browse_url:{_uuid.uuid4().hex[:8]}"
    if not _from_planner:
        abort.register_task(_task_id)
    status.set(StatusPhase.BROWSING, detail=url[:40], cursor_follows=False)

    try:
        if abort.is_aborted():
            raise UserAborted(abort.reason)
        return await _browse_url_body(params, llm_response, bridge, url=url)
    except UserAborted:
        if _from_planner:
            raise  # let planner see the abort, not a "Stopped." string
        try:
            return personality_say("stopped", default="Stopped.")
        except Exception:
            return "Stopped."
    finally:
        if not _from_planner:
            abort.unregister_task(_task_id)
            status.set(StatusPhase.IDLE)


class UnreadablePage(str):
    """The sentence to say when a page could not be read.

    A type rather than a phrase to match, because each personality words it
    differently and the planner still has to see a failed step.
    """


def _refused_status(reader_text: str) -> str:
    """The error status the reader got from the site, or "".

    The reader answers 200 even when the site refused it, and says so in its
    header. Only the header counts: the same words in a page are its content.
    """
    header, marker, _ = reader_text.partition("Markdown Content:")
    if not marker:
        return ""
    found = re.search(r"^Warning: Target URL returned error (\d{3})", header, re.M)
    return found.group(1) if found else ""


async def _browse_url_body(params: dict, llm_response: str, bridge, url: str) -> str:
    """Original browse_url body extracted for clean try/finally wrapping."""
    from ..llm.contracts import ask_for_synthesis
    from ..core.abort import abort, UserAborted
    from ..io.status_broadcaster import status, StatusPhase
    import requests as req

    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url

    jina_url = f"https://r.jina.ai/{url}"
    page_text = None

    try:
        response = req.get(
            jina_url,
            headers={"Accept": "text/plain"},
            timeout=15,
        )
        response.raise_for_status()
        page_text = response.text.strip()
        if len(page_text) > 4000:
            page_text = page_text[:4000] + "\n... (page truncated)"
        logger.info(f"[BROWSE] Fetched {len(page_text)} chars from {url}")
    except Exception as e:
        logger.warning(f"[BROWSE] Jina fetch failed for {url}: {e}")

    if page_text:
        refused = _refused_status(page_text)
        if refused:
            logger.warning(f"[BROWSE] The site returned {refused} for {url}")
            page_text = None

    if not page_text:
        return UnreadablePage(personality_say("page_unreadable"))

    if abort.is_aborted():
        raise UserAborted(abort.reason)
    status.set(StatusPhase.THINKING, detail="summarizing", cursor_follows=False)

    synthesis_prompt = (
        f"The user asked about this page: {url}\n\n"
        f"Here is the page content:\n\n{page_text}\n\n"
        f"Give a concise, natural spoken summary in 3-5 sentences. "
        f"Focus on the most important or interesting content. "
        f"Do not mention the URL or say 'according to the page' — just summarize naturally."
    )

    answer = await ask_for_synthesis(synthesis_prompt, max_tokens=150)

    if answer == "__LLM_UNAVAILABLE__":
        return f"Here's what I found: {page_text[:300]}..."

    return answer
