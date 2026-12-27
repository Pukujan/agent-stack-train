"""Optional Codex CLI contract test from the stack checkout on macOS.

Create only temporary settings, fixture documents and an HTML file. The real CLI
talks to a loopback playback server, never to a model or an ACS project.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from test_modules import BASE, digest, encoded, item, registry, resolve, sync

sys.path.insert(0, str(BASE.parent))
from scripts.check_codex_events import Playback, inventory, require


def probe(root, server):
    cli = shutil.which("codex")
    require(
        cli and sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file(),
        "Requires a local macOS codex CLI and sandbox-exec for network isolation",
    )
    work = root / "work"
    home = root / "codex"
    work.mkdir()
    for d in (home, root / "user", root / "tmp"):
        d.mkdir()
    port = server.server_port
    policy = f'(version 1)(allow default)(deny network-outbound)(allow network-outbound (remote ip "localhost:{port}"))'
    restricted = ["/usr/bin/sandbox-exec", "-p", policy]
    command = [*restricted, cli]
    settings = {
        "cwd": work,
        "text": True,
        "env": {
            "HOME": str(root / "user"),
            "TMPDIR": str(root / "tmp"),
            "CODEX_HOME": str(home),
            "XDG_CONFIG_HOME": str(root / "user/.config"),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "PATH": str(Path(cli).parent) + ":/usr/bin:/bin:/usr/sbin:/sbin",
        },
    }

    def run(args):
        return subprocess.run(
            args,
            **settings,
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=25,
        )

    require(
        run([*restricted, "/usr/bin/git", "init", "-q"]).returncode == 0,
        "Fixture Git initialization failed",
    )
    config = home / "config.toml"
    config.write_text(f"""
model_provider="fixture"
sandbox_mode="workspace-write"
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
    model = next(
        m["slug"]
        for m in catalog["models"]
        if m.get("apply_patch_tool_type") == "freeform"
        and m.get("shell_type") == "unified_exec"
    )

    project = {
        "modules": {"design": "^1.0.0", "visual-review": "^1.0.0"},
        "automation": {"designTask": ["design"], "uiChanged": ["visual-review"]},
    }
    docs = {"design": b"design-example-871", "visual-review": b"review-example-129"}
    rows = {
        name: [dict(item(doc=body), path=name + ".md")] for name, body in docs.items()
    }
    lock = resolve(project, registry(rows))
    (work / "agent.json").write_bytes(encoded(project))
    (work / "agent.lock").write_bytes(encoded(lock))
    sync(
        project,
        lock,
        root / "user" / ".cache" / "agent-modules",
        loader=lambda r: docs[Path(r["path"]).stem],
    )
    locked = digest(encoded(lock))
    fragment = json.loads(
        run(
            [
                sys.executable,
                "-I",
                str(BASE / "app"),
                "hooks",
                "--app",
                "codex",
                "--project",
                str(work),
                "--trust-lock",
                locked,
            ]
        ).stdout
    )
    fixture = fragment["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    hook_file = home / "hooks.json"
    hook_file.write_text(json.dumps(fragment))
    listed = inventory(command, settings)
    require(
        {h["eventName"] for h in listed} == {"userPromptSubmit", "postToolUse"}
        and len(listed) == 2,
        "Unexpected hook inventory",
    )
    with config.open("a") as out:
        for h in listed:
            require(
                h["sourcePath"] == str(hook_file)
                and h["command"] == fixture
                and h["enabled"],
                "A hook did not come from this fixture",
            )
            out.write(
                f"[hooks.state.{json.dumps(h['key'])}]\ntrusted_hash={json.dumps(h['currentHash'])}\n"
            )
    require(
        all(h["trustStatus"] == "trusted" for h in inventory(command, settings)),
        "Fixture hash validation failed",
    )

    print(version, "recognized both generated hooks")
    server.edit = "*** Begin Patch\n*** Add File: index.html\n+<h1>Weekly visits</h1>\n*** End Patch\n"
    # Use Codex workspace sandboxing for this edit. macOS disallows a nested profile.
    result = run(
        [
            cli,
            "exec",
            "--sandbox",
            "workspace-write",
            "--strict-config",
            "--ephemeral",
            "--model",
            model,
            "Make weekly visits easier to read on my phone.",
        ]
    )

    require(result.returncode == 0 and len(server.seen) == 2, "Local playback failed")
    require(
        (work / "index.html").read_text().strip() == "<h1>Weekly visits</h1>",
        "Missing edit",
    )
    require(b"design-example-871" in server.seen[0], "Missing design guidance")
    require(
        b"review-example-129" not in server.seen[0]
        and b"review-example-129" in server.seen[1],
        "Incorrect review trigger",
    )
    print("Design arrived before the edit and visual review arrived after it.")


def main():
    if sys.argv[1:] != ["--offline"]:
        sys.exit(
            "Use --offline to run a disposable macOS CLI fixture with a loopback responder."
        )
    with (
        tempfile.TemporaryDirectory() as tmp,
        ThreadingHTTPServer(("127.0.0.1", 0), Playback) as server,
    ):
        server.seen = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            probe(Path(tmp).resolve(), server)
        finally:
            server.shutdown()


if __name__ == "__main__":
    main()
