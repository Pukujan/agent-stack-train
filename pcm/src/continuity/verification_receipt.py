"""A short machine-written list of the checks an author's agent ran, and CI's view of it.

`continuity verify-receipt run` runs one check, records its name, command,
pass or fail and the counts it printed, and the commit it ran on. `render`
turns the file into a block for the pull-request description. CI then reads
the block back and compares it with its own results for the same commit; a
claim CI contradicts, or cannot see, becomes a warning in plain words.

The receipt says what the tools saw, not what anyone wrote about them. It is
still the author's file: a receipt can be edited by hand, which is why CI's
own result is the judge and the receipt only tells it what to compare.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .pr_card import FENCE_RE, Finding, parse_card, visible_text

SCHEMA = "continuity.verification-receipt.v1"
FENCE_LANG = "verification-receipt"
OUTPUT_TAIL = 20_000

# Words in the card that claim checks passed. Without a receipt this is the author's word only.
PASS_CLAIM_RE = re.compile(
    r"\b(?:tests?|checks?|ci|suite|lint|build|typecheck)\b[^.\n]{0,40}\b(?:pass(?:es|ed)?|green|succeed(?:s|ed)?|ok)\b",
    re.IGNORECASE,
)
COUNT_PATTERNS = {
    "passed": (
        re.compile(r"(\d+)\s+(?:tests?\s+)?passed", re.IGNORECASE),
        re.compile(r"Tests:\s+(?:\d+\s+\w+,\s+)*?(\d+)\s+passed", re.IGNORECASE),
    ),
    "failed": (re.compile(r"(\d+)\s+(?:tests?\s+)?failed", re.IGNORECASE),),
    "skipped": (re.compile(r"(\d+)\s+(?:tests?\s+)?skipped", re.IGNORECASE),),
}
UNITTEST_RAN_RE = re.compile(r"^Ran (\d+) tests? in", re.MULTILINE)
UNITTEST_FAILED_RE = re.compile(r"^FAILED \((?P<detail>[^)]*)\)", re.MULTILINE)
UNITTEST_OK_RE = re.compile(r"^OK(?: \((?P<detail>[^)]*)\))?\s*$", re.MULTILINE)
# The review and picture jobs' own check runs; a receipt never claims them.
OWN_JOBS = ("pr-review", "pr-visuals")
# Tokens that must never reach a pull request, even inside a recorded command.
TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9-]{16,}|"
                      r"xox[abpr]-[A-Za-z0-9-]{10,}|AKIA[A-Z0-9]{16})\b")
CI_FAILED = {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
CI_PASSED = {"success", "neutral", "skipped"}


@dataclass
class Check:
    name: str
    command: str
    result: str
    exit_code: int | None = None
    passed: int | None = None
    failed: int | None = None
    skipped: int | None = None
    ci_check: str | None = None

    def counts(self) -> str:
        parts = [f"{value} {label}" for label, value in
                 (("passed", self.passed), ("failed", self.failed), ("skipped", self.skipped)) if value is not None]
        return ", ".join(parts)


def parse_counts(output: str) -> dict[str, int]:
    """Counts a test runner printed: unittest's summary, or pytest, jest, vitest and playwright lines."""
    counts: dict[str, int] = {}
    ran = UNITTEST_RAN_RE.findall(output)
    if ran:
        total = int(ran[-1])
        failed = skipped = 0
        failed_match = list(UNITTEST_FAILED_RE.finditer(output))
        ok_match = list(UNITTEST_OK_RE.finditer(output))
        detail = (failed_match[-1].group("detail") if failed_match else
                  (ok_match[-1].group("detail") or "") if ok_match else "")
        for key, value in re.findall(r"(\w+)=(\d+)", detail):
            if key in {"failures", "errors"}:
                failed += int(value)
            elif key == "skipped":
                skipped += int(value)
        counts = {"passed": total - failed - skipped, "failed": failed, "skipped": skipped}
        return counts
    for key, patterns in COUNT_PATTERNS.items():
        for pattern in patterns:
            found = pattern.findall(output)
            if found:
                counts[key] = int(found[-1])
                break
    if counts and "failed" not in counts:
        counts["failed"] = 0
    return counts


def head_commit(cwd: Path | None = None) -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def redact(command: str, cwd: Path | None = None) -> str:
    """A command as it may appear on a pull request: no home folder, no working folder, no tokens."""
    text = TOKEN_RE.sub("[redacted]", command)
    for folder, name in ((Path(cwd or Path.cwd()), "."), (Path.home(), "~")):
        # On macOS /var resolves to /private/var. Replacing the shorter suffix first leaves /private~.
        paths = {str(folder.absolute()), str(folder.resolve())}
        aliases = {path.removeprefix("/private") for path in paths if path.startswith("/private/")}
        for spelling in sorted(paths | aliases, key=len, reverse=True):
            if len(spelling) > 1:
                text = text.replace(spelling, name)
    return text


def load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema": SCHEMA, "commit": "", "checks": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
        raise ValueError(f"{path} is not a verification receipt")
    return data


def run_check(path: Path, name: str, command: list[str], ci_check: str | None = None,
              cwd: Path | None = None) -> tuple[int, dict[str, Any]]:
    """Run one check and record it. A later run of the same name replaces the earlier one."""
    started = time.monotonic()
    proc = subprocess.run(command, cwd=cwd, capture_output=True, text=True)
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    entry: dict[str, Any] = {
        "name": name,
        "command": redact(" ".join(command), cwd),
        "result": "pass" if proc.returncode == 0 else "fail",
        "exit_code": proc.returncode,
        "seconds": round(time.monotonic() - started, 1),
        **parse_counts(output[-OUTPUT_TAIL:]),
    }
    if ci_check:
        entry["ci_check"] = ci_check
    receipt = load(path)
    commit = head_commit(cwd)
    if receipt.get("commit") and receipt["commit"] != commit:
        receipt["checks"] = []  # a receipt describes one commit; a new commit starts a new list
    receipt.update(schema=SCHEMA, commit=commit)
    receipt["checks"] = [c for c in receipt["checks"] if c.get("name") != name] + [entry]
    path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return proc.returncode, entry


def _checks(receipt: dict[str, Any]) -> list[Check]:
    checks = []
    for raw in receipt.get("checks", []):
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        checks.append(Check(
            name=str(raw["name"]),
            command=str(raw.get("command", "")),
            result="pass" if str(raw.get("result", "")).lower() == "pass" else "fail",
            exit_code=raw.get("exit_code") if isinstance(raw.get("exit_code"), int) else None,
            passed=raw.get("passed") if isinstance(raw.get("passed"), int) else None,
            failed=raw.get("failed") if isinstance(raw.get("failed"), int) else None,
            skipped=raw.get("skipped") if isinstance(raw.get("skipped"), int) else None,
            ci_check=str(raw["ci_check"]) if raw.get("ci_check") else None,
        ))
    return checks


def render(receipt: dict[str, Any]) -> str:
    """The block for a pull-request description: a plain list a person reads and the data CI reads."""
    lines = [
        "<details>",
        "<summary>Verification receipt: the checks the author's tools ran</summary>",
        "",
        f"Written by `continuity verify-receipt` on commit `{str(receipt.get('commit', ''))[:12] or 'unknown'}`.",
        "",
    ]
    for check in _checks(receipt):
        mark = "passed" if check.result == "pass" else "FAILED"
        counts = f" ({check.counts()})" if check.counts() else ""
        lines.append(f"- {check.name}: {mark}{counts}. Command: `{check.command.replace('`', '')}`")
    lines += ["", f"```{FENCE_LANG}", json.dumps(receipt, indent=2), "```", "", "</details>"]
    return "\n".join(lines) + "\n"


def from_body(body: str) -> tuple[dict[str, Any] | None, str | None]:
    """The receipt in a description, or (None, a reason it could not be read)."""
    for match in FENCE_RE.finditer(visible_text(body)):
        if match.group("lang").strip().lower() != FENCE_LANG:
            continue
        try:
            data = json.loads(match.group("body"))
        except json.JSONDecodeError:
            return None, "unreadable"
        if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
            return None, "unreadable"
        return data, None
    return None, None


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _match_ci(check: Check, ci: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if check.ci_check:
        return [run for run in ci if str(run.get("name", "")) == check.ci_check]
    wanted = _norm(check.name)
    if not wanted:
        return []
    exact = [run for run in ci if _norm(str(run.get("name", ""))) == wanted]
    if exact:
        return exact
    return [run for run in ci if wanted in _norm(str(run.get("name", ""))) or
            (_norm(str(run.get("name", ""))) and _norm(str(run.get("name", ""))) in wanted)]


def compare(body: str, head_sha: str, ci_runs: list[dict[str, Any]],
            ignore: tuple[str, ...] = ()) -> tuple[list[Finding], list[str]]:
    """Compare the receipt in `body` with CI's runs for `head_sha`: (warnings, what matched)."""
    findings: list[Finding] = []
    matched: list[str] = []
    runs = [run for run in ci_runs
            if str(run.get("name", "")) not in ignore and not str(run.get("name", "")).startswith(OWN_JOBS)]
    receipt, problem = from_body(body)
    card = parse_card(body)
    claim_text = " ".join([card.sentence, card.fields.get("proven", "")]) if card else ""
    if problem:
        findings.append(Finding(
            "receipt-unreadable",
            "The verification receipt in the description cannot be read, so none of its results can be compared "
            "with CI. Write it again with `continuity verify-receipt render`; don't edit it by hand.",
        ))
    elif receipt is None and PASS_CLAIM_RE.search(claim_text):
        findings.append(Finding(
            "receipt-missing",
            "The card says checks passed, but there is no verification receipt, so that is the author's word "
            "only. Ask the author's agent to record its checks with `continuity verify-receipt run` and add "
            "the block it renders.",
        ))

    # Even when the author supplied no usable receipt, report CI's own
    # unfinished and failed checks on the pull request and linked issue.
    checks = _checks(receipt or {})
    commit = str((receipt or {}).get("commit", ""))
    same = bool(head_sha) and len(commit) >= 7 and (head_sha.startswith(commit) or commit.startswith(head_sha))
    if receipt is not None and head_sha and not same:
        findings.append(Finding(
            "receipt-stale",
            f"The receipt was written for commit `{commit[:7] or 'unknown'}`, but this pull request is now at "
            f"`{head_sha[:7]}`. Its results describe an older version of the change.",
        ))
    pending = [run for run in runs if str(run.get("status", "completed")) != "completed"]
    for check in checks:
        found = _match_ci(check, runs)
        if not found:
            findings.append(Finding(
                "receipt-unconfirmed",
                f"The receipt says “{_short(check.name)}” {_verb(check.result)}. "
                "GitHub has not reported a matching check for this commit.",
            ))
            continue
        done = [run for run in found if str(run.get("status", "completed")) == "completed"]
        if not done:
            continue
        ci_failed = [run for run in done if str(run.get("conclusion", "")) in CI_FAILED]
        if ci_failed:
            name = _short(str(ci_failed[0].get("name", "")))
            result = str(ci_failed[0]["conclusion"]).replace("_", " ")
            claim = f"The receipt says “{_short(check.name)}” passed. " if check.result == "pass" else ""
            findings.append(Finding(
                "receipt-contradicted" if claim else "ci-failed",
                f"{claim}GitHub reported {result} for “{name}” on this commit. Trust CI's result.",
            ))
            continue
        # A matrix can include a completed job and another job still queued.
        # A completed check can also be skipped or neutral.
        if len(done) < len(found):
            continue
        if any(run.get("conclusion") != "success" for run in done):
            findings.append(Finding(
                "receipt-unconfirmed",
                f"CI did not report a pass or failure for every check matching “{_short(check.name)}”. "
                "A skipped or neutral check cannot confirm the receipt.",
            ))
            continue
        if check.result == "fail":
            findings.append(Finding(
                "receipt-failed-ci-passed",
                f"The receipt says “{_short(check.name)}” failed when the author ran it, but CI's run passed. "
                "Ask the author whether something on their machine differs.",
            ))
            continue
        for run in done:
            for key in ("passed", "failed"):
                mine, theirs = getattr(check, key), run.get(key)
                if isinstance(mine, int) and isinstance(theirs, int) and mine != theirs:
                    findings.append(Finding(
                        "receipt-count-mismatch",
                        f"The receipt says “{_short(check.name)}” had {mine} {key}, but CI counted {theirs}. "
                        "The author may have run a different set of tests.",
                    ))
                    break
        if same:
            matched.append(f"“{_short(check.name)}” {_verb(check.result)} for the author and in CI.")
    claimed = {id(run) for check in checks for run in _match_ci(check, runs)}
    for run in runs:
        if id(run) in claimed or str(run.get("conclusion", "")) not in CI_FAILED:
            continue
        findings.append(Finding(
            "ci-failed-unmentioned",
            f"CI's check “{_short(str(run.get('name', '')))}” failed on this commit, and the receipt does not "
            "mention it.",
        ))
    if pending:
        findings.append(Finding(
            "ci-pending",
            f"Checks still pending on GitHub when this review ran: {len(pending)}.",
        ))
    return findings, matched


def _verb(result: str) -> str:
    return "passed" if result == "pass" else "failed"


def _short(text: str, limit: int = 60) -> str:
    text = re.sub(r"[`\n\r<>@]", "", text).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"
