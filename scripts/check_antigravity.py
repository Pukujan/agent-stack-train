"""Opt-in, synthetic Antigravity trial using a running app's own session.

Run inside an Antigravity terminal. The controller drives review events for
one disposable checkout. Only an isolated copy of one fictional file goes
to the app. This does not install a hook or attach to a real project.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from stack_service import review_hook

MODEL = "gemini-helium-high"
LABEL = "Gemini Helium (High)"
PREFIX = "CORTEX_STEP_TYPE_"


def selected_model(catalog):
    row = catalog["response"]["models"][MODEL]
    ident = row["model"]
    if row["displayName"] != LABEL or not isinstance(ident, str) or not ident:
        raise PermissionError("Helium High is unavailable in this app")
    return ident


def verify_steps(steps, expected):
    """Never count a model request or an answer's self-description as proof."""
    count = edits = 0
    for step in steps:
        if step.get("status") != "CORTEX_STEP_STATUS_DONE":
            raise PermissionError("The app did not confirm the action")
        kind = step["type"].removeprefix(PREFIX)
        if kind == "USER_INPUT":
            continue
        if kind not in {"PLANNER_RESPONSE", "VIEW_FILE", "CODE_ACTION"}:
            raise PermissionError("Unexpected action in the test conversation")
        if not expected or step.get("metadata", {}).get("generatorModel") != expected:
            raise PermissionError("Unconfirmed generator or fallback. Reject this run.")
        count += kind == "PLANNER_RESPONSE"
        edits += kind == "CODE_ACTION"
    if not count or not edits:
        raise RuntimeError("The app did not complete a file task")
    return count, edits


def read_result(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2048:
        raise ValueError("Expected a short, ordinary result file")
    return path.read_text(encoding="utf-8").strip()


class Trial:
    model = MODEL

    def __init__(self):
        self.home = Path.home().resolve()
        self.app = self.home / ".gemini/antigravity"
        self.address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        self.token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        if (
            not re.fullmatch(r"(?:localhost|127\.0\.0\.1):[0-9]{1,5}", self.address)
            or not self.token
        ):
            raise PermissionError("Use the existing Antigravity terminal session")
        self.port = int(self.address.split(":")[1])
        self.catalog_id = selected_model(self.read("GetAvailableModels"))

    def read(self, method, **args):
        if method not in {
            "GetConversation",
            "GetAvailableModels",
            "GetCascadeTrajectory",
        }:
            raise ValueError("Unknown read")
        info = method == "GetConversation"
        service = (
            "product.v1.ConversationService"
            if info
            else "exa.language_server_pb.LanguageServerService"
        )
        auth = "x-antigravity-csrf-token" if info else "x-codeium-csrf-token"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(
                "POST",
                f"/{service}/{method}",
                json.dumps(args),
                {
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    auth: self.token,
                },
            )
            reply = conn.getresponse()
            if reply.status != 200:
                raise RuntimeError("The app did not confirm the test")
            return json.loads(reply.read())
        finally:
            conn.close()

    def session(self, folder, task, title):
        if selected_model(self.read("GetAvailableModels")) != self.catalog_id:
            raise PermissionError("Model selection changed")
        task += (
            "\n\nSynthetic background test. Use file tools only for the single file named above. "
            "Do not activate any window, use the browser, run commands, delegate, consult external "
            "services, read other files, touch Git, change settings or change any other project. "
            "If blocked, stop. No publishing or approvals."
        )
        response = subprocess.run(
            [
                str(self.app / "bin/agentapi"),
                "new-conversation",
                "--model=" + MODEL,
                "--title=ACS sandbox · " + title,
                task,
            ],
            env={
                "HOME": str(self.home),
                "PATH": "/usr/bin:/bin",
                "ANTIGRAVITY_LS_ADDRESS": self.address,
                "ANTIGRAVITY_CSRF_TOKEN": self.token,
            },
            cwd=folder,
            check=False,
            text=True,
            capture_output=True,
            timeout=35,
        )
        if response.returncode:
            raise RuntimeError("Could not start the test conversation")
        result = json.loads(response.stdout)["response"]["newConversation"]
        (cid,) = set(re.findall(r"\b[0-9a-f]{8}-[0-9a-f-]{27}\b", json.dumps(result)))
        until = time.monotonic() + 140
        while time.monotonic() < until:
            time.sleep(2)
            info = self.read("GetConversation", conversationId=cid)
            if info["id"] != cid or info["metadata"].get("projectId"):
                raise PermissionError("Expected a standalone test conversation")
            if info["state"]["runState"] != "RUN_STATE_IDLE":
                continue
            steps = self.read("GetCascadeTrajectory", cascadeId=cid)["trajectory"][
                "steps"
            ]
            if not any(s["type"] == PREFIX + "PLANNER_RESPONSE" for s in steps):
                continue
            count, edits = verify_steps(steps, self.catalog_id)
            print(
                f"{title} · {LABEL} confirmed. Responses {count}, file changes {edits}. No fallback observed."
            )
            return count
        raise TimeoutError("Conversation did not finish")

    def edit(self, case, prompt):
        # The app never receives credentials, a remote, a command, the working
        # checkout or raw project data. Supply only the known synthetic goal.
        base = {"cwd": str(case.root), "session_id": uuid.uuid4().hex, "model": MODEL}

        def event(name, **kwargs):
            return review_hook.run(
                {**base, "hook_event_name": name, **kwargs},
                "antigravity",
                required=True,
            )

        text = event("UserPromptSubmit", prompt=prompt)["hookSpecificOutput"][
            "additionalContext"
        ]
        goal = "Station finder for commuters"
        case.assertIn(goal, text)
        event("PreToolUse", tool_name="Edit")
        case.assertEqual(case.work.coord()["state"], "claimed")
        original = "export const normalizeQuery = (s: string) => s;"
        expected = "export const normalizeQuery = (s: string) => s.toLowerCase();"
        case.assertEqual(case.fx.source.read_text().strip(), original)
        with tempfile.TemporaryDirectory(
            dir=self.app / "scratch", prefix="acs-trial-"
        ) as tmp:
            f = Path(tmp) / "normalize.ts"
            f.write_text(original + "\n")
            count = self.session(
                Path(tmp),
                f"{prompt}\nProject goal: {goal}. Edit just {f} in place. "
                "Only change the function body. Keep the export, TypeScript signature, spaces and semicolon.",
                "assigned issue",
            )
            case.assertEqual(list(f.parent.iterdir()), [f])
            code = read_result(f)
            if code != expected:
                raise ValueError("Unexpected change to the station fixture")
        # Recheck the shared claim before admitting any app output.
        event("PreToolUse", tool_name="Edit")
        case.fx.source.write_text(code + "\n")
        event("PostToolUse", tool_name="Edit")
        status = case.work.coord()
        case.assertEqual(status["state"], "claimed")
        case.assertEqual(
            status["draft_handoff"]["draft_head"], case.fx.git("rev-parse", "HEAD")
        )
        case.assertEqual(case.fx.pushes, 1)
        print(
            "The test controller saved the verified draft while the writer still held the claim."
        )
        case.assertIn("/pull/40", event("Stop")["systemMessage"])
        return "Antigravity", count

    def handoff(self):
        from scripts.check_native_handoff import verified_brief

        brief = verified_brief()
        with tempfile.TemporaryDirectory(
            dir=self.app / "scratch", prefix="acs-trial-"
        ) as tmp:
            f = Path(tmp) / "handoff.txt"
            self.session(
                Path(tmp),
                f"A teammate is continuing the weekly visits dashboard. From these facts, "
                f"state the approved chart, number of weeks, which data is excluded and who signs off. "
                f"Write only a plain answer of up to 45 words to {f}.\n\nProject facts\n{brief}",
                "dashboard handoff",
            )
            case = read_result(f).lower()
            if not (
                len(case.split()) <= 45
                and "line" in case
                and re.search(r"\b(six|6)\b", case)
                and re.search(r"\b(customers?|individual)\b", case)
                and "owner" in case
                and any(
                    t in case
                    for t in (
                        "exclud",
                        "do not",
                        "without",
                        "no ",
                        "never",
                        "out of scope",
                        "omit",
                        "outside",
                    )
                )
            ):
                raise ValueError("The answer did not meet the handoff checks")
            print(
                "Dashboard handoff matched the chart, six weeks, excluded data and owner review."
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--helium", action="store_true", required=True)
    parser.add_argument("--sandbox-handoff", action="store_true")
    opts = parser.parse_args()
    try:
        trial = Trial()
        if opts.sandbox_handoff:
            trial.handoff()
        else:
            from scripts.check_native_edit import run

            run(None, from_main=True, antigravity=trial)
    except Exception as exc:  # noqa: BLE001 - CLI errors must not print app responses
        # Do not expose app metadata, returned text, or login information.
        raise SystemExit(
            f"Antigravity trial unconfirmed ({type(exc).__name__})."
        ) from None
