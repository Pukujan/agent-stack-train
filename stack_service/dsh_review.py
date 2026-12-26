"""One opt-in DSH headless turn for an enrolled ACS checkout.

Headless emits tool events after dispatch. An explicit write run therefore
needs its claim before launching DSH. The caller keeps approval authority.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from . import review_hook
from .enrollment import resolve_enrollment

DSH = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
MODEL = "vibe/deepseek-v4.1-flash"
_DISABLED = (
    "credentials",
    "authorization",
    "deepseek-account",
    "session-title-llm",
    "llm-deepseek",
    "llm-deepseek-account",
    "tool-web",
    # A second sandbox for shell commands cannot run under the network boundary.
    "tool-bash",
    "tool-pwsh",
    "tool-workflow",
    "tool-subagent",
    "tool-subagent-fork",
    "tool-agent-team",
    "tool-skill",
)


def _profile(url: str) -> str:
    return f"""- id: llm-pi-ai
  config:
    providers:
      acs:
        api: openai-completions
        apiKeyEnv: ACS_LOOPBACK
        baseURL: {url}
        models:
          - id: {MODEL}
            name: Vibe DeepSeek
            contextWindow: 65536
            maxTokens: 4096
            input:
              - text
- id: agent-default-model
  config:
    provider: acs
    model: {MODEL}
""" + "".join(f"- id: {name}\n  disabled: true\n" for name in _DISABLED)


def _check_profile(config: str, expected: str) -> None:
    """Compare the CLI's normalized --dump-config rows. Reject changed formats."""

    def rows(source):
        result = {}
        key = None
        for line in source.splitlines():
            if line.startswith("- id: "):
                key = line[6:]
                if key in result:
                    raise ValueError("Duplicate DSH plugin")
                result[key] = []
            elif line.strip() and not line.startswith(("#", "  name: ")):
                if key is None:
                    raise ValueError("Unknown DSH profile format")
                result[key].append(line)
        return result

    active = rows(config)
    for key, required in rows(expected).items():
        actual = active.get(key, [])
        if key in _DISABLED:
            actual = [line for line in actual if line.startswith("  disabled:")]
        if actual != required:
            raise PermissionError("Unconfirmed DeepSeek Harness route")


def _request(body: dict):
    """Pin each request. Forward no credentials, routing overrides or proxy settings."""
    if (
        not isinstance(body, dict)
        or body.get("model") != MODEL
        or not isinstance(body.get("messages"), list)
        or not body["messages"]
        or body.get("disable_fallbacks", True) is not True
        or {
            "fallbacks",
            "api_base",
            "base_url",
            "api_key",
            "extra_body",
            "deployment_id",
        }
        & body.keys()
    ):
        raise PermissionError("Unexpected model request")
    allowed = {
        "model",
        "messages",
        "tools",
        "tool_choice",
        "stream",
        "stream_options",
        "temperature",
        "top_p",
        "max_tokens",
        "max_completion_tokens",
        "stop",
        "parallel_tool_calls",
        "reasoning_effort",
    }
    request = {key: body[key] for key in allowed if key in body}
    request["disable_fallbacks"] = True
    return request


def _complete(body: dict):
    request = _request(body)
    upstream = http.client.HTTPConnection("lite-llm", timeout=90)
    try:
        upstream.request(
            "POST",
            "/v1/chat/completions",
            json.dumps(request).encode(),
            {"Content-Type": "application/json"},
        )
        with upstream.getresponse() as response:
            if response.status != 200:
                raise RuntimeError("LiteLLM request failed")
            return response.getheader("Content-Type"), response.read()
    finally:
        upstream.close()


class _Edits:
    """Keep only the CLI's call IDs and outcomes. Never take instructions from tool output."""

    def __init__(self, root, hook):
        self.root, self.hook = root, hook
        self.session = None
        self.calls = {}
        self.failed = False
        self.saved = set()
        self.finished = False
        self.ready = threading.Condition()

    def observe(self, record):
        with self.ready:
            kind, ident = record.get("type"), record.get("callId")
            if self.finished:
                self.failed = True
            elif not self.session:
                self.session = record.get("sessionId")
                if (
                    kind != "session"
                    or not isinstance(self.session, str)
                    or not self.session
                    or record.get("cwd") != str(self.root)
                    or record.get("truncated")
                ):
                    self.failed = True
            elif kind == "tool_call":
                if not isinstance(ident, str) or not ident or ident in self.calls:
                    self.failed = True
                else:
                    self.calls[ident] = False
            elif kind == "tool_result":
                if (
                    self.calls.get(ident) is not False
                    or record.get("status") != "completed"
                    or record.get("error")
                    or record.get("truncated")
                ):
                    self.failed = True
                else:
                    self.calls[ident] = True
            elif kind == "final":
                self.finished = True
            elif kind not in {"status", "thinking", "text"}:
                self.failed = True
            self.ready.notify_all()

    def before_next(self, messages):
        # DSH waits for the next model response here. Only checkpoint a whole
        # batch the *native process* confirmed, never a pasted tool transcript.
        ids = set()
        for message in reversed(messages):
            if not isinstance(message, dict) or message.get("role") != "tool":
                break
            ident = message.get("tool_call_id")
            if not isinstance(ident, str) or not ident or ident in ids:
                raise ValueError("Unconfirmed tool ID")
            ids.add(ident)
        if not ids:
            return
        with self.ready:
            complete = self.ready.wait_for(
                lambda: self.failed or all(self.calls.get(i) for i in ids), timeout=5
            )
            if (
                self.failed
                or not complete
                or not all(self.calls.values())
                or self.calls.keys() - self.saved - ids
            ):
                raise RuntimeError("Unconfirmed tool batch")
            if ids <= self.saved:
                return
            self.hook(
                "PostToolUse", tool_name="Edit", permission_mode="workspace-write"
            )
            self.saved.update(ids)

    def run(self, cmd, *, input, cwd, env, timeout, **_):
        # Read event lines as DSH emits them. Do not persist the session or
        # include tool output, model reasoning or local paths in any receipt.
        with subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as proc:
            timer = threading.Timer(timeout, proc.kill)
            timer.start()
            records = []
            try:
                proc.stdin.write(input)
                proc.stdin.close()
                for line in proc.stdout:
                    record = json.loads(line)
                    self.observe(record)
                    if self.failed:
                        raise RuntimeError("Unconfirmed native session or tool result")
                    if record.get("type") in ("session", "final"):
                        records.append(line)
                if not all(self.calls.values()):
                    raise RuntimeError("Unfinished tool batch")
                return subprocess.CompletedProcess(cmd, proc.wait(), "".join(records))
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()


@contextmanager
def _relay(edits=None):
    """Private per-invocation path on loopback. A rejected request spoils the run."""
    route = "/" + uuid.uuid4().hex + "/v1"
    accepted = failed = False

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *args):
            pass

        def do_POST(self):
            nonlocal accepted, failed
            try:
                length = int(self.headers["Content-Length"])
                if (
                    failed
                    or self.path != route + "/chat/completions"
                    or not 0 < length <= (8 << 20)
                ):
                    raise ValueError("Unexpected DSH request")
                request = _request(json.loads(self.rfile.read(length)))
                if accepted and edits is not None:
                    edits.before_next(request["messages"])
                mime, data = _complete(request)
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                accepted = True
            except (
                OSError,
                TypeError,
                ValueError,
                RuntimeError,
                http.client.HTTPException,
            ):
                failed = True
                self.send_error(502)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(
            target=server.serve_forever, args=(0.05,), daemon=True
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{route}"
        finally:
            server.shutdown()
            thread.join()
    if failed or not accepted:
        raise RuntimeError("No confirmed DeepSeek run")


def _answer(result, root: Path) -> str:
    """DSH documents exit zero AND a completed final turn as the success signal."""
    result.check_returncode()
    records = (json.loads(line) for line in result.stdout.rstrip("\n").split("\n"))
    first = next(records, {})
    session = first.get("sessionId")
    if (
        first.get("type") != "session"
        or not isinstance(session, str)
        or not session
        or first.get("truncated")
        or first.get("cwd") != str(root)
    ):
        raise RuntimeError("Wrong headless session")
    answer = None
    for record in records:
        kind = record.get("type")
        if answer is not None or kind not in {
            "status",
            "thinking",
            "text",
            "tool_call",
            "tool_result",
            "final",
        }:
            raise RuntimeError("Unexpected headless event")
        if kind == "tool_result" and record.get("status") != "completed":
            raise RuntimeError("DSH reported a tool failure")
        if kind == "final":
            if (
                record.get("sessionId") != session
                or record.get("truncated")
                or (record.get("reason") or {}).get("kind") != "completed"
            ):
                raise RuntimeError("DSH did not complete this session")
            answer = record.get("text")
            if not isinstance(answer, str) or not answer.strip():
                raise RuntimeError("No final response")
    if answer is None:
        raise RuntimeError("Missing final response")
    return answer


def _command(root: Path, profile: Path, url: str, write: bool) -> list[str]:
    """Give the macOS CLI only the fixed relay and hide the user's home data."""
    policy = f"""(version 1)
    (allow default)
    (deny network*)
    (allow network-outbound (remote tcp "localhost:{urlsplit(url).port}"))
    (deny file-read-data (require-all
        (subpath (param "USER_HOME"))
        (require-not (subpath (param "PROJECT")))
        (require-not (subpath (param "SCRATCH")))))
    (deny file-write* (subpath (param "PROTECTED")))
    """
    return [
        "/usr/bin/sandbox-exec",
        "-D",
        f"USER_HOME={Path.home().resolve()}",
        "-D",
        f"PROJECT={root}",
        "-D",
        f"SCRATCH={profile.parent}",
        "-D",
        f"PROTECTED={root / '.git' if write else root}",
        "-p",
        policy,
        DSH,
        "--profile",
        "headless",
        "--patch",
        str(profile),
    ]


def run(prompt: str, *, workspace_write: bool = False) -> tuple[str, str]:
    root = Path.cwd().resolve()
    if not prompt.strip() or type(workspace_write) is not bool:
        raise ValueError("Expected a request and explicit access mode")
    # Headless otherwise reads API keys from the invocation directory.
    if os.path.lexists(root / ".env"):
        raise PermissionError("Expected a checkout without a local .env")
    mode = "workspace-write" if workspace_write else "read-only"
    event = {"cwd": str(root), "session_id": uuid.uuid4().hex, "model": MODEL}

    def hook(kind, **fields):
        return review_hook.run(
            {**event, "hook_event_name": kind, **fields}, "dsh", required=True
        )

    enrollment = (
        resolve_enrollment(root, "dsh", Path.home()) if workspace_write else None
    )
    edits = (
        _Edits(root, hook)
        if enrollment and enrollment[1].get("checkpoints") is True
        else None
    )
    with tempfile.TemporaryDirectory(prefix="acs-dsh-") as temp, _relay(edits) as url:
        home = Path(temp).resolve()
        if home.is_relative_to(root):
            raise PermissionError(
                "A private temporary folder outside the project is required"
            )
        profile = home / "profile.yml"
        patch = _profile(url)
        profile.write_text(patch)
        env = {
            "HOME": str(home),
            "DSH_HOME": str(home / ".dsh"),
            "TMPDIR": str(home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "TERM": "dumb",
            "LANG": "en_US.UTF-8",
            "ACS_LOOPBACK": "local-routing-only",
            "DSH_PERMISSION_MODE": mode,
        }
        cmd = _command(root, profile, url, workspace_write)
        options = {"cwd": root, "env": env, "capture_output": True, "text": True}
        config = subprocess.run(
            [*cmd, "--dump-config"],
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=True,
            **options,
        )
        _check_profile(config.stdout, patch)
        context = hook("UserPromptSubmit", prompt=prompt)["hookSpecificOutput"][
            "additionalContext"
        ]
        if not isinstance(context, str) or not context.strip():
            raise PermissionError("Missing project context")
        if (
            workspace_write
            and hook("PreToolUse", tool_name="Edit", permission_mode=mode) != {}
        ):
            raise PermissionError("No authorization for workspace edits")
        launch = edits.run if edits else subprocess.run
        result = launch(
            [
                *cmd,
                "--permission-mode",
                mode,
                "--approval-policy",
                "never",
                "--json",
                "-",
            ],
            input=f"{context}\n\nUser request\n{prompt}",
            timeout=600,
            check=False,  # _answer requires both the return code and a successful final event.
            **options,
        )
        answer = _answer(result, root)
    return answer, hook("Stop").get("systemMessage", "")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--workspace-write",
        action="store_true",
        help="Claim an enrolled task before edits and deliver verified changes for review.",
    )
    parser.add_argument(
        "request", nargs="?", default="-", help="Prompt, or - to read stdin"
    )
    args = parser.parse_args()
    try:
        prompt = sys.stdin.read() if args.request == "-" else args.request
        answer, receipt = run(prompt, workspace_write=args.workspace_write)
    except Exception as exc:  # noqa: BLE001 - never log hook details, prompts or provider output
        print(
            f"DeepSeek review paused ({type(exc).__name__}). Delivery unconfirmed.",
            file=sys.stderr,
        )
        return 1
    print(answer)
    if receipt:
        print(receipt, file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
