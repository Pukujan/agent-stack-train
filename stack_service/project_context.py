"""Bounded, read-only context for a single GitHub project and its Octo development lane."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .key_broker import DECISION_CONTEXT_QUERY, collection_matches
from .workspace_store import AuthenticationError, AuthorizationError, NotFoundError, WorkspaceError

# Scope patterns grant access. They are never sent to Octo as concrete targets.
_MEMORY = ("dev_memory", "dev_sandbox_acs_test", "test_memory")
_GRAPH = ("dev_decisions", "test_decisions")
READ_OK = {"ok", "empty"}


def excerpt(text: str, max_chars: int) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= max_chars:
        return clean
    return clean[: max(0, max_chars - 3)].rstrip() + "..."


def _markdown_excerpt(doc: str, source: str) -> str:
    doc = re.sub(r"<!--.*?-->", "", doc, flags=re.S)
    parts = re.split(r"(?m)^#{1,3}[ \t]+([^\n]+)\n", doc)
    sections = {h.strip().casefold(): s.strip() for h, s in zip(parts[1::2], parts[2::2])}
    if source == "project_goal":
        for heading in ("main goal", "project goal", "goal", "purpose", "objective"):
            if sections.get(heading):
                return excerpt(sections[heading], 540)
    else:
        current = [
            f"{key.title()}: {excerpt(sections[key], 180)}"
            for key in ("active", "blockers", "next atomic action")
            if sections.get(key)
        ]
        if current:
            return " ".join(current)
    return excerpt(doc, 540)


def _github_status(ok: bool, data: Any, err: str) -> str:
    if ok and isinstance(data, dict):
        return "ok"
    if "404" in err:
        return "not_found_or_inaccessible"
    if "403" in err or "401" in err:
        return "denied"
    return "unavailable"


def github_context(
    repo: str,
    issue_number: int | None,
    fetch: Callable[[str], tuple[bool, Any, str]] | None,
    *,
    include_files: bool,
    redact: Callable[[str], str],
    revision: str = "",
) -> dict[str, Any]:
    """Read an exact worktree revision when available. Never fetch returned URLs."""
    if revision and not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("An exact GitHub commit is required")
    suffix = "?ref=" + revision if revision else ""
    statuses = {"project_goal": "unconfigured", "pcm_current": "unconfigured", "issue": "not_requested"}
    result = {"project_goal": None, "pcm_current": None, "issue": None, "source_status": statuses}
    if fetch is not None and include_files:
        for source, path in (("project_goal", "PROJECT.md"), ("pcm_current", "checkpoints/CURRENT.md")):
            ok, data, err = fetch(f"repos/{repo}/contents/{path}{suffix}")
            statuses[source] = _github_status(ok, data, err)
            if statuses[source] != "ok":
                continue
            try:
                if data.get("encoding") != "base64" or data.get("type", "file") != "file":
                    raise ValueError("Not an inline GitHub file")
                encoded = data["content"]
                if not isinstance(encoded, str) or len(encoded) > 256 * 1024:
                    raise ValueError("Invalid file")
                text = base64.b64decode("".join(encoded.split()), validate=True).decode("utf-8")
                result[source] = _markdown_excerpt(redact(text), source) or None
                statuses[source] = "ok" if result[source] else "empty"
            except (ValueError, KeyError):
                statuses[source] = "unavailable"

    if issue_number is not None:
        statuses["issue"] = "unconfigured"
        if fetch is not None:
            ok, data, err = fetch(f"repos/{repo}/issues/{issue_number}")
            statuses["issue"] = _github_status(ok, data, err)
            if statuses["issue"] == "ok":
                if data.get("number", issue_number) != issue_number or not data.get("title"):
                    statuses["issue"] = "unavailable"
                else:
                    labels = data.get("labels")
                    result["issue"] = {
                        "number": issue_number,
                        "title": excerpt(redact(str(data["title"])), 180),
                        "state": excerpt(str(data.get("state") or ""), 20),
                        "labels": [
                            excerpt(redact(str(label["name"])), 60)
                            for label in (labels[:6] if isinstance(labels, list) else [])
                            if isinstance(label, dict) and label.get("name")
                        ],
                        "url": f"https://github.com/{repo}/issues/{issue_number}",
                        "body_excerpt": excerpt(redact(str(data.get("body") or "")), 700),
                    }
    result["github_connected"] = any(state in READ_OK for state in statuses.values())
    return result


def _failure(exc: Exception) -> str:
    if isinstance(exc, (AuthenticationError, AuthorizationError, PermissionError)):
        return "denied"
    if isinstance(exc, NotFoundError):
        return "unconfigured"
    return "unavailable"


def _matches_repo(repo: str, *values: Any, required: bool = False) -> bool:
    named = [v for v in values if v is not None]
    return (bool(named) or not required) and all(
        isinstance(v, str) and str(v).strip().lower() == repo for v in named
    )


def _tagged(expected: str, *values: Any) -> bool:
    """An empty set of tags is never evidence of the required state."""
    return expected in values and all(v is None or v == expected for v in values)


def _decision(match: dict[str, Any], repo: str, collection: str, *, scoped: bool = False) -> dict[str, Any] | None:
    meta = match.get("metadata") if isinstance(match.get("metadata"), dict) else {}
    if not _matches_repo(repo, match.get("repo"), meta.get("repo"), required=scoped):
        return None
    if scoped and not all(
        _tagged(value, match.get(field), meta.get(field))
        for field, value in (("kind", "decision"), ("status", "current"), ("collection", collection))
    ):
        return None
    if any(d.get("collection", collection) != collection for d in (match, meta)):
        return None
    if any(str(d.get("status", "")).lower() in {"superseded", "obsolete", "revoked", "pending", "draft"} for d in (match, meta)):
        return None
    if meta.get("kind") in ("issue", "goal"):
        return None
    title = str(match.get("title") or meta.get("title") or "")
    snippet = str(match.get("content") or match.get("text") or match.get("snippet") or "")
    if not title and not snippet:
        return None
    score = match.get("score")
    return {
        "document_id": excerpt(str(match.get("documentId") or match.get("id") or ""), 120),
        "title": excerpt(title, 160),
        "score": score if isinstance(score, (int, float)) else None,
        "excerpt": excerpt(snippet, 320),
    }


def _task(row: dict[str, Any], repo: str, *, scoped: bool = False) -> dict[str, Any] | None:
    if (not _matches_repo(repo, row.get("decisionRepo"), row.get("d.repo"), required=scoped)
            or not _matches_repo(repo, row.get("taskRepo"), row.get("t.repo"), required=scoped)):
        return None
    if scoped and (not _tagged("current", row.get("decisionStatus"), row.get("d.status"))
                   or not _tagged("open", row.get("taskStatus"), row.get("t.status"))):
        return None
    if (row.get("decisionStatus") or row.get("d.status") or "current") != "current":
        return None
    if (row.get("taskStatus") or row.get("t.status") or "open") != "open":
        return None
    decision_key = str(row.get("decisionKey") or row.get("d.key") or "")
    task_key = str(row.get("taskKey") or row.get("t.key") or "")
    if not decision_key or not task_key:
        return None
    return {
        "decision_key": excerpt(decision_key, 120),
        "decision_title": excerpt(str(row.get("decisionTitle") or row.get("d.title") or ""), 160),
        "task_key": excerpt(task_key, 120),
        "task_title": excerpt(str(row.get("taskTitle") or row.get("t.title") or ""), 160),
    }


@dataclass
class Memory:
    collection: str | None = None
    namespace: str | None = None
    decisions: list[dict[str, Any]] = field(default_factory=list)
    affected_tasks: list[dict[str, Any]] = field(default_factory=list)
    decisions_status: str = "unconfigured"
    graph_status: str = "unconfigured"

    @property
    def connected(self) -> bool:
        return self.decisions_status in READ_OK or self.graph_status in READ_OK

    def read(
        self,
        repo: str,
        query: str,
        workspace_id: str,
        post: Callable[[str, dict[str, Any]], tuple[int, Any]],
        *,
        graph: bool = True, scoped: bool = False, repo_spelling: str = "",
    ) -> None:
        """Keep independent failure states for meaning search and graph lookup."""
        def rows(path: str, body: dict[str, Any], name: str, limit: int) -> tuple[str, list[dict[str, Any]]]:
            try:
                status, data = post(path, {"workspaceId": workspace_id, **body})
            except Exception as exc:
                return _failure(exc), []
            if status in (401, 403):
                return "denied", []
            values = data.get(name) if isinstance(data, dict) else None
            if status != 200 or not isinstance(values, list) or any(not isinstance(v, dict) for v in values[:limit]):
                return "unavailable", []
            return ("ok" if values else "empty"), values[:limit]

        if self.collection:
            filters: dict[str, Any] = {"collection": self.collection}
            if scoped:
                # Octo applies metadata before ranking. Without this, GitHub
                # events and pending notes can consume all five result slots.
                spelling = repo_spelling.strip()
                target = {"$in": [repo, spelling]} if spelling.lower() == repo and spelling != repo else repo
                filters["metadata"] = {"repo": target, "kind": "decision", "status": "current"}
                filters["latestVersionOnly"] = True
            self.decisions_status, matches = rows(
                "/rag/query", {"query": query[:1200], "filter": filters, "limit": 5}, "matches", 5
            )
            self.decisions = [item for m in matches if (item := _decision(m, repo, self.collection, scoped=scoped))]
            if matches and not self.decisions:
                self.decisions_status = "filtered"
        if graph and self.namespace:
            self.graph_status, links = rows(
                "/graph/query", {"namespace": self.namespace, "language": "cypher", "query": DECISION_CONTEXT_QUERY}, "rows", 10
            )
            self.affected_tasks = [item for row in links if (item := _task(row, repo, scoped=scoped))]
            if links and not self.affected_tasks:
                self.graph_status = "filtered"


def scoped_memory(
    handle: str, broker: Any, repo: str, live: dict[str, Any], query: str,
    *, collection: str = "", namespace: str = "", graph: bool = True, read: bool = True, repo_spelling: str = "",
) -> Memory:
    """Use a short-lived read-only lease bound to the live project's permitted development targets."""
    result = Memory()
    org_id = live["org_id"]
    policy = live["lease_policy"]

    def failed(state: str) -> Memory:
        result.decisions_status = state
        result.graph_status = state if graph else "not_requested"
        return result

    if not live["permissions"]["dev_ledger_and_test_data"] or "read" not in policy["actions"]:
        return failed("denied")
    if broker is None:
        return failed("unconfigured")
    lease = None
    try:
        binding = next((b for b in broker.list_bindings(handle, org_id, repo) if b["lane"] == "dev_test"), None)
        if not binding:
            return failed("unconfigured")
        if "read" not in binding["allowed_actions"]:
            return failed("denied")

        def choose(requested: str, defaults: tuple[str, ...]) -> str | None:
            return next((
                target for target in defaults
                if (not requested or target == requested.lower())
                and collection_matches(target, binding["allowed_collections"])
                and collection_matches(target, policy["collections"])
            ), None)

        result.collection = choose(collection, _MEMORY)
        result.namespace = choose(namespace, _GRAPH)
        if not result.collection:
            result.decisions_status = "denied"
        if not graph:
            result.graph_status = "not_requested"
        elif not result.namespace:
            result.graph_status = "denied"
        targets = [name for name in (result.collection, result.namespace if graph else None) if name]
        if not targets or not read:
            if not read:
                result.decisions_status = "not_requested"
            return result

        lease = broker.mint_lease(handle, org_id, repo, lane="dev_test", scopes=["read"],
                                  collections=targets, ttl_seconds=min(60, policy["ttl_seconds"]))

        def request(path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
            payload = {"method": "GET", "path": path} if body is None else {"method": "POST", "path": path, "body": body}
            reply = broker.execute_brokered(
                lease["lease_token"], org_id, repo, lane="dev_test", action="read", payload=payload,
            )
            return reply.get("status"), reply.get("data")

        status, data = request("/capabilities")
        if status in (401, 403):
            return failed("denied")
        if status != 200 or not isinstance(data, dict):
            return failed("unavailable")
        token = data.get("token") if isinstance(data.get("token"), dict) else {}
        workspace_id = token.get("workspaceId") or data.get("workspaceId")
        if not isinstance(workspace_id, str) or not workspace_id.strip() or data.get("workspaceId", workspace_id) != workspace_id:
            return failed("unavailable")
        result.read(repo, query, workspace_id, request, graph=graph, scoped=True, repo_spelling=repo_spelling)
        return result
    except Exception as exc:
        return failed(_failure(exc))
    finally:
        if lease is not None:
            try:
                broker.revoke_lease(handle, org_id, lease["lease_id"])
            except WorkspaceError:
                # Never expose the lease to the caller. Its short expiry limits a failed revocation.
                pass
