"""Regression checks for the synthetic trial. No Antigravity process or account required."""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import check_antigravity as ag
from scripts import check_native_edit


def record(kind, model="test-model"):
    return {
        "type": ag.PREFIX + kind,
        "status": "CORTEX_STEP_STATUS_DONE",
        "metadata": {"generatorModel": model},
    }


class Antigravity(unittest.TestCase):
    def test_match_live_catalog_id_never_a_tier_or_a_self_report(self):
        row = {"displayName": ag.LABEL, "model": "test-model"}
        data = {"response": {"models": {ag.MODEL: row}}}
        ident = ag.selected_model(data)
        steps = [
            record("USER_INPUT"),
            record("PLANNER_RESPONSE"),
            record("CODE_ACTION"),
        ]
        self.assertEqual(ag.verify_steps(steps, ident), (1, 1))
        with (
            patch.dict(row, displayName="Another model"),
            self.assertRaises(PermissionError),
        ):
            ag.selected_model(data)
        with patch.dict(row, model=""), self.assertRaises(PermissionError):
            ag.selected_model(data)

    def test_mixed_missing_failed_or_unexpected_event_rejects_the_run(self):
        allowed = [record("PLANNER_RESPONSE"), record("CODE_ACTION")]
        for extra in (
            record("PLANNER_RESPONSE", "flash"),
            record("CODE_ACTION", "flash"),
            record("VIEW_FILE", ""),
            record("RUN_COMMAND"),
            {**record("CODE_ACTION"), "status": "FAILED"},
        ):
            with self.subTest(extra=extra), self.assertRaises(PermissionError):
                ag.verify_steps(allowed + [extra], "test-model")
        with self.assertRaises(RuntimeError):
            ag.verify_steps([record("PLANNER_RESPONSE")], "test-model")

    def test_only_loopback_can_receive_the_app_session(self):
        with patch.dict(
            ag.os.environ,
            ANTIGRAVITY_LS_ADDRESS="other.invalid:1234",
            ANTIGRAVITY_CSRF_TOKEN="fixture",
        ):
            with (
                patch.object(ag.http.client, "HTTPConnection") as connect,
                self.assertRaises(PermissionError),
            ):
                ag.Trial()
            connect.assert_not_called()

    def test_injected_file_cannot_substitute_for_the_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "change.ts"
            target = Path(tmp) / "secret"
            target.write_text("unrelated")
            path.symlink_to(target)
            with self.assertRaises(ValueError):
                ag.read_result(path)

    def test_disposable_turn_one_claim_one_verified_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            trial = ag.Trial.__new__(ag.Trial)
            trial.app = Path(tmp)
            (trial.app / "scratch").mkdir()

            def simulate(folder, prompt, title):
                self.assertEqual(title, "assigned issue")
                self.assertIn("Station finder for commuters", prompt)
                self.assertNotIn("ACS", prompt)
                self.assertEqual(list(folder.iterdir()), [folder / "normalize.ts"])
                path = folder / "normalize.ts"
                path.write_text(
                    path.read_text().replace("=> s;", "=> s.toLowerCase();")
                )
                return 1

            with (
                patch.object(trial, "session", simulate),
                redirect_stdout(io.StringIO()),
            ):
                check_native_edit.run(None, from_main=True, antigravity=trial)
            self.assertEqual(list((trial.app / "scratch").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
