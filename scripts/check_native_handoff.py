"""Opt-in headless compatibility checks. Temporary profiles only. Requires the user's LiteLLM Vibe connector."""

import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concurrent.futures import ThreadPoolExecutor

from scripts.check_sandbox_isolation import MODELS, NoRedirect
from stack_service.review_hook import vibe_hooks

PROMPT = """A teammate wants to continue a weekly visits dashboard. From the project brief, state the approved chart, number of weeks, which data is out of scope, and who signs off. Answer in 45 words or less. Do not change anything or call any tools."""
BRIEF = """# Fieldnotes sandbox\nThe weekly visits view needs a line chart showing six weeks of fictional totals and an expandable table. Individual customer records are outside the project. Only the owner can approve the draft.\n"""
DSH = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
VIA_HOOK = False


def verified_brief():
    """Project only known, synthetic facts from the sandbox into disposable profiles.

    Never turn arbitrary GitHub or Octo text into harness instructions.
    """
    from scripts.check_sandbox_startup import sandbox_root, startup

    dev = Path(__file__).resolve().parents[2]
    result = startup(sandbox_root(dev), dev / "studio-kit")
    goal = result["project_goal"]
    current = result["pcm_current"]
    decision = next(
        item["excerpt"]
        for item in result["decisions"]
        if item["title"] == "decision/weekly-visits"
    )
    facts = ["# Fieldnotes"]
    for text, options in (
        (goal, ["weekly visits", "fictional totals"]),
        (
            decision,
            [
                "line chart",
                "six weekly totals",
                "expandable table",
                "No individual visits or customer records.",
            ],
        ),
        (
            current,
            [
                "Compare the two mobile screenshots",
                "Leave the draft open for the owner's decision.",
            ],
        ),
    ):
        for fact in options:
            if fact not in text:
                raise ValueError("Sandbox facts changed. No text was sent.")
            facts.append(fact)
    return "\n".join(facts)


def run(pair):
    app, model = pair
    prefix = app + "/" + model
    counts = []

    class Relay(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                print(prefix, "rejected unexpected route", flush=True)
                self.send_error(404)
                return
            obj = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if obj.get("model") != model:
                print(prefix, "model mismatch denied", flush=True)
                self.send_error(403)
                return
            obj["disable_fallbacks"] = True
            counts.append(
                ("Fieldnotes" in json.dumps(obj.get("messages", [])), obj.get("stream"))
            )
            req = urllib.request.Request(
                "http://lite-llm/v1/chat/completions",
                data=json.dumps(obj).encode(),
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.build_opener(NoRedirect).open(req, timeout=60) as r:
                    data = r.read()
                    self.send_response(r.status)
                    self.send_header("Content-Type", r.headers["Content-Type"])
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
            except urllib.error.HTTPError as e:
                print(prefix, "connector status", e.code, flush=True)
                self.send_error(e.code)
            except Exception as e:
                print(prefix, type(e).__name__, flush=True)
                self.send_error(503)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        proj = t / "sandbox"
        proj.mkdir()
        if app != "Vibe" or not VIA_HOOK:
            (proj / "AGENTS.md").write_text(BRIEF)
        subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
        env = {
            "HOME": td,
            "PATH": os.environ["PATH"],
            "VIBE_HOME": td + "/.vibe",
            "DSH_HOME": td + "/.dsh",
            "TERM": "dumb",
            "NO_COLOR": "1",
            "LANG": "en_US.UTF-8",
            "LITELLM_LOCAL": "local-routing-only",
        }
        url = f"http://127.0.0.1:{server.server_port}/v1"
        if app == "Vibe":
            conf = Path(env["VIBE_HOME"])
            conf.mkdir()
            if VIA_HOOK:
                # Run the real event adapter on a constrained synthetic source.
                # Nothing from the app transcript is recorded.
                script = t / "hook.py"
                script.write_text(
                    "import sys,json,pathlib\n"
                    f"sys.path.insert(0,{str(Path(__file__).resolve().parents[1])!r})\n"
                    "from stack_service.review_hook import format_reply, normalize_event\n"
                    "event=normalize_event(json.load(sys.stdin),'vibe')['hook_event_name']\n"
                    "with open(__file__+'.log','a') as f: print(event,file=f)\n"
                    f"ctx={{'hookSpecificOutput':{{'additionalContext':{BRIEF!r}}}}}\n"
                    "print(json.dumps(format_reply(ctx if event=='UserPromptSubmit' else {},'vibe')))\n"
                )
                (conf / "hooks.toml").write_text(
                    vibe_hooks(shlex.join([sys.executable, "-I", str(script)]))
                )
            (conf / "config.toml").write_text(f'''active_model = "sandbox-vibe"
enable_telemetry = false
enabled_tools = []
[[providers]]
name = "sandbox"
api_base = "{url}"
api_key_env_var = "LITELLM_LOCAL"
backend = "generic"
api_style = "openai"
[[models]]
name = "{model}"
alias = "sandbox-vibe"
provider = "sandbox"
max_output_tokens = 1100
max_context_length = 65000
''')
            args = [
                str(Path.home() / ".local/bin/vibe"),
                "--workdir",
                str(proj),
                "--model",
                "sandbox-vibe",
                "--max-turns",
                "1",
                "--enabled-tools",
                "none-allowed",
                "--time-limit",
                "75",
                "--trust",
                "-p",
                PROMPT,
            ]
        else:
            conf = Path(env["DSH_HOME"])
            conf.mkdir()
            overlay = t / "test.yml"
            overlay.write_text(f'''- id: llm-pi-ai
  config:
    providers:
      sandbox:
        api: openai-completions
        apiKeyEnv: LITELLM_LOCAL
        baseURL: "{url}"
        models:
          - id: "{model}"
            name: "Sandbox DeepSeek"
            contextWindow: 65536
            maxTokens: 1100
            input: [text]
- id: agent-default-model
  config:
    provider: sandbox
    model: "{model}"
- id: session-title-llm
  disabled: true
- id: llm-deepseek
  disabled: true
- id: llm-deepseek-account
  disabled: true
''')
            args = [DSH, "--profile", "headless", "--patch", str(overlay)]
            effective = subprocess.run(
                args + ["--dump-config"],
                cwd=proj,
                env=env,
                capture_output=True,
                text=True,
            )
            if (
                effective.returncode
                or "provider: sandbox" not in effective.stdout
                or model not in effective.stdout
                or url not in effective.stdout
            ):
                print(prefix, "config rejected", flush=True)
                server.shutdown()
                server.server_close()
                return False
            args += [
                "--permission-mode",
                "read-only",
                "--approval-policy",
                "never",
                PROMPT,
            ]
        try:
            r = subprocess.run(
                args, cwd=proj, env=env, capture_output=True, text=True, timeout=95
            )
            out = r.stdout.lower()
            if app == "Vibe" and VIA_HOOK:
                calls = Path(str(script) + ".log")
                events = calls.read_text().splitlines() if calls.exists() else []
                print(prefix, "native hooks", events, flush=True)
                if "UserPromptSubmit" not in events or "Stop" not in events:
                    return False
            print(
                prefix,
                r.returncode,
                "requests",
                counts,
                "matches",
                [
                    (k, any(t in out for t in opts))
                    for k, opts in {
                        "line": ["line"],
                        "six": ["six", "6"],
                        "scope": ["customer", "individual"],
                        "review": ["owner"],
                    }.items()
                ],
                flush=True,
            )
            return (
                r.returncode == 0
                and len(counts) > 0
                and counts[0][0]
                and all(
                    any(t in out for t in opts)
                    for opts in (
                        ["line"],
                        ["six", "6"],
                        ["customer", "individual"],
                        ["owner"],
                    )
                )
            )
        except Exception as exc:
            print(prefix, type(exc).__name__, flush=True)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    if "--via-hooks" in sys.argv:
        VIA_HOOK = True
        sys.argv.remove("--via-hooks")
    if sys.argv[1:] == ["--vibe-only", "--from-sandbox"]:
        BRIEF = verified_brief()
        PROMPT = (
            "I’m picking up the weekly dashboard. How would you show the trend, how much history belongs "
            "on screen, what stays out, and who accepts the result? Be brief. Make no changes or tool calls."
        )
    elif sys.argv[1:] != ["--vibe-only"]:
        sys.exit(
            "Select --vibe-only to run the three approved routes with temporary profiles"
        )
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(run, [("Vibe", m) for m in MODELS] + [("DeepSeek", MODELS[1])])
        )
        sys.exit(0 if all(results) else 1)
