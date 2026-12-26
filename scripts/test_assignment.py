"""Offline assignment discovery against synthetic, read-only GitHub responses."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stack_service import assignment  # noqa: E402


ROOT = Path("/fixture/project")
REPO = "lab/search"
URL = "https://api.github.com/repos/Lab/Search"


def issue(number, actor="Alex", parent=1, **changes):
    return {
        "id": 1000 + number, "number": number, "state": "open", "repository_url": URL,
        "assignees": [{"login": actor}] if actor else [], "sub_issues_summary": {"total": 0},
        "parent_issue_url": f"{URL}/issues/{parent}" if parent else None, **changes,
    }


class Assignment(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.actor = "Alex"
        self.meta = {"full_name": "Lab/Search", "private": True, "archived": False, "disabled": False,
                     "permissions": {"push": True}}
        self.parent = issue(1, parent=None, sub_issues_summary={"total": 2})
        self.pages = {("alex", 1): [issue(2)], ("none", 1): [issue(3, None)]}
        self.issues = {2: issue(2), 3: issue(3, None), 4: issue(4)}
        self.calls = []
        self.enterContext(patch.object(assignment, "checked", self.read))

    def read(self, root, command, operation, path, option, fields):
        self.assertEqual((root, command, operation, option), (ROOT, "gh", "api", "--jq"))
        self.assertNotRegex(fields, "title|body|comment|private-prompt")
        self.calls.append(path)
        if path == "user":
            self.assertEqual(fields, ".login")
            return self.actor
        self.assertTrue(path.startswith("repos/" + REPO))
        url = urlsplit(path.removeprefix("repos/" + REPO))
        if url.path == "":
            self.assertIn(".permissions.push", fields)
            return json.dumps(self.meta)
        if url.path == "/issues":
            query = parse_qs(url.query, strict_parsing=True)
            self.assertEqual(query["state"], ["open"])
            self.assertEqual(query["per_page"], ["100"])
            return json.dumps(self.pages[(query["assignee"][0], int(query["page"][0]))])
        if url.path.endswith("/parent"):
            return json.dumps(self.parent)
        self.assertRegex(url.path, r"^/issues/[0-9]+$")
        return json.dumps(self.issues[int(url.path.split("/")[-1])])

    def select(self, prompt="Fix the search private-prompt", **options):
        return assignment.select_assignment(ROOT, REPO, "alex", prompt, **options)

    def test_unique_assigned_leaf_excludes_parent_pr_closed_standalone_and_other_users(self):
        self.pages["alex", 1] += [
            self.parent, {"number": 5, "pull_request": {}}, issue(6, state="closed"),
            issue(7, parent=None), issue(8, "sam"), issue(9, None),
        ]
        self.assertEqual(self.select(allow_unassigned=True), 2)
        self.assertNotIn("private-prompt", str(self.calls))
        self.assertNotIn("assignee=none", str(self.calls))
        self.assertEqual(self.calls[-2:], [f"repos/{REPO}/issues/2", f"repos/{REPO}/issues/2/parent"])

    def test_design_examples_and_explicit_colors_are_not_issue_numbers(self):
        prompt = "Use https://example.org/gallery/weekly for layout. Set the accent to #123456."
        self.assertEqual(self.select(prompt), 2)
        self.assertNotIn("gallery", str(self.calls))
        self.pages["alex", 1].append(issue(4))
        with self.assertRaises(ValueError):
            self.select(prompt)
        self.assertEqual(self.select("For #4 change the fill: #f0a and background #031026."), 4)
        for link in ("https://example.org/issues/2", "https://example.org/pull/4", "https://example.org/#2"):
            with self.subTest(link=link), self.assertRaises(ValueError):
                self.select(f"Use {link} for #4.")

    def test_only_one_explicit_local_reference_can_disambiguate(self):
        self.pages["alex", 1].append(issue(4, title="exact private-prompt match"))
        with self.assertRaises(ValueError):
            self.select("exact private-prompt match")
        self.assertEqual(self.select("Try issue #4."), 4)
        with self.assertRaises(ValueError):
            self.select("Start #3", allow_unassigned=True)
        for prompt in ("#2 #4", "#2 or #2", "other/repo#2", "other/repo #2", "other/repo issue #2",
                       "https://github.com/lab/search/issues/2",
                       "github.com/lab/search/issues/2", "https://example.org/#2", "issue 2", "#02", "#2a", "#2.4"):
            with self.subTest(prompt=prompt), self.assertRaises(ValueError):
                self.select(prompt)
        self.assertNotIn("private-prompt", str(self.calls))

    def test_unassigned_requires_opt_in_and_no_competing_issue(self):
        self.pages["alex", 1] = []
        with self.assertRaises(ValueError):
            self.select()
        self.assertNotIn("assignee=none", str(self.calls))
        self.assertEqual(self.select(allow_unassigned=True), 3)
        self.assertEqual(assignment.verify_assignment(ROOT, REPO, "alex", 3, allow_unassigned=True), 3)
        for leaves in ([issue(3, "sam")], [issue(3, None), issue(4, None)], []):
            self.pages["none", 1] = leaves
            with self.subTest(leaves=leaves), self.assertRaises(ValueError):
                self.select("#3", allow_unassigned=True)
        with self.assertRaises(ValueError):
            self.select(allow_unassigned="true")

    def test_live_recheck_blocks_changed_assignments_and_wrong_branch(self):
        self.assertEqual(assignment.verify_assignment(ROOT, REPO, "alex", 2), 2)
        for changed in (issue(2, "sam"), issue(2, None), issue(2, state="closed"), issue(2, parent=5),
                        issue(2, id=999), issue(2, pull_request={}), issue(2, sub_issues_summary={"total": 1})):
            self.issues[2] = changed
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                assignment.verify_assignment(ROOT, REPO, "alex", 2, allow_unassigned=True)
        for number in (3, 0, True, "2"):
            with self.subTest(number=number), self.assertRaises(ValueError):
                assignment.verify_assignment(ROOT, REPO, "alex", number)

    def test_requires_open_native_parent_and_valid_identity(self):
        for change in ({"number": 5}, {"state": "closed"}, {"repository_url": "https://api.github.com/repos/other/repo"},
                       {"pull_request": {}}, {"sub_issues_summary": {"total": 0}}):
            with self.subTest(change=change), patch.dict(self.parent, change), self.assertRaises(ValueError):
                self.select()
        for change in ({"private": False}, {"disabled": True}, {"archived": True}, {"full_name": "other/repo"}):
            with self.subTest(change=change), patch.dict(self.meta, change), self.assertRaises(PermissionError):
                self.select()
        self.actor = "sam"
        with self.assertRaises(PermissionError):
            self.select()
        for repo, actor in (("bad/repo?x=y", "alex"), (REPO, "alex&assignee=none")):
            with self.assertRaises(ValueError):
                assignment.select_assignment(ROOT, repo, actor, "")

    def test_no_issue_selection_or_recheck_without_confirmed_push_permission(self):
        self.assertEqual(self.select(), 2)
        del self.meta["permissions"]
        for fields in ({}, {"permissions": None}, {"permissions": {"pull": True}},
                       {"permissions": {"push": False}}, {"permissions": {"push": "true"}},
                       {"permissions": {"push": 1}}):
            for fallback in (False, True):
                self.calls.clear()
                with self.subTest(fields=fields, fallback=fallback), patch.dict(self.meta, fields):
                    with self.assertRaises(PermissionError):
                        self.select(allow_unassigned=fallback)
                    with self.assertRaises(PermissionError):
                        assignment.verify_assignment(ROOT, REPO, "alex", 2, allow_unassigned=fallback)
                    self.assertFalse(any("/issues" in path for path in self.calls))

    def test_missing_or_foreign_assignment_evidence_blocks_unassigned_fallback(self):
        incomplete = issue(2)
        del incomplete["parent_issue_url"]
        for leaf in (incomplete, issue(2, parent_issue_url="https://api.github.com/repos/other/repo/issues/1"),
                     issue(2, assignees=None), issue(2, sub_issues_summary={}), issue(2, parent=2)):
            self.pages["alex", 1] = [leaf]
            with self.subTest(leaf=leaf), self.assertRaises(ValueError):
                self.select(allow_unassigned=True)
        self.assertNotIn("assignee=none", str(self.calls))

    def test_pagination_is_complete_bounded_and_fails_on_inconsistent_pages(self):
        def page(start):
            return [issue(i, parent=None) for i in range(start, start + 100)]

        self.pages["alex", 1] = page(10)
        self.pages["alex", 2] = [issue(2)]
        self.assertEqual(self.select(), 2)
        self.pages["alex", 1][0] = issue(4)
        for last in ([issue(2)], [issue(4)], {"error": "truncated"}, [issue(2, assignees=None)]):
            self.pages["alex", 2] = last
            with self.assertRaises(ValueError):
                self.select()
        for n in range(2, assignment._PAGES + 1):
            self.pages["alex", n] = page(n * 100)
        with self.assertRaises(ValueError):
            self.select("#4")


if __name__ == "__main__":
    unittest.main()
