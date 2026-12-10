"""A step that was recovered hands the recovery's result to the steps that need it.

Live: reading a ticket page failed, a browser step recovered it and read
"Thu, 17 Dec | 12:15 PM", then the next step asked for "$step_1", got nothing,
and the model invented a date.

Run with:  py -3.11 -m pytest tests/test_recovered_step_output.py -v
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.actions.planner.planner import (  # noqa: E402
    Plan, PlanStep, _resolve_references,
)
from assistant.brain.plan_runner import _mark_origin_recovered  # noqa: E402


def _plan(recovery_status):
    failed = PlanStep(step_id=1, tool="browse_url", goal="read the page",
                      status="failed", output="That page won't load for me.")
    fix = PlanStep(step_id=3, tool="browser_action", goal="read it in a browser",
                   status=recovery_status, output="Thu, 17 Dec | 12:15 PM")
    plan = Plan(original_goal="when is the show", steps=[failed, fix])
    plan._recovery_origin = 1
    plan._recovery_step_ids = [3]
    _mark_origin_recovered(fix, plan)
    return plan


def test_a_reference_to_a_recovered_step_reads_the_recovery():
    plan = _plan("success")
    assert _resolve_references("from $step_1", plan) == "from Thu, 17 Dec | 12:15 PM"


def test_a_failed_recovery_hands_on_nothing():
    plan = _plan("failed")
    assert _resolve_references("from $step_1", plan) == "from $step_1"
