"""Mixed integration test. Local ACS code and test identity, real private GitHub and scoped ACS Octo reads."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import hashlib
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.check_sandbox_isolation import REPO, Sandbox, require, sandbox_actor
from stack_service.bridge import Bridge
from stack_service.key_broker import KeyBroker
from stack_service.mcp_server import RequestAccess, handle_rpc_message
from stack_service.workspace_store import WorkspaceStore
from stack_service.review_hook import Work
from stack_service.review_plan import resolve_plan


def sandbox_root(dev: Path) -> Path:
    import re
    require(re.fullmatch(r"[a-z0-9_-]+/[a-z0-9_-][a-z0-9_.-]*", REPO), "Set ACS_TEST_REPOSITORY")
    return dev / REPO.split("/")[1]


def startup(root: Path, kit: Path, *, review=False) -> dict:
    sandbox = Sandbox()
    bridge = Bridge(sandbox.session, root)
    require(bridge.target == (REPO, 2), "Wrong private sandbox branch")
    store = WorkspaceStore(":memory:")
    org, actor = "sandbox", (sandbox.actor if review else "local-tester")
    store.create_organization(org, "Test", actor)
    store.add_project(actor, org, REPO)
    session = store.create_session(actor)
    targets = ["dev_sandbox_acs_test", "test_decisions"]

    def github(path: str, _credential: str):
        require(
            path.startswith(f"repos/{REPO}/") and ".." not in path,
            "Unexpected GitHub path",
        )
        r = subprocess.run(
            ["gh", "api", path], capture_output=True, text=True, timeout=25
        )
        return (
            (True, json.loads(r.stdout), "")
            if r.returncode == 0
            else (False, None, "GitHub unavailable")
        )

    def forward(_binding, action, payload):
        require(
            action == "read"
            and payload["path"] in {"/capabilities", "/rag/query", "/graph/query"},
            "Unexpected action",
        )
        status, data = sandbox.proxy(
            lease["lease_token"], payload["path"], payload.get("body")
        )
        return {"status": status, "data": data}

    broker = KeyBroker(store, upstream_executor=forward)
    broker.register_binding(
        actor,
        org,
        REPO,
        lane="dev_test",
        target_ref="Synthetic upstream",
        upstream_secret="offline-placeholder",
        allowed_actions=["read"],
        allowed_collections=targets,
    )
    access = RequestAccess(
        workspace_session=True,
        workspace_store=store,
        key_broker=broker,
        github_user=actor,
        github_token=None if review else "offline-adapter",
        github_repo=REPO,
        session_id=session["session_id"],
        runner_token=bridge.headers["X-ACS-Runner-Token"],
        allow_server_octo=False,
        studio_kit_dir=kit,
    )
    captured = []

    def serve(msg, **_):
        result = handle_rpc_message(
            msg,
            access=replace(access, runner_token=bridge.headers["X-ACS-Runner-Token"]),
        )
        if msg["method"] == "tools/call":
            captured.append(result["result"]["structuredContent"])
        return result

    lease = sandbox.mint(targets)
    try:
        with (
            patch("stack_service.mcp_tools._fetch_github_api_json", github),
            patch.object(bridge, "send", serve),
        ):
            if review:
                with tempfile.TemporaryDirectory() as t:
                    state = Path(t).resolve()
                    verifier = state / "read_only.py"
                    verifier.write_text("raise SystemExit(1)\n")
                    template = {
                        "org": org,
                        "github_user": actor,
                        "repo": REPO,
                        "root": str(root),
                        "apps": ["codex"],
                        "files": ["index.html"],
                        "verifier": str(verifier),
                        "verifier_sha256": hashlib.sha256(
                            verifier.read_bytes()
                        ).hexdigest(),
                        "branch_prefixes": ["codex/"],
                        "require": ["decisions"],
                        **dict.fromkeys(
                            (
                                "before",
                                "question",
                                "assumption",
                                "unchanged",
                                "check",
                                "evidence",
                            ),
                            "No writes in this read-only probe.",
                        ),
                    }
                    plan = resolve_plan(template, root, "codex")
                    require(
                        (plan["parent"], plan["slice"], plan["total"]) == (1, 1, 1),
                        "Unexpected native issue tree",
                    )
                    work = Work(bridge, plan, state, "codex", "read-only-sandbox")
                    event = work.handle(
                        {
                            "hook_event_name": "UserPromptSubmit",
                            "prompt": "How should I improve the weekly visits dashboard on mobile?",
                        }
                    )
                    text = event["hookSpecificOutput"]["additionalContext"]
                    result = json.loads(text.split("\n", 1)[1])
                    require(
                        result["source_status"]["github_auth"] == "local_account",
                        "GitHub context missing",
                    )
                    require(
                        not work.handle({"hook_event_name": "Stop"}), "Unexpected draft"
                    )
                    require(
                        len(captured) == 3 and captured[-1]["outcome"] == "status",
                        "Unexpected action",
                    )
                    print(
                        "Review prompt identified native parent 1 and task 2. Read-only stop made no claim or push."
                    )
            else:
                bridge.exchange(
                    {"id": 1, "jsonrpc": "2.0", "method": "initialize", "params": {}}
                )
                require(len(captured) == 1, "Automatic check did not run exactly once")
                result = captured[0]
        print("Startup", result["source_status"], result.get("routes"), flush=True)
        if review:
            notes = [
                ref["uri"]
                for ref in result.get("studio_kit", {}).get("references", [])
                if ref.get("notes")
            ]
            require(
                {
                    "studio-kit://ux/examples/octo",
                    "studio-kit://ux/examples/nyc-map-agent",
                }
                <= set(notes),
                "Missing the two approved design references",
            )
            print("Included design notes", notes)
        require(
            all(
                result["source_status"][k] == "ok"
                for k in ("issue", "project_goal", "pcm_current", "decisions")
            ),
            "Incomplete startup",
        )
        require(
            "weekly visits" in result["project_goal"].lower()
            and "mobile" in result["pcm_current"].lower()
            and result["issue"]["number"] == 2
            and result["routes"].get("design") == "studio-ux"
            and any("six weekly totals" in x["excerpt"] for x in result["decisions"]),
            "Goal, checkpoint, dashboard route or decision missing",
        )
        return result
    finally:
        sandbox.revoke(lease)
        store.close()


def hosted(root: Path) -> bool:
    """Exercise the installed bridge contract. Report when GitHub reads were recovered locally."""
    actor = sandbox_actor(REPO)
    session = (Path.home() / ".config/acs/token").read_text().strip()
    bridge = Bridge(session, root)
    require(bridge.target == (REPO, 2), "Wrong private sandbox branch")
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True, timeout=5
    ).strip()

    def request(method, **params):
        reply = bridge.exchange(
            {"jsonrpc": "2.0", "id": "probe", "method": method, "params": params}
        ) or {}
        value = reply.get("result") or {}
        if value.get("isError") or "error" in reply:
            return {}
        return value

    tools = request("tools/list").get("tools", [])
    grant = bridge.project_scope(REPO) if tools else {}
    if (grant.get("allowed") is not True or grant.get("repo") != REPO
            or grant.get("handle") != actor or grant.get("role") != "owner"):
        print("Hosted ACS did not confirm this GitHub account and current sandbox name. Startup stopped.")
        return False
    present = any(t["name"] == "stack_coordinate_task" for t in tools)
    data = request(
        "tools/call", name="stack_start_task",
        arguments={"query": "Improve the weekly visits dashboard on mobile", "max_tokens": 2500},
    ).get("structuredContent") or {}
    state = {}
    if present:
        state = request(
            "tools/call", name="stack_coordinate_task",
            arguments={"repo": REPO, "issue_number": 2, "action": "status"},
        ).get("structuredContent") or {}
    refs = {
        r.get("uri") for r in (data.get("studio_kit") or {}).get("references", []) if r.get("notes")
    }
    checks = {
        "startup_answered": bool(data),
        "checkout": data.get("repo") == REPO and data.get("context_revision") == head,
        "goal": "weekly visits" in str(data.get("project_goal")).lower(),
        "checkpoint": "mobile" in str(data.get("pcm_current")).lower(),
        "issue": (data.get("issue") or {}).get("number") == 2,
        "decision": any("six weekly totals" in str(d.get("excerpt")) for d in data.get("decisions") or []),
        "design": (data.get("routes") or {}).get("design") == "studio-ux",
        "examples": {"studio-kit://ux/examples/octo", "studio-kit://ux/examples/nyc-map-agent"} <= refs,
        "coordination": present,
        "issue_status": state.get("repo") == REPO and state.get("issue_number") == 2 and state.get("outcome") == "status",
    }
    print("Hosted project startup, tools listed", len(tools))
    source = data.get("source_status", {}).get("github_auth")
    print("GitHub context source", source or ("hosted" if data.get("github_connected") else "missing"))
    print(json.dumps(checks, sort_keys=True))
    return all(checks.values())


if __name__ == "__main__":
    dev = Path(__file__).resolve().parents[2]
    if sys.argv[1:] == ["--hosted"]:
        sys.exit(0 if hosted(sandbox_root(dev)) else 1)
    if sys.argv[1:] not in ([], ["--via-hook"]):
        sys.exit("Choose --via-hook or --hosted, or omit both for a local bridge check.")
    result = startup(
        sandbox_root(dev),
        dev / "studio-kit",
        review=sys.argv[1:] == ["--via-hook"],
    )
    print(
        "Draft goal, current checkpoint, issue, Studio UX and decision recovered at",
        result["context_revision"],
    )
