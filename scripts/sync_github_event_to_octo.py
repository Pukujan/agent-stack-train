#!/usr/bin/env python3
"""Sync GitHub issues and merged pull requests into Octo memory and decision graph.

Runs automatically from GitHub Actions (`octo-event-sync.yml`) whenever an
issue is opened/edited/closed/reopened or a pull request merges into main.
Exits 0 cleanly if no Octo key is configured in repository secrets.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASE = "https://octodb.design-bakery.com/api"
GATEWAY_TIMEOUTS = frozenset({502, 504, 522, 524})

_ISSUE_REF_RE = re.compile(
    r"\b(closes|fixes|resolves|refs)\b:?\s+(?:([\w.-]+/[\w.-]+))?#(\d+)",
    re.IGNORECASE,
)
_SUPERSEDES_RE = re.compile(
    r"^\s*(?:supersedes|replaces)\s*:\s*([A-Za-z0-9_./#-]+)",
    re.IGNORECASE | re.MULTILINE,
)
_ISSUE_ACTIONS = frozenset({"opened", "edited", "closed", "reopened"})


def _load_validate_octo() -> Any:
    script = ROOT / "scripts" / "validate_octo_live.py"
    spec = spec_from_file_location("validate_octo_live", script)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load {script}")
    module = module_from_spec(spec)
    sys.modules["validate_octo_live"] = module
    spec.loader.exec_module(module)
    return module


def _truncate(text: str, limit: int = 4000) -> str:
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 3)].rstrip() + "..."


def build_sync_payload(event_name: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a GitHub webhook/event payload into an Octo RAG + graph sync plan."""
    repo = str(((payload.get("repository") or {}).get("full_name")) or "").strip()
    action = str(payload.get("action") or "").strip()
    if not repo:
        return None

    if event_name == "issues" and action in _ISSUE_ACTIONS:
        issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
        number = int(issue.get("number") or 0)
        if number <= 0:
            return None
        title = str(issue.get("title") or "").strip()
        state = str(issue.get("state") or "open").strip()
        url = str(issue.get("html_url") or "").strip()
        author = str(((issue.get("user") or {}).get("login")) or "").strip()
        labels = [
            str(lb.get("name"))
            for lb in (issue.get("labels") or [])
            if isinstance(lb, dict) and lb.get("name")
        ]
        body = _truncate(str(issue.get("body") or ""), 4000)
        doc_lines = [
            f"Issue {repo}#{number}: {title}",
            f"State: {state}",
            f"Author: {author}" if author else "",
            f"Labels: {', '.join(labels)}" if labels else "",
            f"URL: {url}" if url else "",
            "",
            body,
        ]
        doc_text = "\n".join(line for line in doc_lines if line is not None).strip()
        task_key = f"{repo}#{number}"
        return {
            "kind": "issue",
            "doc_title": f"issue/{task_key}",
            "doc_text": doc_text,
            "metadata": {
                "kind": "issue",
                "repo": repo,
                "issueNumber": number,
                "state": state,
                "githubUrl": url,
            },
            "graph_nodes": [
                {
                    "type": "OpenTask",
                    "key": task_key,
                    "properties": {"title": title, "status": state, "repo": repo, "url": url},
                }
            ],
            "graph_edges": [],
        }

    if event_name == "pull_request" and action == "closed":
        pr = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
        if not bool(pr.get("merged")):
            return None
        number = int(pr.get("number") or 0)
        if number <= 0:
            return None
        title = str(pr.get("title") or "").strip()
        url = str(pr.get("html_url") or "").strip()
        author = str(((pr.get("user") or {}).get("login")) or "").strip()
        merged_at = str(pr.get("merged_at") or "").strip()
        body = _truncate(str(pr.get("body") or ""), 4000)

        decision_key = f"{repo}#pr-{number}"
        doc_lines = [
            f"Merged Pull Request {repo}#{number}: {title}",
            f"Author: {author}" if author else "",
            f"Merged At: {merged_at}" if merged_at else "",
            f"URL: {url}" if url else "",
            "",
            body,
        ]
        doc_text = "\n".join(line for line in doc_lines if line is not None).strip()

        nodes: list[dict[str, Any]] = [
            {
                "type": "Decision",
                "key": decision_key,
                "properties": {
                    "title": title,
                    "status": "current",
                    "repo": repo,
                    "githubUrl": url,
                    "mergedAt": merged_at,
                },
            }
        ]
        edges: list[dict[str, Any]] = []

        linked_status: dict[str, str] = {}
        linked_repo: dict[str, tuple[str, int]] = {}
        for match in _ISSUE_REF_RE.finditer(body):
            verb, explicit_repo, num_str = match.group(1).lower(), match.group(2), match.group(3)
            target_repo = explicit_repo or repo
            task_key = f"{target_repo}#{num_str}"
            status = "closed" if verb in {"closes", "fixes", "resolves"} else "open"
            if linked_status.get(task_key) != "closed":
                linked_status[task_key] = status
            linked_repo[task_key] = (target_repo, int(num_str))

        for task_key, status in linked_status.items():
            target_repo, issue_num = linked_repo[task_key]
            nodes.append(
                {
                    "type": "OpenTask",
                    "key": task_key,
                    "properties": {
                        "status": status,
                        "repo": target_repo,
                        "url": f"https://github.com/{target_repo}/issues/{issue_num}",
                    },
                }
            )
            edges.append(
                {
                    "type": "AFFECTS",
                    "fromType": "Decision",
                    "fromKey": decision_key,
                    "toType": "OpenTask",
                    "toKey": task_key,
                    "properties": {"relation": status},
                }
            )

        seen_sup: set[str] = set()
        for match in _SUPERSEDES_RE.finditer(body):
            sup_key = match.group(1).strip()
            if not sup_key or sup_key == decision_key or sup_key in seen_sup:
                continue
            seen_sup.add(sup_key)
            nodes.append(
                {
                    "type": "Decision",
                    "key": sup_key,
                    "properties": {"status": "superseded"},
                }
            )
            edges.append(
                {
                    "type": "SUPERSEDES",
                    "fromType": "Decision",
                    "fromKey": decision_key,
                    "toType": "Decision",
                    "toKey": sup_key,
                    "properties": {},
                }
            )

        return {
            "kind": "merged_pr",
            "doc_title": f"decision/{decision_key}",
            "doc_text": doc_text,
            "metadata": {
                "kind": "merged_pr",
                "repo": repo,
                "prNumber": number,
                "decisionKey": decision_key,
                "githubUrl": url,
            },
            "graph_nodes": nodes,
            "graph_edges": edges,
        }

    return None


def sync_event(
    event_name: str,
    payload: dict[str, Any],
    *,
    octo_client: Any | None = None,
    collection: str = "dev_memory",
    namespace: str = "dev_decisions",
) -> dict[str, Any]:
    """Push the normalized GitHub event plan into Octo RAG and non-ledger graph."""
    if namespace.lower() == "ledger":
        raise PermissionError("RESERVED_NAMESPACE: direct writes to reserved namespace 'ledger' are forbidden")

    plan = build_sync_payload(event_name, payload)
    if plan is None:
        return {"synced": False, "skipped": True, "reason": "event ignored"}

    client = octo_client
    if client is None:
        key = (os.environ.get("OCTO_STACK_WS_KEY") or os.environ.get("OCTO_WS_KEY") or "").strip()
        if not key:
            return {"synced": False, "skipped": True, "reason": "no Octo key set"}
        base = (os.environ.get("OCTO_URL") or DEFAULT_BASE).rstrip("/")
        mod = _load_validate_octo()
        client = mod.OctoClient(key, base=base, timeout=15)

    caps = client.request("GET", "/capabilities")
    if caps.status != 200 or not isinstance(caps.data, dict):
        raise RuntimeError(f"Octo capabilities check returned {caps.status}")
    ws_id = str((caps.data.get("token") or {}).get("workspaceId") or "")
    if not ws_id:
        raise RuntimeError("Octo workspaceId missing from capabilities response")

    doc_status = "indexing"
    doc_id = ""
    try:
        doc_res = client.request(
            "POST",
            "/rag/documents",
            body={
                "workspaceId": ws_id,
                "collection": collection,
                "title": plan["doc_title"],
                "text": plan["doc_text"],
                "metadata": plan["metadata"],
            },
        )
        if doc_res.status in (200, 201) and isinstance(doc_res.data, dict):
            doc_status = "indexed"
            doc_id = str(doc_res.data.get("documentId") or doc_res.data.get("id") or "")
        elif doc_res.status in GATEWAY_TIMEOUTS:
            doc_status = "indexing"
        else:
            raise RuntimeError(f"Octo RAG document write failed ({doc_res.status})")
    except RuntimeError as exc:
        if "timed out" not in str(exc).lower():
            raise

    graph_res = client.request(
        "POST",
        "/graph/upsert",
        body={
            "workspaceId": ws_id,
            "namespace": namespace,
            "nodes": plan["graph_nodes"],
            "edges": plan["graph_edges"],
        },
    )
    if graph_res.status not in (200, 201):
        raise RuntimeError(f"Octo graph upsert failed ({graph_res.status})")

    return {
        "synced": True,
        "skipped": False,
        "kind": plan["kind"],
        "doc_title": plan["doc_title"],
        "doc_status": doc_status,
        "document_id": doc_id,
        "nodes": len(plan["graph_nodes"]),
        "edges": len(plan["graph_edges"]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync GitHub issues and merged PRs to Octo.")
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""), help="GitHub event name")
    parser.add_argument("--event-path", default=os.environ.get("GITHUB_EVENT_PATH", ""), help="Path to event JSON")
    parser.add_argument("--collection", default="dev_memory")
    parser.add_argument("--namespace", default="dev_decisions")
    args = parser.parse_args(argv)

    if not args.event or not args.event_path:
        print("Skipped: GITHUB_EVENT_NAME or GITHUB_EVENT_PATH not provided.")
        return 0
    event_file = Path(args.event_path)
    if not event_file.is_file():
        print(f"Skipped: event payload file not found ({event_file}).")
        return 0

    payload = json.loads(event_file.read_text(encoding="utf-8"))
    result = sync_event(
        args.event,
        payload,
        collection=args.collection,
        namespace=args.namespace,
    )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
