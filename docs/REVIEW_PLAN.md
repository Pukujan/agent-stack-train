# Enroll a project for repeat reviews

An enrolled checkout can move from `codex/12-stations` to `review/issue-23-search` without a new hook or hand-written task plan. The branch selects an open GitHub issue. Native sub-issue links determine the parent and the position in the work. The project owner controls the scope, verification and review wording.

## Connect once and reuse the setup

An owner can share the approved file list and review wording through the protected default branch. Each collaborator chooses their own coding apps and points ACS to an independently installed verifier. Once enrolled, they can open another clone of the same project in the approved folder and ask for normal work from any source subdirectory.

### Prepare the project

Start with a working local profile as described below. The two export commands print JSON for review. They leave the repository and app settings alone.

| Command | Proposed location on the protected default branch |
| --- | --- |
| `acs-connect --app codex --export scope` | `.github/acs-enrollment.json` |
| `acs-connect --app codex --export wording` | `.github/acs-review.json` |

Export requires a local profile with `auto_start` set. For wording, use the original locally written profile. Review both files before sharing them. Scope includes the organization, project, branch prefixes, exact files, assignment policy, verifier digest and any required sources, pictures or decision file. Neither file contains a local verifier path, user account, credential or command. Never share the personal enrollment file.

### Connect a teammate

After one personal sign-in to the bridge and GitHub CLI, open a trusted private clone. The project verifier must already be installed outside the directory containing the clones. This example previews an enrollment for two apps.

```sh
acs-connect --app codex --app vibe --verifier /opt/team/check_stations.py --reuse-clones
```

The preview checks that ACS offers shared claims, the account has a writing role, GitHub reports push permission, and both files come from the same protected revision. It never executes a verifier or writes local settings. To accept the displayed scope, repeat the command with `--accept` followed by the preview's confirmation digest. The digest identifies the proposal and carries no access rights. A changed proposal requires a fresh review. An identical retry keeps one profile. A conflicting local profile stays intact.

Without `--reuse-clones`, approval is specific to this checkout. With it, only standalone direct child clones of the same GitHub project under the approved parent qualify. The hook rejects ambiguous roots, nested projects, linked or mismatched origins and a verifier inside the clone directory. A checkout-specific restriction takes precedence. A different project never inherits this approval. Existing accounts, personal settings and permissions are never inferred from a GitHub file.

Install the trusted app hooks once. Run `acs-connect --app codex --check` from the checkout root for a read-only enrollment check. The check cannot prove the app ran its hooks, that a claim succeeded or that GitHub accepted a push. A teammate who only reads reviews can use the ordinary workspace without this writing setup.

Every automatic task rechecks the approved scope and current role. Changes to the shared file list, verifier, assignment policy or required sources pause the workflow. GitHub can update the review wording without enlarging file access. The permitted source names are `issue`, `project_goal`, `pcm_current`, `decisions`, `affected_tasks`, `studio_kit` and `editorial`. A required decision needs actual decision text. A design brief needs usable guidance. An editorial brief needs both facts and sources.

## Set up the original local profile

1. Use a dedicated checkout with a matching GitHub fetch and push origin. Sign into ACS and the GitHub CLI with the intended account. The project must be private and active. The ACS session must have current access to the project.
2. Choose the exact editable files and a trusted Python verifier outside the checkout. Record the verifier's SHA-256 digest, for example with `shasum -a 256 /absolute/path/check_stations.py`. The verifier runs with isolated Python in the checkout and must leave the work unchanged.
3. Put one entry per authorized checkout in `~/.config/acs/review.json`. Use its absolute, resolved path. Keep the file outside the project, owned by the current account and private to it. The example below uses fictional values and a placeholder digest.
4. Configure the coding app once with its hook fragment. For example, `acs-review-hook --hooks codex` prints the fragment for Codex. The command does not install anything or grant tool permissions.

```json
[
  {
    "root": "/home/alex/work/map-review",
    "org": "demo",
    "repo": "lab/map",
    "github_user": "alex",
    "apps": ["codex", "claude"],
    "branch_prefixes": ["codex/", "review/"],
    "files": ["src/stations.py", "tests/test_stations.py"],
    "verifier": "/home/alex/checks/check_stations.py",
    "verifier_sha256": "replace-with-the-verifier-digest",
    "check": "Station search",
    "evidence": "The approved station search tests passed.",
    "before": "Riders could miss a station when searching by name.",
    "question": "Can you find the station you expected?",
    "assumption": "Riders search using different spellings.",
    "unchanged": "The station list stays the same."
  }
]
```

Use lowercase identifiers for the organization, repository and GitHub account. Each prefix is one alphanumeric segment ending in a slash. Each file is an exact, visible relative path. Every listed file must exist by verification time, and the check must support the stated evidence. Keep the profile's review wording accurate across its approved work. An existing plan with an explicit `branch` keeps its pinned task details.

Optional `pictures` entries are pairs of before and after PNG paths from the file list. Screen changes require distinct evidence and a fresh after picture. A `decision_file` names an approved Markdown file for a pending decision. A `require` array can name additional startup sources that must be available.

## Begin on the default branch

With `"auto_start": "assigned"` in the local profile, a teammate can open a clean, current copy of the private project's default branch and type “Make the weekly visits chart easier to read.” No issue number or ACS command is needed if GitHub shows just one eligible assignment. The issue must be open, have an open native parent and have no children of its own. If several assigned tasks qualify, one local reference such as `#12` can identify the intended one. Missing or ambiguous assignments pause the turn.

With `"auto_start": "single-open"`, a project can also use a sole unassigned child when the account has no eligible assignments. Even an explicit issue number cannot pick one of several unassigned children. Both modes check the signed-in account and current project rights. Omitting `auto_start` keeps the existing numbered branch workflow.

At startup the hook reads the issue and project context. An answer without a tool call leaves the default branch untouched. The first editing or shell tool triggers a fresh check and a shared ACS claim. If the first permitted prefix is `codex/`, a new task uses a branch like `codex/12-work`. Nothing is pushed to the default branch.

If a teammate released a draft, the hook verifies the GitHub author, issue receipt, exact commit, review state and approved files. In an editing session, the first recognized local read can claim and fetch that draft so the app sees the prior change. A plan-only session cannot perform this switch. An unrelated open draft, a changed review, an unverified release, a dirty checkout or a conflicting branch stops the switch. The hook never resets a branch or overwrites ignored files.

If a push fails, keep the same session and review branch for the retry. Returning to the default branch cannot discard an unfinished delivery. A machine failure before a push can still lose local work.

## Save progress during a long task

With `"checkpoints": true` in the approved scope, a coding app can update the team's draft while the person is still working. This setting changes when files can leave the machine. It must be part of the reviewed enrollment and the server must support the `checkpoint` action. Existing enrollments keep their end-of-turn behavior. The generated app fragment includes a fourth event after a tool finishes. Older three-event installations only deliver at the end. DeepSeek Harness uses its headless launcher and verified tool groups instead.

Each new, verified edit can produce a commit, a PCM checkpoint, a push, a draft update and issue receipts. The approved check must represent work that is ready to share. A missing file, missing fresh screen evidence or a failing check keeps the change local. ACS checks the decision file separately and only queues a note when that file changes. A checkpoint advances the shared revision without making the issue available to another writer. The last verified draft survives a crash. The unfinished work after it may be lost. At the end, an unchanged checkout releases the claim without a second delivery.

## Share review wording with a new collaborator

A project can keep its review wording on the protected default branch of its private GitHub repository. Each collaborator keeps their own local enrollment. They can pick up the shared wording without copying a teammate's account, paths, app permissions or verifier.

The shared file is `.github/acs-review.json`. It contains just the three matching identifiers and six short text fields shown below. The check name is a label for the result of the local verifier. The project owner should keep the evidence statement accurate for the pinned verifier.

```json
{
  "org": "demo",
  "repo": "lab/map",
  "verifier_sha256": "replace-with-the-verifier-digest",
  "check": "Station search",
  "evidence": "The approved station search tests passed.",
  "before": "Riders could miss a station when searching by name.",
  "question": "Can you find the station you expected?",
  "assumption": "Riders search using different spellings.",
  "unchanged": "The station list stays the same."
}
```

To opt in, the collaborator sets `"portable_template": true` in their own local profile and omits the six text fields. This example uses a different checkout and a narrower scope than the first profile.

```json
[
  {
    "root": "/home/sam/checkouts/map",
    "org": "demo",
    "repo": "lab/map",
    "github_user": "sam",
    "apps": ["codex"],
    "branch_prefixes": ["codex/"],
    "files": ["src/stations.py"],
    "verifier": "/home/sam/checks/check_stations.py",
    "verifier_sha256": "replace-with-the-verifier-digest",
    "portable_template": true
  }
]
```

The hook uses authenticated GitHub reads to confirm the private repository, account and protected default branch. It requests the file at that branch's exact commit. It ignores checkout files and issue-branch copies. The organization, repository and verifier digest must match the local profile. The verifier itself must already exist on the collaborator's machine.

The hook accepts a UTF-8 JSON file up to 32 KiB. Each text field allows up to 500 characters of plain, single-line wording. Links, markup, duplicate keys, commands as settings, and any additional fields cause the hook to pause. A missing file or unconfirmed protection also pauses review. All file and branch permissions, app and account choices, pictures, decision paths and required sources remain local. Existing profiles without this option make no template requests.

## How the hook chooses the task

The branch name after the prefix starts with the issue number or a lowercase label and number, such as `12-stations` or `issue-12-stations`. The hook checks the authenticated GitHub account, project, open leaf issue, open native parent and complete list of that parent's children. A text reference to a parent in an issue body cannot establish a link.

Child numbers are sorted numerically, including closed issues. A teammate can close or reopen a sibling while you work without changing your position or interrupting delivery. The checkpoint points to the parent issue for the current list of remaining work. Closing the active task or its parent still stops review.

Only a short, plain issue title can appear as a quoted label in the summary. Otherwise the summary uses the issue number. Issue content cannot change the verifier, check, paths, branch policy or permissions.

The plan is resolved again at each hook event. A changed plan pauses existing work. After checks pass, the review hook can commit approved files and a checkpoint, push the review branch, create or update a draft pull request, and write handoff receipts. Owner approval, merge and deployment remain separate. See [portable work](PORTABLE_WORK.md) for the full lifecycle.

Run `python -m unittest scripts.test_review_plan scripts.test_review_hook scripts.test_assignment scripts.test_checkout_start scripts.test_enrollment scripts.test_connect_project scripts.test_checkpoint` from the stack root to exercise disposable Git checkouts and mock GitHub responses.
