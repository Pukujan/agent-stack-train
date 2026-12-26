"""Opt-in macOS Codex CLI contract test. Run with --offline.

All input is synthetic. The CLI gets a fresh home, disposable Git checkout,
a read-only sandbox and access to just one loopback port. A local responder
plays fixed tool requests. No model, ACS account, or real review sink is used.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from stack_service.review_hook import hooks  # noqa: E402

# Run the real handler and stdout/error encoder in a fresh subprocess. Replace
# enrollment, the worktree and all external actions with deterministic fixtures.
_RECORDER = r'''
import contextlib, io, json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from stack_service import review_hook

root = Path(__file__).parent
scenario = (root / "case").read_text()
class Fixture:
    def begin(self, prompt):
        if scenario == "reject":
            raise PermissionError
        return "fixture-context-73"
    def pre_edit(self):
        raise PermissionError
    def finish(self, model):
        if scenario == "retry":
            raise RuntimeError
        return "https://example.invalid/review/73"

def dispatch(event, app):
    return review_hook.Work.handle(Fixture(), event)

review_hook.run = dispatch
sys.argv = ["acs-review-hook", sys.argv[-1]]
event = json.load(sys.stdin)
sys.stdin = io.StringIO(json.dumps(event))
with contextlib.redirect_stdout(io.StringIO()) as output:
    code = review_hook.main()
response = json.loads(output.getvalue())
with (root / "events").open("a") as log:
    log.write(json.dumps([event, response]) + "\n")
print(json.dumps(response))
sys.exit(code)
'''


def require(ok, description):
    if not ok:
        raise RuntimeError(description)


class Playback(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        seen = self.server.seen
        if self.path != "/v1/responses" or len(seen) >= 4 or self.headers.get("Authorization"):
            self.send_error(400)
            return
        body = self.rfile.read(int(self.headers["Content-Length"]))
        seen.append(body)
        turn = len(seen)
        edit = getattr(self.server, "edit", None)
        if turn == 1:
            item = {
                "type": "custom_tool_call", "id": "ctc_1", "call_id": "call_1", "name": "apply_patch",
                "input": edit or "*** Begin Patch\n*** Add File: probe.txt\n+offline\n*** End Patch\n",
            }
        elif turn == 2 and not edit:
            item = {
                "type": "function_call", "id": "fc_2", "call_id": "call_2", "name": "exec_command",
                "arguments": json.dumps({"cmd": "pwd", "login": False}),
            }
        else:
            item = {
                "type": "message", "id": f"msg_{turn}", "role": "assistant",
                "content": [{"type": "output_text", "text": "fixture-finished"}],
            }
        item["status"] = "completed"
        events = [
            {"type": "response.created", "response": {"id": f"resp_{turn}"}},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {
                "id": f"resp_{turn}", "status": "completed", "output": [item],
                "usage": {"input_tokens": 10, "output_tokens": 6, "total_tokens": 16},
            }},
        ]
        stream = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(stream)))
        self.end_headers()
        self.wfile.write(stream)


def inventory(command, settings):
    """Read this CLI's hook names, commands, timeouts and trust hashes."""
    messages = [
        {"id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "offline_fixture", "title": "Fixture", "version": "1"},
            "capabilities": {"experimentalApi": True},
        }},
        {"method": "initialized", "params": {}},
        {"id": 2, "method": "hooks/list", "params": {"cwds": [str(settings["cwd"])]}},
    ]
    with subprocess.Popen(
        [*command, "app-server", "--stdio"], **settings,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        timer = threading.Timer(10, process.terminate)
        timer.start()
        try:
            for msg in messages:
                process.stdin.write(json.dumps(msg) + "\n")
            process.stdin.flush()
            for line in process.stdout:
                data = json.loads(line)
                if data.get("id") == 2:
                    entry, = data["result"]["data"]
                    require(not entry["errors"], "CLI rejected the generated hook fragment")
                    return entry["hooks"]
            raise RuntimeError("No hook inventory from this CLI")
        finally:
            timer.cancel()
            process.terminate()


def probe(root, server, *, task=None, event_relay=None):
    cli = shutil.which("codex")
    require(cli and sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file(),
            "Requires a local macOS codex CLI and sandbox-exec for network isolation")
    work = root / "work"
    home = root / "codex"
    if task is None:
        work.mkdir()
    for d in (home, root / "user", root / "tmp"):
        d.mkdir()
    port = server.server_port
    policy = f'(version 1)(allow default)(deny network-outbound)(allow network-outbound (remote ip "localhost:{port}"))'
    restricted = ["/usr/bin/sandbox-exec", "-p", policy]
    command = [*restricted, cli]
    settings = {"cwd": work, "text": True, "env": {
        "HOME": str(root / "user"), "TMPDIR": str(root / "tmp"), "CODEX_HOME": str(home),
        "XDG_CONFIG_HOME": str(root / "user/.config"), "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1", "PATH": str(Path(cli).parent) + ":/usr/bin:/bin:/usr/sbin:/sbin",
    }}

    def run(args):
        return subprocess.run(args, **settings, stdin=subprocess.DEVNULL, capture_output=True, timeout=25)

    if task is None:
        require(run([*restricted, "/usr/bin/git", "init", "-q"]).returncode == 0, "Fixture Git initialization failed")
    else:
        require(work.is_dir() and event_relay and getattr(server, "edit", None), "Missing fixture")
    config = home / "config.toml"
    config.write_text(f"""
model_provider="fixture"
sandbox_mode="{'workspace-write' if task else 'read-only'}"
cli_auth_credentials_store="file"
web_search="disabled"
check_for_update_on_startup=false
[model_providers.fixture]
name="offline"
base_url="http://127.0.0.1:{port}/v1"
wire_api="responses"
requires_openai_auth=false
request_max_retries=0
stream_max_retries=0
[analytics]
enabled=false
[features]
shell_snapshot=false
plugins=false
apps=false
""")
    version = run([*command, "--version"]).stdout.strip()
    catalog = json.loads(run([*command, "debug", "models", "--bundled"]).stdout)
    model = next(m["slug"] for m in catalog["models"] if m.get("apply_patch_tool_type") == "freeform"
                 and m.get("shell_type") == "unified_exec")
    recorder = root / "record.py"
    recorder.write_text(event_relay if task else _RECORDER)
    fixture = shlex.join([sys.executable, "-I", "-B", str(recorder), str(ROOT), "codex"])
    fragment = hooks("codex")
    for group in fragment["hooks"].values():
        spec = group[0]["hooks"][0]
        require(spec["command"] == "acs-review-hook codex", "Unexpected adapter command")
        spec["command"] = fixture
    hook_file = home / "hooks.json"
    hook_file.write_text(json.dumps(fragment))
    listed = inventory(command, settings)
    require({h["eventName"] for h in listed} == {"userPromptSubmit", "preToolUse", "postToolUse", "stop"} and len(listed) == 4,
            "Unexpected hook inventory")
    with config.open("a") as out:
        for h in listed:
            require(h["sourcePath"] == str(hook_file) and h["command"] == fixture and h["enabled"],
                    "A hook did not come from this fixture")
            out.write(f'[hooks.state.{json.dumps(h["key"])}]\ntrusted_hash={json.dumps(h["currentHash"])}\n')
    require(all(h["trustStatus"] == "trusted" for h in inventory(command, settings)), "Fixture hash validation failed")
    print(version, "recognized all four generated hooks")
    if task:
        # Apple's sandbox-exec cannot nest a second Seatbelt profile for a file
        # write. Use Codex's own workspace sandbox for the fixed patch. The
        # isolated profile has just the loopback provider and no account.
        result = run([cli, "exec", "--strict-config", "--ephemeral", "--sandbox", "workspace-write",
                      "--model", model, task])
        require(result.returncode == 0 and len(server.seen) == 2, "Scripted edit did not finish")
        require(b"Station finder for commuters" in server.seen[0], "Project facts missing from Codex")
        return
    log = root / "events"
    for case in ("accept", "retry", "reject"):
        server.seen = []
        (root / "case").write_text(case)
        log.write_text("")
        result = run([*command, "exec", "--strict-config", "--ephemeral", "--model", model, "fixture-prompt"])
        events = [json.loads(line) for line in log.read_text().splitlines()]
        names = [e["hook_event_name"] for e, _ in events]
        expected = ["UserPromptSubmit"]
        if case != "reject":
            expected.extend(["PreToolUse", "PreToolUse", "Stop"])
        if case == "retry":
            expected.append("Stop")
        require(names == expected, "Hook sequence mismatch on " + case)
        require(len({e["session_id"] for e, _ in events}) == 1 and all(
            e["session_id"] and Path(e["cwd"]).resolve() == work and e["model"] == model for e, _ in events
        ), "Session, worktree or model mismatch")
        require(events[0][0]["prompt"] == "fixture-prompt", "User prompt missing")
        if case == "reject":
            require(not server.seen, "Rejected prompt reached the provider")
            print("Blocked prompt prevented all requests. CLI exit", result.returncode)
            continue
        require(result.returncode == 0 and len(server.seen) == (4 if case == "retry" else 3), "Unexpected turn count")
        require(b"fixture-context-73" in server.seen[0], "Additional context did not reach the request")
        for i, name in enumerate(("apply_patch", "Bash"), start=1):
            event, output = events[i]
            require(event["tool_name"] == name and event["tool_input"]["command"], "Unexpected tool name or input")
            require(output.get("decision") == "block" and output["reason"].encode() in server.seen[i],
                    "Tool rejection was not returned to the provider")
        require(not (work / "probe.txt").exists(), "Rejected edit ran")
        require(events[3][0]["stop_hook_active"] is False and events[3][0]["last_assistant_message"] == "fixture-finished",
                "Missing initial Stop fields")
        if case == "retry":
            require(events[3][1]["reason"].encode() in server.seen[3] and events[4][0]["stop_hook_active"]
                    and events[4][1]["continue"] is False, "Stop retry handling failed")
            print("One Stop retry, followed by a clean halt")
        else:
            require("review/73" in events[3][1]["systemMessage"], "Missing Stop handoff message")
            print("Context accepted. apply_patch and Bash blocked. Stop handoff visible in headless output:",
                  "review/73" in result.stdout + result.stderr)


def main():
    if sys.argv[1:] != ["--offline"]:
        sys.exit("Use --offline to run a disposable macOS CLI fixture with a loopback responder.")
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Playback) as server:
        server.seen = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            probe(Path(tmp).resolve(), server)
        finally:
            server.shutdown()


if __name__ == "__main__":
    main()
