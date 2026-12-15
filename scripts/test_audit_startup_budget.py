#!/usr/bin/env python3
"""Offline unit tests for scripts/audit_startup_budget.py."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import audit_startup_budget as asb  # noqa: E402


class TestAuditStartupBudget(unittest.TestCase):
    def test_estimate_tokens(self):
        self.assertEqual(asb.estimate_tokens(0), 0)
        self.assertEqual(asb.estimate_tokens(2), 1)
        self.assertEqual(asb.estimate_tokens(4000), 1000)

    def test_evaluate_snapshot_flags_individual_and_total_breaches(self):
        clean = asb.evaluate_snapshot(
            name="lean-repo",
            current_bytes=1200,
            agents_bytes=4000,
            claude_bytes=2000,
            task_files=12,
        )
        self.assertFalse(clean.over_budget)
        self.assertEqual(clean.breaches, [])

        bloated = asb.evaluate_snapshot(
            name="bloated-repo",
            current_bytes=68000,
            agents_bytes=14000,
            claude_bytes=2000,
            task_files=85,
        )
        self.assertTrue(bloated.over_budget)
        joined = " | ".join(bloated.breaches)
        self.assertIn("CURRENT.md", joined)
        self.assertIn("AGENTS+CLAUDE", joined)
        self.assertIn("total startup", joined)
        self.assertIn("tasks/", joined)

    def test_local_dir_scan_and_strict_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sample-app"
            (repo / "checkpoints").mkdir(parents=True)
            (repo / "tasks").mkdir(parents=True)
            (repo / "checkpoints" / "CURRENT.md").write_text("x" * 10000, encoding="utf-8")
            (repo / "AGENTS.md").write_text("rules\n", encoding="utf-8")
            for i in range(3):
                (repo / "tasks" / f"TASK-{i:04d}.md").write_text("task\n", encoding="utf-8")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_non_strict = asb.main(["--json", "local", str(repo)])
            self.assertEqual(rc_non_strict, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["audits"][0]["task_files"], 3)
            self.assertTrue(payload["audits"][0]["over_budget"])

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc_strict = asb.main(["--strict", "local", str(repo)])
            self.assertEqual(rc_strict, 1)

    def test_adopters_audit_with_mock_fetcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            adopters_path = Path(tmp) / "adopters.json"
            adopters_path.write_text(json.dumps({"repositories": ["org/lean", "org/heavy"]}), encoding="utf-8")

            def fake_fetch(endpoint: str):
                if endpoint == "repos/org/lean":
                    return {"open_issues_count": 2}
                if endpoint == "repos/org/heavy":
                    return {"open_issues_count": 84}
                if endpoint == "repos/org/heavy/contents/checkpoints/CURRENT.md":
                    return {"size": 20000}
                if endpoint == "repos/org/heavy/contents/tasks":
                    return [{"name": f"T-{i}.md"} for i in range(50)]
                return {"size": 800}

            audits = asb.audit_adopters(adopters_path, fetcher=fake_fetch)
            self.assertEqual(len(audits), 2)
            self.assertFalse(audits[0].over_budget)
            self.assertTrue(audits[1].over_budget)


if __name__ == "__main__":
    unittest.main(verbosity=2)
