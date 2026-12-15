"""Thin per-machine CLI and 6-tool hosted Agent Stack MCP service."""

from __future__ import annotations

__version__ = "0.1.0"

TOOL_NAMES: tuple[str, ...] = (
    "stack_start_task",
    "stack_file_goal",
    "stack_prepare_pr",
    "stack_explain_failure",
    "stack_record_decision",
    "stack_audit_health",
)

__all__ = ["__version__", "TOOL_NAMES"]
