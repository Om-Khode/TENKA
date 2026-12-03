"""A plan step can carry structured values, so a note is not re-parsed from a sentence.

The live failure: "write a note about india and then read it back" produced a
`create_note` step whose goal was a sentence, and `_extract_note_params`
re-parsed that sentence with regexes into a title of "Plan Note" and a body that
was the instruction itself ("Write a note about India"). On another run it
split on the word "content" and saved a fragment. The reply then described
content the file did not contain.

`executor.py` had already said the fix: the re-parse stays "until the planner
emits `title` and `content` as structured fields at plan time". So:

  S1  a plan step carries `parameters`, filtered to the keys its tool's
      manifest row declares -- the plan is model output, and a model that can
      name arbitrary keys can name `url` or `_planner_goal`
  S2  the executor lays them over the re-parse, so the planner's values win
  S3  a `$step_N` inside a value goes through the same fence as the goal
  S4  the note that lands on disk has the planner's title and body

Run with:  py -3.11 -m pytest tests/test_planner_structured_params.py -v
"""
import asyncio
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from assistant.actions.planner import planner as pl  # noqa: E402
from assistant.actions.planner.planner import Plan, PlanStep  # noqa: E402


def _generate(monkeypatch, steps):
    import assistant.memory as memory_mod

    async def _llm(*a, **k):
        return json.dumps(steps)

    monkeypatch.setattr(memory_mod, "build_recent_context", lambda **kw: "")
    return asyncio.run(pl._generate_plan("a goal", _llm))


# ─── S1 — what a plan may carry ──────────────────────────────────────────────

def test_a_declared_tool_keeps_its_structured_values(monkeypatch):
    plan = _generate(monkeypatch, [{
        "step_id": 1, "tool": "create_note", "goal": "save it",
        "parameters": {"title": "Trip", "content": "passport, charger"},
        "depends_on": [], "condition": None}])
    assert plan.steps[0].parameters == {
        "title": "Trip", "content": "passport, charger"}


def test_an_undeclared_key_is_dropped(monkeypatch):
    """The plan is model output. `url` and `_planner_goal` are things handlers
    read; a plan must not be able to set them by naming them."""
    plan = _generate(monkeypatch, [{
        "step_id": 1, "tool": "create_note", "goal": "save it",
        "parameters": {"title": "Trip", "url": "http://evil.example",
                       "_planner_goal": "x", "path": "C:/Windows"},
        "depends_on": [], "condition": None}])
    assert plan.steps[0].parameters == {"title": "Trip"}


def test_a_tool_that_declares_nothing_accepts_nothing(monkeypatch):
    plan = _generate(monkeypatch, [{
        "step_id": 1, "tool": "code_executor", "goal": "do it",
        "parameters": {"title": "x", "goal": "something else"},
        "depends_on": [], "condition": None}])
    assert plan.steps[0].parameters == {}


@pytest.mark.parametrize("bad", [
    {"title": ["a", "b"]}, {"title": {"nested": "x"}}, {"title": 7},
    {"title": ""}, {"title": "   "}, "not a dict", None, [],
])
def test_a_value_that_is_not_text_is_dropped(monkeypatch, bad):
    plan = _generate(monkeypatch, [{
        "step_id": 1, "tool": "create_note", "goal": "save it",
        "parameters": bad, "depends_on": [], "condition": None}])
    assert plan.steps[0].parameters == {}


def test_a_huge_value_is_capped(monkeypatch):
    plan = _generate(monkeypatch, [{
        "step_id": 1, "tool": "create_note", "goal": "save it",
        "parameters": {"content": "x" * 50_000},
        "depends_on": [], "condition": None}])
    assert len(plan.steps[0].parameters["content"]) == pl._MAX_STRUCTURED_PARAM_CHARS


def test_a_plan_without_parameters_is_unchanged(monkeypatch):
    """The permitted path: every existing plan omits the field."""
    plan = _generate(monkeypatch, [{
        "step_id": 1, "tool": "create_note", "goal": "save it",
        "depends_on": [], "condition": None}])
    assert plan is not None and plan.steps[0].parameters == {}


# ─── S2 + S4 — through the executor, onto the disk ───────────────────────────

async def _run_note_step(monkeypatch, tmp_path, step, plan_steps=()):
    """Drive the real executor with `execute` replaced by the real
    `create_note` handler writing into a temp folder, so what is asserted is
    the file, not the params dict."""
    import assistant.actions as actions_mod
    from assistant import config
    from assistant.actions.planner.executor import execute_step
    from assistant.actions.simple import handle_create_note

    seen = {}

    async def _execute(intent, params, llm_response, **kw):
        seen["params"] = params
        return handle_create_note(params, llm_response)

    monkeypatch.setattr(actions_mod, "execute", _execute)
    monkeypatch.setattr(config, "NOTES_DIR", tmp_path / "Notes")

    plan = Plan(original_goal="g", steps=[*plan_steps, step])
    await execute_step(step, plan, llm_func=None)
    return seen, plan


@pytest.mark.asyncio
async def test_the_planners_title_and_body_reach_the_file(monkeypatch, tmp_path):
    step = PlanStep(
        step_id=1, tool="create_note", goal="Write a note about volcanoes",
        parameters={"title": "Volcanoes",
                    "content": "Mountains that vent molten rock."})
    seen, _ = await _run_note_step(monkeypatch, tmp_path, step)

    assert step.status == "success", step.error
    written = tmp_path / "Notes" / "Volcanoes.txt"
    assert written.read_text(encoding="utf-8") == "Mountains that vent molten rock."
    assert not (tmp_path / "Notes" / "Plan Note.txt").exists()


@pytest.mark.asyncio
async def test_a_step_without_parameters_still_falls_back_to_the_reparse(
        monkeypatch, tmp_path):
    """The old path stays for a plan whose model ignored the new field."""
    step = PlanStep(step_id=1, tool="create_note",
                    goal="title 'Errands' and content 'milk and eggs'")
    seen, _ = await _run_note_step(monkeypatch, tmp_path, step)
    assert seen["params"]["title"] == "Errands"
    assert seen["params"]["content"] == "milk and eggs"


# ─── S3 — a reference inside a value is fenced like one in the goal ──────────

@pytest.mark.asyncio
async def test_a_step_reference_inside_content_is_resolved(monkeypatch, tmp_path):
    """Saving a prior step's output as a note is the feature whether the model
    wrote the reference in the goal or in `parameters.content`. `create_note` is
    a local sink, so the same function inlines it."""
    done = PlanStep(step_id=1, tool="web_search", goal="x", status="success",
                    output="the answer is 42")
    step = PlanStep(step_id=2, tool="create_note", goal="save the result",
                    parameters={"title": "Result", "content": "Found: $step_1"})
    seen, _ = await _run_note_step(monkeypatch, tmp_path, step, [done])

    assert "$step_1" not in seen["params"]["content"]
    assert "the answer is 42" in seen["params"]["content"]


@pytest.mark.asyncio
async def test_a_value_resolves_through_the_same_function_as_the_goal(
        monkeypatch, tmp_path):
    """Pinned by interception, not by outcome: if a value were resolved by some
    second implementation, it would pass the test above and bypass the fence the
    day a tool's row changed."""
    done = PlanStep(step_id=1, tool="web_search", goal="x", status="success",
                    output="data")
    step = PlanStep(step_id=2, tool="create_note", goal="save it",
                    parameters={"content": "see $step_1"})

    calls = []
    real = pl._split_references

    def _spy(text, plan, tool):
        calls.append((text, tool))
        return real(text, plan, tool)

    # `execute_step` does `from .planner import _split_references` on every
    # call, so the attribute on the planner module is where it looks.
    monkeypatch.setattr(pl, "_split_references", _spy)
    await _run_note_step(monkeypatch, tmp_path, step, [done])

    assert ("see $step_1", "create_note") in calls


# ─── the prompt ──────────────────────────────────────────────────────────────

def test_the_prompt_teaches_parameters_without_a_test_case_in_it():
    """Prompt examples must not match test cases -- matching examples make
    tests prove nothing."""
    prompt = pl._PLAN_SYSTEM_PROMPT.format(tool_descriptions="t", region_hint="")
    assert '"parameters"' in prompt
    for word in ("india", "volcanoes"):
        assert word not in prompt.lower()


# ─── THE rule: the prompt is generated from the manifest, not written per tool ─

def test_rule_19_names_no_tool():
    """The rule teaches the mechanism. A tool's own guidance lives on its
    manifest row, so adding a tool never means editing prompt prose."""
    prompt = pl._PLAN_SYSTEM_PROMPT.format(tool_descriptions="", region_hint="")
    rule_19 = prompt[prompt.index("19."):prompt.index("Respond ONLY")]
    named = [t for t in pl.TOOL_MANIFEST if t in rule_19]
    assert not named, f"rule 19 names tool(s) {named}; that guidance belongs in the manifest"


def test_a_tools_parameters_and_hints_are_listed_from_its_row():
    listing = pl._render_tool_descriptions()
    line = next(l for l in listing.splitlines() if "create_note:" in l)
    assert "Parameters:" in line
    for key, hint in pl.TOOL_MANIFEST["create_note"]["structured_params"].items():
        assert f"{key} ({hint})" in line


def test_a_tool_with_no_declared_parameters_lists_none():
    listing = pl._render_tool_descriptions()
    line = next(l for l in listing.splitlines() if "web_search:" in l)
    assert "Parameters:" not in line


def test_a_new_row_alone_teaches_the_tool_and_filters_its_values(monkeypatch):
    """The test for the claim: a tool added with a manifest row and nothing else
    is described to the planner, and a plan's values for it are accepted and
    filtered -- with no change to the prompt text or to any function."""
    monkeypatch.setitem(pl.TOOL_MANIFEST, "zz_new_tool", {
        "description": "Do a new thing.",
        "param_key": "goal", "context_key": None, "inline_refs": True,
        "sink": pl.SINK_LOCAL, "interactive": False,
        "structured_params": {"alpha": "the first value"},
    })

    line = next(l for l in pl._render_tool_descriptions().splitlines()
                if "zz_new_tool:" in l)
    assert "alpha (the first value)" in line
    assert pl._structured_params(
        "zz_new_tool", {"alpha": "v", "beta": "nope"}) == {"alpha": "v"}


def test_both_planning_prompts_use_the_one_renderer():
    """The recovery planner builds its tool list too. Two hand-rolled copies is
    how one of them stops listing a tool's parameters."""
    import inspect

    assert "tool_desc_parts" not in inspect.getsource(pl)
    assert inspect.getsource(pl).count(
        "tool_descriptions = _render_tool_descriptions()") == 2
