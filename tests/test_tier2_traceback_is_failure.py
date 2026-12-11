"""A script that exits 0 with a traceback on stderr did not succeed.

Live: a speed test's four download threads all died on `args=(i)` (not a
tuple). The main thread went on, divided zero bytes by eight seconds, printed
"0.0" and exited 0. The sandbox returned that stdout, so "0.0 Mbps" was spoken
as a result, the retry loop never ran, and the script was cached as a template.
"""
from __future__ import annotations

import pytest

from assistant.code_executor import runner
from assistant.code_executor._utils import _needs_retry
from assistant.code_executor.run_kinds import ONLINE

pytestmark = pytest.mark.usefixtures("sandbox_runtime")


def _run(code: str) -> str:
    return runner.run_script(code, ONLINE, timeout=20)

# What the live script did, minimised: threads that crash, a main thread that
# prints a number anyway, exit code 0.
_CRASHING_THREADS = """\
import threading
def worker(idx):
    pass
threads = [threading.Thread(target=worker, args=(i)) for i in range(2)]
for t in threads:
    t.start()
for t in threads:
    t.join()
print("0.0")
"""


def test_crashed_threads_with_exit_0_are_reported_as_an_error():
    result = _run(_CRASHING_THREADS)
    assert result.startswith("ERROR:"), result
    assert "Traceback (most recent call last)" in result
    assert "TypeError" in result, "the real exception must reach the retry loop"


def test_that_error_is_what_triggers_the_self_healing_loop():
    result = _run(_CRASHING_THREADS)
    assert _needs_retry(result) is True


def test_a_clean_run_is_still_a_success():
    result = _run('print("12.3")')
    assert result == "12.3"


def test_a_warning_on_stderr_is_not_mistaken_for_a_crash():
    """Only a traceback counts. Scripts routinely warn and still succeed."""
    code = ('import sys, warnings\n'
            'warnings.warn("deprecated thing")\n'
            'print("ok", file=sys.stdout)\n')
    assert _run(code) == "ok"
