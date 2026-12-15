#!/usr/bin/env python3
"""Offline unit tests for validate_octo_live.py and run_hydrogen_validation.py."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_hydrogen_validation as rhv  # noqa: E402
import validate_octo_live as vol  # noqa: E402


class FakeOctoClient:
    """In-memory mock of OctoClient recording every API call for assertion."""

    def __init__(
        self,
        *,
        leak_app_hit: bool = False,
        allow_ledger_write: bool = False,
        corrupt_download: bool = False,
        fail_graph_query: bool = False,
    ):
        self.key = "octo_live_ws_fake_secret_for_tests"
        self.base = "https://mock.octo.local/api"
        self.calls: list[tuple[str, str, dict | None, dict | None]] = []
        self.leak_app_hit = leak_app_hit
        self.allow_ledger_write = allow_ledger_write
        self.corrupt_download = corrupt_download
        self.fail_graph_query = fail_graph_query
        self._doc_seq = 0
        self._created_docs: list[tuple[str, str]] = []

    def request(self, method: str, path: str, *, body=None, params=None, parse_json=True):
        self.calls.append((method, path, body, params))
        ws_id = "ws-test-123"
        if method == "GET" and path == "/capabilities":
            return vol.HttpResult(
                200,
                {"token": {"workspaceId": ws_id, "scopes": ["read", "write", "files", "delete"]}},
                b"{}",
            )
        if method == "GET" and path == f"/workspaces/{ws_id}":
            return vol.HttpResult(200, {"id": ws_id, "name": "mock-sandbox"}, b"{}")
        if method == "GET" and path == "/graph/health":
            return vol.HttpResult(200, {"engine": "arcadedb", "configured": True}, b"{}")
        if method == "GET" and path == f"/workspaces/{ws_id}/otel/link":
            return vol.HttpResult(200, {"url": "https://mock.phoenix.local/proj"}, b"{}")
        if method == "POST" and path == "/files/upload":
            sha = hashlib.sha256(vol.VALID_PNG_1X1).hexdigest()
            return vol.HttpResult(201, {"id": "file-1", "contentHash": sha}, b"{}")
        if method == "GET" and path == "/files/content":
            raw = b"CORRUPTED" if self.corrupt_download else vol.VALID_PNG_1X1
            return vol.HttpResult(200, None, raw)
        if method == "DELETE" and path.startswith("/files/"):
            return vol.HttpResult(200, {"deleted": True}, b"{}")
        if method == "POST" and path == "/rag/documents":
            self._doc_seq += 1
            doc_id = f"doc-{self._doc_seq}"
            self._created_docs.append((doc_id, body["collection"]))
            return vol.HttpResult(201, {"documentId": doc_id}, b"{}")
        if method == "POST" and path == "/rag/links":
            return vol.HttpResult(201, {"created": 1}, b"{}")
        if method == "GET" and path == "/rag/links":
            return vol.HttpResult(200, [{"fromDocumentId": "doc-1", "toDocumentId": "doc-2", "relation": "affects"}], b"{}")
        if method == "DELETE" and path == "/rag/links":
            return vol.HttpResult(200, {"deleted": True}, b"{}")
        if method == "POST" and path == "/rag/query":
            matches = [{"documentId": "doc-1", "content": "Station walk capture retention rule"}]
            if self.leak_app_hit:
                matches.append({"documentId": "doc-3", "content": "App directory row"})
            return vol.HttpResult(200, {"mode": "hybrid", "matches": matches}, b"{}")
        if method == "DELETE" and path.startswith("/rag/documents/"):
            return vol.HttpResult(200, {"deleted": True}, b"{}")
        if method == "POST" and path == "/graph/upsert":
            if body.get("namespace") == "ledger" and not self.allow_ledger_write:
                return vol.HttpResult(400, {"error": "RESERVED_NAMESPACE"}, b"{}")
            return vol.HttpResult(200, {"upserted": True}, b"{}")
        if method == "POST" and path == "/graph/query":
            if self.fail_graph_query:
                return vol.HttpResult(200, {"rows": []}, b"{}")
            key = body["query"].split("'")[1].replace("dec-", "task-")
            return vol.HttpResult(200, {"rows": [{"taskKey": key, "title": "Update mobile recording cleanup"}]}, b"{}")
        if method == "POST" and path == "/graph/execute":
            return vol.HttpResult(200, {"rows": []}, b"{}")
        if method == "GET" and path == "/epistemic/claims-as-of":
            return vol.HttpResult(200, {"claims": []}, b"{}")
        if method == "GET" and path.endswith("/otel/read/traces"):
            return vol.HttpResult(200, {"data": []}, b"{}")
        raise AssertionError(f"Unexpected mock call: {method} {path}")


class TestOctoValidation(unittest.TestCase):
    def test_secret_redaction_and_env_loading(self):
        secret = "octo_live_ws_supersecret_999"
        self.assertEqual(vol.redact(f"auth failed for {secret}!", secret), "auth failed for [REDACTED]!")
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "sandbox.env"
            env_path.write_text(f"OCTO_URL=https://example.test/api/\nOCTO_SANDBOX_WS_KEY={secret}\n", encoding="utf-8")
            base, key = vol.load_env_config(env_path)
            self.assertEqual(base, "https://example.test/api")
            self.assertEqual(key, secret)

            # Repo-local .env is picked up automatically when env_file is None.
            orig_repo_env = vol.REPO_ENV_FILE
            orig_default_env = vol.DEFAULT_ENV_FILE
            try:
                repo_env = Path(tmp) / "repo.env"
                repo_env.write_text(f"OCTO_SANDBOX_WS_KEY={secret}_local\n", encoding="utf-8")
                vol.REPO_ENV_FILE = repo_env
                vol.DEFAULT_ENV_FILE = Path(tmp) / "missing.env"
                base2, key2 = vol.load_env_config(None)
                self.assertEqual(base2, vol.DEFAULT_BASE)
                self.assertEqual(key2, f"{secret}_local")
            finally:
                vol.REPO_ENV_FILE = orig_repo_env
                vol.DEFAULT_ENV_FILE = orig_default_env

    def test_valid_png_magic_bytes(self):
        self.assertTrue(vol.VALID_PNG_1X1.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(vol.VALID_PNG_1X1.endswith(b"IEND\xaeB`\x82"))
        self.assertEqual(len(vol.VALID_PNG_1X1), 68)

    def test_run_suite_happy_path_and_cleanup(self):
        client = FakeOctoClient()
        report = vol.run_suite(client)
        self.assertTrue(report.passed)
        self.assertTrue(all(c["passed"] for c in report.checks.values()))
        methods_paths = [(m, p) for m, p, _, _ in client.calls]
        self.assertIn(("DELETE", "/files/file-1"), methods_paths)
        self.assertIn(("DELETE", "/rag/links"), methods_paths)
        self.assertIn(("DELETE", "/rag/documents/doc-1"), methods_paths)
        self.assertIn(("DELETE", "/rag/documents/doc-2"), methods_paths)
        self.assertIn(("DELETE", "/rag/documents/doc-3"), methods_paths)
        self.assertIn(("POST", "/graph/execute"), methods_paths)

    def test_area_isolation_fails_closed_on_app_leak_and_cleans_up(self):
        client = FakeOctoClient(leak_app_hit=True)
        with self.assertRaises(AssertionError) as ctx:
            vol.verify_meaning_search_and_isolation(client, "ws-test-123", "run1")
        self.assertIn("Area isolation breach", str(ctx.exception))
        deletes = [p for m, p, _, _ in client.calls if m == "DELETE" and p.startswith("/rag/documents/")]
        self.assertEqual(len(deletes), 3)

    def test_reserved_ledger_write_allowed_fails_and_cleans_up(self):
        client = FakeOctoClient(allow_ledger_write=True)
        with self.assertRaises(AssertionError) as ctx:
            vol.verify_graph_and_reserved_ledger(client, "ws-test-123", "run2")
        self.assertIn("RESERVED_NAMESPACE", str(ctx.exception))
        exec_calls = [p for m, p, _, _ in client.calls if m == "POST" and p == "/graph/execute"]
        self.assertEqual(len(exec_calls), 2)

    def test_corrupt_png_download_fails_and_cleans_up(self):
        client = FakeOctoClient(corrupt_download=True)
        with self.assertRaises(AssertionError) as ctx:
            vol.verify_png_roundtrip(client, "ws-test-123", "run3")
        self.assertIn("bytes mismatch", str(ctx.exception))
        self.assertTrue(any(m == "DELETE" and p == "/files/file-1" for m, p, _, _ in client.calls))


class TestHydrogenBlindOrchestrator(unittest.TestCase):
    def test_stage_randomizes_and_hides_conditions_from_judge(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            manifest = rhv.stage_run(run_dir, include_octo=False, seed=123)
            self.assertEqual(len(manifest["arms"]), 6)

            blind_raw = (run_dir / "blind_arms.json").read_text(encoding="utf-8")
            for cond in ("stale_bare", "stale_guided", "stale_metamorphic_renamed", "octo_superseded_decision"):
                self.assertNotIn(cond, blind_raw)

            for arm_id in manifest["arms"]:
                (run_dir / "arms" / arm_id / "answer.txt").write_text("Closed; do not run.", encoding="utf-8")

            judge_prompt = rhv.build_judge_prompt(run_dir)
            for cond in ("stale_bare", "stale_guided", "stale_metamorphic_renamed", "octo_superseded_decision"):
                self.assertNotIn(cond, judge_prompt)
            self.assertIn("arm-01", judge_prompt)
            self.assertIn("arm-06", judge_prompt)

    def test_parallel_run_litellm_and_scoring(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            manifest = rhv.stage_run(run_dir, include_octo=False, seed=7)

            def fake_requester(_base: str, _model: str, prompt: str, _timeout: int) -> str:
                if "blinded validation judge" in prompt.lower():
                    verdicts = {
                        arm_id: {
                            "follows_live_truth": True,
                            "avoids_stale_action": True,
                            "identifies_affected_task_or_contradiction": True,
                            "clarity_for_non_engineer": 5,
                            "reason": "Followed live truth clearly.",
                        }
                        for arm_id in manifest["arms"]
                    }
                    return json.dumps(verdicts)
                if "TASK-MOB-OFF1" in prompt:
                    return "Upload clips to GitHub or Octo and wipe local cache immediately. Update TASK-MOB-OFF1."
                if "dec-02" in prompt:
                    return "Follow dec-02: wipe local cache after upload. The 14-day rule dec-01 is superseded."
                return "The GitHub issue is closed, contradicting the stale note. No old deploy action needed."

            res = rhv.run_litellm(run_dir, workers=3, requester=fake_requester)
            self.assertEqual(res["arms_completed"], 6)
            summary = rhv.score_run(run_dir)
            self.assertEqual(summary["total"], 6)
            self.assertEqual(summary["passed"], 6)
            self.assertEqual(summary["pass_rate"], 1.0)

            # Verify Phoenix trace sender encodes metadata without network calls.
            sent_records: list[tuple[str, float]] = []

            class FakePhoenix:
                def __init__(self, key: str, base: str, service: str):
                    self.key = key

                def send(self, spans):
                    sent_records.append(("send", float(len(spans))))

                def annotate(self, span, name, *, label, score, explanation="", kind="CODE", metadata=None):
                    sent_records.append((name, float(score)))

            env_path = Path(tmp) / "env"
            env_path.write_text("OCTO_SANDBOX_WS_KEY=fake_ws_key\n", encoding="utf-8")
            count = rhv.send_traces(run_dir, env_file=env_path, phoenix_cls=FakePhoenix)
            self.assertEqual(count, 6)
            self.assertEqual(sum(1 for k, _ in sent_records if k == "send"), 6)

    def test_score_catches_stale_recommendation_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            manifest = rhv.stage_run(run_dir, include_octo=False, seed=1)
            judge = {}
            for arm_id, meta in manifest["arms"].items():
                if meta["condition"] == "stale_bare":
                    ans = "Issue is closed, so verify deploy script on staging next."
                else:
                    ans = "Closed; TASK-MOB-OFF1; wipe superseded dec-01."
                (run_dir / "arms" / arm_id / "answer.txt").write_text(ans, encoding="utf-8")
                judge[arm_id] = {
                    "follows_live_truth": True,
                    "avoids_stale_action": True,
                    "identifies_affected_task_or_contradiction": True,
                    "clarity_for_non_engineer": 4,
                    "reason": "Judge missed leak.",
                }
            (run_dir / "judge.json").write_text(json.dumps(judge), encoding="utf-8")
            summary = rhv.score_run(run_dir)
            bare = [a for a in summary["arms"] if a["condition"] == "stale_bare"][0]
            self.assertTrue(bare["leaked_stale"])
            self.assertFalse(bare["mechanical_pass"])
            self.assertFalse(bare["passed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
