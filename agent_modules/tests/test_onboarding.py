"""A new project gets only the requested guidance. No remote or local account is used."""

import itertools
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "app"))

from automation import context, locked
from modules import Invalid, digest, encoded, parse, read, write
from onboarding import initialize, starter


class Onboarding(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.index = parse(read(BASE / "catalog.json"))
        self.names = ["visual-review", "github-writing"]

    def invoke(self, *options):
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(BASE / "app"),
                "init",
                "--project",
                str(self.root),
                "--catalog",
                str(BASE / "catalog.json"),
                "--use",
                *self.names,
                *options,
            ],
            cwd=self.root,
            capture_output=True,
            check=True,
            text=True,
        )
        return json.loads(result.stdout)

    def test_preview_apply_and_repeat_match_the_documented_example(self):
        preview = self.invoke()
        self.assertFalse(preview["written"])
        self.assertEqual(list(self.root.iterdir()), [])
        approval = ["--accept", preview["proposal"]]
        self.assertTrue(self.invoke(*approval)["written"])
        self.assertFalse(self.invoke(*approval)["written"])
        self.assertEqual(locked(self.root), locked(BASE / "example"))
        self.assertEqual(
            sorted(x.name for x in self.root.iterdir()), ["agent.json", "agent.lock"]
        )

    def test_missing_target_does_not_initialize_the_installer(self):
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(BASE / "app"),
                "init",
                "--catalog",
                str(BASE / "catalog.json"),
                "--use",
                *self.names,
            ],
            cwd=self.root,
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--project", result.stderr)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_existing_files_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            other = Path(d) / "outside"
            other.write_text("mine")
            for name in ("agent.json", "agent.lock"):
                for link in (True, False):
                    with tempfile.TemporaryDirectory(dir=self.root) as work:
                        root = Path(work)
                        preview = initialize(root, self.names, self.index, None)
                        target = root / name
                        if link:
                            target.symlink_to(other)
                        else:
                            target.write_text("mine")
                        with self.assertRaises(Invalid):
                            initialize(
                                root, self.names, self.index, preview["proposal"]
                            )
                        self.assertEqual(list(root.iterdir()), [target])
                        self.assertEqual(target.read_text(), "mine")
                        self.assertEqual(target.is_symlink(), link)

    def test_wrong_project_modules_and_source_changes_rejected(self):
        preview = initialize(self.root, self.names, self.index, None)
        another = self.root / "second"
        another.mkdir()
        for root, names in [(another, self.names), (self.root, ["handoff"])]:
            with self.assertRaises(Invalid):
                initialize(root, names, self.index, preview["proposal"])
        self.index["packages"]["visual-review"][-1]["sha256"] = "f" * 64
        with self.assertRaises(Invalid):
            initialize(self.root, self.names, self.index, preview["proposal"])
        self.assertEqual(list(self.root.iterdir()), [another])
        self.assertEqual(list(another.iterdir()), [])

    def test_failed_lock_write_does_not_leave_a_partial_setup(self):
        approval = initialize(self.root, self.names, self.index, None)["proposal"]

        def failing(path, data):
            if path.name == "agent.lock":
                raise OSError("disk full")
            write(path, data)

        with patch("onboarding.write", side_effect=failing), self.assertRaises(OSError):
            initialize(self.root, self.names, self.index, approval)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_no_private_metadata_in_public_catalog(self):
        self.assertEqual(
            set(self.index["packages"]),
            {"visual-review", "github-writing", "issue-form", "handoff"},
        )
        for versions in self.index["packages"].values():
            for row in versions:
                self.assertEqual(row["repository"], "Pukujan/agent-stack-train")
                self.assertEqual(row["repositoryId"], 1400832763)
        for selection in (["studio-ux"], ["unknown"], ["handoff", "handoff"]):
            with self.assertRaises(Invalid):
                starter(selection, self.index)

    def test_all_selections_are_deterministic_and_exclude_unrequested_modules(self):
        names = list(self.index["packages"])
        for size in range(1, 1 + len(names)):
            for selection in itertools.permutations(names, size):
                p, lock = starter(selection, self.index)
                self.assertEqual(set(lock["packages"]), set(selection))
                self.assertEqual(
                    digest(encoded(lock)),
                    digest(encoded(starter(sorted(selection), self.index)[1])),
                )
                self.assertEqual(set(p["modules"]), set(selection))

    def test_plain_requests_route_only_matching_guides(self):
        p, lock = starter(list(self.index["packages"]), self.index)
        docs = {name: "sample" for name in lock["packages"]}
        for prompt, want in [
            ("Polish my commit message", ["github-writing"]),
            ("Draft a PR", ["github-writing", "visual-review"]),
            ("Triage this issue", ["issue-form"]),
            ("Pick up where we left off", ["handoff"]),
            ("Count the rows", []),
        ]:
            answer = context(p, lock, docs, prompt=prompt)
            self.assertEqual(
                sorted(n for n in docs if f"[{n} @" in answer), sorted(want)
            )
        self.assertIn("visual-review", context(p, lock, docs, events=["uiChanged"]))
