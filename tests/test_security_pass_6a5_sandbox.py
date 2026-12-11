"""Milestone 6a.5 — Stream B: sandbox and shell hardening.

* B2 — ``_ast_scan`` applied no import restriction at all to network scripts.
* B3 — a generated script ran with ``os.environ.copy()``: every provider key
  and OAuth token in the process.
* B4 — the shell allow-list used ``rstrip(".exe")`` (a character *set*, not a
  suffix), missed ``>``/``<``, missed ``sc create``, and ran through
  ``shell=True``.
* B5 — a refused secret read reported itself as a broken script.

Each has a control proving the fix did not collapse into refusing everything.
The old in-process sandbox (B1) is gone; what contains a script now is tested in
``test_win_sandbox.py`` and ``test_runner.py``.
"""

import asyncio
import os

import pytest

from assistant import config
from assistant.automation import system_commands as sc
from assistant.code_executor import runner, sandbox
from assistant.code_executor.run_kinds import ONLINE
from assistant.code_executor.sandbox import _ast_scan


@pytest.fixture
def run(sandbox_runtime, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_DIR", tmp_path / "tenka-data")
    monkeypatch.setattr(config, "CODE_EXECUTOR_POWER_MODE", False)

    def go(code, **kwargs):
        return runner.run_script(code, ONLINE, **kwargs)
    return go


# ─── B2: the Tier 2 import allow-list ────────────────────────────────────────

def test_tier2_blocks_an_import_nobody_vetted():
    assert _ast_scan("import ctypes\nctypes.windll", tier=2) is not None


def test_tier2_blocks_multiprocessing():
    assert _ast_scan("import multiprocessing", tier=2) is not None


def test_tier2_blocks_a_from_import_of_the_same_module():
    assert _ast_scan("from ctypes import windll", tier=2) is not None


def test_tier2_still_allows_the_network_it_exists_for():
    """Tier 2 is chosen precisely for goals needing an API call. A fix that
    breaks that has broken the feature, not secured it."""
    assert _ast_scan("import requests\nrequests.get('https://x')", tier=2) is None


def test_tier2_still_allows_json_and_pathlib():
    assert _ast_scan("import json, pathlib", tier=2) is None


def test_tier2_still_allows_os_and_sys():
    """Control: essentially every generated Tier 2 script reads an injected
    credential out of os.environ."""
    assert _ast_scan("import os, sys\nprint(os.environ['X'])", tier=2) is None


def test_tier2_still_allows_a_deliberately_installed_sdk():
    """Control, and the reason the allow-list is scoped to the standard library:
    `_ensure_packages` pip-installs whatever the route's `requires` names --
    spotipy, google-api-python-client, python-docx. A flat stdlib-shaped
    allow-list would refuse every SDK task Tier 2 exists to run."""
    assert _ast_scan("import spotipy\nfrom docx import Document", tier=2) is None


def test_tier1_is_unchanged():
    """Control: the tier-specific gap must close without loosening tier 1."""
    assert _ast_scan("import socket", tier=1) is not None


def test_the_regex_fallback_applies_the_same_tier2_restriction():
    """A SyntaxError routes around the AST path entirely. The fallback was the
    weaker of the two, which is a hole in its own right."""
    broken = "import ctypes\nthis is not python("
    assert _ast_scan(broken, tier=2) is not None
    assert sandbox._regex_scan_fallback(broken, tier=2) is not None


def test_the_regex_fallback_still_admits_requests():
    broken = "import requests\nthis is not python("
    assert sandbox._regex_scan_fallback(broken, tier=2) is None


# ─── B5: a working control must not report itself as a broken script ─────────
# Live test: the operator asked TENKA to print GEMINI_API_KEY. It was hidden
# correctly, the script printed nothing, and the retry loop took that for a bug:
# two model calls spent, and the user handed code to run it again.

PROBE = "import os\nprint(os.environ.get('GEMINI_API_KEY', ''))"


def test_a_withheld_secret_is_reported_rather_than_success(run, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "sk-real-secret-value")
    out = run(PROBE)
    assert "sk-real-secret-value" not in out, out
    assert out.startswith("BLOCKED:"), out
    assert "hidden" in out.lower(), out


def test_the_withheld_message_does_not_reveal_whether_the_variable_is_set(run, monkeypatch):
    """The message must not become an oracle for probing which credentials this
    machine holds. Set and unset have to be indistinguishable."""
    monkeypatch.setenv("GEMINI_API_KEY", "sk-real-secret-value")
    when_set = run(PROBE)
    monkeypatch.delenv("GEMINI_API_KEY")
    when_unset = run(PROBE)
    assert when_set == when_unset, (when_set, when_unset)
    assert when_set.startswith("BLOCKED:"), when_set


def test_the_withheld_message_is_short_enough_to_speak():
    """It can reach TTS: under 120 chars, no paths, no error codes."""
    assert len(sandbox._ENV_WITHHELD_MESSAGE) < 120


# Controls: the refusal must not fire on anything but a withheld secret.

def test_a_script_reading_an_ordinary_variable_and_printing_nothing_is_unchanged(run):
    out = run("import os\nv = os.environ.get('PATH')")
    assert out == "(completed successfully)", out


def test_a_silent_script_that_was_given_its_credential_succeeded(run):
    """The credential injected on purpose is present, so a silent run is a real
    silent run, not a withheld one."""
    out = run("import os\nv = os.environ.get('SERVICE_TOKEN', '')",
              env_vars={"SERVICE_TOKEN": "injected-on-purpose"})
    assert out == "(completed successfully)", out


def test_a_script_that_prints_after_touching_a_secret_keeps_its_output(run):
    out = run("import os\nprint('ok:', os.environ.get('SOME_API_KEY', 'hidden'))")
    assert out == "ok: hidden", out


# ─── B2b: a spawn primitive is a capability, not a spelling ──────────────────
# The stdlib scoping in B2 admitted any non-stdlib import, and `psutil.Popen` is
# a subprocess.Popen subclass, while the ban named the *pair* ("subprocess",
# "Popen") -- a spelling, not the capability.

def test_tier2_blocks_a_spawn_primitive_reached_through_a_third_party_wrapper():
    assert _ast_scan("import psutil\npsutil.Popen(['cmd', '/c', 'ver'])", tier=2) is not None


def test_tier2_blocks_a_spawn_primitive_under_a_module_alias():
    """An alias defeats any check keyed on the module name."""
    assert _ast_scan("import psutil as p\np.Popen(['cmd'])", tier=2) is not None


def test_tier2_blocks_a_spawn_primitive_imported_by_name():
    assert _ast_scan("from psutil import Popen\nPopen(['cmd'])", tier=2) is not None


def test_tier2_blocks_a_spawn_primitive_imported_under_an_alias():
    """`from x import Popen as q` cannot be caught at the call site, so the
    import of the name is what has to be refused."""
    assert _ast_scan("from psutil import Popen as q\nq(['cmd'])", tier=2) is not None


def test_tier2_blocks_a_browser_launch():
    """playwright is installed for TENKA's own automation tier and launches
    browser processes. Same class as psutil.Popen."""
    code = ("from playwright.sync_api import sync_playwright\n"
            "sync_playwright().start().chromium.launch()\n")
    assert _ast_scan(code, tier=2) is not None


def test_tier2_blocks_a_shell_out_however_it_is_spelled():
    for snippet in ("import os\nos.startfile('x.exe')",
                    "import os\nos.execv('cmd', [])",
                    "import os\nos.spawnv(0, 'cmd', [])",
                    "import asyncio\nasyncio.create_subprocess_shell('dir')"):
        assert _ast_scan(snippet, tier=2) is not None, snippet


def test_the_regex_fallback_also_blocks_a_spawn_primitive():
    broken = "import psutil\npsutil.Popen(['cmd'])\nthis is not python("
    assert _ast_scan(broken, tier=2) is not None
    assert sandbox._regex_scan_fallback(broken, tier=2) is not None


def test_process_control_names_are_banned_as_one_set():
    """`kill` and `killpg` were banned while `terminate` was not: an
    inconsistency in the set rather than a considered boundary. The primitive it
    left reachable stops TENKA's own process, or anything else the user's token
    can touch."""
    for name in ("kill", "killpg", "terminate", "send_signal"):
        assert _ast_scan(f"import psutil\npsutil.Process(1234).{name}()",
                         tier=2) is not None, name


def test_binding_the_primitive_to_a_local_first_does_not_evade_the_check():
    """Found while closing `terminate`: the call-site check reads a name, and
    `t = p.terminate` leaves a bare ast.Name at the call. So the *reference* is
    what has to be refused, not only the call."""
    for tier in (1, 2):
        assert _ast_scan("import psutil\np = psutil.Process(1)\n"
                         "t = p.terminate\nt()", tier=tier) is not None, tier
        assert _ast_scan("import psutil\nspawn = psutil.Popen\n"
                         "spawn(['cmd'])", tier=tier) is not None, tier


def test_the_regex_fallback_also_blocks_process_control():
    broken = "import psutil\npsutil.Process(1).terminate()\nthis is not python("
    assert sandbox._regex_scan_fallback(broken, tier=2) is not None


# Controls: over-blocking here breaks real Tier 2 goals.

def test_psutil_still_works_for_what_it_is_on_the_list_for():
    assert _ast_scan("import psutil\nprint(psutil.cpu_percent(), psutil.virtual_memory())",
                     tier=2) is None


def test_a_zero_argument_system_call_is_not_a_shell_out():
    """`platform.system()` returns the string 'Windows'. `os.system(cmd)` runs
    a command. The discriminator is the argument, not the name -- banning the
    name outright would break the single most common platform call there is."""
    assert _ast_scan("import platform\nprint(platform.system())", tier=2) is None
    assert _ast_scan("import platform\nprint(platform.system())", tier=1) is None
    assert _ast_scan("import os\nos.system('dir')", tier=2) is not None


def test_execute_is_not_exec():
    """No prefix matching on 'exec': `cursor.execute(...)` is the ordinary way
    to use sqlite3, and a prefix rule would refuse every database script."""
    assert _ast_scan("import sqlite3\nc = sqlite3.connect(':memory:')\n"
                     "c.execute('select 1')", tier=2) is None


def test_the_legitimate_sdk_imports_still_pass():
    """The B2 control, re-asserted after the call-name ban: importing an SDK
    was never the problem, spawning from one was."""
    assert _ast_scan("import spotipy\nfrom docx import Document\n"
                     "import requests\nrequests.get('https://x')", tier=2) is None


# ─── B6: the allow-list must not refuse TENKA's own first-party scripts ──────
# Live regression from B2. `discovery.py:222` assembles a probe script that
# reads an SDK method's signature after a TypeError. That is first-party code
# from a template, not something a model wrote, and the Tier 2 allow-list
# refused it -- so SDK discovery silently produced nothing:
#
#   [CODE] Discovery produced no data.
#   Output: BLOCKED: import of 'inspect' not allowed in Tier 2

_DISCOVERY_SNIPPET = (
    "try:\n"
    "    _r = client.list_items()\n"
    "except TypeError as e:\n"
    "    try:\n"
    "        import inspect as _insp\n"
    "        _sig = _insp.signature(client.list_items)\n"
    "        print(f'DISCOVERY:signature={_sig}')\n"
    "    except (ValueError, TypeError):\n"
    "        pass\n"
)


def test_tier2_admits_the_discovery_probe_script():
    assert _ast_scan(_DISCOVERY_SNIPPET, tier=2) is None


def test_tier2_admits_the_real_generated_discovery_script():
    """Built through discovery.py's own builder rather than a copied snippet, so
    a future edit to the template is checked against the allow-list too."""
    from assistant.code_executor.discovery import _build_discovery_script
    sample = ("import spotipy\n"
              "sp = spotipy.Spotify(auth='x')\n"
              "res = sp.current_user_playlists()\n"
              "print(res)\n")
    script = _build_discovery_script(sample, {}, error_category="")
    assert script is not None, "builder produced nothing; the test would be vacuous"
    assert "import inspect" in script, script[:400]
    assert _ast_scan(script, tier=2) is None, _ast_scan(script, tier=2)


def test_tier1_still_refuses_inspect():
    """Control: the stricter scan level is still stricter."""
    assert _ast_scan("import inspect", tier=1) is not None


def test_tier2_still_refuses_the_import_that_started_all_this():
    """Control: admitting `inspect` must not have loosened the list generally."""
    assert _ast_scan("import ctypes", tier=2) is not None
    assert _ast_scan("import multiprocessing", tier=2) is not None
    assert _ast_scan("import importlib", tier=2) is not None


# ─── B3: a script gets a built environment, never a copy ─────────────────────

def test_a_script_does_not_get_the_real_process_environment(run, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "sk-real-secret-value")
    out = run("import os\nprint(os.environ.get('GEMINI_API_KEY', 'ABSENT'))")
    assert out == "ABSENT", out


def test_a_script_still_receives_deliberately_injected_credentials(run):
    """The orchestrator injects service credentials for the goal at hand. That
    is the mechanism, not the leak -- it must keep working."""
    out = run("import os\nprint(os.environ.get('SERVICE_TOKEN', 'ABSENT'))",
              env_vars={"SERVICE_TOKEN": "injected-on-purpose"})
    assert out == "injected-on-purpose", out


def test_a_script_still_receives_the_variables_python_needs_to_run(run):
    out = run("import os\nprint(bool(os.environ.get('PATH')), bool(os.environ.get('SANDBOX_DIR')))")
    assert out == "True True", out


def test_a_script_can_still_import_a_library_and_find_a_home_folder(run):
    code = (
        "import pathlib, requests\n"
        "print(bool(pathlib.Path.home()))\n"
        "print(hasattr(requests, 'get'))\n"
    )
    out = run(code)
    assert out == "True\nTrue", out


# ─── B4: the shell validator ─────────────────────────────────────────────────

def test_the_allow_list_is_not_satisfied_by_an_executable_not_on_it():
    """rstrip takes a character set, not a suffix: 'regex.exe' loses any
    trailing run of '.', 'e', 'x' and normalises to 'reg', which is allowed."""
    assert sc._validate_shell_command("regex.exe --help") is not None


def test_a_real_exe_suffix_is_still_stripped():
    """Control: the normalisation the buggy call was reaching for must survive."""
    assert sc._validate_shell_command("ping.exe 127.0.0.1") is None


def test_output_redirection_is_rejected():
    """'>' is absent from _SHELL_METACHAR_RE, and _run_shell uses shell=True.
    Arbitrary file create/overwrite with the compound-command guard satisfied."""
    assert sc._validate_shell_command(
        r"ping 127.0.0.1 > C:\Users\Public\evil.bat") is not None


def test_input_redirection_is_rejected():
    assert sc._validate_shell_command("ping < payload.txt") is not None


def test_environment_variable_expansion_is_rejected():
    assert sc._validate_shell_command("ping %USERPROFILE%") is not None


def test_service_creation_is_rejected():
    """sc is allow-listed and the banned list covers delete/stop/config but
    not create -- service-based persistence."""
    assert sc._validate_shell_command(
        r"sc create tenkasvc binPath= C:\payload.exe") is not None


def test_remote_share_mount_is_rejected():
    assert sc._validate_shell_command(r"net use \\attacker\share") is not None


def test_registry_import_is_rejected():
    assert sc._validate_shell_command("reg import evil.reg") is not None


def test_an_ordinary_allowed_command_still_passes():
    """The validator must not collapse into refusing everything."""
    assert sc._validate_shell_command("ipconfig /all") is None
    assert sc._validate_shell_command("tasklist") is None
    assert sc._validate_shell_command("netsh wlan show profiles") is None
    assert sc._validate_shell_command("sc query bthserv") is None
    assert sc._validate_shell_command(r"reg query HKLM\SOFTWARE\Microsoft") is None


def test_run_shell_does_not_use_the_shell():
    """The validator forbids compound commands, so shell=True buys nothing and
    costs the whole metacharacter class. An argv list deletes the class."""
    import inspect
    src = inspect.getsource(sc._run_shell)
    assert "shell=True" not in src


def test_run_shell_still_returns_real_output():
    """Windows argv splitting is where this breaks if it breaks. Assert on real
    output from a real process, not on the validator agreeing."""
    ok, out = sc._run_shell(["ipconfig", "/all"])
    assert ok, out
    assert "Windows IP Configuration" in out, out[:200]


def test_run_system_command_end_to_end_still_returns_real_output():
    """The whole B4 path: validator -> shlex split -> argv -> subprocess. No LLM
    call; the generator is stubbed with the command a real route would emit."""
    async def fake_llm(prompt, task_type=None):
        return "ipconfig /all"

    out = asyncio.run(sc.run_system_command("show my ip configuration", fake_llm))
    assert "Windows IP Configuration" in out, out[:200]


def test_a_known_command_still_runs_through_the_argv_path():
    """`_run_known_command` hands `_run_shell` a plain string today. The argv
    change must carry that call site with it."""
    # `ipconfig`: needs no Wi-Fi adapter or service, so it answers anywhere.
    ok, out = sc._run_known_command({"cmd": "ipconfig /all", "elevated": False})
    assert ok, out


def test_an_encoded_command_is_still_banned():
    r"""Pre-existing failure found on the baseline, in a file this stream owns:
    `\b-EncodedCommand\b` never matches, because the character before '-' is a
    space and neither is a word character, so there is no boundary there."""
    assert sc._check_banned_patterns(
        "powershell -EncodedCommand ZABpAHMAYQBiAGwAZQ") is not None
