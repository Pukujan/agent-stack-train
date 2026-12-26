"""Offline regression tests for the edge Studio Kit volume. Uses fabricated files only."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import refresh_studio_kit as refresh  # noqa: E402
from stack_service.studio_kit import (  # noqa: E402
    match_studio_kit_rules,
    read_studio_kit_resource,
    studio_kit_ready,
)


@unittest.skipUnless(os.name == "posix", "The edge refresh container runs Linux")
class SnapshotTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.source = root / "checkout"
        self.store = root / "store"
        self.store.mkdir()
        self.current = self.store / "current"
        self.checkout("first")
        for name, directory in (("SOURCE", self.source), ("STORE", self.store)):
            override = patch.object(refresh, name, directory)
            override.start()
            self.addCleanup(override.stop)
        env = patch.dict(os.environ, {"STUDIO_KIT_DIR": str(self.current)})
        env.start()
        self.addCleanup(env.stop)

    def checkout(self, version):
        (self.source / "ux").mkdir(parents=True, exist_ok=True)
        (self.source / "ux/SKILL.md").write_text("Test guidance " + version)
        (self.source / "ux/rules.json").write_text('[{"id":"chart","instead":"' + version + '"}]')

    def command(self, *args):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = refresh.main(list(args))
        self.assertNotIn("private-fixture", output.getvalue())
        return code

    def guidance(self):
        self.assertTrue(studio_kit_ready())
        return match_studio_kit_rules("chart")["matched_rules"][0]["guidance"]

    def test_fresh_job_repairs_replaced_checkout_without_restarting_the_reader(self):
        self.assertEqual(self.command(), 1)
        self.assertEqual(list(self.store.iterdir()), [])
        self.assertEqual(self.command("--refresh"), 0)
        old = self.current.resolve()
        self.assertEqual(self.guidance(), "first")
        old_checkout = self.source.with_name("detached")
        self.source.rename(old_checkout)
        self.checkout("second")
        self.assertNotEqual(self.source.stat().st_ino, old_checkout.stat().st_ino)
        self.assertEqual(self.command("--verify"), 1)
        self.assertEqual(self.current.resolve(), old)
        self.assertEqual(self.guidance(), "first")
        self.assertEqual(self.command("--refresh"), 0)
        self.assertEqual(self.guidance(), "second")
        self.assertTrue(studio_kit_ready(old))
        self.assertEqual(self.command("--verify"), 0)
        active = self.current.resolve()
        self.assertEqual(self.command("--refresh"), 0)
        self.assertEqual(self.current.resolve(), active)
        self.checkout("third")
        self.assertEqual(self.command("--refresh"), 0)
        self.assertFalse(old.exists())
        self.assertTrue(studio_kit_ready(active))
        self.assertEqual(self.guidance(), "third")

    def test_bad_source_does_not_displace_current_snapshot(self):
        self.assertEqual(self.command("--refresh"), 0)
        active = self.current.resolve()
        for contents in ("", "private-fixture", "[]", '[{"id":"private-fixture"}]'):
            (self.source / "ux/rules.json").write_text(contents)
            self.assertEqual(self.command("--refresh"), 2)
            self.assertEqual(self.current.resolve(), active)
            self.assertEqual(self.guidance(), "first")
        self.source.rename(self.source.with_name("old"))
        self.assertEqual(self.command("--verify"), 2)
        self.assertFalse(self.source.exists())
        self.source.mkdir()
        self.assertEqual(self.command("--refresh"), 2)
        self.assertEqual(self.guidance(), "first")

    def test_snapshot_is_limited_to_published_resources(self):
        for name in ("shared/brands/example.md", "marketing/SKILL.md", "ux/exemplars/octo/NOTES.md",
                     "shared/brands/.hidden.json", "private-fixture", ".git/config", "ux/notes.md"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("private-fixture")
        self.assertEqual(self.command("--refresh"), 0)
        self.assertEqual(
            {str(p.relative_to(self.current)) for p in self.current.rglob("*") if p.is_file()},
            {"ux/SKILL.md", "ux/rules.json", "shared/brands/example.md", "marketing/SKILL.md",
             "ux/exemplars/octo/NOTES.md"},
        )
        self.assertEqual(read_studio_kit_resource("studio-kit://brands/example.md")["text"], "private-fixture")
        (self.source / "shared/brands/example.md").unlink()
        self.assertEqual(self.command("--verify"), 1)
        self.assertEqual(self.command("--refresh"), 0)
        with self.assertRaises(KeyError):
            read_studio_kit_resource("studio-kit://brands/example.md")

    def test_links_cannot_substitute_unpublished_content(self):
        path = self.source / "ux/SKILL.md"
        path.unlink()
        other = self.source / "private-fixture"
        other.write_text("private-fixture")
        path.symlink_to(other)
        self.assertEqual(self.command("--refresh"), 2)
        self.assertFalse(self.current.exists())
        path.unlink()
        path.write_text("guide")
        self.current.symlink_to(other)
        self.assertEqual(self.command("--refresh"), 2)
        self.assertEqual(self.current.resolve(), other)

    def test_interrupted_refresh_leaves_the_prior_copy_readable(self):
        self.assertEqual(self.command("--refresh"), 0)
        self.checkout("second")

        def interrupted(*args):
            self.assertEqual(self.guidance(), "first")
            raise OSError("private-fixture")

        with patch.object(refresh.os, "replace", side_effect=interrupted):
            self.assertEqual(self.command("--refresh"), 2)
        self.assertEqual(self.guidance(), "first")
        self.assertEqual(len(list(self.store.glob("kit-*"))), 1)
        self.assertEqual(self.command("--refresh"), 0)
        self.assertEqual(self.guidance(), "second")

    def test_corrupt_active_snapshot_can_be_rebuilt(self):
        self.assertEqual(self.command("--refresh"), 0)
        (self.current / "ux/rules.json").unlink()
        self.assertFalse(studio_kit_ready())
        self.assertEqual(self.command("--verify"), 1)
        self.assertEqual(self.command("--refresh"), 0)
        self.assertEqual(self.guidance(), "first")

    def test_writer_excludes_another_refresh(self):
        import fcntl

        fd = os.open(self.store, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(self.command("--refresh"), 2)
            self.assertFalse(self.current.exists())
        finally:
            os.close(fd)
        self.assertEqual(self.command("--refresh"), 0)


class EdgeConfigurationTests(unittest.TestCase):
    def test_only_the_isolated_job_mount_is_tied_to_the_checkout(self):
        config = (ROOT / "deploy/compose.edge.yml").read_text()
        job, reader = config.split("\n  agent-stack-mcp:\n")
        self.assertIn("network_mode: none", job)
        self.assertNotIn("environment:", job)
        self.assertIn("create_host_path: false", job)
        self.assertIn("read_only: true\n        bind:", job)
        self.assertIn(f"target: {refresh.SOURCE}", job)
        self.assertNotIn("STUDIO_KIT_HOST_PATH", reader)
        self.assertIn("condition: service_completed_successfully", reader)
        self.assertIn(f"STUDIO_KIT_DIR: {refresh.STORE}/current", reader)
        self.assertIn(f"studio-kit-snapshot:{refresh.STORE.parent}:ro", reader)
        self.assertIn("d.get('studio_kit')", reader)
        dockerfile = (ROOT / "deploy/Dockerfile").read_text()
        self.assertIn(f"mkdir -p {refresh.STORE}", dockerfile.split("USER appuser")[1])


if __name__ == "__main__":
    unittest.main()
