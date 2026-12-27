"""The high-level workflow tools for the Hosted Agent Stack MCP service.

1. ``stack_start_task``
2. ``stack_file_goal``
3. ``stack_prepare_pr``
4. ``stack_explain_failure``
5. ``stack_record_decision``
6. ``stack_audit_health``
7. ``stack_get_governance_and_scope``
8. ``stack_octo_request``
9. ``stack_coordinate_task``

Stdlib-only, Python >= 3.11. Every output and error passes through
``redact_secrets`` so workspace keys or bearer tokens are never exposed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

from ._paths import (
    audit_budget_script,
    cache_gc_script,
    ensure_continuity_importable,
    load_module,
    repo_root,
    validate_octo_script,
)
from .coordination import TOOL_DEFINITION as COORDINATION_TOOL, stack_coordinate_task
from .project_context import READ_OK, Memory, excerpt as _truncate_text, github_context, scoped_memory
from .studio_kit import match_studio_kit_rules, workflow_routes
from .workspace_store import WorkspaceError, normalize_repo

# Transient runner/network patterns for ``stack_explain_failure``.
_TRANSIENT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("timeout", r"\b(?:timed\s*out|timeout|etimedout)\b"),
    ("HTTP gateway/service error", r"\b(?:502|503|504|service unavailable|bad gateway|gateway time-?out)\b"),
    ("rate limit", r"\b(?:rate\s*limit|too many requests|429)\b"),
    ("out of memory", r"\b(?:out of memory|oom(?:-?kill(?:ed)?)?|cannot allocate memory)\b"),
    ("runner lost or canceled", r"\b(?:runner (?:lost|shutdown|terminated)|cancell?ed|job was cancelled?)\b"),
    ("temporary network reset", r"\b(?:connection reset|econnreset|temporary failure in name resolution)\b"),
)

# Code/test/check failure patterns caused by the change itself.
_CHANGE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("test or assertion failure", r"\b(?:assertionerror|assert\b|failed\s+\d+|fail:|test\w*\s+failed)\b"),
    ("lint or static-type error", r"\b(?:ruff|mypy|eslint|tsc\s|flake8|syntaxerror|importerror|typeerror|nameerror)\b"),
    ("PR description or shape gate", r"\b(?:missing section|template text left unfilled|open with the problem|pr-check)\b"),
    ("stack pin or policy gate", r"\b(?:stale prose pin|prose_pin|check_pins|reserved_namespace|validate_content_system)\b"),
    ("startup budget or size limit", r"\b(?:budget|exceeded|too large|over limit)\b"),
)

_FAILURE_CONCLUSIONS = frozenset({"failure", "failed", "timed_out", "action_required", "startup_failure"})
_HICCUP_CONCLUSIONS = frozenset({"timed_out", "cancelled", "canceled"})
_PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})


def redact_secrets(value: Any, extra_secrets: tuple[str, ...] = ()) -> Any:
    """Recursively mask any sensitive token in structured responses or errors."""
    candidates = [s for s in extra_secrets if s]
    for env_name in (
        "OCTO_SANDBOX_WS_KEY",
        "OCTO_STACK_WS_KEY",
        "OCTO_WS_KEY",
        "AGENT_STACK_MCP_TOKEN",
        "COMMAND_CENTER_PUBLISH_TOKEN",
        "COMMAND_CENTER_PUBLISH_TOKENS",
        "PUBLISH_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
    ):
        val = os.environ.get(env_name, "")
        if val:
            candidates.append(val)

    if isinstance(value, str):
        masked = value
        for secret in candidates:
            masked = masked.replace(secret, "[REDACTED]")
        masked = re.sub(r"\bocto_(?:live|test)_(?:ws|acc)_[A-Za-z0-9_-]{8,}\b", "[REDACTED_OCTO_KEY]", masked)
        masked = re.sub(r"\bocto_vault_[A-Za-z0-9_-]{8,}\b", "[REDACTED_VAULT_TOKEN]", masked)
        masked = re.sub(r"\bacs_(?:sess|lease)_[A-Za-z0-9_-]{8,}\b", "[REDACTED_ACS_TOKEN]", masked)
        masked = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,})\b", "[REDACTED_GH_TOKEN]", masked)
        masked = re.sub(r"((?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]{12,}", r"\1[REDACTED]", masked)
        return masked
    if isinstance(value, list):
        return [redact_secrets(item, extra_secrets) for item in value]
    if isinstance(value, tuple):
        return [redact_secrets(item, extra_secrets) for item in value]
    if isinstance(value, dict):
        return {str(k): redact_secrets(v, extra_secrets) for k, v in value.items()}
    return value


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, round(len(text.encode("utf-8")) / 4))


def _cypher_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _run_gh_json(args: list[str], *, input_data: dict[str, Any] | None = None) -> tuple[bool, Any, str]:
    """Run ``gh`` CLI cleanly, returning ``(ok, parsed_json, error_text)``."""
    cmd = ["gh", *args]
    stdin_text = json.dumps(input_data) if input_data is not None else None
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except FileNotFoundError:
        return False, None, "GitHub CLI (gh) is not installed on this machine"
    except subprocess.TimeoutExpired:
        return False, None, "GitHub request timed out"

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"gh exited {proc.returncode}").strip()
        return False, None, err
    try:
        return True, json.loads(proc.stdout) if proc.stdout.strip() else {}, ""
    except ValueError:
        return True, {"raw": proc.stdout.strip()}, ""


class _NoGitHubRedirect(urllib.request.HTTPRedirectHandler):
    """Do not forward project credentials or follow a repository move outside the authorized slug."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _fetch_github_api_json(path: str, token: str) -> tuple[bool, Any, str]:
    """Fetch JSON from GitHub REST API using a caller's token (never logged)."""
    clean_path = path.lstrip("/")
    req = urllib.request.Request(
        f"https://api.github.com/{clean_path}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "agent-stack-mcp",
        },
        method="GET",
    )
    try:
        with urllib.request.build_opener(_NoGitHubRedirect()).open(req, timeout=5) as resp:
            limit = 320 * 1024
            raw = resp.read(limit + 1)
            if len(raw) > limit:
                return False, None, "GitHub response too large"
            return True, json.loads(raw), ""
    except urllib.error.HTTPError as exc:
        return False, None, f"GitHub API returned {exc.code}"
    except (OSError, ValueError):
        return False, None, "GitHub request failed"


def _resolve_octo_client(
    octo_client: Any | None = None,
    *,
    env_file: Path | None = None,
    octo_key_override: str | None = None,
    allow_server_octo: bool = True,
) -> tuple[Any | None, str | None, str | None]:
    """Return ``(client, workspace_id, note)`` without failing if offline."""
    if octo_client is not None:
        try:
            caps = octo_client.request("GET", "/capabilities")
        except Exception as exc:
            return None, None, redact_secrets(str(exc))
        if caps.status != 200 or not isinstance(caps.data, dict):
            return None, None, f"Octo capabilities check failed ({caps.status})"
        ws_id = str((caps.data.get("token") or {}).get("workspaceId") or "")
        if not ws_id:
            return None, None, "Octo token did not advertise a workspaceId"
        return octo_client, ws_id, None

    override_key = (octo_key_override or "").strip()
    if not allow_server_octo and not override_key:
        return None, None, "Per-project Octo ledger locked"

    root = repo_root()
    mod = load_module("validate_octo_live", validate_octo_script(root))
    if override_key:
        base = os.environ.get("OCTO_URL") or mod.DEFAULT_BASE
        client = mod.OctoClient(override_key, base=base, timeout=12)
    else:
        try:
            base, key = mod.load_env_config(env_file)
        except RuntimeError as exc:
            return None, None, str(exc)
        client = mod.OctoClient(key, base=base, timeout=12)

    try:
        caps = client.request("GET", "/capabilities")
    except Exception as exc:
        return None, None, redact_secrets(str(exc), (override_key,))
    if caps.status != 200 or not isinstance(caps.data, dict):
        return None, None, f"Octo capabilities check returned {caps.status}"
    ws_id = str((caps.data.get("token") or {}).get("workspaceId") or "")
    if not ws_id:
        return None, None, "Octo workspaceId missing from capabilities response"
    return client, ws_id, None


def _emit_phoenix_trace(client: Any, ws_id: str, span_name: str, attrs: dict[str, Any]) -> bool:
    """Best-effort OTLP span emit to Octo Phoenix."""
    if not getattr(client, "key", ""):
        return False
    try:
        otlp_path = repo_root() / "scripts" / "otlp.py"
        if not otlp_path.is_file():
            return False
        otlp_mod = load_module("otlp", otlp_path)
        phoenix = otlp_mod.Phoenix(client.key, base=client.base, service="agent-stack-mcp")
        span = otlp_mod.Span(span_name, attrs)
        span.end(None)
        phoenix.send([span])
        return True
    except Exception:
        return False


def _is_session(access: dict[str, Any]) -> bool:
    return bool(access.get("workspace_session") or (access.get("github_user") and access.get("_workspace_store")))


def _request_repo(args: dict[str, Any], access: dict[str, Any]) -> str:
    """A header-bound caller cannot change projects through the tool arguments."""
    bound = access.get("github_repo")
    try:
        repo = normalize_repo(args.get("repo") or bound or "")
        if len(repo) > 160:
            raise ValueError("Repository slug is too long")
        if bound and normalize_repo(bound) != repo:
            raise PermissionError("Repository differs from the authorized GitHub project")
        return repo
    except WorkspaceError as exc:
        raise ValueError(str(exc)) from None


def _fit_startup_budget(result: dict[str, Any], max_tokens: int) -> None:
    """Trim long text before dropping the last result. Include envelope fields in the estimate."""
    result.update(max_tokens=max_tokens, estimated_tokens=max_tokens, within_budget=True, trace_sent=False)
    kit = result["studio_kit"]
    while len(json.dumps(result).encode("utf-8")) > max_tokens * 4:
        editorial = result.get("editorial", {})
        longest = max(("facts", "sources", "guidance"), key=lambda k: len(editorial.get(k, [])))
        if "routes" in result and max_tokens < 500:
            result.pop("routes")
        elif len(editorial.get(longest, [])) > 1:
            editorial[longest].pop()
        elif len(kit.get("references", [])) > 1:
            kit["references"].pop()
        elif len(kit["resources"]) > 1:
            kit["resources"].pop()
        elif len(result["affected_tasks"]) > 1:
            result["affected_tasks"].pop()
        elif len(result["decisions"]) > 1:
            result["decisions"].pop()
        elif len(kit["matched_rules"]) > 1:
            kit["matched_rules"].pop()
        elif result["issue"] and len(result["issue"]["body_excerpt"]) > 100:
            result["issue"]["body_excerpt"] = _truncate_text(result["issue"]["body_excerpt"], 100)
        elif len(result["pcm_current"] or "") > 140:
            result["pcm_current"] = _truncate_text(result["pcm_current"], 140)
        elif len(result["project_goal"] or "") > 140:
            result["project_goal"] = _truncate_text(result["project_goal"], 140)
        elif result["decisions"] and len(result["decisions"][0]["excerpt"]) > 90:
            result["decisions"][0]["excerpt"] = _truncate_text(result["decisions"][0]["excerpt"], 90)
        elif kit["resources"]:
            kit["resources"].pop()
        elif kit.get("references"):
            kit["references"].pop()
        elif kit["matched_rules"]:
            kit["matched_rules"].pop()
        elif result["issue"] and (result["issue"]["labels"] or result["issue"]["body_excerpt"]):
            result["issue"].update(labels=[], body_excerpt="")
        elif result["decisions"] and result["decisions"][0]["excerpt"]:
            result["decisions"][0]["excerpt"] = ""
        elif result["affected_tasks"]:
            result["affected_tasks"].pop()
        elif result["decisions"]:
            result["decisions"].pop()
        elif "editorial" in result:
            result.pop("editorial")
        else:
            break
    result["estimated_tokens"] = _estimate_tokens(json.dumps(result))
    result["within_budget"] = result["estimated_tokens"] <= max_tokens


def stack_start_task(
    args: dict[str, Any],
    *,
    octo_client: Any | None = None,
    gh_runner: Callable[..., tuple[bool, Any, str]] | None = None,
    access: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return compact GitHub and development-memory context under the caller's live project scope."""
    ctx = access or {}
    repo = _request_repo(args, ctx)
    session = _is_session(ctx)
    role = str(ctx.get("role") or "owner")
    publish_unlocked = bool(ctx.get("publish_unlocked", role in {"owner", "local"}))
    if session:
        handle, _, broker, repo, live = _resolve_access_for_repo(args, ctx)
        role = live["role"]
        publish_unlocked = live["permissions"]["publisher"]

    issue_number = args.get("issue_number")
    if issue_number is not None and (type(issue_number) is not int or not 1 <= issue_number <= 2**31 - 1):
        raise ValueError("Issue number must be a positive integer")
    collection = str(args.get("collection") or "").strip()
    namespace = str(args.get("graph_namespace") or "").strip()
    max_tokens = max(200, min(4000, int(args.get("max_tokens") or 1200)))
    github_token = str(ctx.get("github_token") or "").strip()
    octo_key = str(ctx.get("octo_key") or "").strip()
    hints = (github_token, octo_key)
    warnings: list[str] = []

    # Never let a hosted caller fall through to the server's ambient gh credentials.
    fetch = None
    if github_token:
        fetch = lambda path: _fetch_github_api_json(path, github_token)
    elif not session and (gh_runner is not None or access is None or role == "local"):
        fetch = lambda path: (gh_runner or _run_gh_json)(["api", path])
    revision = str(args.get("revision") or "").strip()
    github = github_context(repo, issue_number, fetch, include_files=bool(github_token), revision=revision,
                            redact=lambda text: redact_secrets(text, hints))
    if revision:
        github["context_revision"] = revision
    statuses = github["source_status"]
    if issue_number is not None and statuses["issue"] != "ok":
        warnings.append(f"GitHub issue lookup skipped ({statuses['issue']})")

    query = str(args.get("query") or "").strip()
    memory_query = redact_secrets(query[:1200], hints) if query else (
        f"decisions for {repo}" + (f" issue {issue_number}" if issue_number else "")
    )
    if session and not github_token:
        statuses["github_auth"] = "reconnect_required"
        warnings.append("GitHub context unavailable. A current GitHub sign-in linked to this coding app is required.")
    issue = github["issue"]
    if not query and issue:
        query = f"{issue['title']} {issue['body_excerpt'][:240]}".strip()
    query = redact_secrets(query[:1200] or f"active decisions and constraints for {repo}", hints)
    client = ws_id = None
    if session:
        memory = scoped_memory(
            handle, broker, repo, live, memory_query, collection=collection, namespace=namespace,
            repo_spelling=str(args.get("repo") or ctx.get("github_repo") or ""),
        )
        if memory.decisions_status == "denied":
            warnings.append("Per-project Octo ledger locked by the current project scope")
        elif memory.decisions_status == "unconfigured":
            warnings.append("No Octo development binding for this project")
    else:
        memory = Memory(collection or "dev_memory", namespace or "dev_decisions")
        allow_server_octo = bool(ctx.get("allow_server_octo", role in {"local", "owner"}))
        client, ws_id, note = _resolve_octo_client(
            octo_client, octo_key_override=octo_key or None, allow_server_octo=allow_server_octo,
        )
        if client is not None and ws_id:
            def post(path: str, body: dict[str, Any]) -> tuple[int, Any]:
                reply = client.request("POST", path, body=body)
                return reply.status, reply.data

            memory.read(repo, query, ws_id, post)
        else:
            state = "denied" if not allow_server_octo and not octo_key else "unavailable"
            memory.decisions_status = memory.graph_status = state
            if note:
                warnings.append(f"Octo memory offline: {note}")

    statuses.update(decisions=memory.decisions_status, affected_tasks=memory.graph_status)
    if (session or ws_id) and memory.decisions_status == "unavailable":
        warnings.append(f"Octo {memory.collection or 'memory'} query skipped (unavailable)")
    if (session or ws_id) and memory.graph_status == "unavailable":
        warnings.append("Octo dependency graph unavailable")
    studio_kit = match_studio_kit_rules(query, base_dir=ctx.get("studio_kit_dir"))
    routes = workflow_routes(query, studio_kit)
    from .editorial import editorial_context
    editorial = editorial_context(repo, query, live=live if session else None)
    if editorial is not None:
        statuses["editorial"] = editorial["status"]
        if editorial["status"] not in READ_OK:
            warnings.append("Editorial sources unavailable. Do not invent project facts or publish.")
    if routes.get("design") == "unavailable":
        warnings.append("Studio UX guide or rules unavailable. No brand verification.")
    ledger_unlocked = memory.decisions_status in READ_OK if session else memory.connected
    result = {
        "repo": repo,
        **github,
        "collection": memory.collection,
        "graph_namespace": memory.namespace,
        "decisions": memory.decisions,
        "affected_tasks": memory.affected_tasks,
        "studio_kit": studio_kit,
        "routes": routes,
        **({"editorial": editorial} if editorial is not None else {}),
        "harness_access": {
            "role": role,
            "acs": "unlocked",
            "studio_kit": "unlocked" if studio_kit["available"] else "unavailable",
            "octo_ledger": "unlocked" if ledger_unlocked else f"locked ({memory.decisions_status})",
            "publishing": "unlocked" if publish_unlocked else "locked (separate per-project publisher token required)",
        },
        "octo_connected": memory.connected,
        "warnings": warnings,
    }
    result = redact_secrets(result, (*hints, getattr(client, "key", "")))
    _fit_startup_budget(result, max_tokens)

    if client is not None and ws_id:
        result["trace_sent"] = _emit_phoenix_trace(
            client, ws_id, "stack_start_task",
            {
                "repo": repo,
                "harness": str(args.get("harness") or "unspecified"),
                "estimated_tokens": result["estimated_tokens"],
                "within_budget": result["within_budget"],
                "decision_hits": len(result["decisions"]),
            },
        )
    return result


def stack_file_goal(
    args: dict[str, Any],
    *,
    octo_client: Any | None = None,
    gh_runner: Callable[..., tuple[bool, Any, str]] | None = None,
    access: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Plan or file a parent goal issue, linked child sub-issues, and milestone."""
    ctx = access or {}
    repo = _request_repo(args, ctx)
    session = _is_session(ctx)
    preview_only = session or ctx.get("role") not in {None, "local", "owner"}
    if session:
        _resolve_access_for_repo(args, ctx)
    goal_title = str(args.get("goal_title") or "").strip()
    goal_body = str(args.get("goal_body") or "").strip()
    raw_subs = args.get("sub_issues") or []
    milestone = str(args.get("milestone") or "").strip() or None
    apply = bool(args.get("apply", False))
    mirror_to_octo = bool(args.get("mirror_to_octo", False))
    collection = str(args.get("collection") or "dev_memory").strip() or "dev_memory"

    if preview_only and apply:
        raise PermissionError("Filing goals and mirroring them to Octo are unavailable for this session")
    if not goal_title or not goal_body:
        raise ValueError("Both `goal_title` and `goal_body` are required")
    if not isinstance(raw_subs, list):
        raise ValueError("`sub_issues` must be a list of {title, body} objects")

    sub_issues: list[dict[str, str]] = []
    for idx, item in enumerate(raw_subs, start=1):
        if not isinstance(item, dict) or not str(item.get("title") or "").strip():
            raise ValueError(f"sub_issues[{idx - 1}] must include a non-empty `title`")
        sub_issues.append(
            {
                "title": str(item["title"]).strip(),
                "body": str(item.get("body") or f"Sub-task #{idx} for goal: {goal_title}").strip(),
            }
        )

    plan = {
        "repo": repo,
        "milestone": milestone,
        "parent_issue": {"title": goal_title, "body": goal_body},
        "sub_issues": sub_issues,
        "native_sub_issue_links": len(sub_issues),
        "mirror_to_octo": mirror_to_octo,
    }
    if not apply:
        return {
            "applied": False,
            "mode": "dry_run",
            "plan": plan,
            "plain_summary": (
                f"Ready to file goal '{goal_title}' with {len(sub_issues)} linked sub-issue(s) in {repo}"
                + (f" under milestone '{milestone}'." if milestone else ".")
                + (" Preview only for this session." if preview_only else " Re-run with apply=true to create them on GitHub.")
            ),
        }

    run_gh = gh_runner or _run_gh_json
    milestone_num: int | None = None
    if milestone:
        ok_m, m_list, err_m = run_gh(["api", f"repos/{repo}/milestones?state=open&per_page=100"])
        if not ok_m or not isinstance(m_list, list):
            raise RuntimeError(f"Could not inspect milestones for {repo}: {err_m}")
        for m in m_list:
            if isinstance(m, dict) and str(m.get("title")) == milestone:
                milestone_num = int(m["number"])
                break
        if milestone_num is None:
            raise ValueError(f"Open milestone '{milestone}' not found in {repo}")

    parent_payload: dict[str, Any] = {"title": goal_title, "body": goal_body}
    if milestone_num is not None:
        parent_payload["milestone"] = milestone_num
    ok_p, parent_data, err_p = run_gh(["api", "--method", "POST", f"repos/{repo}/issues", "--input", "-"], input_data=parent_payload)
    if not ok_p or not isinstance(parent_data, dict):
        raise RuntimeError(f"Failed to create parent goal issue: {err_p}")

    parent_number = int(parent_data["number"])
    created_children: list[dict[str, Any]] = []
    for sub in sub_issues:
        child_payload: dict[str, Any] = {"title": sub["title"], "body": f"{sub['body']}\n\nParent: #{parent_number}"}
        if milestone_num is not None:
            child_payload["milestone"] = milestone_num
        ok_c, child_data, err_c = run_gh(
            ["api", "--method", "POST", f"repos/{repo}/issues", "--input", "-"], input_data=child_payload
        )
        if not ok_c or not isinstance(child_data, dict):
            raise RuntimeError(f"Failed to create sub-issue '{sub['title']}': {err_c}")
        child_id = int(child_data["id"])
        ok_link, _, err_link = run_gh(
            [
                "api",
                "--method",
                "POST",
                f"repos/{repo}/issues/{parent_number}/sub_issues",
                "--input",
                "-",
            ],
            input_data={"sub_issue_id": child_id},
        )
        if not ok_link:
            raise RuntimeError(f"Created child #{child_data['number']} but failed to link sub-issue: {err_link}")
        created_children.append(
            {"number": int(child_data["number"]), "title": sub["title"], "url": child_data.get("html_url")}
        )

    octo_doc_id: str | None = None
    access_ctx = access if isinstance(access, dict) else {}
    octo_key_override = str(access_ctx.get("octo_key") or "").strip() or None
    allow_server_octo = bool(access_ctx.get("allow_server_octo", True))
    if mirror_to_octo:
        client, ws_id, note = _resolve_octo_client(
            octo_client,
            octo_key_override=octo_key_override,
            allow_server_octo=allow_server_octo,
        )
        if client is not None and ws_id:
            text_lines = [f"Goal #{parent_number}: {goal_title}", "", goal_body, "", "Sub-issues:"]
            text_lines.extend(f"- #{c['number']}: {c['title']}" for c in created_children)
            res = client.request(
                "POST",
                "/rag/documents",
                body={
                    "workspaceId": ws_id,
                    "collection": collection,
                    "title": f"{repo}#goal-{parent_number}",
                    "text": "\n".join(text_lines),
                    "metadata": {"repo": repo, "parentIssue": parent_number, "kind": "goal"},
                },
            )
            if res.status in (200, 201) and isinstance(res.data, dict):
                octo_doc_id = str(res.data.get("documentId") or res.data.get("id") or "")

    return redact_secrets(
        {
            "applied": True,
            "mode": "applied",
            "repo": repo,
            "parent_issue": {
                "number": parent_number,
                "title": goal_title,
                "url": parent_data.get("html_url"),
            },
            "sub_issues": created_children,
            "milestone": milestone,
            "octo_document_id": octo_doc_id,
            "plain_summary": (
                f"Filed goal #{parent_number} ({goal_title}) with {len(created_children)} natively linked "
                f"sub-issue(s) in {repo}."
            ),
        }
    )


def stack_prepare_pr(args: dict[str, Any]) -> dict[str, Any]:
    """Validate a pull-request summary card and required plain sections."""
    body = str(args.get("body") or "")
    branch = str(args.get("branch") or "")
    author = str(args.get("author") or "").strip() or None
    association = str(args.get("association") or "OWNER").strip() or None
    raw_files = args.get("changed_files")
    changed_files = [str(f) for f in raw_files] if isinstance(raw_files, list) else None
    private_repo = bool(args.get("private_repo", False))

    root = repo_root()
    ensure_continuity_importable(root)
    from continuity.pr_card import check_pr_card
    from continuity.pr_check import branch_issue, check_pr_body

    owning = branch_issue(branch)
    errors, body_warnings = check_pr_body(body, owning_issue=owning)
    card_findings = check_pr_card(
        body,
        author=author,
        association=association,
        files=changed_files,
        private=private_repo,
    )
    warnings = [*body_warnings, *(f.text for f in card_findings)]

    hints: list[str] = []
    if errors:
        hints.append("Fix the blocking items above so GitHub's pull-request check passes on the first try.")
    elif warnings:
        hints.append("Blocking shape checks passed; address the optional readability hints if helpful for reviewers.")
    else:
        hints.append("Ready to open or update the pull request.")

    plain_summary = (
        "Pull-request description passes all required readability and issue-link checks."
        if not errors
        else f"Pull-request description needs {len(errors)} fix(es) before opening."
    )

    return {
        "ok": len(errors) == 0,
        "owning_issue_from_branch": owning,
        "errors": errors,
        "warnings": warnings,
        "hints": hints,
        "plain_summary": plain_summary,
    }


def _classify_check(name: str, conclusion: str, log_excerpt: str, changed_files: list[str]) -> dict[str, str]:
    norm_conclusion = (conclusion or "unknown").strip().lower()
    if norm_conclusion in _PASSING_CONCLUSIONS:
        return {
            "name": name,
            "conclusion": norm_conclusion,
            "category": "passed",
            "reason": "This check passed and needs no action.",
            "next_step": "None.",
        }

    text = f"{name}\n{log_excerpt}".lower()
    basenames = [Path(f).name.lower() for f in changed_files if f]
    matched_files = [f for f, b in zip(changed_files, basenames) if f.lower() in text or (len(b) > 4 and b in text)]

    # Look for strong change-caused signals first (including matching changed paths).
    for label, pattern in _CHANGE_PATTERNS:
        if re.search(pattern, text):
            file_note = f" (mentions changed file `{matched_files[0]}`)" if matched_files else ""
            return {
                "name": name,
                "conclusion": norm_conclusion,
                "category": "caused_by_change",
                "reason": f"Failed due to a {label}{file_note}.",
                "next_step": "Inspect the failing test/rule output in this check, fix it locally, and push an update.",
            }

    if matched_files and norm_conclusion in _FAILURE_CONCLUSIONS:
        return {
            "name": name,
            "conclusion": norm_conclusion,
            "category": "caused_by_change",
            "reason": f"Failure output references changed file `{matched_files[0]}`.",
            "next_step": f"Review changes in `{matched_files[0]}` and re-run that local check.",
        }

    for label, pattern in _TRANSIENT_PATTERNS:
        if re.search(pattern, text) or norm_conclusion in _HICCUP_CONCLUSIONS:
            return {
                "name": name,
                "conclusion": norm_conclusion,
                "category": "likely_runner_hiccup",
                "reason": f"Looks like a temporary runner or network issue ({label}), not a bug in your edits.",
                "next_step": "Re-run the failed job once; escalate only if it fails the same way twice.",
            }

    return {
        "name": name,
        "conclusion": norm_conclusion,
        "category": "needs_inspection",
        "reason": "The check failed without a clear network/runner hiccup signature.",
        "next_step": "Open the failing step's log and compare it with your edited files.",
    }


def stack_explain_failure(args: dict[str, Any]) -> dict[str, Any]:
    """Explain failed checks in plain English for mixed-level collaborators."""
    raw_checks = args.get("checks")
    if not isinstance(raw_checks, list) or not raw_checks:
        raise ValueError("`checks` must be a non-empty list of {name, conclusion, log_excerpt} objects")

    raw_files = args.get("changed_files") or []
    changed_files = [str(f) for f in raw_files if isinstance(f, str)]

    items: list[dict[str, str]] = []
    for entry in raw_checks:
        if not isinstance(entry, dict):
            raise ValueError("Each check entry must be an object with `name` and `conclusion`")
        items.append(
            _classify_check(
                name=str(entry.get("name") or "unnamed check"),
                conclusion=str(entry.get("conclusion") or "failure"),
                log_excerpt=str(entry.get("log_excerpt") or ""),
                changed_files=changed_files,
            )
        )

    action_required = sum(1 for item in items if item["category"] in {"caused_by_change", "needs_inspection"})
    hiccups = sum(1 for item in items if item["category"] == "likely_runner_hiccup")

    if action_required == 0 and hiccups == 0:
        summary = "All reported checks passed; nothing needs fixing."
    elif action_required > 0 and hiccups == 0:
        summary = f"{action_required} check(s) point to something in your change and should be fixed before merging."
    elif action_required == 0 and hiccups > 0:
        summary = f"{hiccups} check(s) look like temporary runner/network hiccups; try re-running them."
    else:
        summary = (
            f"{action_required} check(s) need a fix in your branch, while {hiccups} look(s) like a "
            "temporary runner hiccup."
        )

    return redact_secrets(
        {
            "summary": summary,
            "action_required_count": action_required,
            "runner_hiccup_count": hiccups,
            "items": items,
        }
    )


def stack_record_decision(
    args: dict[str, Any],
    *,
    octo_client: Any | None = None,
    access: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a project decision in Octo ``dev_memory`` and decision-ripple graph."""
    decision_key = str(args.get("decision_key") or "").strip()
    title = str(args.get("title") or "").strip()
    summary = str(args.get("summary") or "").strip()
    github_url = str(args.get("github_url") or "").strip()
    supersedes_key = str(args.get("supersedes_key") or "").strip() or None
    collection = str(args.get("collection") or "dev_memory").strip() or "dev_memory"
    namespace = str(args.get("namespace") or "dev_decisions").strip() or "dev_decisions"
    apply = bool(args.get("apply", False))
    check_supersedes = bool(args.get("check_supersedes", True))

    if not decision_key or not title or not summary:
        raise ValueError("`decision_key`, `title`, and `summary` are required")

    # Security invariant from VALIDATION.md: direct graph mutations to `ledger` MUST fail closed.
    if namespace.lower() == "ledger":
        raise PermissionError("RESERVED_NAMESPACE: direct writes to reserved namespace 'ledger' are forbidden")

    raw_tasks = args.get("affected_tasks") or []
    if not isinstance(raw_tasks, list):
        raise ValueError("`affected_tasks` must be a list of {key, title} objects")
    affected_tasks: list[dict[str, str]] = []
    for item in raw_tasks:
        if isinstance(item, dict) and str(item.get("key") or "").strip():
            affected_tasks.append(
                {
                    "key": str(item["key"]).strip(),
                    "title": str(item.get("title") or item["key"]).strip(),
                }
            )

    doc_text = f"{title}\n\n{summary}" + (f"\n\nSource: {github_url}" if github_url else "")
    nodes: list[dict[str, Any]] = [
        {
            "type": "Decision",
            "key": decision_key,
            "properties": {"title": title, "status": "current", "githubUrl": github_url},
        }
    ]
    edges: list[dict[str, Any]] = []
    for task in affected_tasks:
        nodes.append(
            {
                "type": "OpenTask",
                "key": task["key"],
                "properties": {"title": task["title"], "status": "open"},
            }
        )
        edges.append(
            {
                "type": "AFFECTS",
                "fromType": "Decision",
                "fromKey": decision_key,
                "toType": "OpenTask",
                "toKey": task["key"],
                "properties": {},
            }
        )
    if supersedes_key:
        nodes.append(
            {
                "type": "Decision",
                "key": supersedes_key,
                "properties": {"status": "superseded"},
            }
        )
        edges.append(
            {
                "type": "SUPERSEDES",
                "fromType": "Decision",
                "fromKey": decision_key,
                "toType": "Decision",
                "toKey": supersedes_key,
                "properties": {},
            }
        )

    plan = {
        "collection": collection,
        "namespace": namespace,
        "document": {
            "title": f"decision/{decision_key}",
            "text": doc_text,
            "metadata": {
                "kind": "decision",
                "decisionKey": decision_key,
                "githubUrl": github_url,
            },
        },
        "graph": {"nodes": nodes, "edges": edges},
    }

    access_ctx = access if isinstance(access, dict) else {}
    octo_key_override = str(access_ctx.get("octo_key") or "").strip() or None
    allow_server_octo = bool(access_ctx.get("allow_server_octo", access_ctx.get("role") in {None, "local", "owner"}))
    github_token = str(access_ctx.get("github_token") or "").strip() or None

    if _is_session(access_ctx):
        handle, _, broker, repo, live = _resolve_access_for_repo(args, access_ctx)
        if apply:
            if (args.get("apply") is not True or affected_tasks or supersedes_key or not args.get("issue_number")
                    or not re.fullmatch(r"[a-zA-Z0-9._-]{1,96}", decision_key)
                    or not re.fullmatch(rf"https://github\.com/{re.escape(repo)}/commit/[a-f0-9]{{40}}", github_url, re.I)):
                raise PermissionError("Session writes require a claimed issue and a same-project source commit. Graph edits are separate.")
            from .decision_note import save_note
            return save_note(args, access_ctx, handle, broker, repo, live, plan, decision_key)
        hints = (octo_key_override or "", github_token or "")
        memory = scoped_memory(
            handle, broker, repo, live, redact_secrets(f"{title} {summary}", hints),
            collection=str(args.get("collection") or "").strip(),
            namespace=str(args.get("namespace") or "").strip(),
            repo_spelling=str(args.get("repo") or access_ctx.get("github_repo") or ""),
            graph=False, read=check_supersedes and not supersedes_key,
        )
        plan.update(collection=memory.collection, namespace=memory.namespace)
        candidates = [
            {k: m[k] for k in ("document_id", "title", "score")}
            for m in memory.decisions if m["title"] != f"decision/{decision_key}"
        ][:3]
        return redact_secrets({
            "applied": False,
            "mode": "dry_run",
            "repo": repo,
            "plan": plan,
            "possible_superseded_decisions": candidates,
            "source_status": {"decisions": memory.decisions_status},
            "plain_summary": f"Preview of decision '{decision_key}'. A current issue claim and source commit are required to save a project note.",
        }, hints)

    def _find_possible_superseded(resolved_client: Any, resolved_ws: str) -> list[dict[str, Any]]:
        if supersedes_key or not check_supersedes or resolved_client is None or not resolved_ws:
            return []
        try:
            q_res = resolved_client.request(
                "POST",
                "/rag/query",
                body={
                    "workspaceId": resolved_ws,
                    "query": f"{title} {summary}".strip(),
                    "filter": {"collection": collection},
                    "limit": 3,
                },
            )
        except Exception:
            return []
        if q_res.status != 200 or not isinstance(q_res.data, dict):
            return []
        target_doc = f"decision/{decision_key}"
        candidates: list[dict[str, Any]] = []
        for match in q_res.data.get("matches") or []:
            if not isinstance(match, dict):
                continue
            meta = match.get("metadata") if isinstance(match.get("metadata"), dict) else {}
            doc_title = str(match.get("title") or meta.get("title") or "")
            if doc_title == target_doc:
                continue
            candidates.append(
                {
                    "document_id": str(match.get("documentId") or match.get("id") or ""),
                    "title": doc_title,
                    "score": match.get("score"),
                }
            )
        return candidates

    if not apply:
        possible_superseded: list[dict[str, Any]] = []
        should_check = (
            not supersedes_key
            and check_supersedes
            and (
                octo_client is not None
                or access is not None
                or bool(os.environ.get("OCTO_STACK_WS_KEY") or os.environ.get("OCTO_WS_KEY"))
            )
        )
        if should_check:
            dry_client, dry_ws, _ = _resolve_octo_client(
                octo_client,
                octo_key_override=octo_key_override,
                allow_server_octo=allow_server_octo,
            )
            if dry_client is not None and dry_ws:
                possible_superseded = _find_possible_superseded(dry_client, dry_ws)

        supersede_note = (
            f" Found {len(possible_superseded)} possible earlier decision(s) to check for supersession."
            if possible_superseded
            else ""
        )
        dry_secrets = tuple(s for s in (octo_key_override or "", github_token or "") if s)
        return redact_secrets(
            {
                "applied": False,
                "mode": "dry_run",
                "plan": plan,
                "possible_superseded_decisions": possible_superseded,
                "plain_summary": (
                    f"Ready to record decision '{decision_key}' in Octo '{collection}' and link "
                    f"{len(affected_tasks)} open task(s) in '{namespace}'.{supersede_note} Re-run with apply=true to persist."
                ),
            },
            dry_secrets,
        )

    client, ws_id, note = _resolve_octo_client(
        octo_client,
        octo_key_override=octo_key_override,
        allow_server_octo=allow_server_octo,
    )
    if client is None or not ws_id:
        raise RuntimeError(f"Cannot record decision: Octo unavailable ({note})")

    possible_superseded = _find_possible_superseded(client, ws_id)

    doc_res = client.request(
        "POST",
        "/rag/documents",
        body={"workspaceId": ws_id, "collection": collection, **plan["document"]},
    )
    if doc_res.status not in (200, 201) or not isinstance(doc_res.data, dict):
        raise RuntimeError(f"Octo RAG document write failed ({doc_res.status}): {doc_res.data}")
    doc_id = str(doc_res.data.get("documentId") or doc_res.data.get("id") or "")

    graph_res = client.request(
        "POST",
        "/graph/upsert",
        body={"workspaceId": ws_id, "namespace": namespace, "nodes": nodes, "edges": edges},
    )
    if graph_res.status not in (200, 201):
        raise RuntimeError(f"Octo graph upsert failed ({graph_res.status}): {graph_res.data}")

    _emit_phoenix_trace(
        client,
        ws_id,
        "stack_record_decision",
        {"decision_key": decision_key, "collection": collection, "namespace": namespace, "tasks": len(affected_tasks)},
    )
    secret_hint = tuple(s for s in (getattr(client, "key", ""), octo_key_override or "", github_token or "") if s)
    return redact_secrets(
        {
            "applied": True,
            "mode": "applied",
            "workspace_id": ws_id,
            "collection": collection,
            "namespace": namespace,
            "document_id": doc_id,
            "decision_key": decision_key,
            "affected_task_keys": [t["key"] for t in affected_tasks],
            "possible_superseded_decisions": possible_superseded,
            "plain_summary": (
                f"Recorded decision '{decision_key}' in '{collection}' and linked {len(affected_tasks)} "
                f"task(s) in '{namespace}'."
            ),
        },
        secret_hint,
    )


def stack_audit_health(args: dict[str, Any]) -> dict[str, Any]:
    """Audit startup token budgets and read-only local cache health."""
    mode = str(args.get("mode") or "local").strip().lower()
    include_cache = bool(args.get("include_cache", True))
    root = repo_root()
    audit_mod = load_module("audit_startup_budget", audit_budget_script(root))

    if mode == "local":
        target = Path(str(args.get("path") or root))
        audits = [asdict(audit_mod.audit_local_dir(target))]
    elif mode == "adopters":
        adopters_file = Path(str(args.get("adopters_file") or (root / "adopters.json")))
        audits = [asdict(item) for item in audit_mod.audit_adopters(adopters_file)]
    else:
        raise ValueError("`mode` must be 'local' or 'adopters'")

    cache_info: dict[str, Any] | None = None
    if include_cache and mode == "local":
        cache_path = cache_gc_script(root)
        if cache_path.is_file():
            cache_mod = load_module("cache_gc", cache_path)
            cache_dir = cache_mod.drc.default_cache_dir().expanduser()
            cache_info = cache_mod.cache_status(cache_dir, use_gh=False)

    over = [a["name"] for a in audits if a["over_budget"]]
    plain_summary = (
        f"Audited {len(audits)} repo(s): all within startup context budgets."
        if not over
        else f"Audited {len(audits)} repo(s): {len(over)} over startup budget ({', '.join(over)})."
    )
    return redact_secrets(
        {
            "mode": mode,
            "audits": audits,
            "over_budget_count": len(over),
            "local_cache": cache_info,
            "plain_summary": plain_summary,
        }
    )


_LIVE_GOVERNANCE_RULES: tuple[str, ...] = (
    "Link every change to an owning GitHub OIO issue (`Closes #N` when done, `Refs #N` for partial progress) and connect child issues natively as sub-issues.",
    "Never push directly to the default branch; open a pull request using `.github/pull_request_template.md`.",
    "Open the PR description with one plain-English problem sentence above the table, then fill all seven Plain PR Card rows (`Opened by`, `Written by` naming your exact model and coding tool, `Proven`, `Assumed`, `Not done`, `Feedback wanted`, `Answers`).",
    "Include a `## Before and after` comparison (side-by-side screenshots from the running app whenever UI or screen files change) and a `verification-receipt` block matching CI checks.",
    "Use `stack_octo_request` whenever an Octo project binding is active in ACS rather than reading raw workspace keys from local `.env` files.",
)


def _resolve_access_for_repo(
    args: dict[str, Any],
    access: dict[str, Any] | None,
) -> tuple[str, Any, Any, str, dict[str, Any]]:
    norm_repo = _request_repo(args, access or {})
    handle = str((access or {}).get("github_user") or "").strip()
    store = (access or {}).get("_workspace_store")
    broker = (access or {}).get("_key_broker")
    if not handle or store is None:
        raise PermissionError("Authenticated ACS workspace session is required")

    live = store.resolve_effective_access(handle, norm_repo)
    if not live.get("allowed") or not live.get("org_id"):
        raise PermissionError(f"Caller @{handle} has no ACS access to '{norm_repo}'")
    return handle, store, broker, norm_repo, live


def stack_get_governance_and_scope(
    args: dict[str, Any],
    *,
    access: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the caller's live team group, lease policy, non-secret Octo bindings, and governance rules."""
    handle, _, broker, norm_repo, live = _resolve_access_for_repo(args, access)
    org_id = str(live["org_id"])
    safe_bindings: list[dict[str, Any]] = []
    secret_hints: list[str] = []
    if broker is not None:
        secret_hints.extend(broker.all_upstream_secrets())
        for binding in broker.list_bindings(handle, org_id, norm_repo):
            parsed = urllib.parse.urlsplit(str(binding.get("upstream_url") or ""))
            safe_bindings.append(
                {
                    "lane": binding["lane"],
                    "target_ref": binding["target_ref"],
                    "allowed_actions": binding["allowed_actions"],
                    "allowed_collections": binding["allowed_collections"],
                    "upstream_host": parsed.netloc or "octodb.design-bakery.com",
                }
            )
    return redact_secrets(
        {
            "handle": handle,
            "org_id": org_id,
            "repo": norm_repo,
            "allowed": True,
            "role": live["role"],
            "group_id": live.get("group_id"),
            "group_name": live.get("group_name"),
            "permissions": live["permissions"],
            "lease_policy": live["lease_policy"],
            "octo_bindings": safe_bindings,
            "live_governance_rules": list(_LIVE_GOVERNANCE_RULES),
        },
        tuple(secret_hints),
    )


def _infer_broker_action(method: str, explicit_action: Any) -> str:
    if isinstance(explicit_action, str) and explicit_action.strip():
        cand = explicit_action.strip().lower()
        if cand in {"read", "write", "edit", "delete"}:
            return cand
        raise ValueError("`action` must be one of: read, write, edit, delete")
    upper = method.upper()
    if upper in {"GET", "HEAD"}:
        return "read"
    if upper in {"PUT", "PATCH"}:
        return "edit"
    if upper == "DELETE":
        return "delete"
    return "write"


def stack_octo_request(
    args: dict[str, Any],
    *,
    access: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one Octo API request through an ephemeral lease matching the caller's live team group."""
    handle, _, broker, norm_repo, live = _resolve_access_for_repo(args, access)
    if broker is None:
        raise PermissionError("ACS key broker is unavailable")
    org_id = str(live["org_id"])

    method = str(args.get("method") or "GET").strip().upper()
    if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}:
        raise ValueError("`method` must be GET, HEAD, POST, PUT, PATCH, or DELETE")
    path = str(args.get("path") or "").strip()
    if not path:
        raise ValueError("`path` is required (for example '/workspaces')")
    collection = str(args.get("collection") or "").strip()
    lane = str(args.get("lane") or "dev_test").strip() or "dev_test"
    action = _infer_broker_action(method, args.get("action"))

    lease = broker.mint_auto_lease(handle, org_id, norm_repo, lane=lane)
    lease_token = str(lease["lease_token"])
    lease_id = str(lease["lease_id"])
    secret_hints: tuple[str, ...] = broker.all_upstream_secrets() + (lease_token,)

    payload: dict[str, Any] = {"method": method, "path": path}
    if args.get("body") is not None:
        payload["body"] = args["body"]
    if collection:
        payload["collection"] = collection

    try:
        res = broker.execute_brokered(
            lease_token,
            org_id,
            norm_repo,
            lane=lane,
            action=action,
            payload=payload,
        )
    except Exception as exc:
        raise RuntimeError(redact_secrets(str(exc), secret_hints)) from None
    finally:
        try:
            broker.revoke_lease(handle, org_id, lease_id)
        except WorkspaceError:
            pass

    return redact_secrets(
        {
            "status": res.get("status", 200),
            "lane": lease["lane"],
            "group_name": lease.get("group_name"),
            "scopes": lease["scopes"],
            "collections": lease.get("collections"),
            "data": res["data"] if "data" in res else res.get("error", res),
        },
        secret_hints,
    )


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "stack_start_task",
        "description": "Read the project goal, current checkpoint, optional GitHub issue, and scoped Octo decisions and dependencies. Reports each source's availability.",
        "inputSchema": {
            "type": "object",
            "required": ["repo"],
            "properties": {
                "repo": {"type": "string", "description": "GitHub repository in owner/name format"},
                "issue_number": {"type": "integer", "minimum": 1, "description": "Optional GitHub issue number"},
                "revision": {"type": "string", "pattern": "^[0-9a-f]{40}$", "description": "Pushed worktree commit for draft project context. Approval is independent."},
                "query": {"type": "string", "description": "Meaning search query when no issue number is given"},
                "collection": {"type": "string", "description": "Defaults to the permitted development collection"},
                "graph_namespace": {"type": "string", "description": "Defaults to the permitted decision namespace"},
                "max_tokens": {"type": "integer", "default": 1200},
                "harness": {"type": "string", "description": "Caller tool name for telemetry"},
            },
        },
    },
    {
        "name": "stack_file_goal",
        "description": "Plan or file a parent goal issue with linked children and an optional Octo mirror. ACS sessions can preview only.",
        "inputSchema": {
            "type": "object",
            "required": ["repo", "goal_title", "goal_body"],
            "properties": {
                "repo": {"type": "string"},
                "goal_title": {"type": "string"},
                "goal_body": {"type": "string"},
                "sub_issues": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["title"],
                        "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
                    },
                },
                "milestone": {"type": "string"},
                "apply": {"type": "boolean", "default": False},
                "mirror_to_octo": {"type": "boolean", "default": False},
                "collection": {"type": "string", "default": "dev_memory"},
            },
        },
    },
    {
        "name": "stack_prepare_pr",
        "description": "Validate a pull-request summary card, required plain-English sections, issue link, and visual-proof expectations.",
        "inputSchema": {
            "type": "object",
            "required": ["body"],
            "properties": {
                "body": {"type": "string"},
                "branch": {"type": "string"},
                "author": {"type": "string"},
                "association": {"type": "string", "default": "OWNER"},
                "changed_files": {"type": "array", "items": {"type": "string"}},
                "private_repo": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "stack_explain_failure",
        "description": "Classify failed checks into change-caused errors vs temporary runner hiccups in plain English.",
        "inputSchema": {
            "type": "object",
            "required": ["checks"],
            "properties": {
                "checks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["name", "conclusion"],
                        "properties": {
                            "name": {"type": "string"},
                            "conclusion": {"type": "string"},
                            "log_excerpt": {"type": "string"},
                        },
                    },
                },
                "changed_files": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "stack_record_decision",
        "description": "Check earlier decisions. Scoped sessions can save a pending development note tied to the active issue claim and source commit.",
        "inputSchema": {
            "type": "object",
            "required": ["decision_key", "title", "summary"],
            "properties": {
                "repo": {"type": "string", "description": "GitHub owner/name. Required for ACS sessions without a bound repository."},
                "decision_key": {"type": "string"},
                "issue_number": {"type": "integer", "minimum": 1},
                "expected_revision": {"type": "integer", "minimum": 1},
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "github_url": {"type": "string"},
                "supersedes_key": {"type": "string"},
                "affected_tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["key"],
                        "properties": {"key": {"type": "string"}, "title": {"type": "string"}},
                    },
                },
                "collection": {"type": "string", "description": "Defaults to the permitted development collection"},
                "namespace": {"type": "string", "description": "Defaults to the permitted decision namespace"},
                "check_supersedes": {"type": "boolean", "default": True},
                "apply": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "stack_audit_health",
        "description": "Audit startup token budgets (local checkout or adopters.json) and read-only local scratch cache health.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["local", "adopters"], "default": "local"},
                "path": {"type": "string"},
                "include_cache": {"type": "boolean", "default": True},
                "adopters_file": {"type": "string"},
            },
        },
    },
    {
        "name": "stack_get_governance_and_scope",
        "description": "Fetch live ACS repository governance rules, active saved team group, allowed collections/actions, and non-secret Octo bindings for the caller.",
        "inputSchema": {
            "type": "object",
            "required": ["repo"],
            "properties": {
                "repo": {"type": "string", "description": "GitHub repository in owner/name format"},
            },
        },
    },
    {
        "name": "stack_octo_request",
        "description": "Execute a scoped Octo API request automatically using the caller's live team group or custom policy in ACS (never exposes raw keys or lease tokens).",
        "inputSchema": {
            "type": "object",
            "required": ["repo", "method", "path"],
            "properties": {
                "repo": {"type": "string", "description": "GitHub repository in owner/name format"},
                "method": {"type": "string", "enum": ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]},
                "path": {"type": "string", "description": "Octo API path such as /workspaces or /rag/search"},
                "collection": {"type": "string", "description": "Target Octo collection or namespace"},
                "action": {"type": "string", "enum": ["read", "write", "edit", "delete"]},
                "lane": {"type": "string", "enum": ["dev_test", "prod"], "default": "dev_test"},
                "body": {"type": "object", "description": "Optional JSON request body"},
            },
        },
    },
    COORDINATION_TOOL,
]

TOOL_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "stack_start_task": stack_start_task,
    "stack_file_goal": stack_file_goal,
    "stack_prepare_pr": stack_prepare_pr,
    "stack_explain_failure": stack_explain_failure,
    "stack_record_decision": stack_record_decision,
    "stack_audit_health": stack_audit_health,
    "stack_get_governance_and_scope": stack_get_governance_and_scope,
    "stack_octo_request": stack_octo_request,
    "stack_coordinate_task": stack_coordinate_task,
}
