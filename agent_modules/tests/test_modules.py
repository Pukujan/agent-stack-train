"""Offline regression tests. All authorizations, clients and credentials are synthetic."""

import copy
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

from automation import config, context, hook, locked
from catalogs import compare, dashboard, inventory, listed
from modules import (
    Invalid,
    build,
    catalog,
    digest,
    encoded,
    fetch,
    manifest,
    matches,
    parse,
    read,
    resolve,
    sync,
    validate,
    write,
)


def item(v="1.0.0", deps=None, doc=b"sample"):
    return {
        "version": v,
        "dependencies": deps or {},
        "repository": "sample/design",
        "repositoryId": 7,
        "commit": "a" * 40,
        "path": "guide.md",
        "sha256": digest(doc),
    }


def project(mods=None):
    return {
        "modules": mods or {"design": "^1.0.0"},
        "automation": {"designTask": ["design"]},
    }


def registry(rows=None):
    return {"format": 1, "packages": rows or {"design": [item()]}}


class Resolver(unittest.TestCase):
    def test_version_ranges(self):
        for spec, good, bad in [
            ("^0.0.3", "0.0.3", "0.0.4"),
            ("^0.1.0", "0.1.9", "0.2.0"),
            ("~1.2.0", "1.2.5", "1.3.0"),
            ("^1.3.0", "1.4.0", "2.0.0"),
            ("1.0.0", "1.0.0", "1.0.1"),
        ]:
            self.assertTrue(matches(good, spec))
            self.assertFalse(matches(bad, spec))
        for rule in ["latest", "*", True, "01.1.0", "1.0.1-beta", "^", None]:
            with self.assertRaises(Invalid):
                matches("1.0.0", rule)

    def test_resolver_matches_exhaustive_simple_oracle(self):
        releases = [item("1.0.0"), item("1.2.0"), item("1.10.0"), item("2.0.0")]
        for order in itertools.permutations(releases):
            for requirement, best in [
                ("^1.0.0", "1.10.0"),
                ("~1.2.0", "1.2.0"),
                ("2.0.0", "2.0.0"),
            ]:
                p = project({"design": requirement})
                result = resolve(p, registry({"design": list(order)}))
                self.assertEqual(result["packages"]["design"]["version"], best)
                self.assertEqual(parse(encoded(result)), validate(p, result))

    def test_shared_dependency_backtracks(self):
        index = registry(
            {
                "design": [
                    item(deps={"shared": "1.0.0"}),
                    item("1.1.0", {"shared": "2.0.0"}),
                ],
                "wording": [item(deps={"shared": "^1.0.0"})],
                "shared": [item(), item("2.0.0")],
            }
        )
        p = project({"wording": "1.0.0", "design": "^1.0.0"})
        lock = resolve(p, index)
        self.assertEqual(lock["packages"]["design"]["version"], "1.0.0")
        docs = {n: n for n in index["packages"]}
        self.assertLess(
            context(p, lock, docs, prompt="design").index("[shared"),
            context(p, lock, docs, prompt="design").index("[design"),
        )
        index["packages"]["design"].pop(0)
        with self.assertRaises(Invalid):
            resolve(p, index)

    def test_cycle_missing_and_duplicates(self):
        for rows in [
            {"design": [item(deps={"design": "1.0.0"})]},
            {"design": [item(deps={"missing": "1.0.0"})]},
            {"design": [item(), item()]},
        ]:
            with self.assertRaises(Invalid):
                resolve(project(), registry(rows))
        with self.assertRaises(Invalid):
            parse(b'{"modules": {}, "modules": {}}')

    def test_manifest_cannot_launch_programs(self):
        for bad in [
            dict(project(), scripts={"setup": "test"}),
            dict(project(), automation={"shell": ["design"]}),
            dict(project(), automation={"designTask": ["unknown"]}),
        ]:
            with self.assertRaises(Invalid):
                manifest(bad)

    def test_catalog_and_release_boundaries(self):
        for key, value in [
            ("path", "../foo.md"),
            ("commit", "main"),
            ("repository", "evil/x?a=1"),
            ("sha256", "1" * 62),
            ("path", "code.py"),
            ("repositoryId", True),
        ]:
            with self.assertRaises(Invalid):
                catalog(registry({"design": [dict(item(), **{key: value})]}))
        p = project()
        original = resolve(p, registry())
        for k, v in [("repositoryId", 5), ("version", "1.1.0"), ("sha256", "2" * 64)]:
            changed = copy.deepcopy(original)
            changed["packages"]["design"][k] = v
            with self.assertRaises(Invalid):
                listed(changed, registry())
        for k in ["1.0.0", "0.9.0"]:
            with self.assertRaises(Invalid):
                compare(original, {"packages": {"design": item(k, doc=b"changed")}})

    def test_access_denied_moved_archived(self):
        for override in [
            {"archived": True},
            {"disabled": True},
            {"id": 8},
            {"full_name": "elsewhere/design"},
        ]:
            response = {"id": 7, "full_name": "sample/design"}
            response.update(override)
            with (
                patch("modules.github", return_value=response) as api,
                self.assertRaises(Invalid),
            ):
                fetch(item())
            api.assert_called_once()
        with (
            patch(
                "modules.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1),
            ),
            self.assertRaises(Invalid),
        ):
            fetch(item())

    def test_built_catalog_and_example(self):
        p, lock = locked(BASE / "example")
        index = parse(read(BASE / "catalog.json"))
        self.assertEqual(lock, resolve(p, index))
        for n, rows in parse(read(BASE / "sources.json"))["packages"].items():
            self.assertEqual(
                rows,
                [
                    {k: v for k, v in r.items() if k != "sha256"}
                    for r in index["packages"][n]
                ],
            )
        source = item()
        del source["sha256"]
        self.assertEqual(
            build(registry({"design": [source]}), lambda r: b"sample"), registry()
        )


class Local(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.root = Path(self.home.name).resolve()
        self.cache = self.root / "cache"
        self.p = project()
        self.lock = resolve(self.p, registry())
        self.approval = digest(encoded(self.lock))
        write(self.root / "agent.json", encoded(self.p))
        write(self.root / "agent.lock", encoded(self.lock))

    def install(self):
        sync(self.p, self.lock, self.cache, loader=lambda r: b"sample")

    def test_offline_and_integrity(self):
        for mode in [{"offline": True}, {"loader": lambda r: b"wrong"}]:
            with self.assertRaises(Invalid):
                sync(self.p, self.lock, self.cache, **mode)
        self.install()
        self.assertEqual(
            sync(self.p, self.lock, self.cache, offline=True), {"design": "sample"}
        )
        (self.cache / digest(b"sample")).write_bytes(b"tamper")
        with self.assertRaises(Invalid):
            sync(self.p, self.lock, self.cache, offline=True)

    def test_cache_symlink_rejected(self):
        self.cache.mkdir()
        (self.cache / digest(b"sample")).symlink_to(self.root / "agent.json")
        with self.assertRaises(Invalid):
            sync(self.p, self.lock, self.cache, offline=True)

    def test_graph_and_changed_manifest(self):
        self.lock["packages"]["extra"] = item()
        with self.assertRaises(Invalid):
            validate(self.p, self.lock)
        write(
            self.root / "agent.json",
            encoded(project({"design": "^2.0.0"})),
            replace=True,
        )
        with self.assertRaises(Invalid):
            locked(self.root)

    def test_no_new_event_without_a_new_lock(self):
        changed = copy.deepcopy(self.p)
        changed["automation"]["sessionStart"] = ["design"]
        # The packages and all their ranges still match. Only the trigger changed.
        with self.assertRaises(Invalid):
            validate(changed, self.lock)

    def test_all_hook_types_and_scope(self):
        self.install()
        for app, event, post in [
            ("codex", "UserPromptSubmit", "PostToolUse"),
            ("claude", "UserPromptSubmit", "PostToolUse"),
            ("gemini", "BeforeAgent", "AfterTool"),
            ("vibe", "pre_agent", "post_tool"),
        ]:
            self.assertTrue(config(app, ["my app"], self.root, self.approval))
            invoke = lambda app=app, **event: hook(
                app, self.root, self.approval, event, self.cache
            )
            data = {
                "hook_event_name": event,
                "cwd": str(self.root),
                "prompt": "Make weekly visits easier to read on my phone",
            }
            self.assertIn("[design @", str(invoke(**data)))
            self.assertEqual(invoke(**dict(data, prompt="What is 1+1?")), {})
            self.assertEqual(invoke(**dict(data, cwd=str(self.root.parent))), {})
            with self.assertRaises(Invalid):
                hook(app, self.root, "wrong", data, self.cache)
            nested = self.root / app
            nested.mkdir()
            (nested / ".git").mkdir()
            self.assertEqual(invoke(**dict(data, cwd=str(nested))), {})
            self.assertEqual(
                invoke(
                    cwd=str(self.root),
                    hook_event_name=post,
                    tool_name="Edit",
                    tool_input={"file_path": "hello.md"},
                ),
                {},
            )

    def test_ui_edit_only_after_matching_tool(self):
        self.p["automation"]["uiChanged"] = ["design"]
        lock = resolve(self.p, registry())
        write(self.root / "agent.json", encoded(self.p), replace=True)
        write(self.root / "agent.lock", encoded(lock), replace=True)
        sync(self.p, lock, self.cache, loader=lambda r: b"sample")
        for file, ok in [
            ("index.html", True),
            ("src/index.tsx", True),
            ("../index.html", False),
            ("index.py", False),
        ]:
            data = {
                "cwd": str(self.root),
                "hook_event_name": "PostToolUse",
                "tool_name": "apply_patch",
                "tool_input": "*** Update File: " + file,
            }
            self.assertEqual(
                bool(hook("codex", self.root, digest(encoded(lock)), data, self.cache)),
                ok,
            )
            data["tool_input"] = {"command": data["tool_input"]}
            self.assertEqual(
                bool(hook("codex", self.root, digest(encoded(lock)), data, self.cache)),
                ok,
            )
            self.assertFalse(
                hook(
                    "codex",
                    self.root,
                    digest(encoded(lock)),
                    dict(data, error="failed"),
                    self.cache,
                )
            )

    def test_dashboard_escapes_and_distinguishes_problem(self):
        index = registry({"design": [item(), item("1.3.0")]})
        report = inventory([self.root, self.root / "<unavailable>"], index)
        self.assertEqual(
            [row["status"] for row in report["projects"]],
            ["Update available", "Needs review"],
        )
        self.assertIn("&lt;unavailable&gt;", dashboard(report, index))
        self.assertEqual(locked(self.root)[1], self.lock)

    def test_update_requires_consistent_preview(self):
        index = self.root / "catalog.json"
        write(index, encoded(registry({"design": [item(), item("1.1.0")]})))
        cmd = [
            sys.executable,
            "-I",
            str(BASE / "app"),
            "update",
            "--project",
            str(self.root),
            "--catalog",
            str(index),
        ]
        result = json.loads(subprocess.check_output(cmd))
        self.assertFalse(result["written"])
        self.assertEqual(locked(self.root)[1], self.lock)
        write(
            index, encoded(registry({"design": [item(), item("1.2.0")]})), replace=True
        )
        self.assertNotEqual(
            subprocess.run(
                cmd + ["--accept", result["proposal"]], capture_output=True, check=False
            ).returncode,
            0,
        )
        self.assertEqual(locked(self.root)[1], self.lock)
        current = json.loads(subprocess.check_output(cmd))
        self.assertTrue(
            json.loads(
                subprocess.check_output(cmd + ["--accept", current["proposal"]])
            )["written"]
        )
        self.assertFalse(json.loads(subprocess.check_output(cmd))["changes"])


class Screens(unittest.TestCase):
    @staticmethod
    def png(w, color):
        import struct
        from zlib import compress, crc32

        def chunk(name, payload):
            return (
                struct.pack(">I", len(payload))
                + name
                + payload
                + struct.pack(">I", crc32(name + payload))
            )

        return (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", compress(b"\0" + color * w))
            + chunk(b"IEND", b"")
        )

    def test_pair_valid_distinct_same_dimensions(self):
        from evidence import comparison

        with tempfile.TemporaryDirectory() as d:
            project_dir = Path(d)
            _, lock = locked(BASE / "example")
            red = self.png(4, b"\xff\0\0")
            blue = self.png(4, b"\0\0\xff")
            for device in ["desktop", "mobile"]:
                for kind, img in [("before", red), ("after", blue)]:
                    dest = project_dir / "evidence" / f"{kind}-{device}.png"
                    write(dest, img)
            report = comparison(project_dir, lock)
            self.assertEqual(report.count("data:image/png;base64,"), 4)
            for bad in (
                red,
                blue[:-3],
                self.png(3, b"\0\0\xff"),
                blue[:40] + b"\0\0" + blue[42:],
            ):
                write(dest, bad, replace=True)
                with self.assertRaises(ValueError):
                    comparison(project_dir, lock)

    def test_remote_digest_and_no_redirects(self):
        from io import BytesIO

        from catalogs import NoRedirect, get_index

        raw = encoded(registry())
        url = "https://catalog.invalid/catalog.json"
        with self.assertRaises(Invalid):
            get_index(url)
        with self.assertRaises(Invalid):
            get_index("http://catalog.invalid/catalog.json", digest(raw))
        with self.assertRaises(Invalid):
            NoRedirect().redirect_request(None)
        with patch("catalogs.build_opener") as opener:
            opener.return_value.open.side_effect = [BytesIO(raw), BytesIO(raw)]
            self.assertEqual(get_index(url, digest(raw)), registry())
            with self.assertRaises(Invalid):
                get_index(url, "0" * 64)

    def test_optional_design_catalog_needs_no_acs_component(self):
        from onboarding import starter

        index = registry(
            {
                "studio-ux": [item(deps={"studio-references": "1.0.0"})],
                "studio-references": [item()],
                "visual-review": [item()],
            }
        )
        p, lock = starter(["studio-ux", "visual-review"], index)
        self.assertEqual(
            set(lock["packages"]), {"studio-ux", "studio-references", "visual-review"}
        )
        docs = {
            "studio-ux": json.dumps(
                {"principles": {"test": "phone first"}, "rules": []}
            ),
            "studio-references": json.dumps(
                {"example": {"web": {"home": "Example reference"}}}
            ),
            "visual-review": "Look at the pictures.",
        }
        result = context(
            p, lock, docs, prompt="Make weekly visits easier to read on my phone"
        )
        self.assertIn("phone first", result)
        self.assertIn("Example reference", result)
        self.assertNotIn("Look at the pictures", result)
        self.assertIn(
            "Look at the pictures", context(p, lock, docs, events=["uiChanged"])
        )

    def test_hook_from_unrelated_root_no_reads(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d).resolve()
            self.assertEqual(
                hook(
                    "codex",
                    folder / "other",
                    "",
                    {"cwd": d, "hook_event_name": "UserPromptSubmit"},
                    folder,
                ),
                {},
            )
