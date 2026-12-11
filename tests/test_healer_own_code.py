"""The self-healing loop must be able to repair a bug in the script's own text.

Live: a generated speed test crashed all four worker threads on `args=(i)` (not
a tuple). The loop ran three times and gave up, because
  - the error was filed as a wrong call to an outside service, so it probed a
    thread lock as if it were an SDK client;
  - the fixer was shown only the first 800 characters of the code and the first
    300 of the error, which hid both the bug and the `TypeError`, and it copied
    the cut-off text into a replacement that ended mid-string;
  - its "fix" deleted the whole `worker` function while `Thread(target=worker)`
    stayed.
"""
from __future__ import annotations

import asyncio

import pytest

from assistant.code_executor import retry, runner
from assistant.code_executor._utils import _needs_retry
from assistant.code_executor.run_kinds import ONLINE

# Long enough that an 800-character cut hides the bug at the bottom.
_PADDING = "# " + "reference notes about measuring throughput. " * 25 + "\n"
_BROKEN = (
    "import threading\n" + _PADDING +
    "def worker(idx):\n"
    "    pass\n"
    "threads = [threading.Thread(target=worker, args=(i)) for i in range(1)]\n"
    "for t in threads:\n"
    "    t.start()\n"
    "for t in threads:\n"
    "    t.join()\n"
    'print("0.0")\n'
)
# One thread: two crashing at once interleave their tracebacks, and the error
# text the test looks for is sometimes cut in half.
_BUG_LINE = "threads = [threading.Thread(target=worker, args=(i)) for i in range(1)]"
_FIX_LINE = "threads = [threading.Thread(target=worker, args=(i,)) for i in range(1)]"
_FIXED = _BROKEN.replace(_BUG_LINE, _FIX_LINE)


@pytest.fixture(scope="module")
def real_error(sandbox_runtime) -> str:
    """What the sandbox really returns for the broken script."""
    out = runner.run_script(_BROKEN, ONLINE, timeout=20)
    assert out.startswith("ERROR:"), out
    return out


def test_the_script_is_long_enough_for_the_old_cut_to_hide_the_bug():
    assert len(_BROKEN) > 800
    assert "args=(i)" not in _BROKEN[:800]


# ─── classification ─────────────────────────────────────────────────────────

def test_a_bug_in_the_scripts_own_function_call_is_not_an_sdk_error(real_error):
    diag = retry._classify_error(real_error)
    assert diag["category"] == "own_code", diag
    assert diag["needs_discovery"] is False


def test_a_name_error_is_the_scripts_own_bug():
    tb = ('Traceback (most recent call last):\n  File "x.py", line 2, in <module>\n'
          "NameError: name 'speed' is not defined")
    assert retry._classify_error(tb)["category"] == "own_code"


def test_an_sdk_wrong_argument_error_still_gets_discovery():
    """Non-regression: this is what discovery exists for."""
    tb = ('Traceback (most recent call last):\n  File "x.py", line 3, in <module>\n'
          "TypeError: Spotify.search() got an unexpected keyword argument 'foo'")
    diag = retry._classify_error(tb)
    assert diag["category"] == "api_endpoint"
    assert diag["needs_discovery"] is True


def test_own_code_is_not_saved_as_service_knowledge():
    from assistant import knowledge
    assert knowledge.is_structural_error("own_code") is False


# ─── what the fixer is shown ────────────────────────────────────────────────

def test_the_error_digest_keeps_the_exception_the_first_300_chars_lose(real_error):
    assert "TypeError" not in real_error[:300], "premise: the old cut dropped it"
    digest = retry._error_digest(real_error)
    assert "TypeError" in digest and "must be an iterable" in digest
    assert len(digest) <= 700


def test_the_fixer_is_shown_the_whole_script_and_the_real_error(real_error):
    seen = {}

    async def fake_llm(prompt, **kw):
        seen["prompt"] = prompt
        return f"<fix><old>{_BUG_LINE}</old><new>{_FIX_LINE}</new></fix>"

    asyncio.run(retry._plan_fix(
        "measure speed", _BROKEN, real_error,
        {"diagnosis": "x"}, None, None, "", "", fake_llm))

    assert "args=(i)" in seen["prompt"], "the bug was cut off"
    assert "TypeError" in seen["prompt"], "the real error was cut off"


# ─── a fix that deletes what is still used ──────────────────────────────────

def test_a_fix_that_deletes_a_still_used_function_is_refused():
    plan = ("<fix><old>def worker(idx):\n    pass\n</old><new></new></fix>")
    assert asyncio.run(retry._execute_fix_plan(_BROKEN, plan, None)) is None


def test_deleting_an_unused_helper_is_still_allowed():
    code = ("import sys, time\n"
            "def unused_helper_that_nothing_calls():\n    return 1\n"
            "started = time.perf_counter()\n"
            "elapsed = time.perf_counter() - started\n"
            "label = 'run'\n"
            "count = 3\n"
            "print(f'{label} finished in {elapsed:.3f} seconds')\n"
            "print(f'{count} items')\n"
            "sys.stdout.flush()\n")
    plan = ("<fix><old>def unused_helper_that_nothing_calls():\n"
            "    return 1\n</old><new></new></fix>")
    out = asyncio.run(retry._execute_fix_plan(code, plan, None))
    assert out is not None and "unused_helper" not in out


# ─── the loop's mechanics, end to end ───────────────────────────────────────

def test_the_broken_script_is_repaired_when_the_fix_is_applied(real_error):
    """Run -> classify -> plan -> apply -> run, with a model that answers
    correctly. Proves everything around the model passes the right things; it
    does not prove a real model will answer correctly."""
    async def fake_llm(prompt, **kw):
        # only answers correctly if it was actually shown the bug
        if "args=(i)" in prompt and "TypeError" in prompt:
            return f"<fix><old>{_BUG_LINE}</old><new>{_FIX_LINE}</new></fix>"
        return "<fix><old>nothing</old><new>nothing</new></fix>"

    diag = retry._classify_error(real_error)
    plan = asyncio.run(retry._plan_fix(
        "measure speed", _BROKEN, real_error, diag, None, None, "", "", fake_llm))
    fixed = asyncio.run(retry._execute_fix_plan(_BROKEN, plan, fake_llm))

    assert fixed == _FIXED
    result = runner.run_script(fixed, ONLINE, timeout=20)
    assert result == "0.0"
    assert _needs_retry(result) is False


# ─── the sanitiser that corrupted one-element tuples ────────────────────────

def test_the_oauth_sanitiser_leaves_one_element_tuples_alone():
    """`_sanitize_oauth_imports` tidied commas on EVERY script, turning
    `args=(i,)` into `args=(i)`. That is the bug the speed test died of, and the
    same pass undid the repair for it."""
    from assistant.code_executor._utils import _sanitize_oauth_imports
    code = ("t = threading.Thread(target=f, args=(i,))\n"
            "pair = (1,)\n"
            "d = dict(a=(2,), b=3)\n")
    assert _sanitize_oauth_imports(code) == code


def test_the_sanitiser_still_tidies_commas_after_it_removes_something():
    from assistant.code_executor._utils import _sanitize_oauth_imports
    from assistant import service_registry as sr
    cls = sorted(sr.ALL_BANNED_AUTH_CLASSES)[0]
    code = f"from somewhere import {cls}\nx = foo(1, 2,)\n"
    out = _sanitize_oauth_imports(code)
    assert cls not in out
    assert "foo(1, 2)" in out, out
