"""Offline Command Center routing and scope tests. Never start a vault helper."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stack_service.editorial import editorial_context, wants_editorial  # noqa: E402
from stack_service.mcp_tools import stack_start_task  # noqa: E402
from stack_service.workspace_store import WorkspaceStore  # noqa: E402

REPO = "studio/sample"
LIVE = {"allowed": True, "org_id": "lab", "repo": REPO, "role": "collaborator"}
KEY = "lab:" + REPO
TASK = "Put together something for LinkedIn about private-issue-123."
SITE = "nyc-map-agent"
PROJECT = {
    "site": SITE, "slug": "station-update", "vault_item": "editorial_fixture",
    "roles": ["collaborator"], "source_hosts": ["transit.example.org"],
}
SOURCE = "https://transit.example.org/news/station"


class Editorial(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"ACS_EDITORIAL_PROJECTS": json.dumps({KEY: PROJECT})}, clear=True))
        self.proxy = self.enterContext(patch("stack_service.editorial.subprocess.run"))
        self.pack = {
            "storyMode": "spotlight",
            "moment": {
                "slug": PROJECT["slug"], "project_id": SITE, "title": "Station update",
                "summary": "A second elevator is open.", "sources": [{"url": SOURCE}],
            },
            "sites": {
                SITE: {"reader": "Local riders", "angle": "Useful directions", "voiceFromBrandGuide": "Be specific."},
                "octo": {"reader": "private-other-reader"},
            },
            "backstage": {"verifiedUrls": [SOURCE, "https://transit.example.org/private-unrelated"]},
            "existingPosts": [{"status": "draft", "bodyPreview": "private-draft"}],
            "people": [{"name": "private-person"}], "passages": ["private-notes"],
            "graphClaims": [{"statement": "private-other-project"}],
        }
        self.reply()

    def reply(self):
        self.proxy.return_value.stdout = json.dumps({"ok": True, "pack": self.pack}).encode()

    def test_ordinary_requests_and_technical_tasks(self):
        for task in (
            TASK, "Write a short post", "Help us announce the launch", "Can you word this for customers?",
            "Tell our readers what changed", "Draft a story", "Polish the homepage copy",
            "A blog article", "Prepare release notes", "Video script", "Publish a newsletter",
            "Turn this into a press release", "Write a short update about what shipped",
        ):
            with self.subTest(task=task):
                self.assertTrue(wants_editorial(task))
        for task in (
            "Update commit messages", "Write a Python script", "Write tests for POST /api/data",
            "Add a new POST route", "Create users", "Publish the npm package", "Write a PR description",
        ):
            with self.subTest(task=task):
                self.assertIsNone(editorial_context(REPO, task, live=LIVE))
        self.proxy.assert_not_called()

    def test_startup_uses_live_scope_and_sends_only_fixed_identifiers(self):
        store = WorkspaceStore(":memory:")
        self.addCleanup(store.close)
        store.create_organization("lab", "Lab", "alice")
        store.add_project("alice", "lab", REPO)
        store.create_invite("alice", "lab", "bob", [REPO], base_role="collaborator")
        store.create_session("bob")
        ctx = {
            "github_user": "bob", "github_repo": REPO, "_workspace_store": store,
            "studio_kit_dir": self.enterContext(tempfile.TemporaryDirectory()),
            "role": "owner", "publish_unlocked": True,
        }
        args = {"repo": REPO, "query": TASK, "site": "octo", "slug": "private-override"}
        result = stack_start_task(args, access=ctx)
        self.assertIn("draft only", result["routes"]["editorial"])
        self.assertEqual(result["source_status"]["editorial"], "ok")
        self.assertTrue(result["harness_access"]["publishing"].startswith("locked"))
        self.assertTrue(result["within_budget"])
        context = result["editorial"]
        self.assertEqual(context["sources"], [SOURCE])
        self.assertEqual(context["facts"], ["Station update", "A second elevator is open."])
        self.assertIn("Local riders", str(context["guidance"]))
        self.assertIn("Be specific.", str(context["guidance"]))
        self.assertNotIn("private-", json.dumps(context))
        self.proxy.assert_called_once()
        argv = self.proxy.call_args.args[0]
        self.assertEqual(argv[:-1], [
            str(Path.home() / ".local/bin/octo-vault"), "proxy", PROJECT["vault_item"], "POST",
            "https://content.design-bakery.com/api/editorial/story-pack", "--data",
        ])
        self.assertEqual(json.loads(argv[-1]), {
            "sites": [SITE], "storyMode": "spotlight", "slug": PROJECT["slug"], "ragTopK": 1,
        })
        self.assertTrue(self.proxy.call_args.kwargs["check"])
        self.assertEqual(self.proxy.call_args.kwargs["stdin"], subprocess.DEVNULL)
        store.remove_org_member("alice", "lab", "bob")
        with self.assertRaises(PermissionError):
            stack_start_task(args, access=ctx)
        self.proxy.assert_called_once()

    def test_no_fallback_to_another_tenant_or_unapproved_role(self):
        for live in (
            None, {}, {**LIVE, "allowed": False}, {**LIVE, "role": "owner"}, {**LIVE, "role": "reviewer"},
            {**LIVE, "org_id": "another"}, {**LIVE, "org_id": "lab:other"}, {**LIVE, "repo": "other/repo"},
        ):
            with self.subTest(live=live):
                result = editorial_context(REPO, TASK, live=live)
                self.assertIn(result["status"], {"denied", "unconfigured"})
                self.assertIn("Draft only", result["guidance"][0])
                self.assertFalse(result["facts"] or result["sources"])
        del os.environ["ACS_EDITORIAL_PROJECTS"]
        self.assertEqual(editorial_context(REPO, TASK, live=LIVE)["status"], "unconfigured")
        self.proxy.assert_not_called()

    def test_invalid_or_ambiguous_config_never_runs_proxy(self):
        for change in (
            {"slug": "../another"}, {"vault_item": "--data"}, {"site": "unknown"}, {"roles": []},
            {"roles": "collaborator"}, {"roles": ["collaborator", "unknown"]}, {"source_hosts": ["*"]},
            {"source_hosts": ["127.0.0.1"]}, {"endpoint": "https://other.example.org"},
        ):
            with self.subTest(change=change):
                os.environ["ACS_EDITORIAL_PROJECTS"] = json.dumps({KEY: {**PROJECT, **change}})
                self.assertEqual(editorial_context(REPO, TASK, live=LIVE)["status"], "denied")
        for raw in ("{", "[]", '{"%s": null, "%s": %s}' % (KEY, KEY, json.dumps(PROJECT))):
            os.environ["ACS_EDITORIAL_PROJECTS"] = raw
            self.assertEqual(editorial_context(REPO, TASK, live=LIVE)["status"], "unavailable")
        self.proxy.assert_not_called()

    def test_scope_is_checked_again_on_returned_pack(self):
        for change in (
            {"moment": {**self.pack["moment"], "project_id": "octo"}},
            {"moment": {**self.pack["moment"], "slug": "another-update"}},
            {"sites": {"octo": {}}}, {"storyMode": "firsthand"},
        ):
            with self.subTest(change=change):
                self.proxy.return_value.stdout = json.dumps({"ok": True, "pack": {**self.pack, **change}})
                result = editorial_context(REPO, TASK, live=LIVE)
                self.assertEqual(result["status"], "denied")
                self.assertNotIn("Station update", json.dumps(result))
                self.assertNotIn("Local riders", json.dumps(result))

    def test_empty_story_then_approved_brand_guidance(self):
        self.proxy.return_value.stdout = b'{"ok":true,"pack":{"moment":null}}'
        self.assertEqual(editorial_context(REPO, TASK, live=LIVE)["status"], "empty")
        os.environ["ACS_EDITORIAL_PROJECTS"] = json.dumps({KEY: {**PROJECT, "site": "design-bakery"}})
        self.pack["moment"]["project_id"] = "design-bakery"
        self.pack["sites"]["design-bakery"] = {"reader": "Prospective clients"}
        self.reply()
        result = editorial_context(REPO, TASK, live=LIVE)
        self.assertEqual(result["status"], "ok")
        self.assertIn("first-person singular", str(result["guidance"]))
        self.assertIn("Prospective clients", str(result["guidance"]))
        self.assertNotIn("Local riders", str(result["guidance"]))

    def test_sources_must_be_approved_and_belong_to_this_moment(self):
        bad = [SOURCE + "?token=private", SOURCE + "#private", "https://private@transit.example.org/path",
               "https://transit.example.org.bad.example/path", "http://transit.example.org/path"]
        self.pack["backstage"]["verifiedUrls"].extend(bad)
        self.pack["moment"]["sources"] = [{"url": url} for url in bad + [SOURCE + "-unverified"]]
        self.reply()
        result = editorial_context(REPO, TASK, live=LIVE)
        self.assertEqual(result["status"], "empty")
        self.assertFalse(result["facts"] or result["sources"])
        self.assertIn("Local riders", str(result["guidance"]))
        self.pack["moment"]["sources"].extend([{"url": SOURCE}, {"url": SOURCE}])
        self.pack["moment"]["summary"] = "private-contact@example.org"
        self.pack["sites"][SITE]["angle"] = "Read https://private.example.org"
        self.pack["sites"][SITE]["voiceFromBrandGuide"] = "Bearer private-fixture"
        self.reply()
        result = editorial_context(REPO, TASK, live=LIVE)
        self.assertEqual(result["sources"], [SOURCE])
        self.assertEqual(result["facts"], ["Station update"])
        self.assertNotIn("private", json.dumps(result))

    def test_upstream_failure_has_local_guidance_and_no_raw_errors(self):
        for failure in (
            FileNotFoundError("private"), subprocess.TimeoutExpired("private", 8),
            subprocess.CalledProcessError(1, "private", output="private"),
        ):
            self.proxy.side_effect = failure
            result = editorial_context(REPO, TASK, live=LIVE)
            self.assertEqual(result["status"], "unavailable")
            self.assertIn("Draft only", result["guidance"][0])
            self.assertNotIn("private", json.dumps(result))
        self.proxy.side_effect = None
        for body in (b"private", b'{"ok":false,"error":"private"}', b'{"ok":true,"pack":[]}'):
            self.proxy.return_value.stdout = body
            self.assertEqual(editorial_context(REPO, TASK, live=LIVE)["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
