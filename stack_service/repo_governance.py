"""GitHub repository governance inspector and one-click bootstrapper.

Inspects and installs the ACS repository governance baseline onto connected
GitHub repositories using the owner/admin's OAuth token:
  - ``.github/pull_request_template.md`` (Plain PR Card + Before & after + Stack bookkeeping)
  - ``AGENTS.md`` live-governance block (preserving existing repository instructions)
  - ``.github/workflows/acs-pr-review.yml`` (calls reusable strict PR review + issue receipts)
  - ``.github/workflows/acs-adopter-check.yml`` (enforces reader-first PR shape & OIO issue link)
  - Optional ``.github/workflows/pr-visuals-capture.yml`` & ``pr-visuals-publish.yml``
  - GitHub Repository Ruleset ``"ACS Governance Gate"`` on the default branch
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .workspace_store import AuthorizationError, NotFoundError, ValidationError, normalize_repo

GhApiFn = Callable[[str, str, dict[str, Any] | None, str], tuple[int, Any]]

LIVE_GOV_START = "<!-- acs:live-governance:start -->"
LIVE_GOV_END = "<!-- acs:live-governance:end -->"
LIVE_GOV_RE = re.compile(
    re.escape(LIVE_GOV_START) + r".*?" + re.escape(LIVE_GOV_END),
    re.DOTALL,
)
RULESET_NAME = "ACS Governance Gate"
GOV_BRANCH = "chore/acs-governance-setup"

PR_TEMPLATE_BODY = """<!-- The plain card. Above the table, write one or two sentences a person who never reads code can follow: what was wrong for them, and what is different now. Keep the sentence above every heading; `continuity pr-check` fails a description that opens with a heading, a table or an issue reference. -->

| | |
| --- | --- |
| **Opened by** | your GitHub login, then owner, collaborator or community |
| **Written by** | a person, or an agent for a person: name the model and the tool |
| **Proven** | what you ran or looked at and saw work |
| **Assumed** | what you believe but did not check |
| **Not done** | what this leaves for later, or nothing |
| **Feedback wanted** | the one kind of feedback you want |
| **Answers** | Closes #N or Refs #N |

## Human outcome

What changed for the person or project?

## Before and after

**Before:** what happened, step by step. **After:** what happens now.

## Change and scope

Summarize the change and important boundaries.

## What stays unchanged

Name the behavior, files, or ownership that stay unchanged.

## Verification

List focused commands and observed results. Link the CI run; do not paste full logs.

<details>
<summary>Stack bookkeeping</summary>

## Evidence and provenance (when relevant)

- Task ID and leaf owning issue, parent ancestry and dependencies:
- Starting revision, inputs, or source:
- Direct citations or reproducible artifact:
- What remains unknown:

## Continuity closeout

- One next action or explicit completion:

</details>
"""

AGENTS_GOV_BLOCK = f"""{LIVE_GOV_START}
## Live ACS Server Governance (All Agents & Harnesses)

This repository is governed through the shared **Agent Coordination System (ACS)** server (`https://acs.design-bakery.com/mcp`). Before starting any implementation, opening a pull request, or accessing project Octo collections:

1. **Fetch live governance & your group scope:** Call `stack_get_governance_and_scope` on the ACS server (`repo` = this `owner/name`) to confirm your active role, saved team group, allowed collections/actions, and current delivery rules.
2. **Use group-scoped Octo access via ACS:** When an Octo project binding is active in ACS, use `stack_octo_request` rather than reading raw workspace keys from local files. Your permissions follow your team group live.
3. **Every change flows through an owning GitHub issue + rich pull request:**
   - Start from or open an issue describing the goal or problem, link child issues natively when splitting work, and never push directly to the default branch.
   - Open every pull request using `.github/pull_request_template.md`: open with a plain-English problem sentence above the table, fill all seven card rows (naming model and tool in **Written by**), include **Before and after** screenshots or tables whenever screen or user-facing files change, include a `verification-receipt` block when CI checks run, and close or reference the owning issue (`Closes #N` or `Refs #N`).
{LIVE_GOV_END}"""


def _render_pr_review_workflow(*, strict: bool) -> str:
    strict_flag = " --strict" if strict else ""
    return f"""name: Plain pull-request review

on:
  pull_request:
    types: [opened, edited, synchronize, reopened, ready_for_review]
  workflow_run:
    workflows: [Quality & State Guardrails, CI]
    types: [completed]

permissions:
  contents: read
  issues: write
  pull-requests: write
  checks: read

jobs:
  review:
    name: review
    runs-on: ubuntu-latest
    if: github.event_name != 'workflow_run' || github.event.workflow_run.event == 'pull_request'
    concurrency:
      group: pr-review-${{{{ github.event.pull_request.number || github.event.workflow_run.head_sha }}}}
      cancel-in-progress: true
    steps:
      - name: Check out stack PR review helpers
        uses: actions/checkout@v4
        with:
          repository: Pukujan/agent-stack-train
          ref: main
          path: .stack-train
          sparse-checkout: pcm/src
          persist-credentials: false

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Review pull request and verify governance
        env:
          GH_TOKEN: ${{{{ github.token }}}}
          REPO: ${{{{ github.repository }}}}
          PR_NUMBER: ${{{{ github.event.pull_request.number }}}}
          WORKFLOW_SHA: ${{{{ github.event.workflow_run.head_sha }}}}
          SAME_REPO: ${{{{ github.event_name == 'workflow_run' || github.event.pull_request.head.repo.full_name == github.repository }}}}
        run: |
          if [ -n "$PR_NUMBER" ]; then
            target=(--pr "$PR_NUMBER")
          else
            target=(--sha "$WORKFLOW_SHA")
          fi
          post_flag=()
          if [ "$SAME_REPO" = "true" ]; then
            post_flag=(--post)
          fi
          PYTHONPATH=.stack-train/pcm/src python -m continuity pr-review \\
            --repo "$REPO" "${{target[@]}}" "${{post_flag[@]}}"{strict_flag} \\
            --ignore-check "gates" \\
            --ignore-check "ACS PR check" \\
            --ignore-check "Plain pull-request review" \\
            --ignore-check "review" \\
            --ignore-check "PR visuals capture" \\
            --ignore-check "capture" \\
            --ignore-check "PR visuals publish" \\
            --ignore-check "publish" \\
            --out "$RUNNER_TEMP/review.md"
          status=$?
          if [ -f "$RUNNER_TEMP/review.md" ]; then
            cat "$RUNNER_TEMP/review.md" >> "$GITHUB_STEP_SUMMARY"
          fi
          exit $status
"""


ADOPTER_CHECK_WORKFLOW = """name: ACS PR check

on:
  pull_request:
    types: [opened, edited, synchronize, reopened, ready_for_review]

permissions:
  contents: read

jobs:
  acs-pr-check:
    name: ACS PR check
    runs-on: ubuntu-latest
    steps:
      - name: Check out pull request
        uses: actions/checkout@v4

      - name: Check out stack helpers
        uses: actions/checkout@v4
        with:
          repository: Pukujan/agent-stack-train
          ref: main
          path: .stack-train
          sparse-checkout: |
            pcm/src
            oio/.github/scripts
          persist-credentials: false

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Validate reader-first PR shape & owning issue link
        env:
          GH_TOKEN: ${{ github.token }}
          PR_BODY: ${{ github.event.pull_request.body }}
          BRANCH: ${{ github.head_ref }}
          REPO: ${{ github.repository }}
        run: |
          printf '%s\n' "$PR_BODY" > "$RUNNER_TEMP/pr-body.md"
          PYTHONPATH=.stack-train/pcm/src python -m continuity pr-check --body-file "$RUNNER_TEMP/pr-body.md" --branch "$BRANCH"
          python .stack-train/oio/.github/scripts/oio_close_refs.py --require-link --repo "$REPO" --body-file "$RUNNER_TEMP/pr-body.md"
"""


def _render_visuals_capture_workflow(setup_command: str, capture_command: str) -> str:
    setup_line = f"      setup_command: {json.dumps(setup_command)}\n" if setup_command else ""
    return (
        "name: PR visuals capture\n\n"
        "on:\n"
        "  pull_request:\n\n"
        "permissions:\n"
        "  contents: read\n\n"
        "jobs:\n"
        "  capture:\n"
        "    uses: Pukujan/agent-stack-train/.github/workflows/pr-visuals-capture.yml@main\n"
        "    with:\n"
        "      stack_ref: main\n"
        f"{setup_line}"
        f"      capture_command: {json.dumps(capture_command)}\n"
    )


VISUALS_PUBLISH_WORKFLOW = """name: PR visuals publish

on:
  workflow_run:
    workflows: [PR visuals capture]
    types: [completed]

permissions:
  contents: write
  issues: write
  pull-requests: write
  actions: read

jobs:
  publish:
    uses: Pukujan/agent-stack-train/.github/workflows/pr-visuals-publish.yml@main
    with:
      stack_ref: main
"""


def default_gh_api(
    method: str,
    path: str,
    payload: dict[str, Any] | None,
    token: str,
) -> tuple[int, Any]:
    """Call the GitHub REST API and return `(http_status, parsed_json_or_none)`."""
    clean_path = path.lstrip("/")
    url = f"https://api.github.com/{clean_path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "agent-stack-workspace",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else None
        except ValueError:
            parsed = {"message": raw[:240]}
        return exc.code, parsed
    except (urllib.error.URLError, OSError) as exc:
        raise ValidationError(f"Could not reach GitHub API: {exc}") from None


def _get_file(
    api: GhApiFn,
    token: str,
    repo: str,
    path: str,
    ref: str,
) -> tuple[bool, str | None, str | None]:
    encoded_ref = urllib.parse.quote(ref, safe="")
    status, data = api("GET", f"repos/{repo}/contents/{path}?ref={encoded_ref}", None, token)
    if status == 404 or not isinstance(data, dict):
        return False, None, None
    if status in (401, 403):
        raise AuthorizationError(
            "Reconnect GitHub to grant repository access.",
            error_code="github_reconnect_required",
        )
    if status != 200:
        return False, None, None
    sha = str(data.get("sha") or "").strip() or None
    raw_content = str(data.get("content") or "")
    text: str | None = None
    if raw_content:
        try:
            text = base64.b64decode(raw_content).decode("utf-8", errors="replace")
        except ValueError:
            text = None
    return True, sha, text


def _has_active_protection(api: GhApiFn, token: str, repo: str, default_branch: str) -> bool:
    status, rulesets = api("GET", f"repos/{repo}/rulesets", None, token)
    if status == 200 and isinstance(rulesets, list):
        for rs in rulesets:
            if isinstance(rs, dict) and str(rs.get("enforcement") or "").lower() == "active":
                return True
    p_status, _ = api(
        "GET",
        f"repos/{repo}/branches/{urllib.parse.quote(default_branch, safe='')}/protection",
        None,
        token,
    )
    return p_status == 200


def inspect_repo_governance(
    access_token: str,
    repo: str,
    *,
    gh_api: GhApiFn | None = None,
) -> dict[str, Any]:
    """Inspect whether a GitHub repository has ACS templates, workflows, and protection active."""
    if not access_token:
        raise AuthorizationError(
            "Reconnect GitHub to grant repository access.",
            error_code="github_reconnect_required",
        )
    norm_repo = normalize_repo(repo)
    api = gh_api or default_gh_api
    status, repo_meta = api("GET", f"repos/{norm_repo}", None, access_token)
    if status in (401, 403):
        raise AuthorizationError(
            "Reconnect GitHub to grant repository access.",
            error_code="github_reconnect_required",
        )
    if status == 404 or not isinstance(repo_meta, dict):
        raise NotFoundError(f"GitHub repository '{norm_repo}' not found")
    if status != 200:
        raise ValidationError(f"GitHub could not inspect '{norm_repo}' ({status})")

    default_branch = str(repo_meta.get("default_branch") or "main").strip() or "main"
    private = bool(repo_meta.get("private", False))

    tpl_ok, _, tpl_text = _get_file(api, access_token, norm_repo, ".github/pull_request_template.md", default_branch)
    agents_ok, _, agents_text = _get_file(api, access_token, norm_repo, "AGENTS.md", default_branch)
    rev_ok, _, _ = _get_file(api, access_token, norm_repo, ".github/workflows/acs-pr-review.yml", default_branch)
    adopter_ok, _, _ = _get_file(api, access_token, norm_repo, ".github/workflows/acs-adopter-check.yml", default_branch)
    cap_ok, _, _ = _get_file(api, access_token, norm_repo, ".github/workflows/pr-visuals-capture.yml", default_branch)
    pub_ok, _, _ = _get_file(api, access_token, norm_repo, ".github/workflows/pr-visuals-publish.yml", default_branch)
    prot_ok = _has_active_protection(api, access_token, norm_repo, default_branch)

    checks = {
        "pr_template": bool(tpl_ok and tpl_text and "Opened by" in tpl_text and "Before and after" in tpl_text),
        "agents_governance": bool(agents_ok and agents_text and LIVE_GOV_START in agents_text),
        "pr_review_workflow": bool(rev_ok),
        "adopter_check_workflow": bool(adopter_ok),
        "visuals_workflows": bool(cap_ok and pub_ok),
        "branch_protection": bool(prot_ok),
    }
    ready = (
        checks["pr_template"]
        and checks["agents_governance"]
        and checks["pr_review_workflow"]
        and checks["adopter_check_workflow"]
        and checks["branch_protection"]
    )
    return {
        "repo": norm_repo,
        "default_branch": default_branch,
        "private": private,
        "checks": checks,
        "ready": ready,
    }


def _merge_agents_md(existing: str | None) -> str:
    if not existing or not existing.strip():
        return "# Project Governance\n\n" + AGENTS_GOV_BLOCK + "\n"
    if LIVE_GOV_START in existing and LIVE_GOV_END in existing:
        return LIVE_GOV_RE.sub(AGENTS_GOV_BLOCK, existing, count=1)
    return existing.rstrip() + "\n\n" + AGENTS_GOV_BLOCK + "\n"


def _put_file(
    api: GhApiFn,
    token: str,
    repo: str,
    path: str,
    branch: str,
    content: str,
    message: str,
) -> tuple[int, Any]:
    exists, sha, current = _get_file(api, token, repo, path, branch)
    if exists and current == content:
        return 200, {"unchanged": True}
    payload: dict[str, Any] = {
        "message": message,
        "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha
    return api("PUT", f"repos/{repo}/contents/{path}", payload, token)


def _apply_ruleset(
    api: GhApiFn,
    token: str,
    repo: str,
    *,
    strict: bool,
) -> str:
    required_checks = [{"context": "ACS PR check"}]
    if strict:
        required_checks.append({"context": "review"})
    ruleset_payload: dict[str, Any] = {
        "name": RULESET_NAME,
        "target": "branch",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [
            {"type": "deletion"},
            {"type": "non_fast_forward"},
            {
                "type": "pull_request",
                "parameters": {
                    "required_approving_review_count": 0,
                    "dismiss_stale_reviews_on_push": False,
                    "require_code_owner_review": False,
                    "require_last_push_approval": False,
                    "required_review_thread_resolution": False,
                    "allowed_merge_methods": ["squash", "merge", "rebase"],
                },
            },
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": False,
                    "do_not_enforce_on_create": False,
                    "required_status_checks": required_checks,
                },
            },
        ],
    }

    list_status, rulesets = api("GET", f"repos/{repo}/rulesets", None, token)
    existing_id: int | None = None
    if list_status == 200 and isinstance(rulesets, list):
        for rs in rulesets:
            if isinstance(rs, dict) and rs.get("name") == RULESET_NAME and rs.get("id"):
                existing_id = int(rs["id"])
                break

    if existing_id is not None:
        st, _ = api("PUT", f"repos/{repo}/rulesets/{existing_id}", ruleset_payload, token)
    else:
        st, _ = api("POST", f"repos/{repo}/rulesets", ruleset_payload, token)

    if st in (200, 201):
        return "active"
    if st in (403, 404):
        return "plan_gated"
    return f"error_{st}"


def apply_repo_governance(
    access_token: str,
    repo: str,
    *,
    strict: bool = True,
    enable_visuals: bool = False,
    capture_command: str = "",
    setup_command: str = "",
    gh_api: GhApiFn | None = None,
) -> dict[str, Any]:
    """Install ACS PR template, AGENTS rules, strict review workflows, and ruleset."""
    if not access_token:
        raise AuthorizationError(
            "Reconnect GitHub to grant repository access.",
            error_code="github_reconnect_required",
        )
    norm_repo = normalize_repo(repo)
    api = gh_api or default_gh_api
    status, repo_meta = api("GET", f"repos/{norm_repo}", None, access_token)
    if status in (401, 403):
        raise AuthorizationError(
            "Reconnect GitHub to grant repository access.",
            error_code="github_reconnect_required",
        )
    if status == 404 or not isinstance(repo_meta, dict):
        raise NotFoundError(f"GitHub repository '{norm_repo}' not found")
    default_branch = str(repo_meta.get("default_branch") or "main").strip() or "main"

    _, _, existing_agents = _get_file(api, access_token, norm_repo, "AGENTS.md", default_branch)
    files_to_write: list[tuple[str, str, str]] = [
        (".github/pull_request_template.md", PR_TEMPLATE_BODY, "chore(acs): add Plain PR card template"),
        ("AGENTS.md", _merge_agents_md(existing_agents), "chore(acs): add live ACS server governance rules"),
        (
            ".github/workflows/acs-pr-review.yml",
            _render_pr_review_workflow(strict=strict),
            "chore(acs): enable strict Plain PR review workflow",
        ),
        (
            ".github/workflows/acs-adopter-check.yml",
            ADOPTER_CHECK_WORKFLOW,
            "chore(acs): add PR shape & issue-link gate workflow",
        ),
    ]
    if enable_visuals and capture_command.strip():
        files_to_write.extend(
            [
                (
                    ".github/workflows/pr-visuals-capture.yml",
                    _render_visuals_capture_workflow(setup_command.strip(), capture_command.strip()),
                    "chore(acs): add PR visual capture workflow",
                ),
                (
                    ".github/workflows/pr-visuals-publish.yml",
                    VISUALS_PUBLISH_WORKFLOW,
                    "chore(acs): add PR visual publishing workflow",
                ),
            ]
        )

    target_branch = default_branch
    applied_via = "direct_branch"
    pr_url: str | None = None

    for idx, (path, content, msg) in enumerate(files_to_write):
        put_status, put_resp = _put_file(api, access_token, norm_repo, path, target_branch, content, msg)
        if put_status in (200, 201):
            continue
        # Protected default branch rejects direct writes -> open a branch + PR instead.
        if idx == 0 and put_status in (403, 409, 422):
            ref_st, ref_data = api(
                "GET",
                f"repos/{norm_repo}/git/ref/heads/{urllib.parse.quote(default_branch, safe='')}",
                None,
                access_token,
            )
            head_sha = (
                str(((ref_data or {}).get("object") or {}).get("sha") or "")
                if ref_st == 200 and isinstance(ref_data, dict)
                else ""
            )
            if not head_sha:
                detail = str((put_resp or {}).get("message") or "Could not push governance files")
                raise ValidationError(detail)
            api(
                "POST",
                f"repos/{norm_repo}/git/refs",
                {"ref": f"refs/heads/{GOV_BRANCH}", "sha": head_sha},
                access_token,
            )
            target_branch = GOV_BRANCH
            applied_via = "pull_request"
            retry_st, retry_resp = _put_file(api, access_token, norm_repo, path, target_branch, content, msg)
            if retry_st not in (200, 201):
                detail = str((retry_resp or {}).get("message") or f"Failed writing {path} ({retry_st})")
                raise ValidationError(detail)
            continue
        detail = str((put_resp or {}).get("message") or f"Failed writing {path} ({put_status})")
        raise ValidationError(detail)

    if applied_via == "pull_request":
        pr_body = (
            "Adds ACS repository governance templates, shared agent rules, and strict PR review checks.\n\n"
            "| | |\n"
            "| --- | --- |\n"
            "| **Opened by** | @acs-workspace, owner |\n"
            "| **Written by** | ACS Dashboard Governance Setup |\n"
            "| **Proven** | Installed templates and workflows onto branch |\n"
            "| **Assumed** | None |\n"
            "| **Not done** | Nothing |\n"
            "| **Feedback wanted** | Confirm workflow merge |\n"
            "| **Answers** | Refs #1 |\n\n"
            "## Human outcome\n\nEvery future pull request uses the reader-first card, before-and-after checks, and ACS live governance.\n\n"
            "## Before and after\n\n"
            "| Step | Before | Now |\n"
            "| --- | --- | --- |\n"
            "| Open PR | Empty description | Plain PR Card + Before & after + ACS checks |\n\n"
            "## Change and scope\n\nAdded `.github/pull_request_template.md`, `AGENTS.md` live governance block, and ACS workflows.\n\n"
            "## What stays unchanged\n\nApplication code and tests stay unchanged.\n\n"
            "## Verification\n\nWorkflows will run immediately on this pull request.\n"
        )
        pr_st, pr_resp = api(
            "POST",
            f"repos/{norm_repo}/pulls",
            {
                "title": "chore(acs): enable live ACS governance and PR checks",
                "head": target_branch,
                "base": default_branch,
                "body": pr_body,
            },
            access_token,
        )
        if pr_st in (200, 201) and isinstance(pr_resp, dict):
            pr_url = str(pr_resp.get("html_url") or "").strip() or None

    ruleset_status = _apply_ruleset(api, access_token, norm_repo, strict=strict)
    state = inspect_repo_governance(access_token, norm_repo, gh_api=api)
    state["applied_via"] = applied_via
    state["pr_url"] = pr_url
    state["branch_protection_status"] = ruleset_status
    return state
