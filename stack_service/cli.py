"""Thin per-machine ``agent-stack`` CLI.

Installed once per developer machine rather than copied into adopter
repositories. Delegates to the stack's canonical modules without duplicating
their business logic. Stdlib-only, Python >= 3.11.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import __version__
from ._paths import (
    audit_budget_script,
    cache_gc_script,
    ensure_continuity_importable,
    load_module,
    repo_root,
    validate_octo_script,
)


def _strip_remainder(rest: list[str]) -> list[str]:
    if rest and rest[0] == "--":
        return rest[1:]
    return rest


def _run_status(path: Path, *, warn_gb: float, min_free_gb: float, as_json: bool) -> int:
    root = repo_root()
    audit_mod = load_module("audit_startup_budget", audit_budget_script(root))
    budget_report = asdict(audit_mod.audit_local_dir(path))

    cache_report: dict[str, Any]
    cache_path = cache_gc_script(root)
    if cache_path.is_file():
        cache_mod = load_module("cache_gc", cache_path)
        cache_dir = cache_mod.drc.default_cache_dir().expanduser()
        cache_report = cache_mod.cache_status(
            cache_dir,
            warn_gb=warn_gb,
            min_free_gb=min_free_gb,
            days=3.0,
            use_gh=False,
        )
    else:
        cache_report = {"available": False, "note": "cache_gc script not bundled in this checkout"}

    payload = {
        "version": __version__,
        "path": str(path.resolve()),
        "startup_budget": budget_report,
        "local_cache": cache_report,
    }
    if as_json:
        print(json.dumps(payload, indent=2))
        return 0

    budget_state = "OVER BUDGET" if budget_report["over_budget"] else "OK"
    print(f"agent-stack status ({path.resolve().name})")
    print(
        f"  Startup budget: {budget_state} (~{budget_report['total_startup_tokens']} tokens: "
        f"CURRENT ~{budget_report['current_tokens']}, rules ~{budget_report['rules_tokens']}, "
        f"tasks {budget_report['task_files']})"
    )
    if budget_report["breaches"]:
        for breach in budget_report["breaches"]:
            print(f"    - {breach}")

    if cache_report.get("available", True) and "total_bytes" in cache_report:
        cache_mod = load_module("cache_gc", cache_gc_script(root))
        print(
            f"  Local cache:    {cache_mod.human_size(cache_report['total_bytes'])} total, "
            f"{cache_mod.human_size(cache_report['free_bytes'])} free, "
            f"{cache_report['sweepable_count']} item(s) safely sweepable "
            f"({cache_mod.human_size(cache_report['sweepable_bytes'])})"
        )
        for warning in cache_report.get("warnings") or []:
            print(f"    - WARNING: {warning}")
    else:
        print(f"  Local cache:    {cache_report.get('note', 'unavailable')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-stack",
        description="Thin per-machine CLI and 6-tool hosted Agent Stack MCP service.",
    )
    parser.add_argument("--version", action="version", version=f"agent-stack {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Inspect local startup budget and scratch cache health")
    p_status.add_argument("--path", type=Path, default=Path("."), help="Local repository path (default: .)")
    p_status.add_argument("--warn-gb", type=float, default=10.0, help="Warn when cache reaches this GB (default 10)")
    p_status.add_argument("--min-free-gb", type=float, default=10.0, help="Warn when free disk is below GB (default 10)")
    p_status.add_argument("--json", action="store_true", help="Emit structured JSON instead of plain text")

    p_sweep = sub.add_parser("sweep", help="Safely sweep idle scratch/worktree folders (dry-run without --yes)")
    p_sweep.add_argument("args", nargs=argparse.REMAINDER, help="Flags passed through to cache_gc gc")

    p_finish = sub.add_parser("finish", help="Remove a finished task scratch folder or worktree immediately")
    p_finish.add_argument("args", nargs=argparse.REMAINDER, help="Paths/flags passed through to cache_gc finish")

    p_budget = sub.add_parser("budget", help="Audit startup token budgets (local or adopters)")
    p_budget.add_argument("args", nargs=argparse.REMAINDER, help="Args passed through to audit_startup_budget.py")

    p_receipt = sub.add_parser("receipt", help="Run/record local verification receipts (continuity verify-receipt)")
    p_receipt.add_argument("args", nargs=argparse.REMAINDER, help="Args passed through to continuity verify-receipt")

    p_pr = sub.add_parser("pr-check", help="Check a pull-request description (continuity pr-check)")
    p_pr.add_argument("args", nargs=argparse.REMAINDER, help="Args passed through to continuity pr-check")

    p_octo = sub.add_parser("validate-octo", help="Run the live Octo validation suite")
    p_octo.add_argument("args", nargs=argparse.REMAINDER, help="Args passed through to validate_octo_live.py")

    p_mcp = sub.add_parser("mcp", help="Run the 6-tool Hosted Agent Stack MCP server")
    p_mcp.add_argument("--transport", choices=("stdio", "http"), default="stdio", help="Transport mode (default: stdio)")
    p_mcp.add_argument("--host", default="127.0.0.1", help="HTTP bind host (default: 127.0.0.1)")
    p_mcp.add_argument("--port", type=int, default=8765, help="HTTP bind port (default: 8765)")

    args = parser.parse_args(argv)
    root = repo_root()

    if args.command == "status":
        return _run_status(args.path, warn_gb=args.warn_gb, min_free_gb=args.min_free_gb, as_json=args.json)

    if args.command == "sweep":
        mod = load_module("cache_gc", cache_gc_script(root))
        return int(mod.main(["gc", *_strip_remainder(args.args)]))

    if args.command == "finish":
        mod = load_module("cache_gc", cache_gc_script(root))
        return int(mod.main(["finish", *_strip_remainder(args.args)]))

    if args.command == "budget":
        mod = load_module("audit_startup_budget", audit_budget_script(root))
        return int(mod.main(_strip_remainder(args.args)))

    if args.command == "receipt":
        ensure_continuity_importable(root)
        from continuity.cli import main as continuity_main

        return int(continuity_main(["verify-receipt", *_strip_remainder(args.args)]))

    if args.command == "pr-check":
        ensure_continuity_importable(root)
        from continuity.cli import main as continuity_main

        return int(continuity_main(["pr-check", *_strip_remainder(args.args)]))

    if args.command == "validate-octo":
        mod = load_module("validate_octo_live", validate_octo_script(root))
        return int(mod.main(_strip_remainder(args.args)))

    if args.command == "mcp":
        from .mcp_server import serve_http, serve_stdio

        if args.transport == "stdio":
            return serve_stdio()
        return serve_http(host=args.host, port=args.port)

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
