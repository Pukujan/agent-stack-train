"""Offline checks for generated adopter rules, PR evidence and setup branch safety."""

from __future__ import annotations

import base64
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "pcm/src")]

from continuity.cli import main as continuity  # noqa: E402
from stack_service import repo_governance as gov  # noqa: E402

REPO = "studio/map"
FIXTURE = ROOT / "pcm/tests/fixtures/pr_review/good-small-fix.json"
ADOPTER = ".github/workflows/acs-adopter-check.yml"
REVIEW = ".github/workflows/acs-pr-review.yml"


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(FIXTURE.read_text(encoding="utf-8"))["data"]
        self.pr = self.data["pr"]
        self.body = self.pr["body"]
        self.head = self.pr["head_sha"]

    def review(self, body, *, strict=True):
        self.pr["body"] = body
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as output:
            path = Path(directory) / "pr.json"
            path.write_text(json.dumps(self.data), encoding="utf-8")
            args = ["pr-review", "--repo", self.data["repo"], "--from-json", str(path)]
            code = continuity([*args, "--strict"] if strict else args)
            return code, output.getvalue()

    def test_real_pcm_strict_review_and_warning_mode(self):
        self.assertEqual(self.review(self.body)[0], 0)
        for old, new, finding in (
            ("**Assumed**", "**Unknown**", "card-assumed-missing"),
            ("Closes #12", "No issue", "no-issue"),
            ("## Human outcome", "## Missing", "missing section"),
            (self.head, "a" * 40, "receipt-stale"),
        ):
            with self.subTest(finding):
                changed = self.body.replace(old, new)
                code, output = self.review(changed)
                self.assertEqual(code, 1)
                self.assertIn(finding, output)
                self.assertEqual(self.review(changed, strict=False)[0], 0)
        self.data["files"].append({"path": "Map.tsx"})
        code, output = self.review(self.body)
        self.assertEqual(code, 1)
        self.assertIn("screen-without-picture", output)

    def test_strict_adopter_needs_current_populated_receipt_even_without_pass_claim(self):
        self.assertEqual(gov._evidence_errors(self.body, self.head, ["map.py"]), [])
        no_claim = self.body.split("<details>")[0].replace("the search tests pass, and ", "")
        self.assertEqual(self.review(no_claim)[0], 0)
        for bad in (
            no_claim, self.body.replace(self.head, self.head[:7]),
            self.body.replace('"checks": [', '"checks": [], "old": ['),
            self.body.replace('"result": "pass"', '"result": "fail"'),
            self.body.replace('"result": "pass"', '"result": "pass", "exit_code": 2'),
            self.body.replace('"command"', '"unused"'),
        ):
            self.assertTrue(gov._evidence_errors(bad, self.head, ["map.py"]))

    def test_screen_needs_distinct_comparison_images_or_recording(self):
        before = "![before](https://assets.example/before.png)"
        after = "![after](https://assets.example/after.png)"
        def errors(media):
            body = self.body.replace("## Before and after", "## Before and after\n\n" + media)
            return gov._evidence_errors(body, self.head, ["map.TSX"])

        for missing in ("", before, before + before, before + "<!-- " + after + " -->",
                        before + " " + chr(96) + after + chr(96),
                        before + "\n\n## Unrelated section\n" + after,
                        before + after.replace("after.png", "before.png?x=1"),
                        before + " ![after](file:///tmp/after.png)"):
            self.assertTrue(errors(missing), missing)
        self.assertFalse(errors(before + " " + after))
        self.assertFalse(errors(before + ' <img src="https://assets.example/after.png"/>'))
        self.assertFalse(errors("https://assets.example/before-after.mp4"))
        self.assertTrue(gov._evidence_errors(self.body.replace("## Before and after", "## Elsewhere"),
                                             self.head, ["map.py"]))

    def test_review_only_reads_file_metadata_and_fails_on_partial_results(self):
        event = {"repository": {"full_name": REPO}, "pull_request": {
            "head": {"sha": self.head}, "number": 42, "changed_files": 2, "body": self.body,
        }}
        with patch.object(gov.subprocess, "run") as gh, redirect_stdout(io.StringIO()):
            gh.return_value.stdout = '[[{"filename":"a.py"}],[{"filename":"b.py"}]]'
            self.assertEqual(gov._check_event(event), 0)
            self.assertEqual(gh.call_args.args[0], [
                "gh", "api", "--paginate", "--slurp", f"repos/{REPO}/pulls/42/files?per_page=100",
            ])
            gh.return_value.stdout = '[[{"filename":"a.py"}]]'
            self.assertEqual(gov._check_event(event), 1)
            gh.return_value.stdout = '[[{"filename":"a.py"}],[{"filename":"b.css"}]]'
            self.assertEqual(gov._check_event(event), 1)
            gh.return_value.stdout = '[[{"filename":"a.py"},{"filename":"b.txt","previous_filename":"b.css"}]]'
            self.assertEqual(gov._check_event(event), 1)

    def test_adopter_workflows_read_only_trusted_helpers(self):
        strict = gov._render_adopter_check_workflow(strict=True)
        self.assertIn(r"""printf '%s\n' "$PR_BODY" """.strip(), strict)
        self.assertEqual(strict.count("actions/checkout@"), 1)
        self.assertIn("repository: Pukujan/agent-stack-train", strict)
        self.assertIn("--require-link", strict)
        self.assertIn("stack_service.repo_governance", strict)
        self.assertNotIn("stack_service.repo_governance", gov._render_adopter_check_workflow(strict=False))
        self.assertIn("--strict", gov._render_pr_review_workflow(strict=True))
        self.assertNotIn("--strict", gov._render_pr_review_workflow(strict=False))


class Repository:
    """Simulate repository contents, PR proposals and active rules for one default branch."""

    def __init__(self):
        self.files = {"stable": {"AGENTS.md": "# Keep these project instructions\n"}}
        self.rulesets = [{"name": "Release approvals", "id": 8, "enforcement": "active"}]
        self.classic = {}
        self.writes = []
        self.failure = None

    def __call__(self, method, path, payload, token):
        self_path = f"repos/{REPO}"
        assert path == self_path or path.startswith(self_path + "/")
        rel = path[len(self_path):]
        if method != "GET":
            self.writes.append((method, rel, payload))
        if self.failure == (method, rel):
            return 403, {}
        if rel == "":
            return 200, {"default_branch": "stable", "private": True}
        if rel.startswith("/contents/"):
            name, _, ref = rel.removeprefix("/contents/").partition("?ref=")
            if method == "GET":
                contents = self.files[unquote(ref)].get(name)
                if contents is None:
                    return 404, {}
                return 200, {"sha": "source", "content": base64.b64encode(contents.encode()).decode()}
            assert method == "PUT" and payload["branch"] == gov.GOV_BRANCH
            self.files[gov.GOV_BRANCH][name] = base64.b64decode(payload["content"]).decode()
            return 201, {}
        if rel == "/git/ref/heads/stable":
            return 200, {"object": {"sha": "default-head"}}
        if rel == "/git/refs":
            assert payload == {"ref": "refs/heads/" + gov.GOV_BRANCH, "sha": "default-head"}
            if gov.GOV_BRANCH in self.files:
                return 422, {}
            self.files[gov.GOV_BRANCH] = self.files["stable"].copy()
            return 201, {}
        if rel == "/pulls":
            return 201, {"html_url": f"https://github.com/{REPO}/pull/51"}
        if rel == "/branches/stable/protection":
            return 200, self.classic
        if rel == "/rules/branches/stable":
            return 200, [rule for entry in self.rulesets for rule in entry.get("rules", [])]
        if rel == "/rulesets":
            if method == "GET":
                return 200, self.rulesets
            assert method == "POST"
            self.rulesets.append(payload)
            return 201, {}
        raise AssertionError((method, path))

    def apply(self, **options):
        return gov.apply_repo_governance("fixture", REPO, gh_api=self, **options)

    def inspect(self):
        return gov.inspect_repo_governance("fixture", REPO, gh_api=self)


class AdopterTests(unittest.TestCase):
    def test_guidance_is_automatic_preserves_project_and_stops_for_review(self):
        existing = "# Existing rules\n\nKeep the release notes.\n"
        merged = gov._merge_agents_md(existing)
        self.assertTrue(merged.startswith(existing))
        self.assertEqual(gov._merge_agents_md(merged), merged)
        for term in ("stack_start_task", "stack_get_governance_and_scope", "stack_coordinate_task",
                     "expected_revision", "owned_by_me", "request_id", "stack_record_decision",
                     "release", "block", "PCM", "OIO", "CGM", "human-sounding-writing", "commit subjects",
                     "verify-receipt", "running app", "Stop at review", "Never approve"):
            self.assertIn(term, merged)
        with self.assertRaises(gov.ValidationError):
            gov._merge_agents_md(existing + gov.LIVE_GOV_START)

    def test_setup_proposes_review_before_it_requires_new_jobs(self):
        repo = Repository()
        original = repo.rulesets[0].copy()
        result = repo.apply()
        self.assertEqual(result["branch_protection_status"], "pending_merge")
        self.assertEqual(result["applied_via"], "pull_request")
        self.assertFalse(result["ready"])
        self.assertEqual(list(repo.files["stable"]), ["AGENTS.md"])
        self.assertIn("Keep these project instructions", repo.files[gov.GOV_BRANCH]["AGENTS.md"])
        setup = next(data for method, path, data in repo.writes if path == "/pulls")
        self.assertEqual(setup["base"], "stable")
        self.assertNotIn("Refs #1", setup["body"])
        self.assertNotIn("@acs-workspace", setup["body"])
        self.assertTrue(result["checks"]["approval_required"])
        self.assertFalse(result["checks"]["branch_protection"])
        repo.files["stable"] = repo.files.pop(gov.GOV_BRANCH)
        ready = repo.apply()
        self.assertEqual(ready["applied_via"], "unchanged")
        self.assertTrue(ready["ready"])
        self.assertEqual(repo.rulesets[0], original)
        self.assertFalse(any(method == "PUT" and path.startswith("/rulesets") for method, path, _ in repo.writes))
        gate = repo.rulesets[-1]
        self.assertEqual(gate["conditions"], {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}})
        rules = {r["type"]: r.get("parameters") for r in gate["rules"]}
        self.assertEqual(rules["pull_request"]["required_approving_review_count"], 1)
        self.assertTrue(rules["pull_request"]["dismiss_stale_reviews_on_push"])
        self.assertTrue(rules["required_status_checks"]["strict_required_status_checks_policy"])
        contexts = rules["required_status_checks"]["required_status_checks"]
        self.assertEqual({c["context"] for c in contexts}, {"ACS PR check", "review"})
        repo.writes.clear()
        self.assertTrue(repo.apply()["ready"])
        self.assertFalse(repo.writes)
        repo.files["stable"][REVIEW] = gov._render_pr_review_workflow(strict=False)
        self.assertFalse(repo.inspect()["ready"])

    def test_existing_unrelated_and_same_named_rules_do_not_count_as_ready_or_get_overwritten(self):
        repo = Repository()
        repo.apply()
        repo.files["stable"] = repo.files.pop(gov.GOV_BRANCH)
        repo.rulesets.append({"name": gov.RULESET_NAME, "id": 9, "enforcement": "active"})
        repo.writes.clear()
        state = repo.apply()
        self.assertFalse(state["ready"])
        self.assertEqual(state["branch_protection_status"], "review_existing_rules")
        self.assertFalse(repo.writes)
        repo.classic = {"required_status_checks": {"strict": True, "contexts": ["ACS PR check", "review"]}}
        self.assertTrue(repo.inspect()["ready"])
        repo.rulesets = []
        self.assertFalse(repo.inspect()["ready"])
        repo.classic["required_pull_request_reviews"] = {
            "required_approving_review_count": 2, "dismiss_stale_reviews": True,
        }
        self.assertTrue(repo.inspect()["ready"])
        repo.classic["required_status_checks"]["strict"] = False
        self.assertFalse(repo.inspect()["ready"])

    def test_unsupported_plan_and_incomplete_setup_are_never_verified(self):
        repo = Repository()
        repo.failure = ("POST", "/rulesets")
        result = repo.apply()
        self.assertEqual(result["branch_protection_status"], "plan_gated")
        self.assertFalse(result["ready"])
        for path in ("/git/refs", "/pulls", "/contents/AGENTS.md"):
            repo = Repository()
            repo.failure = ("POST" if path != "/contents/AGENTS.md" else "PUT", path)
            with self.assertRaises(gov.ValidationError):
                repo.apply()
            self.assertFalse(any(rel == "/rulesets" for _, rel, _ in repo.writes))
            self.assertEqual(list(repo.files["stable"]), ["AGENTS.md"])

    def test_existing_branch_is_never_repurposed(self):
        repo = Repository()
        repo.files[gov.GOV_BRANCH] = {"AGENTS.md": "Another person's changes"}
        with self.assertRaises(gov.ValidationError):
            repo.apply()
        self.assertEqual(repo.files[gov.GOV_BRANCH]["AGENTS.md"], "Another person's changes")

    def test_agent_instructions_use_the_latest_file_from_the_setup_branch(self):
        repo = Repository()
        repo.files[gov.GOV_BRANCH] = {"AGENTS.md": "New instruction added after the initial read"}
        gov._put_file(repo, "fixture", REPO, "AGENTS.md", gov.GOV_BRANCH,
                      gov._merge_agents_md("Old instructions"), "Update instructions")
        updated = repo.files[gov.GOV_BRANCH]["AGENTS.md"]
        self.assertIn("New instruction", updated)
        self.assertNotIn("Old instructions", updated)
        self.assertIn(gov.AGENTS_GOV_BLOCK, updated)

    def test_warning_mode_does_not_claim_strict_readiness(self):
        repo = Repository()
        repo.apply(strict=False)
        repo.files["stable"] = repo.files.pop(gov.GOV_BRANCH)
        result = repo.apply(strict=False)
        self.assertFalse(result["ready"])
        self.assertNotIn("--strict", repo.files["stable"][REVIEW])
        self.assertEqual(repo.files["stable"][ADOPTER], gov.ADOPTER_CHECK_WORKFLOW)


if __name__ == "__main__":
    unittest.main()
