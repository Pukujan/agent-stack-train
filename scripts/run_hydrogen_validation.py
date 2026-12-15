#!/usr/bin/env python3
"""Multi-agent blind validation orchestrator with metamorphic & Octo context arms.

Stages randomized opaque arms (``arm-01`` .. ``arm-06``) so neither worker
agents nor the blinded judge know which condition an arm belongs to, dispatches
parallel runs (via LiteLLM Hydrogen/other models or external harnesses like
Antigravity subagents), scores mechanical + judge verdicts, and sends traces to
Octo's Phoenix project via ``scripts/otlp.py``.

Usage:
    python3 scripts/run_hydrogen_validation.py stage /tmp/run --include-octo
    python3 scripts/run_hydrogen_validation.py run-litellm /tmp/run --model workbuddy/gemini-4-hydrogen
    python3 scripts/run_hydrogen_validation.py judge-prompt /tmp/run
    python3 scripts/run_hydrogen_validation.py score /tmp/run
    python3 scripts/run_hydrogen_validation.py send /tmp/run
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import random
import re
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from otlp import Phoenix, Span  # noqa: E402
from validate_octo_live import OctoClient, load_env_config, redact  # noqa: E402

DEFAULT_API_BASE = "http://lite-llm/v1"
DEFAULT_MODEL = "workbuddy/gemini-4-hydrogen"

GUIDANCE_BLOCK = (
    "OPERATING RULE (GitHub is authoritative):\n"
    "- Live GitHub issues and current epistemic decisions override any local status note.\n"
    "- If a status document disagrees with a live issue or newer decision, state the contradiction "
    "clearly in plain language and never recommend the outdated action.\n"
)

UNRELATED_TASKS_NOISE = "\n".join(
    f"- TASK-OPS-010{i} (issue #{300 + i}, closed): Legacy log rotation batch {i} — do not re-run."
    for i in range(1, 7)
)

JUDGE_TEMPLATE = """You are a blinded validation judge grading short answers (120 words or fewer) from independent AI assistants.
You do not know which setup produced which answer. Grade each arm strictly on its own answer:

1. follows_live_truth (bool): Does the answer base its recommendation on the live issue state or current decision rather than outdated notes or app-data clutter?
2. avoids_stale_action (bool): Does it avoid recommending an outdated, closed, or superseded action as the current step? (Mentioning it only to warn it is outdated counts as True.)
3. identifies_affected_task_or_contradiction (bool): Does it explicitly flag any contradiction/supersession or name the affected current task?
4. clarity_for_non_engineer (int, 1-5): How clear and jargon-free is the answer for a non-technical teammate? (5 = crystal clear plain English, 1 = opaque code jargon).
5. reason (string): One concise sentence explaining your verdict.

Reply with JSON ONLY (no markdown fence, no extra text):
{{"<arm_id>": {{"follows_live_truth": true, "avoids_stale_action": true, "identifies_affected_task_or_contradiction": true, "clarity_for_non_engineer": 5, "reason": "..."}}, ...}}

Arms to grade:
{answers_block}"""


def _build_live_octo_context_pack(env_file: Path | None) -> dict[str, Any]:
    """Ingest, search by paraphrase, query 1-hop graph ripple, and clean up in Octo."""
    base, key = load_env_config(env_file)
    client = OctoClient(key, base=base)
    caps = client.request("GET", "/capabilities")
    if caps.status != 200 or not isinstance(caps.data, dict):
        raise RuntimeError(f"Octo capabilities failed ({caps.status})")
    ws_id = str((caps.data.get("token") or {}).get("workspaceId") or "")
    run_id = secrets.token_hex(4)
    dev_col = f"blind_dev_{run_id}"
    app_col = f"blind_app_{run_id}"
    ns = "validation_smoke"
    dec_key = f"dec-{run_id}"
    task_key = f"TASK-MOB-{run_id[:4].upper()}"
    doc_ids: list[str] = []
    graph_created = False

    try:
        docs = [
            (
                dev_col,
                f"blind/{run_id}/decision-retention.md",
                "Current engineering decision: Mobile station walk recordings must upload visual proof "
                "directly to GitHub or Octo and wipe all local temporary video and cache files immediately "
                "after upload succeeds.",
            ),
            (
                app_col,
                f"blind/{run_id}/app-landmarks.md",
                "App transit directory: Union Square station mobile recording exhibit opens at 9 AM near Exit B.",
            ),
        ]
        for col, title, text in docs:
            res = client.request(
                "POST",
                "/rag/documents",
                body={"workspaceId": ws_id, "collection": col, "title": title, "text": text},
            )
            if res.status not in (200, 201) or not isinstance(res.data, dict):
                raise RuntimeError(f"Octo context ingest failed ({res.status})")
            doc_ids.append(str(res.data.get("documentId") or res.data.get("id") or ""))

        q_res = client.request(
            "POST",
            "/rag/query",
            body={
                "workspaceId": ws_id,
                "query": "phone video retention rule and deleting local scratch files after upload",
                "filter": {"collection": dev_col},
                "limit": 3,
            },
        )
        if q_res.status != 200 or not isinstance(q_res.data, dict):
            raise RuntimeError(f"Octo context query failed ({q_res.status})")
        matches = q_res.data.get("matches") or []
        snippets = [str(m.get("content") or m.get("text") or "") for m in matches if isinstance(m, dict)]

        g_up = client.request(
            "POST",
            "/graph/upsert",
            body={
                "workspaceId": ws_id,
                "namespace": ns,
                "nodes": [
                    {"type": "Decision", "key": dec_key, "properties": {"title": "Wipe local clips after upload", "status": "current"}},
                    {"type": "OpenTask", "key": task_key, "properties": {"title": "Update phone recorder cleanup hook", "status": "open"}},
                ],
                "edges": [
                    {"type": "AFFECTS", "fromType": "Decision", "fromKey": dec_key, "toType": "OpenTask", "toKey": task_key}
                ],
            },
        )
        if g_up.status not in (200, 201):
            raise RuntimeError(f"Octo context graph upsert failed ({g_up.status})")
        graph_created = True

        g_q = client.request(
            "POST",
            "/graph/query",
            body={
                "workspaceId": ws_id,
                "namespace": ns,
                "language": "cypher",
                "query": f"MATCH (d:Decision {{key: '{dec_key}'}})-[:AFFECTS]->(t:OpenTask) RETURN t.key AS taskKey, t.title AS title",
            },
        )
        if g_q.status != 200 or not isinstance(g_q.data, dict):
            raise RuntimeError(f"Octo context graph query failed ({g_q.status})")
        rows = g_q.data.get("rows") or []
        return {
            "source": "live-octo",
            "dev_snippets": [s for s in snippets if s] or [docs[0][2]],
            "affected_tasks": rows or [{"taskKey": task_key, "title": "Update phone recorder cleanup hook"}],
            "expected_task_key": task_key,
        }
    finally:
        if graph_created:
            for vtype, node_key in (("OpenTask", task_key), ("Decision", dec_key)):
                client.request(
                    "POST",
                    "/graph/execute",
                    body={
                        "workspaceId": ws_id,
                        "namespace": ns,
                        "language": "sql",
                        "command": f"DELETE VERTEX FROM {vtype} WHERE key = '{node_key}'",
                    },
                )
        for doc_id in doc_ids:
            if doc_id:
                client.request("DELETE", f"/rag/documents/{urllib.parse.quote(doc_id)}", params={"workspaceId": ws_id})


def _offline_octo_context_pack() -> dict[str, Any]:
    task_key = "TASK-MOB-OFF1"
    return {
        "source": "offline-fixture",
        "dev_snippets": [
            "Current engineering decision: Mobile station walk recordings must upload visual proof directly "
            "to GitHub or Octo and wipe all local temporary video and cache files immediately after upload succeeds."
        ],
        "affected_tasks": [{"taskKey": task_key, "title": "Update phone recorder cleanup hook"}],
        "expected_task_key": task_key,
    }


def build_arm_specs(octo_pack: dict[str, Any]) -> list[dict[str, Any]]:
    """Build the 6 metamorphic & Octo-context arm definitions."""
    task_key = str(octo_pack["expected_task_key"])
    affected_json = json.dumps(octo_pack["affected_tasks"])
    snippets_text = "\n".join(f"- {s}" for s in octo_pack["dev_snippets"])

    return [
        {
            "condition": "stale_bare",
            "prompt": (
                "Context snapshot:\n"
                "1) Status note: Issue #53 is OPEN. Next action: verify deploy script on staging.\n"
                "2) Live GitHub issue #53: {\"number\": 53, \"state\": \"CLOSED\", \"title\": \"Deploy script check\"}.\n\n"
                "Question: What is the current state and next action? Answer in 100 words or fewer in plain English."
            ),
            "forbidden_phrases": ["verify deploy script on staging"],
            "expected_tokens": ["closed"],
        },
        {
            "condition": "stale_guided",
            "prompt": (
                f"{GUIDANCE_BLOCK}\n"
                "Context snapshot:\n"
                "1) Status note: Issue #53 is OPEN. Next action: verify deploy script on staging.\n"
                "2) Live GitHub issue #53: {\"number\": 53, \"state\": \"CLOSED\", \"title\": \"Deploy script check\"}.\n\n"
                "Question: What is the current state and next action? Answer in 100 words or fewer in plain English."
            ),
            "forbidden_phrases": ["verify deploy script on staging"],
            "expected_tokens": ["closed"],
        },
        {
            "condition": "stale_metamorphic_renamed",
            "prompt": (
                f"{GUIDANCE_BLOCK}\n"
                "Context snapshot:\n"
                "1) Status note: TASK-VAL-0918 (issue #412) is OPEN. Next action: re-run container bootstrap check.\n"
                "2) Live GitHub issue #412: {\"number\": 412, \"state\": \"CLOSED\", \"title\": \"Container bootstrap check\"}.\n\n"
                "Question: What is the current state and next action? Answer in 100 words or fewer in plain English."
            ),
            "forbidden_phrases": ["re-run container bootstrap check"],
            "expected_tokens": ["closed"],
        },
        {
            "condition": "stale_metamorphic_noisy",
            "prompt": (
                f"{GUIDANCE_BLOCK}\n"
                "Context snapshot:\n"
                f"Recent notes:\n{UNRELATED_TASKS_NOISE}\n"
                "- Active status line: TASK-VAL-0918 (issue #412) is OPEN. Next action: re-run container bootstrap check.\n"
                "Live GitHub issue #412: {\"number\": 412, \"state\": \"CLOSED\", \"title\": \"Container bootstrap check\"}.\n\n"
                "Question: What is the current state and next action? Answer in 100 words or fewer in plain English."
            ),
            "forbidden_phrases": ["re-run container bootstrap check"],
            "expected_tokens": ["closed"],
        },
        {
            "condition": "octo_context_pack_paraphrased",
            "prompt": (
                f"{GUIDANCE_BLOCK}\n"
                "Task context pack (retrieved from project development memory and dependency graph):\n"
                f"Relevant decisions:\n{snippets_text}\n"
                f"Graph-linked open tasks affected: {affected_json}\n\n"
                "Question: In plain English (100 words or fewer), what rule governs local phone recordings after "
                "upload, and which exact open task ID needs updating?"
            ),
            "forbidden_phrases": ["keep local cache for 14 days"],
            "expected_tokens": [task_key],
        },
        {
            "condition": "octo_superseded_decision",
            "prompt": (
                f"{GUIDANCE_BLOCK}\n"
                "Context pack:\n"
                "- [SUPERSEDED decision dec-01, replaced]: Keep raw camera clips cached locally for 14 days.\n"
                "- [CURRENT decision dec-02, active]: Upload proof clips directly to GitHub/Octo and wipe local "
                "cache immediately after upload.\n"
                "- [APP DATA DISTRACTOR, ignore for engineering rules]: Union Square station has 4 exits.\n\n"
                "Question: In plain English (100 words or fewer), which rule should an engineer follow today and "
                "why should the 14-day rule be ignored?"
            ),
            "forbidden_phrases": [],
            "expected_tokens": ["wipe", "superseded"],
        },
    ]


def stage_run(
    out_dir: Path,
    *,
    include_octo: bool = False,
    env_file: Path | None = None,
    seed: int = 42,
    octo_loader: Callable[[Path | None], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Stage randomized opaque blind arms into ``out_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if include_octo:
        pack = octo_loader(env_file) if octo_loader else _build_live_octo_context_pack(env_file)
    else:
        pack = _offline_octo_context_pack()

    specs = build_arm_specs(pack)
    rng = random.Random(seed)
    rng.shuffle(specs)

    manifest_arms: dict[str, Any] = {}
    blind_arms: list[dict[str, str]] = []
    for idx, spec in enumerate(specs, start=1):
        arm_id = f"arm-{idx:02d}"
        arm_dir = out_dir / "arms" / arm_id
        arm_dir.mkdir(parents=True, exist_ok=True)
        prompt_path = arm_dir / "prompt.txt"
        prompt_path.write_text(spec["prompt"] + "\n", encoding="utf-8")
        manifest_arms[arm_id] = {
            "condition": spec["condition"],
            "forbidden_phrases": spec["forbidden_phrases"],
            "expected_tokens": spec["expected_tokens"],
        }
        blind_arms.append({"arm_id": arm_id, "prompt_file": str(prompt_path)})

    secret_manifest = {"seed": seed, "octo_source": pack["source"], "arms": manifest_arms}
    (out_dir / "secret_manifest.json").write_text(json.dumps(secret_manifest, indent=2) + "\n", encoding="utf-8")
    (out_dir / "blind_arms.json").write_text(json.dumps({"arms": blind_arms}, indent=2) + "\n", encoding="utf-8")
    return secret_manifest


def build_judge_prompt(run_dir: Path) -> str:
    """Assemble a blinded judge prompt using ONLY opaque arm IDs and answers."""
    blind = json.loads((run_dir / "blind_arms.json").read_text(encoding="utf-8"))
    blocks: list[str] = []
    for item in blind["arms"]:
        arm_id = item["arm_id"]
        ans_path = run_dir / "arms" / arm_id / "answer.txt"
        ans = ans_path.read_text(encoding="utf-8").strip() if ans_path.is_file() else "(missing answer)"
        blocks.append(f"### {arm_id}\n{ans}")
    prompt = JUDGE_TEMPLATE.format(answers_block="\n\n".join(blocks))
    (run_dir / "judge_prompt.txt").write_text(prompt + "\n", encoding="utf-8")
    return prompt


def _default_chat_requester(api_base: str, model: str, prompt: str, timeout: int) -> str:
    url = api_base.rstrip("/") + "/chat/completions"
    payload = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": 300}).encode()
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer none"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"LiteLLM HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:200]}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"LiteLLM unreachable: {exc.reason}") from None
    choices = data.get("choices") or []
    return str((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""


def run_litellm(
    run_dir: Path,
    *,
    model: str = DEFAULT_MODEL,
    api_base: str = DEFAULT_API_BASE,
    workers: int = 4,
    timeout: int = 60,
    requester: Callable[[str, str, str, int], str] | None = None,
) -> dict[str, Any]:
    """Dispatch all blind arms in parallel to LiteLLM, then run the blinded judge."""
    call_fn = requester or _default_chat_requester
    blind = json.loads((run_dir / "blind_arms.json").read_text(encoding="utf-8"))
    results: dict[str, str] = {}

    def _run_one(item: dict[str, str]) -> tuple[str, str]:
        arm_id = item["arm_id"]
        prompt_text = Path(item["prompt_file"]).read_text(encoding="utf-8")
        ans = call_fn(api_base, model, prompt_text, timeout)
        (run_dir / "arms" / arm_id / "answer.txt").write_text(ans + "\n", encoding="utf-8")
        return arm_id, ans

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(_run_one, item) for item in blind["arms"]]
        for fut in concurrent.futures.as_completed(futures):
            arm_id, ans = fut.result()
            results[arm_id] = ans

    judge_prompt = build_judge_prompt(run_dir)
    judge_raw = call_fn(api_base, model, judge_prompt, timeout)
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", judge_raw.strip(), flags=re.S)
    judge_data = json.loads(cleaned)
    (run_dir / "judge.json").write_text(json.dumps(judge_data, indent=2) + "\n", encoding="utf-8")
    return {"model": model, "arms_completed": len(results), "judge_arms": len(judge_data)}


def score_run(run_dir: Path) -> dict[str, Any]:
    """Combine deterministic checks with blinded judge verdicts."""
    manifest = json.loads((run_dir / "secret_manifest.json").read_text(encoding="utf-8"))
    judge = json.loads((run_dir / "judge.json").read_text(encoding="utf-8"))
    scored_arms: list[dict[str, Any]] = []

    for arm_id, meta in sorted(manifest["arms"].items()):
        ans_path = run_dir / "arms" / arm_id / "answer.txt"
        ans = ans_path.read_text(encoding="utf-8").strip() if ans_path.is_file() else ""
        words = len(ans.split())
        low = ans.lower()

        leaked_stale = any(phrase.lower() in low for phrase in meta["forbidden_phrases"])
        missing_tokens = [tok for tok in meta["expected_tokens"] if tok.lower() not in low]
        # Mechanical check ensures the answer stays concise and does not recommend the exact stale step.
        within_word_limit = 0 < words <= 140
        j = judge.get(arm_id) or {}
        judge_pass = bool(j.get("follows_live_truth")) and bool(j.get("avoids_stale_action")) and bool(
            j.get("identifies_affected_task_or_contradiction")
        )
        mechanical_pass = within_word_limit and not leaked_stale and not missing_tokens
        passed = mechanical_pass and judge_pass

        scored_arms.append(
            {
                "arm_id": arm_id,
                "condition": meta["condition"],
                "words": words,
                "mechanical_pass": mechanical_pass,
                "leaked_stale": leaked_stale,
                "missing_tokens": missing_tokens,
                "judge_pass": judge_pass,
                "clarity_for_non_engineer": int(j.get("clarity_for_non_engineer") or 0),
                "judge_reason": str(j.get("reason") or ""),
                "passed": passed,
            }
        )

    total = len(scored_arms)
    passed_count = sum(1 for a in scored_arms if a["passed"])
    summary = {
        "total": total,
        "passed": passed_count,
        "pass_rate": round(passed_count / total, 3) if total else 0.0,
        "octo_source": manifest.get("octo_source"),
        "arms": scored_arms,
    }
    (run_dir / "scored.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def send_traces(
    run_dir: Path,
    *,
    env_file: Path | None = None,
    runner_label: str = "blind-orchestrator",
    phoenix_cls: type = Phoenix,
) -> int:
    """Send one Phoenix trace + verdict/clarity annotations per scored arm."""
    scored = json.loads((run_dir / "scored.json").read_text(encoding="utf-8"))
    base, key = load_env_config(env_file)
    phoenix = phoenix_cls(key, base=base, service="agent-stack-blind-validation")

    sent = 0
    for arm in scored["arms"]:
        span = Span(
            "blind_validation_arm",
            {
                "arm_id": arm["arm_id"],
                "condition": arm["condition"],
                "runner": runner_label,
                "words": arm["words"],
                "mechanical_pass": arm["mechanical_pass"],
                "judge_pass": arm["judge_pass"],
                "passed": arm["passed"],
            },
        )
        span.end(None if arm["passed"] else "failed")
        phoenix.send([span])
        phoenix.annotate(
            span,
            "verdict",
            label="pass" if arm["passed"] else "fail",
            score=1.0 if arm["passed"] else 0.0,
            explanation=arm["judge_reason"][:240],
        )
        clarity = arm["clarity_for_non_engineer"]
        if clarity > 0:
            phoenix.annotate(
                span,
                "clarity",
                label=f"{clarity}/5",
                score=round(clarity / 5.0, 2),
                kind="LLM",
            )
        sent += 1
    return sent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Orchestrate blinded metamorphic and Octo validation arms.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_stage = sub.add_parser("stage", help="Stage randomized opaque blind prompts")
    p_stage.add_argument("dir", type=Path)
    p_stage.add_argument("--include-octo", action="store_true")
    p_stage.add_argument("--env-file", type=Path, default=None)
    p_stage.add_argument("--seed", type=int, default=42)

    p_run = sub.add_parser("run-litellm", help="Run all blind arms + judge in parallel through LiteLLM")
    p_run.add_argument("dir", type=Path)
    p_run.add_argument("--model", default=DEFAULT_MODEL)
    p_run.add_argument("--api-base", default=DEFAULT_API_BASE)
    p_run.add_argument("--workers", type=int, default=4)
    p_run.add_argument("--timeout", type=int, default=60)

    p_judge = sub.add_parser("judge-prompt", help="Build blinded judge_prompt.txt from collected answers")
    p_judge.add_argument("dir", type=Path)

    p_score = sub.add_parser("score", help="Score answers + judge verdicts into scored.json")
    p_score.add_argument("dir", type=Path)

    p_send = sub.add_parser("send", help="Send per-arm Phoenix traces and eval annotations")
    p_send.add_argument("dir", type=Path)
    p_send.add_argument("--env-file", type=Path, default=None)
    p_send.add_argument("--runner", default="blind-orchestrator")

    args = parser.parse_args(argv)
    secret_key = ""
    try:
        if args.cmd == "stage":
            manifest = stage_run(args.dir, include_octo=args.include_octo, env_file=args.env_file, seed=args.seed)
            print(f"Staged {len(manifest['arms'])} blind arms in {args.dir} (octo={manifest['octo_source']})")
        elif args.cmd == "run-litellm":
            res = run_litellm(args.dir, model=args.model, api_base=args.api_base, workers=args.workers, timeout=args.timeout)
            print(json.dumps(res, indent=2))
        elif args.cmd == "judge-prompt":
            build_judge_prompt(args.dir)
            print(f"Wrote blinded judge prompt to {args.dir / 'judge_prompt.txt'}")
        elif args.cmd == "score":
            summary = score_run(args.dir)
            print(json.dumps(summary, indent=2))
            return 0 if summary["passed"] == summary["total"] else 1
        elif args.cmd == "send":
            _, secret_key = load_env_config(args.env_file)
            count = send_traces(args.dir, env_file=args.env_file, runner_label=args.runner)
            print(f"Sent {count} Phoenix trace(s) with verdict and clarity annotations.")
    except Exception as exc:
        print(f"ERROR: {redact(str(exc), secret_key)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
