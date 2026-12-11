"""
test_claude_md.py — Guards the development docs.

CLAUDE.md and ARCHITECTURE.md steer every development session, so these tests
notice when they go missing or rot.

Scope is deliberately narrow: presence, and the handful of facts that silently
go stale and then actively mislead (intent list, subpackage list, layering).
Prose is not asserted — a doc test that pins wording just forces docs to
describe whatever the test was written against, which is how the previous
version of this file ended up demanding a module layout that no longer existed.
"""

import os
import re

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(__file__))
CLAUDE_MD_PATH = os.path.join(REPO_ROOT, "CLAUDE.md")
ARCHITECTURE_MD_PATH = os.path.join(REPO_ROOT, "ARCHITECTURE.md")


@pytest.fixture
def claude_md():
    with open(CLAUDE_MD_PATH, "r", encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def architecture_md():
    with open(ARCHITECTURE_MD_PATH, "r", encoding="utf-8") as f:
        return f.read()


class TestDocsExist:
    def test_claude_md_exists(self):
        assert os.path.isfile(CLAUDE_MD_PATH), (
            "CLAUDE.md must exist at repo root."
        )

    def test_architecture_md_exists(self):
        assert os.path.isfile(ARCHITECTURE_MD_PATH), (
            "ARCHITECTURE.md must exist at repo root."
        )

    def test_docs_not_stubs(self):
        assert os.path.getsize(CLAUDE_MD_PATH) > 2000
        assert os.path.getsize(ARCHITECTURE_MD_PATH) > 5000


class TestTheRule:
    """THE-rule is the one non-negotiable. If it's not in CLAUDE.md, the doc is broken."""

    def test_claude_md_states_the_rule(self, claude_md):
        assert "No hardcoded app-specific rules" in claude_md

    def test_architecture_md_states_the_rule(self, architecture_md):
        assert "No hardcoded app-specific rules" in architecture_md


class TestIntentsInSync:
    """The intent list rots the moment an intent is added. Pin it to config.INTENTS."""

    @pytest.mark.parametrize("path, heading", [
        (".claude/rules/llm-and-intents.md", "## Intents"),
        ("ARCHITECTURE.md", "## 10. Intents"),
    ])
    def test_listed_intents_match_config(self, path, heading):
        from assistant.config import INTENTS

        with open(os.path.join(REPO_ROOT, path), encoding="utf-8") as f:
            text = f.read()
        # The list is the first fenced block after the heading.
        block = re.search(re.escape(heading) + r"\n.*?```\n(.*?)```", text, re.S)
        assert block, f"{path} must carry a fenced intent list under '{heading}'"

        documented = {t for t in re.split(r"[,\s]+", block.group(1)) if t}
        assert documented == set(INTENTS), (
            f"{path}: missing {sorted(set(INTENTS) - documented)}, "
            f"no longer exist {sorted(documented - set(INTENTS))}"
        )


class TestSubpackagesInSync:
    """The approved-subpackage contract is enforced by process rule; keep the doc honest."""

    def test_documented_subpackages_match_disk(self, claude_md):
        import assistant

        pkg_root = os.path.dirname(assistant.__file__)
        on_disk = {
            name for name in os.listdir(pkg_root)
            if os.path.isdir(os.path.join(pkg_root, name))
            and not name.startswith(("_", "."))
        }

        for pkg in on_disk:
            assert f"`{pkg}/`" in claude_md, (
                f"Subpackage '{pkg}/' exists on disk but is not documented in "
                f"CLAUDE.md's approved-subpackage list."
            )


class TestLayeringDocumented:
    def test_io_boundary_stated(self, claude_md):
        assert "io/" in claude_md
        assert "NEVER" in claude_md


class TestDocsAreTracked:
    """The docs were lost once while git ignored them."""

    def test_not_gitignored(self):
        with open(os.path.join(REPO_ROOT, ".gitignore"), encoding="utf-8") as f:
            ignore = f.read().splitlines()

        assert "CLAUDE.md" not in ignore
        assert "ARCHITECTURE.md" not in ignore


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
