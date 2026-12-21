"""Every reason the add-on gives for "not public" is one TENKA knows.

`session.PUBLIC_REASONS` lets a reason through to the card only if it is in
the list; any other is shown as plain "not public". The add-on's reasons live
in its `src/background/public_check.js` (`NOT_PUBLIC_REASONS`). Two checks:

  - `ADDON_REASONS` below, a copy of the add-on's list, always runs;
  - the add-on's own file is read when a checkout is present
    (`WEBINTEL_ADDON_ROOT`, or a sibling `tenka-web-intelligence` folder), and
    the test is reported as skipped when it is not, never as passed.

The add-on holds the other half: `test/reasons.test.mjs` against
`test/tenka_reasons.mjs`, its mirror of this list. Change all three together.

Run with:  py -3.11 -m pytest tests/test_web_intelligence_reasons.py -v
"""
from __future__ import annotations

import os
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.automation.web_intelligence import session  # noqa: E402

#: The add-on's `NOT_PUBLIC_REASONS`, copied.
ADDON_REASONS = (
    "address not kept in full", "not a script or stylesheet",
    "no copy of it is held", "not a web address", "address has user info",
    "address has a query", "address has a long part",
    "address has a value in it", "local or private host",
    "loaded from a local or private address", "differs when fetched again",
    "the watch has ended", "host could not be resolved",
    "could not be fetched again",
)

_ADDON = pathlib.Path(os.environ.get(
    "WEBINTEL_ADDON_ROOT", _ROOT.parent / "tenka-web-intelligence"))
_CHECK = _ADDON / "src" / "background" / "public_check.js"


@pytest.mark.parametrize("reason", ADDON_REASONS)
def test_every_reason_the_add_on_gives_is_known(reason):
    assert reason in session.PUBLIC_REASONS


def test_the_lists_are_the_same_both_ways():
    assert set(ADDON_REASONS) == set(session.PUBLIC_REASONS)


@pytest.mark.parametrize("reason", ADDON_REASONS)
def test_a_known_reason_reaches_the_checked_result(reason):
    raw = {"fileName": "a.js", "type": "script", "line": 1, "column": 1,
           "snippet": "x", "scanWindow": "x", "public": False, "reason": reason}
    assert session._search_result(raw)["reason"] == reason


@pytest.mark.skipif(not _CHECK.exists(), reason=f"no add-on checkout at {_CHECK}")
def test_the_copy_is_the_add_on_s_own_list():
    source = _CHECK.read_text(encoding="utf-8")
    block = re.search(r"export const NOT_PUBLIC_REASONS = Object\.freeze\(\{(.*?)\}\);",
                      source, re.S)
    assert block, "no NOT_PUBLIC_REASONS in public_check.js"
    theirs = re.findall(r'^\s*[A-Z_]+:\s*"([^"]+)",?$', block.group(1), re.M)
    assert theirs, "parsed nothing"
    assert sorted(theirs) == sorted(ADDON_REASONS)
