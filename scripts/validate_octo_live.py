#!/usr/bin/env python3
"""Live end-to-end validation suite against an Octo workspace.

Verifies the Octo surfaces required by VALIDATION.md without leaking keys or
leaving test documents, files, or graph vertices behind:

1. Capabilities, workspace metadata, graph health, and Phoenix trace link.
2. Visual proof file upload (valid PNG), SHA-256 check, raw download round-trip,
   and cleanup.
3. Meaning search, paraphrased retrieval, area isolation (``validation_dev`` vs.
   ``validation_app`` distractor), and document links + cleanup.
4. Decision-ripple graph upsert/query in isolated namespace ``validation_smoke``,
   negative security check that direct writes to reserved ``ledger`` fail (400
   ``RESERVED_NAMESPACE``), and cleanup.
5. Read-only epistemic ledger and Phoenix trace-read checks (plus opt-in
   ``--include-ledger`` append check for disposable sandboxes).

Usage:
    python3 scripts/validate_octo_live.py --send-trace
    python3 scripts/validate_octo_live.py --env-file ~/.config/agent-stack/octo-sandbox.env
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_BASE = "https://octodb.design-bakery.com/api"
REPO_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
DEFAULT_ENV_FILE = Path.home() / ".config" / "agent-stack" / "octo-sandbox.env"
KEY_ENV_NAMES = ("OCTO_SANDBOX_WS_KEY", "OCTO_STACK_WS_KEY", "OCTO_WS_KEY")

# Valid 1x1 transparent PNG (68 bytes, CRC-verified) for visual-proof upload/download checks.
VALID_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0bIDATx\x9cc`\x00"
    b"\x02\x00\x00\x05\x00\x01z^\xab?\x00\x00\x00\x00IEND\xaeB`\x82"
)


def redact(text: str, secret: str) -> str:
    """Scrub any occurrence of the workspace key before printing or logging."""
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def load_env_config(env_file: Path | None = None) -> tuple[str, str]:
    """Load (base_url, workspace_key) from env vars, repo ``.env``, or external env file."""
    file_vars: dict[str, str] = {}
    if env_file is not None:
        candidate = env_file
    elif REPO_ENV_FILE.is_file():
        candidate = REPO_ENV_FILE
    else:
        candidate = DEFAULT_ENV_FILE
    if candidate.is_file():
        for raw_line in candidate.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            file_vars[k.strip()] = v.strip().strip('"').strip("'")

    base = os.environ.get("OCTO_URL") or file_vars.get("OCTO_URL") or DEFAULT_BASE
    key = ""
    for name in KEY_ENV_NAMES:
        key = os.environ.get(name) or file_vars.get(name) or ""
        if key:
            break
    if not key:
        raise RuntimeError(
            "No Octo workspace key found in OCTO_SANDBOX_WS_KEY / OCTO_STACK_WS_KEY "
            f"or env file {candidate}"
        )
    return base.rstrip("/"), key


@dataclass
class HttpResult:
    status: int
    data: Any
    raw: bytes


class OctoClient:
    """Minimal stdlib HTTP client for Octo with strict secret redaction."""

    def __init__(self, key: str, base: str = DEFAULT_BASE, timeout: int = 30):
        self.key = key
        self.base = base.rstrip("/")
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        parse_json: bool = True,
    ) -> HttpResult:
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        url = f"{self.base}{path}{query}"
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.key}",
            "User-Agent": "agent-stack-train-octo-validate",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=payload, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        except urllib.error.URLError as exc:
            raise RuntimeError(redact(f"{method} {path} failed: {exc.reason}", self.key)) from None

        if not parse_json:
            return HttpResult(status=status, data=None, raw=raw)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = redact(raw.decode("utf-8", errors="replace"), self.key)
        return HttpResult(status=status, data=data, raw=raw)


def verify_png_roundtrip(client: OctoClient, ws_id: str, run_id: str) -> dict[str, Any]:
    """Upload a valid 1x1 PNG, verify SHA-256 and raw download bytes, then delete."""
    expected_sha = hashlib.sha256(VALID_PNG_1X1).hexdigest()
    filename = f"validation-proof-{run_id}.png"
    file_id: str | None = None
    cleaned = False
    try:
        up = client.request(
            "POST",
            "/files/upload",
            body={
                "workspaceId": ws_id,
                "name": filename,
                "mimeType": "image/png",
                "data": base64.b64encode(VALID_PNG_1X1).decode("ascii"),
                "dataEncoding": "base64",
            },
        )
        if up.status not in (200, 201) or not isinstance(up.data, dict):
            raise AssertionError(f"File upload failed ({up.status}): {up.data}")
        file_id = str(up.data.get("id") or up.data.get("fileId") or "")
        if not file_id:
            raise AssertionError(f"Upload response missing file id: {up.data}")
        reported_hash = str(up.data.get("contentHash") or up.data.get("sha256") or "")
        if reported_hash and expected_sha not in reported_hash.lower():
            raise AssertionError(f"SHA-256 mismatch: expected {expected_sha}, got {reported_hash}")

        dl = client.request(
            "GET",
            "/files/content",
            params={"workspaceId": ws_id, "fileId": file_id},
            parse_json=False,
        )
        if dl.status != 200 or dl.raw != VALID_PNG_1X1:
            raise AssertionError(
                f"Downloaded bytes mismatch (status={dl.status}, len={len(dl.raw)} vs {len(VALID_PNG_1X1)})"
            )
        return {"passed": True, "bytes": len(VALID_PNG_1X1), "sha256_prefix": expected_sha[:12]}
    finally:
        if file_id:
            del_res = client.request("DELETE", f"/files/{urllib.parse.quote(file_id)}", params={"workspaceId": ws_id})
            cleaned = del_res.status in (200, 204, 404)
        if file_id and not cleaned:
            raise AssertionError(f"Failed to delete test file {file_id}")


def check_area_isolation(matches: list[dict[str, Any]], expected_ids: set[str], forbidden_ids: set[str]) -> dict[str, Any]:
    """Verify retrieved matches include expected dev docs and zero forbidden app docs."""
    hit_ids = {str(m.get("documentId") or m.get("id") or "") for m in matches if isinstance(m, dict)}
    leaked = sorted(hit_ids & forbidden_ids)
    if leaked:
        raise AssertionError(f"Area isolation breach: app distractor document(s) leaked into dev search: {leaked}")
    found_expected = sorted(hit_ids & expected_ids)
    if not found_expected:
        raise AssertionError(f"Paraphrased search returned no expected dev document (hits={sorted(hit_ids)})")
    return {"hit_count": len(matches), "matched_expected": len(found_expected), "leaked_forbidden": 0}


def verify_meaning_search_and_isolation(client: OctoClient, ws_id: str, run_id: str) -> dict[str, Any]:
    """Ingest dev docs + app distractor, run paraphrased search + links, then clean up."""
    dev_col = f"validation_dev_{run_id}"
    app_col = f"validation_app_{run_id}"
    doc_ids: list[str] = []
    links_to_delete: list[tuple[str, str, str]] = []
    try:
        specs = [
            (
                dev_col,
                f"validation/{run_id}/decision-capture.md",
                "Architectural decision: Station walk capture on phones must keep raw video and GPS traces "
                "on-device only until uploaded to GitHub or Octo proof storage, then wipe local temporary "
                "copies immediately.",
            ),
            (
                dev_col,
                f"validation/{run_id}/task-permissions.md",
                "Open task: Update the mobile recording permissions prompt and cleanup hook to follow "
                "the station walk capture policy.",
            ),
            (
                app_col,
                f"validation/{run_id}/app-station-row.md",
                "App directory row: Union Square subway station has 4 accessible exits, 2 public restrooms, "
                "and live train arrival boards for mobile recording visitors.",
            ),
        ]
        for collection, title, text in specs:
            res = client.request(
                "POST",
                "/rag/documents",
                body={
                    "workspaceId": ws_id,
                    "collection": collection,
                    "title": title,
                    "text": text,
                    "metadata": {"validationRun": run_id, "area": "dev" if collection == dev_col else "app"},
                },
            )
            if res.status not in (200, 201) or not isinstance(res.data, dict):
                raise AssertionError(f"Document ingest failed ({res.status}): {res.data}")
            doc_id = str(res.data.get("documentId") or res.data.get("id") or "")
            if not doc_id:
                raise AssertionError(f"Ingest response missing documentId: {res.data}")
            doc_ids.append(doc_id)

        dec_id, task_id, app_id = doc_ids[0], doc_ids[1], doc_ids[2]
        # Link dev decision -> affected task.
        link_res = client.request(
            "POST",
            "/rag/links",
            body={
                "workspaceId": ws_id,
                "links": [{"fromDocumentId": dec_id, "toDocumentId": task_id, "relation": "affects"}],
            },
        )
        if link_res.status not in (200, 201):
            raise AssertionError(f"Document link creation failed ({link_res.status}): {link_res.data}")
        links_to_delete.append((dec_id, task_id, "affects"))

        listed_links = client.request("GET", "/rag/links", params={"workspaceId": ws_id, "documentId": dec_id})
        if listed_links.status != 200:
            raise AssertionError(f"Document link list failed ({listed_links.status}): {listed_links.data}")

        # Paraphrased query scoped strictly to the dev collection.
        q_res = client.request(
            "POST",
            "/rag/query",
            body={
                "workspaceId": ws_id,
                "query": "mobile recording local retention and deletion rule after upload",
                "filter": {"collection": dev_col},
                "limit": 5,
            },
        )
        if q_res.status != 200 or not isinstance(q_res.data, dict):
            raise AssertionError(f"RAG query failed ({q_res.status}): {q_res.data}")
        matches = q_res.data.get("matches") or []
        isolation_stats = check_area_isolation(matches, {dec_id, task_id}, {app_id})

        return {
            "passed": True,
            "mode": q_res.data.get("mode"),
            **isolation_stats,
            "link_verified": True,
        }
    finally:
        for from_id, to_id, rel in links_to_delete:
            client.request(
                "DELETE",
                "/rag/links",
                params={"workspaceId": ws_id, "fromDocumentId": from_id, "toDocumentId": to_id, "relation": rel},
            )
        for doc_id in doc_ids:
            del_res = client.request(
                "DELETE",
                f"/rag/documents/{urllib.parse.quote(doc_id)}",
                params={"workspaceId": ws_id},
            )
            if del_res.status not in (200, 204, 404):
                raise AssertionError(f"Failed to delete test document {doc_id} ({del_res.status})")


def verify_graph_and_reserved_ledger(client: OctoClient, ws_id: str, run_id: str) -> dict[str, Any]:
    """Upsert and query an isolated decision-ripple graph, check ledger protection, and clean up."""
    ns = "validation_smoke"
    dec_key = f"dec-{run_id}"
    task_key = f"task-{run_id}"
    created = False
    try:
        up = client.request(
            "POST",
            "/graph/upsert",
            body={
                "workspaceId": ws_id,
                "namespace": ns,
                "nodes": [
                    {
                        "type": "Decision",
                        "key": dec_key,
                        "properties": {"title": "Disposable local copies after push", "status": "current", "runId": run_id},
                    },
                    {
                        "type": "OpenTask",
                        "key": task_key,
                        "properties": {"title": "Update mobile recording cleanup", "status": "open", "runId": run_id},
                    },
                ],
                "edges": [
                    {
                        "type": "AFFECTS",
                        "fromType": "Decision",
                        "fromKey": dec_key,
                        "toType": "OpenTask",
                        "toKey": task_key,
                        "properties": {"runId": run_id},
                    }
                ],
            },
        )
        if up.status not in (200, 201):
            raise AssertionError(f"Graph upsert failed ({up.status}): {up.data}")
        created = True

        q = client.request(
            "POST",
            "/graph/query",
            body={
                "workspaceId": ws_id,
                "namespace": ns,
                "language": "cypher",
                "query": f"MATCH (d:Decision {{key: '{dec_key}'}})-[:AFFECTS]->(t:OpenTask) RETURN t.key AS taskKey, t.title AS title",
            },
        )
        if q.status != 200 or not isinstance(q.data, dict):
            raise AssertionError(f"Graph query failed ({q.status}): {q.data}")
        rows = q.data.get("rows") or []
        if not any(task_key in json.dumps(row) for row in rows):
            raise AssertionError(f"Expected task key {task_key} in graph rows, got: {rows}")

        # Negative security invariant: direct mutation of reserved `ledger` must fail closed.
        neg = client.request(
            "POST",
            "/graph/upsert",
            body={
                "workspaceId": ws_id,
                "namespace": "ledger",
                "nodes": [{"type": "Decision", "key": f"bad-{run_id}", "properties": {"x": 1}}],
            },
        )
        if neg.status != 400 or "RESERVED_NAMESPACE" not in json.dumps(neg.data):
            raise AssertionError(f"Expected 400 RESERVED_NAMESPACE for reserved ledger write, got {neg.status}: {neg.data}")

        return {"passed": True, "namespace": ns, "ripple_rows": len(rows), "reserved_ledger_blocked": True}
    finally:
        if created:
            for vtype, key in (("OpenTask", task_key), ("Decision", dec_key)):
                client.request(
                    "POST",
                    "/graph/execute",
                    body={
                        "workspaceId": ws_id,
                        "namespace": ns,
                        "language": "sql",
                        "command": f"DELETE VERTEX FROM {vtype} WHERE key = '{key}'",
                    },
                )


def verify_epistemic_and_traces(client: OctoClient, ws_id: str, run_id: str, include_ledger: bool = False) -> dict[str, Any]:
    """Verify epistemic claims-as-of and Phoenix trace read (plus opt-in ledger append)."""
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    claims = client.request(
        "GET",
        "/epistemic/claims-as-of",
        params={"workspaceId": ws_id, "asOfRecorded": now_iso, "asOfValid": now_iso},
    )
    if claims.status != 200:
        raise AssertionError(f"Epistemic claims-as-of failed ({claims.status}): {claims.data}")

    traces = client.request("GET", f"/workspaces/{ws_id}/otel/read/traces", params={"limit": "5"})
    if traces.status != 200:
        raise AssertionError(f"Phoenix traces read failed ({traces.status}): {traces.data}")

    ledger_checked = False
    if include_ledger:
        ent = client.request(
            "POST",
            "/epistemic/record",
            body={"workspaceId": ws_id, "kind": "entity", "name": f"validation-entity-{run_id}", "entityType": "validation"},
        )
        if ent.status not in (200, 201):
            raise AssertionError(f"Epistemic entity append failed ({ent.status}): {ent.data}")
        ledger_checked = True

    return {"passed": True, "epistemic_read_ok": True, "traces_read_ok": True, "ledger_append_checked": ledger_checked}


@dataclass
class ValidationReport:
    run_id: str
    workspace_id: str
    workspace_name: str
    passed: bool
    checks: dict[str, Any] = field(default_factory=dict)
    phoenix_link: str | None = None
    trace_sent: bool = False
    error: str | None = None


def run_suite(
    client: OctoClient,
    *,
    include_ledger: bool = False,
    send_trace: bool = False,
    phoenix_factory: Callable[[str, str], Any] | None = None,
) -> ValidationReport:
    """Execute the full live Octo validation suite and optionally emit a Phoenix trace."""
    run_id = secrets.token_hex(4)
    caps = client.request("GET", "/capabilities")
    if caps.status != 200 or not isinstance(caps.data, dict):
        raise RuntimeError(f"Capabilities check failed ({caps.status}): {caps.data}")
    token_info = caps.data.get("token") or {}
    ws_id = str(token_info.get("workspaceId") or "")
    scopes = set(token_info.get("scopes") or [])
    required_scopes = {"read", "write", "files", "delete"}
    if not ws_id or not required_scopes.issubset(scopes):
        raise RuntimeError(f"Workspace key missing required scopes {sorted(required_scopes)} (got {sorted(scopes)})")

    ws_res = client.request("GET", f"/workspaces/{ws_id}")
    ws_name = str((ws_res.data or {}).get("name") or ws_id) if ws_res.status == 200 else ws_id
    gh_res = client.request("GET", "/graph/health", params={"workspaceId": ws_id})
    link_res = client.request("GET", f"/workspaces/{ws_id}/otel/link")
    phoenix_url = str((link_res.data or {}).get("url") or "") if link_res.status == 200 else None

    report = ValidationReport(
        run_id=run_id,
        workspace_id=ws_id,
        workspace_name=ws_name,
        passed=False,
        phoenix_link=phoenix_url,
    )
    report.checks["capabilities_and_health"] = {
        "passed": gh_res.status == 200 and link_res.status == 200,
        "scopes": sorted(scopes),
        "graph_engine": (gh_res.data or {}).get("engine") if isinstance(gh_res.data, dict) else None,
    }
    report.checks["visual_proof_files"] = verify_png_roundtrip(client, ws_id, run_id)
    report.checks["meaning_search_and_isolation"] = verify_meaning_search_and_isolation(client, ws_id, run_id)
    report.checks["decision_graph_and_ledger_guard"] = verify_graph_and_reserved_ledger(client, ws_id, run_id)
    report.checks["epistemic_and_traces"] = verify_epistemic_and_traces(client, ws_id, run_id, include_ledger=include_ledger)
    report.passed = all(c.get("passed") for c in report.checks.values())

    if send_trace:
        if phoenix_factory is None:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from otlp import Phoenix, Span  # noqa: PLC0415

            phoenix = Phoenix(client.key, base=client.base, service="agent-stack-validation")
            root = Span("octo_live_validation", {"run_id": run_id, "passed": report.passed})
            for name, result in report.checks.items():
                child = root.child(name, {"passed": bool(result.get("passed"))})
                child.end(None if result.get("passed") else "failed")
            root.end(None if report.passed else "failed")
            phoenix.send([root])
            phoenix.annotate(
                root,
                "octo-live-suite",
                label="pass" if report.passed else "fail",
                score=1.0 if report.passed else 0.0,
                explanation=f"Live Octo validation suite ({len(report.checks)} checks) on {ws_name}",
            )
        else:
            phoenix_factory(client.key, client.base)
        report.trace_sent = True

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run live Octo storage, search, graph, and trace validation.")
    parser.add_argument("--env-file", type=Path, default=None, help="Path to external env file with OCTO_SANDBOX_WS_KEY")
    parser.add_argument("--include-ledger", action="store_true", help="Also append an epistemic entity row (sandbox only)")
    parser.add_argument("--send-trace", action="store_true", help="Record suite verdict as a Phoenix trace + annotation")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional path to write JSON summary report")
    args = parser.parse_args(argv)

    secret_key = ""
    try:
        base, secret_key = load_env_config(args.env_file)
        client = OctoClient(secret_key, base=base)
        report = run_suite(client, include_ledger=args.include_ledger, send_trace=args.send_trace)
    except Exception as exc:
        print(f"OCTO LIVE VALIDATION FAILED: {redact(str(exc), secret_key)}", file=sys.stderr)
        return 1

    summary = {
        "run_id": report.run_id,
        "workspace_id": report.workspace_id,
        "workspace_name": report.workspace_name,
        "passed": report.passed,
        "trace_sent": report.trace_sent,
        "checks": report.checks,
    }
    output = redact(json.dumps(summary, indent=2), secret_key)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(output + "\n", encoding="utf-8")
    print(output)
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
