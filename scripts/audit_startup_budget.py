#!/usr/bin/env python3
"""Audit agent startup context budgets across local checkouts and adopters.

Measures ``checkpoints/CURRENT.md``, ``AGENTS.md`` + ``CLAUDE.md``, and flat
``tasks/`` file counts against configurable token and item limits so context
bloat is caught early rather than silently eating session budgets (#52, #64).

Usage:
    python3 scripts/audit_startup_budget.py local .
    python3 scripts/audit_startup_budget.py adopters --adopters-file adopters.json
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class BudgetThresholds:
    max_current_tokens: int = 1500
    max_rules_tokens: int = 3000
    max_total_startup_tokens: int = 5000
    max_task_files: int = 40


@dataclass
class RepoAudit:
    name: str
    current_bytes: int
    agents_bytes: int
    claude_bytes: int
    task_files: int
    open_issues: int | None = None
    current_tokens: int = 0
    rules_tokens: int = 0
    total_startup_tokens: int = 0
    over_budget: bool = False
    breaches: list[str] = field(default_factory=list)


def estimate_tokens(bytes_count: int) -> int:
    """Rough ~4-bytes-per-token estimate for Markdown startup files."""
    if bytes_count <= 0:
        return 0
    return max(1, round(bytes_count / 4))


def evaluate_snapshot(
    *,
    name: str,
    current_bytes: int,
    agents_bytes: int,
    claude_bytes: int,
    task_files: int,
    open_issues: int | None = None,
    thresholds: BudgetThresholds | None = None,
) -> RepoAudit:
    """Evaluate one repository's startup footprint against budget thresholds."""
    cfg = thresholds or BudgetThresholds()
    current_tokens = estimate_tokens(current_bytes)
    rules_tokens = estimate_tokens(agents_bytes + claude_bytes)
    total_tokens = current_tokens + rules_tokens

    breaches: list[str] = []
    if current_tokens > cfg.max_current_tokens:
        breaches.append(f"CURRENT.md ~{current_tokens} tokens (> {cfg.max_current_tokens})")
    if rules_tokens > cfg.max_rules_tokens:
        breaches.append(f"AGENTS+CLAUDE ~{rules_tokens} tokens (> {cfg.max_rules_tokens})")
    if total_tokens > cfg.max_total_startup_tokens:
        breaches.append(f"total startup ~{total_tokens} tokens (> {cfg.max_total_startup_tokens})")
    if task_files > cfg.max_task_files:
        breaches.append(f"tasks/ has {task_files} files (> {cfg.max_task_files})")

    return RepoAudit(
        name=name,
        current_bytes=current_bytes,
        agents_bytes=agents_bytes,
        claude_bytes=claude_bytes,
        task_files=task_files,
        open_issues=open_issues,
        current_tokens=current_tokens,
        rules_tokens=rules_tokens,
        total_startup_tokens=total_tokens,
        over_budget=bool(breaches),
        breaches=breaches,
    )


def audit_local_dir(path: Path, *, name: str | None = None, thresholds: BudgetThresholds | None = None) -> RepoAudit:
    """Inspect a local checkout directory without network access."""
    root = path.resolve()
    current_path = root / "checkpoints" / "CURRENT.md"
    agents_path = root / "AGENTS.md"
    claude_path = root / "CLAUDE.md"
    tasks_dir = root / "tasks"

    current_bytes = current_path.stat().st_size if current_path.is_file() else 0
    agents_bytes = agents_path.stat().st_size if agents_path.is_file() else 0
    claude_bytes = claude_path.stat().st_size if claude_path.is_file() else 0
    task_files = (
        sum(1 for p in tasks_dir.iterdir() if p.is_file() and p.suffix == ".md")
        if tasks_dir.is_dir()
        else 0
    )

    return evaluate_snapshot(
        name=name or root.name,
        current_bytes=current_bytes,
        agents_bytes=agents_bytes,
        claude_bytes=claude_bytes,
        task_files=task_files,
        thresholds=thresholds,
    )


def _gh_api_json(endpoint: str) -> Any:
    proc = subprocess.run(["gh", "api", endpoint], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return None


def audit_adopters(
    adopters_file: Path,
    *,
    thresholds: BudgetThresholds | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> list[RepoAudit]:
    """Audit every repository listed in ``adopters.json`` via GitHub API."""
    fetch = fetcher or _gh_api_json
    data = json.loads(adopters_file.read_text(encoding="utf-8"))
    repos = data.get("repositories") or []
    results: list[RepoAudit] = []

    for repo in repos:
        meta = fetch(f"repos/{repo}") or {}
        cur = fetch(f"repos/{repo}/contents/checkpoints/CURRENT.md")
        ag = fetch(f"repos/{repo}/contents/AGENTS.md")
        cl = fetch(f"repos/{repo}/contents/CLAUDE.md")
        tasks = fetch(f"repos/{repo}/contents/tasks")

        results.append(
            evaluate_snapshot(
                name=str(repo),
                current_bytes=int(cur.get("size") or 0) if isinstance(cur, dict) else 0,
                agents_bytes=int(ag.get("size") or 0) if isinstance(ag, dict) else 0,
                claude_bytes=int(cl.get("size") or 0) if isinstance(cl, dict) else 0,
                task_files=len(tasks) if isinstance(tasks, list) else 0,
                open_issues=meta.get("open_issues_count") if isinstance(meta, dict) else None,
                thresholds=thresholds,
            )
        )
    return results


def render_table(audits: list[RepoAudit]) -> str:
    """Format a clean human-readable startup budget report."""
    lines = [
        f"{'Repository':40s} | {'CURRENT':8s} | {'RULES':8s} | {'TOTAL':8s} | {'TASKS':5s} | {'STATUS':6s} | Notes",
        "-" * 112,
    ]
    for a in audits:
        status = "OVER" if a.over_budget else "OK"
        notes = "; ".join(a.breaches) if a.breaches else "within startup budget"
        lines.append(
            f"{a.name:40s} | ~{a.current_tokens:6d}t | ~{a.rules_tokens:6d}t | "
            f"~{a.total_startup_tokens:6d}t | {a.task_files:5d} | {status:6s} | {notes}"
        )
    over_count = sum(1 for a in audits if a.over_budget)
    lines.append("")
    lines.append(f"Summary: {len(audits)} audited, {over_count} over budget.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit agent startup token budgets across repos.")
    parser.add_argument("--json", action="store_true", help="Output JSON instead of a table")
    parser.add_argument("--strict", action="store_true", help="Exit 1 if any audited repo is over budget")
    parser.add_argument("--max-current", type=int, default=1500)
    parser.add_argument("--max-rules", type=int, default=3000)
    parser.add_argument("--max-total", type=int, default=5000)
    parser.add_argument("--max-tasks", type=int, default=40)

    sub = parser.add_subparsers(dest="cmd", required=True)
    p_local = sub.add_parser("local", help="Audit a local checkout directory")
    p_local.add_argument("path", type=Path, nargs="?", default=ROOT)

    p_adopters = sub.add_parser("adopters", help="Audit repositories listed in adopters.json via gh api")
    p_adopters.add_argument("--adopters-file", type=Path, default=ROOT / "adopters.json")

    args = parser.parse_args(argv)
    thresholds = BudgetThresholds(
        max_current_tokens=args.max_current,
        max_rules_tokens=args.max_rules,
        max_total_startup_tokens=args.max_total,
        max_task_files=args.max_tasks,
    )

    if args.cmd == "local":
        audits = [audit_local_dir(args.path, thresholds=thresholds)]
    else:
        audits = audit_adopters(args.adopters_file, thresholds=thresholds)

    if args.json:
        print(json.dumps({"thresholds": asdict(thresholds), "audits": [asdict(a) for a in audits]}, indent=2))
    else:
        print(render_table(audits))

    if args.strict and any(a.over_budget for a in audits):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
