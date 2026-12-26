"""Opt-in native macOS agent turn with synthetic data and a private local Git remote.

Codex uses local playback. Vibe and DSH use pinned LiteLLM Vibe aliases.
The optional Antigravity test uses only its own app. GitHub and Octo
upstreams for the edit are simulated. ACS and the Git remote run locally.
"""

import argparse
import base64
import hashlib
import http.client
import json
import shlex
import subprocess
import sys
import threading
import traceback
import uuid
from contextlib import chdir
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from scripts.check_sandbox_isolation import MODELS
from scripts.test_review_hook import KeyBroker, Lifecycle, create_http_server
from stack_service import dsh_review as adapter
from stack_service import review_hook


def vibe_turn(case, real_home, model, prompt):
    """Feed the actual CLI hook JSON to the local service and use only one fixed model."""
    root = case.root
    tmp = root.parent / "vibe-profile"
    tmp.mkdir()
    conf = tmp / ".vibe"
    conf.mkdir()
    key = "/" + uuid.uuid4().hex
    events, calls, errors, denials = [], [], [], []
    tools = {"read_file", "edit", "write_file"}

    class Relay(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                length = int(self.headers["Content-Length"])
                if errors or not 0 < length < (8 << 20):
                    raise ValueError("Unexpected request")
                body = json.loads(self.rfile.read(length))
                if self.path == key + "/event":
                    event = review_hook.normalize_event(body, "vibe")
                    if Path(event["cwd"]).resolve() != root:
                        raise ValueError("Wrong checkout")
                    events.append(
                        (event["hook_event_name"], event.get("tool_name", ""))
                    )
                    denied = False
                    if event["hook_event_name"] == "PreToolUse":
                        if body.get("tool_name", "").rsplit(".", 1)[-1] not in tools:
                            denied = True
                        path = body.get("tool_input", {}).get("file_path")
                        allowed_paths = {case.fx.source}
                        if event["tool_name"] == "read_file":
                            allowed_paths.update(
                                {root, root / "src", case.fx.source.parent}
                            )
                        if (
                            not isinstance(path, str)
                            or (root / path).resolve() not in allowed_paths
                        ):
                            denied = True
                    if denied:
                        denials.append(event["tool_name"])
                        output = {
                            "decision": "block",
                            "reason": "This checkout permits only file tools for station normalization. The verifier runs separately.",
                        }
                    else:
                        output = review_hook.run(body, "vibe", required=True)
                        if (
                            event["hook_event_name"] == "PostToolUse"
                            and event.get("tool_name") in ("Edit", "write_file")
                            and case.fx.pushes
                        ):
                            status = case.work.coord()
                            case.assertEqual(status["state"], "claimed")
                            case.assertEqual(
                                status["draft_handoff"]["draft_head"],
                                case.fx.git("rev-parse", "HEAD"),
                            )
                            print(
                                "Before Stop, the verified draft was saved and ownership stayed with the writer.",
                                flush=True,
                            )
                        if event["hook_event_name"] == "PreToolUse" and case.fx.pushes:
                            case.assertEqual(case.work.coord()["state"], "claimed")
                    reply = review_hook.format_reply(output, "vibe")
                    data = json.dumps(reply).encode()
                    mime = "application/json"
                elif self.path == key + "/v1/chat/completions":
                    messages = str(body.get("messages"))
                    if (
                        body.get("model") != model
                        or len(calls) >= 8
                        or "Station finder for commuters" not in messages
                        or case.session["session_token"] in messages
                    ):
                        raise ValueError("Unexpected model or context")
                    # The native CLI can advertise auxiliary tools even with an explicit allowlist.
                    body["tools"] = [
                        t
                        for t in body.get("tools", [])
                        if t["function"]["name"] in tools
                    ]
                    if not body["tools"]:
                        raise ValueError("Unexpected tools")
                    calls.append(model)
                    allowed = {
                        "model",
                        "messages",
                        "tools",
                        "tool_choice",
                        "stream",
                        "stream_options",
                        "temperature",
                        "max_tokens",
                        "max_completion_tokens",
                        "top_p",
                        "parallel_tool_calls",
                        "stop",
                        "reasoning_effort",
                    }
                    outgoing = {k: body[k] for k in allowed if k in body}
                    outgoing["disable_fallbacks"] = True
                    client = http.client.HTTPConnection("lite-llm", timeout=75)
                    try:
                        client.request(
                            "POST",
                            "/v1/chat/completions",
                            json.dumps(outgoing).encode(),
                            {"Content-Type": "application/json"},
                        )
                        with client.getresponse() as response:
                            if response.status != 200:
                                raise RuntimeError(
                                    "LiteLLM connector refused the request"
                                )
                            mime, data = (
                                response.getheader("Content-Type"),
                                response.read(),
                            )
                    finally:
                        client.close()
                else:
                    raise PermissionError("Bad route")
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (
                ValueError,
                KeyError,
                TypeError,
                OSError,
                AssertionError,
                RuntimeError,
                http.client.HTTPException,
            ) as exc:
                errors.append(
                    (
                        type(exc).__name__,
                        traceback.extract_tb(exc.__traceback__)[-1].lineno,
                    )
                )
                self.send_error(403)

    with ThreadingHTTPServer(("127.0.0.1", 0), Relay) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            port = server.server_port
            url = f"http://127.0.0.1:{port}{key}"
            hook = tmp / "hook.py"
            hook.write_text(
                "import sys, http.client\n"
                f"c=http.client.HTTPConnection('127.0.0.1',{port},timeout=60)\n"
                f"c.request('POST',{key + '/event'!r},sys.stdin.buffer.read())\n"
                "r=c.getresponse()\nif r.status!=200:sys.exit(2)\nsys.stdout.buffer.write(r.read())\n"
            )
            (conf / "hooks.toml").write_text(
                review_hook.vibe_hooks(shlex.join([sys.executable, "-I", str(hook)]))
            )
            (conf / "config.toml").write_text(f'''active_model = "sandbox"
enable_telemetry = false
[[providers]]
name = "local"
api_base = "{url}/v1"
api_key_env_var = "LITELLM_LOCAL"
backend = "generic"
api_style = "openai"
[[models]]
name = "{model}"
alias = "sandbox"
provider = "local"
max_output_tokens = 1400
max_context_length = 65000
''')
            policy = f"""(version 1)
                (allow default)
                (deny network-outbound)
                (allow network-outbound (remote ip "localhost:{port}"))
                (deny file-write* (subpath (param "PRIVATE")) (subpath (param "REAL_HOME")) (subpath (param "GIT")))
                (deny file-read-data (subpath (param "PRIVATE")))"""
            args = [
                "/usr/bin/sandbox-exec",
                "-D",
                f"PRIVATE={root.parent}/.config/acs",
                "-D",
                f"REAL_HOME={real_home}",
                "-D",
                f"GIT={root}/.git",
                "-p",
                policy,
                str(real_home / ".local/bin/vibe"),
                "--workdir",
                str(root),
                "--model",
                "sandbox",
                "--time-limit",
                "135",
                "--max-turns",
                "8",
                "--trust",
                "--approval-policy",
                "accept-edits",
            ]
            for tool in sorted(tools):
                args.extend(["--enabled-tools", tool])
            for tool in [
                "bash",
                "run_typescript",
                "search_tool_functions",
                "skill",
                "wait",
            ]:
                args.extend(["--disabled-tools", tool])
            env = {
                "HOME": str(tmp),
                "VIBE_HOME": str(conf),
                "TMPDIR": str(tmp),
                "LANG": "en_US.UTF-8",
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "TERM": "dumb",
                "NO_COLOR": "1",
                "LITELLM_LOCAL": "local-only",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_ALLOW_PROTOCOL": "file",
            }
            result = subprocess.run(
                [*args, "-p", prompt],
                check=False,
                text=True,
                env=env,
                cwd=root,
                capture_output=True,
                timeout=165,
            )
        finally:
            server.shutdown()
    print(
        "Vibe",
        model,
        "exit",
        result.returncode,
        "events",
        events,
        "errors",
        errors,
        "denied",
        denials,
        "calls",
        len(calls),
        flush=True,
    )
    if errors or result.returncode or not calls:
        raise RuntimeError("Vibe turn unconfirmed")
    case.assertEqual(events[0][0], "UserPromptSubmit")
    case.assertIn(
        "PreToolUse", [kind for kind, tool in events if tool in ("Edit", "write_file")]
    )
    case.assertIn(
        "PostToolUse", [kind for kind, tool in events if tool in ("Edit", "write_file")]
    )
    case.assertEqual(events[-1][0], "Stop")
    return "Vibe", len(calls)


def codex_turn(case, prompt):
    """Exercise an actual CLI patch and enrollment. No network route beyond loopback."""
    from scripts.check_codex_events import Playback, probe

    route = "/" + uuid.uuid4().hex
    events = []

    class Controller(Playback):
        def do_POST(self):
            if self.path != route:
                return super().do_POST()
            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length <= (1 << 20):
                    raise ValueError("Unexpected size")
                event = json.loads(self.rfile.read(length))
                case.assertEqual(Path(event["cwd"]).resolve(), case.root)
                events.append((event["hook_event_name"], event.get("tool_name", "")))
                result = review_hook.run(event, "codex", required=True)
                if event["hook_event_name"] == "PreToolUse":
                    case.assertEqual(event["tool_name"], "apply_patch")
                    case.assertEqual(case.work.coord()["state"], "claimed")
                    case.assertNotIn("toLowerCase", case.fx.source.read_text())
                if event["hook_event_name"] == "PostToolUse":
                    status = case.work.coord()
                    case.assertEqual(status["state"], "claimed")
                    case.assertEqual(
                        status["draft_handoff"]["draft_head"],
                        case.fx.git("rev-parse", "HEAD"),
                    )
                    case.assertEqual(case.fx.pushes, 1)
                    print(
                        "Before Stop, the verified draft was saved and ownership stayed with the writer.",
                        flush=True,
                    )
                data = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (ValueError, KeyError, AssertionError, RuntimeError, OSError) as exc:
                print("Hook failure", type(exc).__name__, flush=True)
                self.send_error(403)

    with ThreadingHTTPServer(("127.0.0.1", 0), Controller) as server:
        server.seen = []
        server.edit = (
            "*** Begin Patch\n*** Update File: src/search/normalize.ts\n@@\n"
            "-export const normalizeQuery = (s: string) => s;\n"
            "+export const normalizeQuery = (s: string) => s.toLowerCase();\n*** End Patch\n"
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            relay = (
                "import sys, http.client\n"
                f"c=http.client.HTTPConnection('127.0.0.1',{server.server_port},timeout=15)\n"
                f"c.request('POST',{route!r},sys.stdin.buffer.read())\n"
                "r=c.getresponse()\nif r.status!=200:sys.exit(2)\nsys.stdout.buffer.write(r.read())\n"
            )
            probe(case.root.parent, server, task=prompt, event_relay=relay)
            case.assertTrue(
                all(
                    case.session["session_token"].encode() not in b for b in server.seen
                )
            )
        finally:
            server.shutdown()
            print("Codex scripted turn", events, flush=True)
    case.assertEqual(
        events,
        [
            ("UserPromptSubmit", ""),
            ("PreToolUse", "apply_patch"),
            ("PostToolUse", "apply_patch"),
            ("Stop", ""),
        ],
    )
    return "Codex", 0


def run(model, *, codex=False, from_main=False, antigravity=None):
    real_home = Path.home().resolve()
    if sum(bool(v) for v in [codex, model, antigravity]) > 1:
        raise ValueError("One test app per run")
    host = (
        "antigravity"
        if antigravity
        else "codex"
        if codex
        else "vibe"
        if model
        else "dsh"
    )
    case = Lifecycle()
    try:
        case.setUp()
        root = case.root
        home = Path.home()
        if home != root.parent or home == real_home:
            raise RuntimeError("A disposable home is required")
        # Check an exact harmless expression without executing any generated code.
        case.check.write_text(
            "from pathlib import Path\n"
            "code=''.join(Path('src/search/normalize.ts').read_text().split())\n"
            "if code.rstrip(';') != 'exportconstnormalizeQuery=(s:string)=>s.toLowerCase()': raise SystemExit(1)\n"
        )
        case.plan["verifier_sha256"] = hashlib.sha256(
            case.check.read_bytes()
        ).hexdigest()
        case.http = True
        kit = home / "kit"
        (kit / "ux").mkdir(parents=True)
        (kit / "ux/SKILL.md").write_text("Station search guidance")
        (kit / "ux/rules.json").write_text(
            '[{"id":"station","instead":"Label the search field"}]'
        )
        server = create_http_server(
            "127.0.0.1",
            0,
            workspace_store=case.db,
            key_broker=KeyBroker(case.db),
            auth_token="",
            studio_kit_dir=kit,
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        case.addCleanup(server.server_close)
        case.addCleanup(server.shutdown)
        case.enterContext(
            patch(
                "stack_service.bridge.ENDPOINT",
                f"http://127.0.0.1:{server.server_address[1]}/mcp",
            )
        )

        def fetch(path, credential):
            case.assertEqual(credential, "fixture-" + case.fx.actor)
            if "/issues/" in path:
                return (
                    True,
                    {**case.issues, "title": "Station search ignores capitalization"},
                    "",
                )
            case.assertTrue(path.endswith("?ref=" + case.fx.git("rev-parse", "HEAD")))
            return (
                True,
                {
                    "content": base64.b64encode(
                        b"Station finder for commuters"
                    ).decode(),
                    "encoding": "base64",
                },
                "",
            )

        case.enterContext(
            patch("stack_service.mcp_tools._fetch_github_api_json", fetch)
        )
        case.work = case.runner()
        if from_main:
            from scripts.test_checkout_start import default_enrollment

            case.plan = default_enrollment(case, case.plan)
            case.assertEqual(case.fx.git("branch", "--show-current"), "main")
        case.plan["checkpoints"] = True
        conf = home / ".config/acs"
        conf.mkdir(parents=True)
        (conf / "review.json").write_text(
            json.dumps(
                [
                    {
                        **case.plan,
                        "apps": [host],
                        "github_user": case.fx.actor,
                    }
                ]
            )
        )
        (conf / "token").write_text(case.session["session_token"])
        for path in conf.iterdir():
            path.chmod(0o600)
        prompt = "Fix station search so mixed-case station names match. Normalize the query to lowercase."
        actual = adapter._complete
        command = adapter._command
        calls = []

        def pinned(body):
            text = str(body.get("messages"))
            if (
                case.session["session_token"] in text
                or "Station finder for commuters" not in text
                or body.get("model") != "vibe/deepseek-v4.1-flash"
                or len(calls) >= 8
            ):
                raise PermissionError("Unconfirmed inputs to native turn")
            if case.fx.pushes and not getattr(case, "observed_draft", False):
                status = case.work.coord()
                case.assertEqual(status["state"], "claimed")
                case.assertEqual(
                    status["draft_handoff"]["draft_head"],
                    case.fx.git("rev-parse", "HEAD"),
                )
                case.observed_draft = True
                print(
                    "Before Stop, the verified draft was saved and ownership stayed with the writer.",
                    flush=True,
                )
            calls.append(body["model"])
            return actual(body)

        def profile(*args):
            # The synthetic Git identity changes HOME. Protect the real home too.
            cmd = command(*args)
            cmd[cmd.index("USER_HOME=" + str(home))] = "USER_HOME=" + str(real_home)
            return cmd

        if antigravity:
            app, count = antigravity.edit(case, prompt)
        elif codex:
            app, count = codex_turn(case, prompt)
        elif model:
            app, count = vibe_turn(case, real_home, model, prompt)
        else:
            with (
                chdir(root),
                patch.object(adapter, "_complete", pinned),
                patch.object(adapter, "_command", profile),
            ):
                _, receipt = adapter.run(prompt, workspace_write=True)
            case.assertTrue(calls and getattr(case, "observed_draft", False))
            case.assertIn("/pull/40", receipt)
            app, count = "DeepSeek Harness", len(calls)
        case.assertIn("toLowerCase", case.fx.source.read_text())
        case.assertEqual(1, case.fx.pushes)
        case.assertEqual(1, len(case.fx.pulls))
        case.assertTrue(case.fx.pulls[0]["draft"])
        case.assertIn(app, case.fx.pulls[0]["body"])
        if host == "dsh":
            case.assertIn(adapter.MODEL, case.fx.pulls[0]["body"])
        if antigravity:
            case.assertIn(antigravity.model, case.fx.pulls[0]["body"])
        case.assertEqual([1, 1], [len(case.fx.comments[x]) for x in (12, 5)])
        case.assertEqual("released", case.work.coord()["state"])
        case.assertEqual(case.work.coord()["revision"], 3)
        case.assertEqual("", case.fx.git("status", "--porcelain"))
        if from_main:
            case.assertEqual(case.fx.git("branch", "--show-current"), "fix/12-work")
            case.assertEqual(case.fx.git("rev-parse", "main"), case.fx.start)
            print("Clean main → assigned task 12 → fix/12-work. Main unchanged.")
        if codex:
            print("Installed Codex · fixed local patch · no external inference")
        elif antigravity:
            print(
                f"Antigravity · {antigravity.model} · {count} confirmed model responses"
            )
        else:
            print(
                f"Installed {app} · {model or adapter.MODEL} · {count} requests via LiteLLM Vibe, fallback disabled"
            )
        print(
            "Ordinary task → project facts → claim → edit → verifier → 1 push → 1 draft → child and parent receipts → released"
        )
        print(
            "Synthetic checkout, real local Git and HTTP ACS. Simulated GitHub API. No live GitHub writes, customer data or publication."
        )
    finally:
        case.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--via-vibe", action="store_true")
    mode.add_argument("--codex-offline", action="store_true")
    parser.add_argument(
        "--from-main",
        action="store_true",
        help="Begin on main with one assigned issue.",
    )
    parser.add_argument(
        "--vibe-model",
        choices=MODELS,
        help="Run native Vibe instead of DeepSeek Harness.",
    )
    args = parser.parse_args()
    if args.codex_offline and args.vibe_model:
        parser.error("Use --via-vibe for Vibe models.")
    run(args.vibe_model, codex=args.codex_offline, from_main=args.from_main)
