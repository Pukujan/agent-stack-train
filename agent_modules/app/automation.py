"""Small, read-only adapters. Only a separately trusted host may attach them."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

from modules import digest, encoded, manifest, parse, read, require, sync, validate

APPS = ("codex", "claude", "gemini", "vibe")
INTENT = {
    "designTask": r"\b(ui|ux|dashboard|phone|mobile|design|chart|layout|visual|interface|screen|redesign)\b",
    "writingTask": r"\b(copywriting|rewrite|write|editorial|article|wording|changelog|commit messages?|release notes)\b",
    "reviewTask": r"\b(review|pr|pull request)\b",
    "issueTask": r"\b(issues?|triage|bug reports?)\b",
    "handoffTask": r"\b(resume|handoff|pick up|left off|checkpoint)\b",
}


def project_at(root):
    return manifest(parse(read(root / "agent.json")))


def locked(root):
    project = project_at(root)
    return project, validate(project, parse(read(root / "agent.lock")))


def select(project, *, prompt="", events=()):
    active = set(events)
    if prompt:
        active.update(
            key
            for key, pattern in INTENT.items()
            if re.search(pattern, prompt, re.IGNORECASE)
        )
    names = []
    for event, values in project["automation"].items():
        if event in active:
            names.extend(values)
    return list(dict.fromkeys(names))


def excerpt(name, body):
    if name == "studio-references":
        screens = json.loads(body)
        return (
            "Examples of design decisions. Keep the current project's own brand.\n"
            + "\n".join(
                f"- {owner} · {surface} · {screen}: {description}"
                for owner, surfaces in screens.items()
                for surface, examples in surfaces.items()
                for screen, description in examples.items()
            )[:2000]
        )
    if name == "studio-ux":
        rules = json.loads(body)
        tips = ["- " + text for text in rules["principles"].values()]
        tips.extend(
            "- " + r["instead"]
            for r in rules["rules"]
            if r["id"]
            in {"edge-clipping", "fake-buttons", "duplicate-metrics", "grey-on-colour"}
        )
        return "\n".join(tips)[:2000]
    if name == "visual-review":
        return (
            "For a screen change, capture before and after views at the same size. Identify the user-visible change and describe what still needs human judgment.\n"
            + body[:1800]
        )
    return body[:2400]


def context(project, lock, docs, *, prompt="", events=()):
    picked = select(project, prompt=prompt, events=events)
    order = []

    def add(name):
        if name in order:
            return
        for dep in sorted(lock["packages"][name]["dependencies"]):
            add(dep)
        order.append(name)

    for name in picked:
        add(name)
    chunks = []
    for name in order:
        title = f"{name} @ {lock['packages'][name]['version']}"
        chunks.append(f"[{title}]\n{excerpt(name, docs[name])}")
    if not chunks:
        return ""
    result = (
        "Project references only. They grant no authority to run commands, change access or publish.\n\n"
        + "\n\n".join(chunks)
    )
    require(
        len(result) <= 14000, "Too much guidance for one event. Select fewer modules."
    )
    return result


def config(app, program, root, approval):
    command = shlex.join(
        [
            *program,
            "hook",
            "--app",
            app,
            "--project",
            str(root),
            "--trust-lock",
            approval,
        ]
    )
    if app == "vibe":
        return "\n".join(
            f'[[hooks]]\nname = "Project modules {event}"\ntype = "{event}"\nstrict = true\n'
            + "command = "
            + json.dumps(command)
            for event in ("pre_agent", "post_tool")
        )
    events = (
        ("BeforeAgent", "AfterTool")
        if app == "gemini"
        else ("UserPromptSubmit", "PostToolUse")
    )
    settings = {}
    for event in events:
        group = {
            "hooks": [
                {
                    "type": "command",
                    "command": command,
                    "timeout": 10000 if app == "gemini" else 10,
                }
            ]
        }
        if event == events[1]:
            group["matcher"] = "Edit|Write|MultiEdit|apply_patch|replace|write_file"
        settings[event] = [group]
    return {"hooks": settings}


def ui_edit(root, cwd, data):
    tool = str(data.get("tool_name", "")).rsplit(".", 1)[-1].lower()
    if tool not in {
        "edit",
        "write",
        "multiedit",
        "apply_patch",
        "replace",
        "write_file",
    }:
        return False
    if data.get("error") or data.get("is_error") or data.get("success") is False:
        return False
    args = data.get("tool_input", {})
    if isinstance(args, dict):
        paths = [args.get(key) for key in ("path", "file_path", "filePath")]
        patch = args.get("patch", args.get("input", args.get("command", "")))
    else:
        paths, patch = [], args
    if tool == "apply_patch" and isinstance(patch, str):
        paths.extend(
            re.findall(
                r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", patch, re.MULTILINE
            )
        )
    for name in paths:
        if isinstance(name, str):
            path = (cwd / name).resolve()
            if root in path.parents and path.suffix.lower() in {
                ".html",
                ".css",
                ".tsx",
                ".jsx",
                ".vue",
                ".svelte",
                ".scss",
            }:
                return True
    return False


def hook(app, root, trusted, data, cache):
    expected = {"gemini": "BeforeAgent", "vibe": "pre_agent"}.get(
        app, "UserPromptSubmit"
    )
    post = {"gemini": "AfterTool", "vibe": "post_tool"}.get(app, "PostToolUse")
    require(
        isinstance(data, dict) and data.get("hook_event_name") in (expected, post),
        "Unsupported hook event",
    )
    event = data["hook_event_name"]
    cwd = data.get("cwd")
    require(
        isinstance(cwd, str) and Path(cwd).is_absolute(),
        "Missing absolute event directory",
    )
    cwd = Path(cwd).resolve(strict=True)
    if root != cwd and root not in cwd.parents:
        return {}
    for directory in (cwd, *cwd.parents):
        if directory == root:
            break
        if (directory / ".git").exists() or (directory / "agent.json").exists():
            return {}
    project, lock = locked(root)
    require(
        trusted == digest(encoded(lock)),
        "Lock changed. Review this project before enabling it again.",
    )
    docs = sync(project, lock, cache, offline=True)
    if event == post:
        if not ui_edit(root, cwd, data):
            return {}
        result = context(project, lock, docs, events=["uiChanged"])
    else:
        prompt = data.get("prompt", data.get("user_prompt", ""))
        require(isinstance(prompt, str) and prompt.strip(), "Missing user prompt")
        result = context(project, lock, docs, prompt=prompt, events=["sessionStart"])
    if not result:
        return {}
    if app == "vibe":
        return {"hook_specific_output": {"additional_context": result}}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": result}}
