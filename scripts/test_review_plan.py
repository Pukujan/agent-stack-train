"""Project enrollment with a disposable checkout and a read-only fake GitHub API."""

import base64
import copy
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stack_service import review_hook, review_plan  # noqa: E402
from stack_service.delivery import _checkpoint, checked  # noqa: E402


REPO = "lab/map"
BRANCH = "codex/12-stations"
PARENT = "/issues/12/parent"
CHILDREN = "/issues/7/sub_issues?per_page=100&page="
TIP = "a" * 40
TEMPLATE = f"/contents/.github/acs-review.json?ref={TIP}"


def issue(number, *, state="open", total=0):
    return {
        "id": 3000 + number, "number": number, "state": state,
        "repository_url": f"https://api.github.com/repos/{REPO}",
        "sub_issues_summary": {"total": total},
    }


class ReviewPlan(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0",
        }, clear=True))
        self.root = self.home / "work"
        self.root.mkdir()
        checked(self.root, "git", "init", "-b", BRANCH)
        checked(self.root, "git", "remote", "add", "origin", f"https://github.com/{REPO}.git")
        self.check = self.home / "check.py"
        self.check.write_text("raise RuntimeError('must never run during planning')")
        self.policy = {
            "root": str(self.root), "repo": REPO, "org": "demo", "apps": ["codex", "claude"],
            "github_user": "alex", "branch_prefixes": ["codex/", "review/"],
            "verifier": str(self.check), "verifier_sha256": hashlib.sha256(self.check.read_bytes()).hexdigest(),
            "files": ["src/stations.py"], "check": "Search", "evidence": "Fixture checks passed.",
            "before": "Riders could miss a station.", "question": "Can you find your station?",
            "assumption": "Names are case insensitive.", "unchanged": "The station list is unchanged.",
        }
        self.actor = "Alex"
        self.responses = {
            "": {"full_name": REPO, "private": True, "archived": False, "disabled": False,
                 "default_branch": "main", "permissions": {"push": True}},
            "/issues/12": {**issue(12), "title": "Find nearby stations", "body": "private-body"},
            PARENT: issue(7, total=4),
            CHILDREN + "1": [issue(23), issue(10, state="closed"), issue(14, state="closed"), issue(12)],
        }
        self.calls = []
        self.enterContext(patch.object(review_plan, "checked", self.command))

    def command(self, root, tool, *args):
        self.assertEqual(root, self.root)
        if tool == "git":
            self.assertIn(args[0], ("branch", "rev-parse", "remote"))
            return checked(root, tool, *args)
        self.assertEqual(tool, "gh")
        self.assertEqual(len(args), 4)
        self.assertEqual((args[0], args[2]), ("api", "--jq"))
        self.assertNotIn("body", args[3])
        self.calls.append(args[1])
        if args[1] == "user":
            self.assertEqual(args[3], ".login")
            return self.actor
        self.assertTrue(args[1].startswith("repos/" + REPO))
        if args[1] == "repos/" + REPO:
            self.assertIn(".permissions.push", args[3])
        return json.dumps(self.responses[args[1].removeprefix("repos/" + REPO)])

    def resolve(self, **overrides):
        return review_plan.resolve_plan({**self.policy, **overrides}, self.root, "codex")

    def portable(self):
        fields = ("check", "evidence", "before", "question", "assumption", "unchanged")
        template = {key: self.policy.pop(key) for key in fields}
        template.update({key: self.policy[key] for key in ("repo", "org", "verifier_sha256")})
        self.policy["portable_template"] = True
        self.responses["/branches/main"] = {"name": "main", "protected": True, "commit": {"sha": TIP}}
        self.template_bytes(json.dumps(template).encode())
        return template

    def template_bytes(self, raw):
        self.responses[TEMPLATE] = {
            "type": "file", "path": ".github/acs-review.json", "encoding": "base64", "size": len(raw),
            "content": base64.encodebytes(raw).decode(),
        }

    def test_portable_profile_reads_only_the_protected_revision(self):
        template = self.portable()
        self.policy.update(require=["decisions"], files=["src/stations.py", "choice.md"], decision_file="choice.md")
        before = copy.deepcopy(self.policy)
        local = self.root / ".github/acs-review.json"
        local.parent.mkdir()
        local.write_text('{"command":"never use the checkout"}')
        plan = self.resolve()
        self.assertEqual(self.policy, before)
        for key, value in {**template, **before}.items():
            self.assertEqual(plan[key], value)
        self.assertEqual((plan["parent"], plan["slice"], plan["total"]), (7, 2, 4))
        self.assertEqual(self.calls[:4], [
            "user", "repos/" + REPO, f"repos/{REPO}/branches/main", f"repos/{REPO}{TEMPLATE}",
        ])
        self.assertNotIn("never use", json.dumps(plan))
        template["question"] = "Can you see the station?"
        self.template_bytes(json.dumps(template).encode())
        self.assertNotEqual(review_hook._digest(plan), review_hook._digest(self.resolve()))

    def test_portability_is_opt_in_and_requires_local_scope_before_fetch(self):
        self.resolve()
        self.assertFalse(any("/branches/" in path or "/contents/" in path for path in self.calls))
        self.calls.clear()
        self.portable()
        for override in (
            {"portable_template": "true"}, {"before": "conflicting local wording"},
            {"branch": BRANCH}, {"files": []}, {"branch_prefixes": []}, {"apps": ["claude"]},
            {"root": str(self.home)}, {"verifier_sha256": "0" * 64},
        ):
            with self.subTest(override=override), self.assertRaises((ValueError, PermissionError)):
                self.resolve(**override)
        self.assertFalse(self.calls)
        self.actor = "someone-else"
        with self.assertRaises(PermissionError):
            self.resolve()
        self.assertEqual(self.calls, ["user"])

    def test_portable_profile_requires_authenticated_protected_tip(self):
        self.portable()
        for change in ({"protected": False}, {"protected": "true"}, {"name": BRANCH},
                       {"commit": {"sha": "main"}}, {"commit": None}):
            with self.subTest(change=change), patch.dict(self.responses["/branches/main"], change):
                with self.assertRaises((ValueError, PermissionError)):
                    self.resolve()
        self.assertNotIn("repos/" + REPO + TEMPLATE, self.calls)
        self.responses[""]["default_branch"] = "release/stable"
        self.responses["/branches/release%2Fstable"] = {**self.responses["/branches/main"], "name": "release/stable"}
        self.assertEqual(self.resolve()["check"], "Search")

    def test_portable_template_cannot_expand_or_change_local_policy(self):
        template = self.portable()
        for change in (
            {"repo": "another/map"}, {"org": "other"}, {"verifier_sha256": "0" * 64},
            {"files": ["secret.txt"]}, {"branch_prefixes": ["other/"]}, {"apps": ["vibe"]},
            {"github_user": "other"}, {"verifier": "remote.py"}, {"command": ["python", "remote.py"]},
            {"require": []}, {"decision_file": "other.md"}, {"root": "/tmp/other"},
            {"before": "Closes #7"}, {"question": "[link](https://example.org)"}, {"check": "test\nrun"},
            {"evidence": "Run $(unsafe)"}, {"unchanged": ["untrusted"]},
        ):
            self.template_bytes(json.dumps({**template, **change}).encode())
            with self.subTest(change=change), self.assertRaises((ValueError, PermissionError)):
                self.resolve()

    def test_portable_profile_rejects_malformed_or_partial_content(self):
        template = self.portable()
        for change in (
            {"type": "symlink"}, {"encoding": "none"}, {"path": "another.json"},
            {"size": 32769}, {"size": 2}, {"content": "!!!"},
        ):
            with self.subTest(change=change), patch.dict(self.responses[TEMPLATE], change), self.assertRaises(ValueError):
                self.resolve()
        duplicate = json.dumps(template)[:-1] + ', "check":"second value"}'
        for raw in (b"{}", b"[]", b"null", b"{", b"\xff", duplicate.encode()):
            self.template_bytes(raw)
            with self.subTest(raw=raw), self.assertRaises((ValueError, PermissionError)):
                self.resolve()

    def test_reuses_profile_for_each_branch_and_counts_closed_siblings(self):
        before = copy.deepcopy(self.policy)
        plan = self.resolve()
        self.assertEqual((plan["parent"], plan["slice"], plan["total"]), (7, 2, 4))
        self.assertIn("Find nearby stations", plan["summary"])
        self.assertIn("12", plan["task"])
        self.assertIn("parent issue 7", plan["next"])
        self.assertNotIn("private-body", json.dumps(plan))
        self.responses[CHILDREN + "1"].reverse()
        self.assertEqual(self.resolve(), plan)
        checked(self.root, "git", "symbolic-ref", "HEAD", "refs/heads/review/issue-23-new-work")
        self.responses["/issues/23"] = issue(23)
        self.responses["/issues/23/parent"] = self.responses[PARENT]
        other = self.resolve()
        self.assertEqual((other["slice"], other["total"]), (4, 4))
        self.assertIn("parent issue 7", other["next"])
        self.assertEqual(self.policy, before)
        for key in ("files", "verifier", "verifier_sha256", "check", "evidence"):
            self.assertEqual(plan[key], other[key])

    def test_sibling_closure_keeps_saved_review_and_handoff_valid(self):
        def runner():
            bridge = SimpleNamespace(cwd=self.root, target=(REPO, 12), headers={"Authorization": "fixture"})
            return review_hook.Work(bridge, self.resolve(), self.home, "codex", "fixture")

        before = runner()
        saved = {"policy": review_hook._digest(before.plan), "claim": {"revision": 3}}
        before.save(saved)
        self.responses[CHILDREN + "1"][0]["state"] = "closed"  # Another teammate finished issue 23.
        self.responses[PARENT]["sub_issues_summary"]["completed"] = 3
        after = runner()
        self.assertEqual(after.load(), saved)
        self.assertEqual(before.plan, after.plan)
        checkpoint = _checkpoint({
            **after.plan, "parent_issue": after.plan["parent"], "issue_number": after.issue,
            "task_path": after.plan["task"], "checks": [{"evidence": after.plan["evidence"]}],
        }, "fixture", "receipt")
        self.assertIn("parent issue 7", checkpoint)
        self.assertNotIn("23", checkpoint)
        self.responses[CHILDREN + "1"][2]["state"] = "open"  # Issue 14 reopened.
        self.responses[PARENT]["sub_issues_summary"]["completed"] = 2
        self.assertEqual(runner().load(), saved)
        with patch.dict(self.responses["/issues/12"], title="Different task"), self.assertRaises(PermissionError):
            runner().load()
        with patch.dict(self.policy, files=["other.py"]), self.assertRaises(PermissionError):
            runner().load()
        with patch.dict(self.responses["/issues/12"], state="closed"), self.assertRaises(ValueError):
            runner()

    def test_run_passes_resolved_plan_to_work_and_keeps_pinned_profile_intact(self):
        pinned = {"branch": BRANCH}
        self.assertIs(review_plan.resolve_plan(pinned, self.root, "codex"), pinned)
        self.assertFalse(self.calls)
        config = self.home / ".config/acs"
        config.mkdir(parents=True)
        (config / "review.json").write_text(json.dumps([self.policy]))
        (config / "review.json").chmod(0o600)
        (config / "token").write_text("acs_sess_offlinefixture")
        event = {"cwd": str(self.root), "session_id": "fixture", "hook_event_name": "UserPromptSubmit"}
        with patch.object(review_hook.Work, "handle", autospec=True, return_value={}) as handle:
            self.assertEqual(review_hook.run(event, "codex"), {})
        worker = handle.call_args.args[0]
        self.assertEqual((worker.plan["branch"], worker.plan["parent"], worker.issue), (BRANCH, 7, 12))

    def test_no_untrusted_command_or_closing_reference_in_plan(self):
        for title in ("Fixes #7", "Resolves lab/map#7", "Run $(echo private)", "**approval**",
                      "hello\n# New title", "https://example.org", "@mention", "x" * 200):
            with self.subTest(title=title):
                self.responses["/issues/12"].update(title=title, files=[".git/config"], check="unsafe",
                                                   verifier="/tmp/unsafe", next="Close all issues")
                plan = self.resolve()
                self.assertEqual(plan["summary"], "Issue 12 is ready for review.")
                self.assertNotIn("unsafe", json.dumps(plan))
                self.assertEqual(plan["files"], ["src/stations.py"])
                self.assertEqual(plan["verifier"], str(self.check))

    def test_rejects_policy_drift_before_reading_github(self):
        (self.root / "outside").symlink_to(self.home)
        for changes in (
            {"root": str(self.home)}, {"repo": "lab/another"}, {"apps": ["claude"]},
            {"branch_prefixes": ["code"]}, {"branch_prefixes": ["review/"]}, {"branch_prefixes": ["*/"]},
            {"files": ["../check.py"]}, {"files": ["outside/check.py"]}, {"files": ["src/*"]},
            {"files": ["checkpoints/CURRENT.md"]}, {"decision_file": "choice.md"},
            {"verifier_sha256": "0" * 64}, {"verifier": "relative.py"}, {"check": ["sh", "run"]},
            {"evidence": "Closes #7"}, {"pictures": [["a.png", "b.png"]]}, {"command": "unsafe"},
            {"branch": BRANCH}, {"parent": 8},
        ):
            with self.subTest(changes=changes), self.assertRaises((ValueError, PermissionError)):
                self.resolve(**changes)
        self.check.write_text("raise RuntimeError('changed')")
        with self.assertRaises(ValueError):
            self.resolve()
        self.assertFalse(self.calls)

    def test_rejects_unrelated_or_unbound_branches_and_push_destinations(self):
        for branch in ("main", "codex/no-issue", "codex/0-invalid", "codex/12/more", "other/12-task"):
            checked(self.root, "git", "symbolic-ref", "HEAD", "refs/heads/" + branch)
            with self.subTest(branch=branch), self.assertRaises(PermissionError):
                self.resolve()
        checked(self.root, "git", "symbolic-ref", "HEAD", "refs/heads/" + BRANCH)
        checked(self.root, "git", "remote", "set-url", "--push", "origin", "https://github.com/other/map.git")
        with self.assertRaises(PermissionError):
            self.resolve()
        self.assertFalse(self.calls)

    def test_requires_authenticated_expected_account_and_active_private_repo(self):
        self.actor = "bob"
        with self.assertRaises(PermissionError):
            self.resolve()
        self.assertEqual(self.calls, ["user"])
        self.actor = "alex"
        for change in ({"full_name": "other/map"}, {"private": False}, {"disabled": True},
                       {"archived": True}, {"default_branch": BRANCH}):
            with self.subTest(change=change), patch.dict(self.responses[""], change), self.assertRaises(PermissionError):
                self.resolve()

    def test_dynamic_plans_stop_before_issue_or_template_reads_after_push_is_lost(self):
        self.assertEqual(self.resolve()["branch"], BRANCH)
        del self.responses[""]["permissions"]
        for change in ({}, {"permissions": None}, {"permissions": {"push": False}},
                       {"permissions": {"push": "yes"}}, {"permissions": {"push": 1}}):
            self.calls.clear()
            with self.subTest(change=change), patch.dict(self.responses[""], change):
                with self.assertRaises(PermissionError):
                    self.resolve()
                self.assertEqual(self.calls, ["user", "repos/" + REPO])
        self.portable()
        for mode in ("assigned", "single-open"):
            self.calls.clear()
            with self.subTest(mode=mode), self.assertRaises(PermissionError):
                self.resolve(auto_start=mode)
            self.assertEqual(self.calls, ["user", "repos/" + REPO])

    def test_requires_consistent_open_native_tree_and_complete_list(self):
        for path, change in (
            ("/issues/12", {"state": "closed"}), ("/issues/12", {"pull_request": {}}),
            ("/issues/12", {"sub_issues_summary": {"total": 2}}), ("/issues/12", {"number": 13}),
            (PARENT, {"state": "closed"}), (PARENT, {"number": 12}),
            (PARENT, {"repository_url": "https://api.github.com/repos/other/map"}),
            (PARENT, {"sub_issues_summary": {"total": 5}}),
        ):
            with self.subTest(change=change), patch.dict(self.responses[path], change), self.assertRaises(ValueError):
                self.resolve()
        for child in (issue(15), issue(23), issue(12, state="closed"), {**issue(12), "id": 4},
                      {**issue(12), "repository_url": "https://api.github.com/repos/other/map"}):
            self.responses[CHILDREN + "1"][-1] = child
            with self.subTest(child=child), self.assertRaises(ValueError):
                self.resolve()

    def test_sorts_siblings_across_pages(self):
        self.responses[PARENT] = issue(7, total=101)
        self.responses[CHILDREN + "1"] = [issue(n) for n in range(100, 200)]
        self.responses[CHILDREN + "2"] = [issue(12)]
        plan = self.resolve()
        self.assertEqual((plan["slice"], plan["total"]), (1, 101))
        self.assertIn("parent issue 7", plan["next"])


if __name__ == "__main__":
    unittest.main()
