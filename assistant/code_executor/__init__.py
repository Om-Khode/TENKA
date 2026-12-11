"""
code_executor — Sandboxed Python code execution for TENKA.

Every generated script goes through `runner.run_script`, inside a Windows
sandbox, as one of three kinds of run (`run_kinds`): with the user's shared
folders, with the internet, or with neither. CODE_EXECUTOR_POWER_MODE=true
is the user's explicit choice to run without the sandbox.
"""

from .orchestrator import execute_code_task
from .routing import detect_service_from_packages, get_oauth_env_map
from ._utils import _needs_retry, _detect_app_not_running
from .retry import pop_pending_knowledge, _pending_knowledge_queue

GUI_HANDOFF_SIGNAL = "__NEEDS_GUI__"
PLANNER_ESCALATION_SIGNAL = "__ESCALATE_PLANNER__"
