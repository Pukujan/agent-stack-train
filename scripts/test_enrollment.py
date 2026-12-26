"""Offline enrollment checks using temporary homes and local Git metadata only."""

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stack_service.enrollment import resolve_enrollment


class Enrollment(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.home),
                    "PATH": os.defpath,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_ALLOW_PROTOCOL": "",
                    "GIT_TERMINAL_PROMPT": "0",
                },
                clear=True,
            )
        )
        self.policy = self.home / ".config/acs/review.json"
        self.policy.parent.mkdir(parents=True)
        self.parent = self.home / "work"
        self.parent.mkdir()
        self.root = self.clone(self.parent / "map")
        self.child = self.root / "src/stations"
        self.child.mkdir(parents=True)
        verifier = self.home / "verify.py"
        verifier.write_text(
            "raise RuntimeError('Never run verifiers during enrollment')"
        )
        self.profile = {
            "clone_parent": str(self.parent),
            "repo": "lab/map",
            "org": "demo",
            "github_user": "alex",
            "apps": ["codex", "claude"],
            "branch_prefixes": ["review/"],
            "files": ["src/stations/search.py"],
            "verifier": str(verifier),
            "verifier_sha256": hashlib.sha256(verifier.read_bytes()).hexdigest(),
            "portable_template": True,
            "auto_start": "assigned",
        }
        self.exact = {
            "root": str(self.root),
            "apps": ["codex"],
            "branch": "review/8-work",
        }
        self.write(self.profile)

    def write(self, *plans):
        self.policy.write_text(json.dumps(plans))
        self.policy.chmod(0o600)

    @staticmethod
    def git(root, *args):
        subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)

    def clone(self, root, url="https://github.com/Lab/Map.git"):
        root.mkdir()
        self.git(root, "init", "-b", "main")
        if url:
            self.git(root, "remote", "add", "origin", url)
        return root

    def resolve(self, cwd=None, app="codex"):
        return resolve_enrollment(cwd or self.child, app, self.home)

    def test_one_profile_covers_fresh_clones_and_subdirectories(self):
        other = self.clone(self.parent / "new name", "git@github.com:lab/map.git")
        before = self.policy.read_bytes()
        for cwd, root in (
            (self.child, self.root),
            (self.root, self.root),
            (other, other),
        ):
            with self.subTest(cwd=cwd):
                target, profile = self.resolve(cwd)
                self.assertEqual(target, root)
                self.assertEqual(
                    profile,
                    {
                        **{
                            k: v for k, v in self.profile.items() if k != "clone_parent"
                        },
                        "root": str(root),
                    },
                )
        self.assertEqual(self.policy.read_bytes(), before)
        self.assertEqual(list(self.policy.parent.iterdir()), [self.policy])

    def test_exact_overrides_parent_including_denial_and_legacy_pins(self):
        self.write(self.profile, self.exact)
        self.assertEqual(self.resolve(), (self.root, self.exact))
        with self.assertRaises(PermissionError):
            self.resolve(app="claude")
        self.write(self.exact)
        self.assertEqual(self.resolve(self.root), (self.root, self.exact))

    def test_unrelated_directories_and_unenrolled_projects_are_ignored(self):
        outside = self.clone(self.home / "unrelated")
        foreign = self.clone(self.parent / "other", "https://github.com/lab/other")
        unconfigured = self.clone(self.parent / "missing", None)
        folder = self.parent / "notes"
        folder.mkdir()
        for cwd in (outside, foreign, unconfigured, folder, self.parent):
            self.assertIsNone(self.resolve(cwd))
        self.policy.unlink()
        self.assertIsNone(self.resolve())

    def test_same_parent_can_map_multiple_projects_but_not_two_policies_per_repo(self):
        unrelated = {**self.profile, "repo": "lab/other"}
        self.write(unrelated, self.profile)
        self.assertEqual(self.resolve()[1]["repo"], "lab/map")
        for first, second in (
            (self.profile, {**self.profile, "apps": ["dsh"]}),
            (self.exact, self.exact),
        ):
            self.write(first, second)
            with self.assertRaises(PermissionError):
                self.resolve()

    def test_nested_repository_and_git_metadata_are_never_subdirectories(self):
        nested = self.clone(self.child / "nested")
        for row in (self.profile, self.exact):
            self.write(row)
            for cwd in (nested, self.root / ".git"):
                with self.assertRaises(PermissionError):
                    self.resolve(cwd)
        self.write(self.profile)
        self.git(self.parent, "init", "-b", "main")
        with self.assertRaises(PermissionError):
            self.resolve()

    def test_no_reusable_verifier_in_sibling_checkout(self):
        other = self.clone(self.parent / "other")
        verifier = other / "check.py"
        verifier.write_bytes(Path(self.profile["verifier"]).read_bytes())
        self.write({**self.profile, "verifier": str(verifier)})
        with self.assertRaises(PermissionError):
            self.resolve()

    def test_unapproved_app_and_modified_verifier_stop_at_resolution(self):
        with self.assertRaises(PermissionError):
            self.resolve(app="gemini")
        Path(self.profile["verifier"]).write_text("pass")
        with self.assertRaises(ValueError):
            self.resolve()

    def test_no_symlink_entry_or_linked_clone(self):
        alias = self.home / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        link = self.root / "link"
        link.symlink_to(self.child, target_is_directory=True)
        for cwd in (alias, link):
            with self.assertRaises(PermissionError):
                self.resolve(cwd)
        linked = self.parent / "linked"
        linked.mkdir()
        (linked / ".git").write_text(f"gitdir: {self.root}/.git")
        with self.assertRaises(PermissionError):
            self.resolve(linked)
        (linked / ".git").unlink()
        (linked / ".git").symlink_to(self.root / ".git", target_is_directory=True)
        with self.assertRaises(PermissionError):
            self.resolve(linked)

    def test_private_policy_and_checkout_boundaries(self):
        for path in (
            self.parent,
            self.root,
            self.policy,
            self.root / ".git",
            self.root / ".git/config",
        ):
            with self.subTest(path=path):
                mode = path.stat().st_mode
                path.chmod(mode | 0o020)
                with self.assertRaises(PermissionError):
                    self.resolve()
                path.chmod(mode)
        target = self.home / "other.json"
        self.policy.rename(target)
        self.policy.symlink_to(target)
        with self.assertRaises(PermissionError):
            self.resolve()

    def test_foreign_owner_refused_before_origin_lookup(self):
        lstat = Path.lstat
        for path in (self.parent, self.root, self.policy):

            def other_owner(here, path=path):
                result = lstat(here)
                if here == path:
                    values = list(result)
                    values[4] = os.getuid() + 1
                    return os.stat_result(values)
                return result

            with (
                patch.object(Path, "lstat", other_owner),
                patch("subprocess.run") as git,
            ):
                with self.assertRaises(PermissionError):
                    self.resolve()
                git.assert_not_called()

    def test_mismatched_push_or_multiple_fetch_destinations_rejected(self):
        self.git(
            self.root,
            "remote",
            "set-url",
            "--push",
            "origin",
            "git@github.com:lab/different.git",
        )
        with self.assertRaises(PermissionError):
            self.resolve()
        self.git(self.root, "config", "--unset-all", "remote.origin.pushurl")
        self.git(
            self.root,
            "remote",
            "set-url",
            "--add",
            "origin",
            "https://github.com/lab/other.git",
        )
        with self.assertRaises(PermissionError):
            self.resolve()

    def test_invalid_profiles_cannot_bypass_template_validation(self):
        for extra in (
            {"branch": "review/8-work"},
            {"root": str(self.root)},
            {"verifier_sha256": "changed"},
            {"apps": "codex"},
            {"command": "untrusted"},
            {"clone_parent": "relative"},
        ):
            self.write({**self.profile, **extra})
            with (
                self.subTest(key=next(iter(extra))),
                self.assertRaises((PermissionError, ValueError)),
            ):
                self.resolve()
        self.policy.write_text(
            '[{"root": "first", "root": "second", "apps": ["codex"]}]'
        )
        with self.assertRaises(ValueError):
            self.resolve()


if __name__ == "__main__":
    unittest.main()
