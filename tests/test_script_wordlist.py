"""A word list for generated scripts: pinned, allowed, importable and advertised.

Run with:  py -3.11 -m pytest tests/test_script_wordlist.py -v
"""
from assistant.code_executor import packages, prompts, script_runtime


def test_wordlist_package_is_allowed_and_pinned_together():
    """Allowlist and pin file are separate lists; a script needs both.

    Allowed but unpinned: the router accepts it and the runtime never installs
    it, so the script fails on import. Pinned but not allowed: it is installed
    and the router refuses to ask for it.
    """
    assert "wordfreq" in packages.TIER2_ALLOWED_PACKAGES
    pins = script_runtime._pinned_packages()
    assert pins.get("wordfreq"), "wordfreq is not pinned"
    assert pins["wordfreq"].count(".") == 2, "pin must be an exact version"


def test_a_script_importing_the_wordlist_is_detected_as_needing_it():
    from assistant.code_executor.router_examples import _infer_requires

    code = "from wordfreq import iter_wordlist, zipf_frequency\n"
    assert _infer_requires(code) == ["wordfreq"]


def test_router_prompt_sends_letter_puzzles_to_the_wordlist():
    """Without the rule the router has no reason to ask for the package."""
    rules = prompts.get_router_system_prompt()
    assert "wordfreq" in rules
    assert "anagrams" in rules


def test_script_writer_is_told_how_to_filter_the_word_list():
    """The router prompt only picks the package; the script is written from the
    code-generation prompt. A rule that lives only in the router never reaches
    the code that needs it, and wordfreq's unfiltered list is full of junk
    ("empd", "midp", "lmpd") that a script then prints as words.
    """
    kinds = list(prompts._ENVIRONMENT)
    assert kinds, "walked no run kinds"
    for kind in kinds:
        prompt = prompts.code_gen_system_prompt(kind)
        assert "zipf_frequency" in prompt, f"no frequency filter for {kind!r}"
        assert ">= 2.5" in prompt
