# Plain pull requests

A person who never reads code should be able to judge a pull request from its first screen: what changed for them, who sent it, whether a person or an agent wrote it, what was proven, and what it looks like. A weak agent can also open a pull request against the wrong issue, call a feature a fix, or say it did work its diff does not contain. This page covers the first piece of [#134](https://github.com/Pukujan/agent-stack-train/issues/134): the plain card, a picture on every pull request, pictures stored in the repository itself, a check of the pull request against its issue, and a check of the author's claimed test results against CI's own.

**Everything here is a warning.** Nothing fails a check or blocks a merge. The checks comment and report; a person decides.

## What the author writes

The pull-request template opens with the card. Above its table goes one or two sentences on what was wrong for a person and what is different now.

| Line | What goes there |
| --- | --- |
| Opened by | the GitHub login, then owner, collaborator or community |
| Written by | a person, or an agent for a person, with the model and the tool |
| Proven | what was run or looked at and seen to work |
| Assumed | what the author believes but did not check |
| Not done | what is left for later, or nothing |
| Feedback wanted | the one kind of feedback the author wants |
| Answers | `Closes #N`, or `Refs #N` for partial work |

Then something that shows the change. The size of the change decides how much, never whether:

| The change | Show |
| --- | --- |
| A tiny fix | a cropped before-and-after screenshot, the old and new text in a `diff` block, or a small table: what you do, before, now |
| A screen changes | real screenshots from the running app, before and now |
| A new flow | screenshots or a short recording, plus a mermaid diagram of the steps |
| Data handling | a mermaid diagram of where the data goes, plus a table from a test run |
| Numbers | a before-and-after table or a chart |

Mermaid diagrams and markdown tables need no storage. Stack bookkeeping (evidence, request IDs, closeout) goes at the bottom, inside the folded "Stack bookkeeping" block.

Never drag a file into a private repository's pull request. GitHub gives the upload an address anyone can open without signing in.

## The verification receipt

The author's agent records each check it runs, and pastes the block it renders into the description:

```bash
continuity verify-receipt run --name "unit tests" --ci-check "test" -- npm test
continuity verify-receipt render
```

The receipt holds the commit, and for each check its name, command, pass or fail, and the counts the test runner printed. CI compares it with its own run of the same commit. `--ci-check` names CI's check that runs the same thing; without it the names are matched loosely. A receipt can be edited by hand, so CI's result is always the judge; the receipt only says what to compare.

## What the checks say

| Warning | Means |
| --- | --- |
| no plain card, or a card line missing or unfilled | the card is not there, or still holds the template's prompt |
| the author is listed as a higher role than GitHub shows | treat the work as the lower role's |
| an agent wrote it but no model is named | name the model and the tool |
| nothing shows the change | add a picture, recording, diagram or table |
| files that draw a screen changed with no screenshot | add the screen before and now |
| a drag-and-drop upload in a private repository | anyone with the link can open it |
| the issue is a bug report, but the pull request calls itself a feature (or the reverse) | check it does what the issue asks |
| changed files share no words with the issue | they may belong to another change |
| the description names a file, a name or tests the diff does not have | the description claims work the change does not contain |
| the receipt was written on an older commit | its results describe an earlier version |
| the receipt says passed, CI's run failed | trust CI |
| checks are still pending | wait for the same review comment to update when CI finishes |
| a matching check was skipped or neutral | the author's result is still unconfirmed |
| the receipt names a check CI does not run | that result is the author's word only |
| a CI check failed that the receipt leaves out | ask why |
| the card says checks passed but there is no receipt | that is the author's word only |

When the issue has a `### Plain steps` list, the review copies it into the comment as a checklist for a person to try. When the adopter has a way to run the steps (below), the result of each step is shown with a screenshot instead.

The review comment goes on the pull request and is updated in place. A short note goes on each issue the pull request closes, one per commit, so the issue keeps a record of every attempt at it.

## What an adopter configures

### 1. The review (any repository)

Add a caller on the default branch. It needs no secrets and runs nothing from the pull request.
Use the exact name of your CI workflow below. Configure CI to run on pull requests
with `types: [opened, synchronize, reopened, edited]` so editing the description
also refreshes the review. Marking a draft ready by itself does not trigger those events.

```yaml
name: Plain pull-request review
on:
  workflow_run:
    workflows: [CI]          # the name of your CI workflow
    types: [requested, completed]
permissions:
  contents: read
  issues: write
  pull-requests: write
  checks: read
jobs:
  pr-review:
    if: github.event.workflow_run.event == 'pull_request'
    uses: Pukujan/agent-stack-train/.github/workflows/pr-review.yml@<stack-commit>
    with:
      stack_ref: <stack-commit>
      ignore_checks: |
        gates
```

Pin `<stack-commit>` to the certified commit in [`stack-releases.json`](../../stack-releases.json), as the close-on-merge callers do. `ignore_checks` leaves out checks that only repeat others' results, such as an aggregate gate.

GitHub [requests the review](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run)
when CI is requested and again when it finishes. A rerun only gets the final update.
The review looks up an open pull request by commit. If CI is never requested,
there is no automatic review. The comment never grants approval.

### 2. Pictures from your browser tests (apps with a screen)

The stack cannot know each app's tests, so the adopter names the commands. Two workflows split the work so no secret ever meets the pull request's code:

```mermaid
graph TD
  A[Pull request opened] --> B[Capture: run tests, no secrets]
  B --> C[Screenshots handed over as an artifact]
  C --> D{From a fork?}
  D -- no --> E[Publish: real pictures only]
  D -- yes --> F[Maintainer approves the run]
  F --> E
  E --> G[pr-assets branch, one comment]
```

1. The capture workflow runs on `pull_request`, with a read-only token and no secrets, because it runs the pull request's code. It runs your tests, which save screenshots into `$PR_VISUALS_DIR`, and hands that folder on.
2. The publish workflow runs on `workflow_run` when the capture finishes. It never runs the pull request's code. It keeps only real pictures (checked from their contents, at most 40 files of 5 MB), commits them to `pr-assets/<number>` in your repository under the commit's folder, and posts one comment that links them by commit-pinned addresses, so a picture never changes after it is posted.
3. Pull requests from forks are skipped until you set `publish_forks: true`. Before you do, create the `pr-assets-fork` environment (Settings, Environments) with required reviewers; each fork's pictures then wait for a maintainer to approve the run. GitHub creates a missing environment without any reviewers, so create it first.

```yaml
# .github/workflows/pr-visuals-capture.yml
name: PR visuals capture
on:
  pull_request:
permissions:
  contents: read
jobs:
  capture:
    uses: Pukujan/agent-stack-train/.github/workflows/pr-visuals-capture.yml@<stack-commit>
    with:
      stack_ref: <stack-commit>
      setup_command: npm ci && npx playwright install --with-deps chromium
      capture_command: npx playwright test e2e/screens.spec.ts
      # optional: runs the issue's plain steps from $PR_STEPS_FILE and writes $PR_VISUALS_DIR/verdict.json
      steps_command: node e2e/run-plain-steps.mjs
```

```yaml
# .github/workflows/pr-visuals-publish.yml
name: PR visuals publish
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
    uses: Pukujan/agent-stack-train/.github/workflows/pr-visuals-publish.yml@<stack-commit>
    with:
      stack_ref: <stack-commit>
```

Name before-and-after screenshots `before-<screen>.png` and `after-<screen>.png` and they are shown side by side. A `verdict.json` from the steps command is a list of `{"step", "result": "pass" | "fail" | "skip", "screenshot", "note"}`; the screenshot is a file name in the same folder.

`storage: octo-files` is reserved for a private-repository store. It is not built; until it is, private repositories use the branch, which only people with access to the repository can see.

## Safety

- Everything a contributor wrote (titles, descriptions, file names, steps, the receipt) is read as data. It is never run, and it is quoted as code in comments, so it cannot add links, pictures, markup or mentions.
- The `workflow_run` review checks out only the pinned stack. It reads the pull request through the GitHub API.
- The capture runs the pull request's code with no secrets; the publish runs no pull-request code.
- Files from a capture are checked from their contents; links, other file types and oversized files are left out and listed.

## Not built yet

Plain steps written into issues as a formal, owner-approved flow; reproducing reported bugs and labelling them; preview links per pull request; per-contributor logs and the weekly report; plain explanations of failed checks. See [#134](https://github.com/Pukujan/agent-stack-train/issues/134).
