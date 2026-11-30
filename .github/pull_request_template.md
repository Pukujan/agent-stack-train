<!-- The plain card. Above the table, write one or two sentences a person who never reads code can follow: what was wrong for them, and what is different now. Keep the sentence above every heading; `continuity pr-check` fails a description that opens with a heading, a table or an issue reference. The card's rows are checked too, as warnings only. -->

| | |
| --- | --- |
| **Opened by** | your GitHub login, then owner, collaborator or community |
| **Written by** | a person, or an agent for a person: name the model and the tool |
| **Proven** | what you ran or looked at and saw work |
| **Assumed** | what you believe but did not check |
| **Not done** | what this leaves for later, or nothing |
| **Feedback wanted** | the one kind of feedback you want |
| **Answers** | Closes #N or Refs #N |

<!-- When a GitHub issue reference appears in a pull-request description or commit message, use a supported issue-closing keyword only when merging should complete that issue. GitHub treats `close`, `closes`, `closed`, `fix`, `fixes`, `fixed`, `resolve`, `resolves`, and `resolved` followed by an issue reference as a close directive; negation does not cancel it. For progress-only work, link with `Refs #<number>` or the GitHub sidebar. After each merge, verify the live issue state before changing task status. See [GitHub's issue-linking rules](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/linking-a-pull-request-to-an-issue). The pull request that finishes a leaf issue says `Closes #<number>`; `Refs #<number>` is for partial progress. -->

## Human outcome

What changed for the person or project?

## Before and after

**Before:** what happened, step by step. **After:** what happens now.

<!-- Show the change; its size decides how much, never whether. `continuity pr-check` warns when nothing here shows it.
- Tiny fix: a cropped before-and-after screenshot, the old and new text in a ```diff block, or a small table: what you do | before | now.
- A screen changes: real screenshots from the running app, before and now. The pr-assets workflow can take and post them.
- A new flow: screenshots or a short recording, plus a mermaid diagram of the steps.
- Data handling: a mermaid diagram of where the data goes, plus a table from a test run.
- Numbers: a before-and-after table or a chart.
Mermaid and tables need no storage. Never drag a file into a private repository's pull request: GitHub gives it a link anyone can open. -->

When the flow has 4 or more steps or 2 or more branches, add a mermaid diagram inside `<details>` next to this text: `graph TD`, at most 8 nodes, labels of 6 words or fewer.

## Change and scope

Summarize the change and important boundaries.

## What stays unchanged

Name the behavior, files, or ownership that stay unchanged, so reviewers can see the blast radius without reading the diff first.

## Verification

List focused commands and observed results. Link the CI run; do not paste full logs.

<!-- Let your tools write the receipt: `continuity verify-receipt run --name "unit tests" --ci-check "<CI check name>" -- <command>` for each check, then paste `continuity verify-receipt render`. CI compares it with its own results for the same commit. -->

<details>
<summary>Stack bookkeeping</summary>

## Evidence and provenance (when relevant)

- Task ID and leaf owning issue, parent ancestry and dependencies (or explicitly none):
- Starting revision, inputs, or source:
- Direct citations or reproducible artifact:
- What remains unknown:

Reproduction details or extended technical notes (only when useful): add exact commands, configuration, inputs, results, and limitations here when they are needed to verify the claim.

## Continuity closeout

- Docs/task/checkpoint/catalog/index synchronized before push; as-of status and source issue revision:
- Request ID / exact pushed SHA / leaf receipt and parent update:
- Required CI on exact candidate / mandatory auto-merge / verified merge and live issue status:
- Issue references: use `Refs #<number>` unless merging should close the issue; verify live issue status after merge.
- One next action or explicit completion:

This template records context; it does not automatically synchronize this pull request with issues or checkpoints.

</details>

<!-- pcm:github-progression:start -->
## GitHub-owned progression

GitHub Issues are required for PCM-governed project work and own task scope, acceptance, priority, ownership, dependencies, lifecycle and durable project progression. Merged default-branch history owns accepted code and normative/domain documents; PR checks and merge records own delivery facts. Checked-in PROJECT/CURRENT/TASK/checkpoint/handoff documents are mandatory versioned projections for task state, not a parallel authority. Local files, registries, context packs and chat are ephemeral execution aids. Domain-document ownership stays with the target project.

Every issue progress update MUST link the leaf child issue that owns the work, its parent ancestry and dependencies (or explicitly none). A top-level deliverable identifies itself as the leaf and says parent: none. Create one child per independently deliverable scope, never one per comment. Record task ID, primary writer and branch on the issue before creating its repository projection. Re-read live issues and relevant source revisions before resuming; the issue verifier checks identity/status, not semantic agreement.

Authorized owner/user direction can revise intent: record it on the owning GitHub issue with a correction/supersession link before dependent work. It cannot alter observed CI/merge facts or waive required gates. Stale projections yield to their field's authority. If direction, ownership or evidence conflicts remain unresolved, pause affected work and record uncertainty; continue independent safe work. One primary writer owns each task branch/checkpoint stream. Coordinate shared-document edits through linked issues/PRs, re-read the current base and reconcile concurrent changes; never force-push or overwrite another writer. Issue prose is not an atomic lock.

Label observed results, repository/external evidence, agent reports and inference separately. Preserve contradictory evidence with source/revision and mark conclusions disputed or unknown until resolved. Append correction/supersession evidence; never rewrite checkpoint history. An upstream correction MUST identify affected descendants and assumptions on their issues; pause, re-plan and revalidate dependent work before resuming. Follow explicit parent/dependency links within the affected scope; cycles or unknown lineage block affected claims. No graph database, local canonical ledger or autonomous polling agent is required.

Before every push, synchronize relevant docs and task/checkpoint projections, CURRENT/HANDOFF when affected, and reviewed catalog/generated index. Record leaf/parent/dependency links, source issue/comment revision, as-of status, evidence, blockers and next action. Commit product/docs first; `continuity checkpoint` then commits and synchronously pushes the checkpoint with a stable request ID. Push at every stop, but open the pull request when the work is done or the branch reaches the cadence limit (`.coord/cadence.json`; by default 10 commits, 400 changed lines or 24 hours), not at every stop; never poll GitHub more often than its `min_poll_seconds` (default 60). Publish a leaf issue receipt keyed by request ID and exact pushed SHA, linking changed docs/checkpoint, PR, tests and pending gates, when the pull request opens, at a handoff or block, and once after the merge, not after every push; each receipt names every request ID and pushed SHA since the previous one, so every push stays traceable; add the linked parent progression update with the merge receipt. Put small steps on the leaf issue's checklist; file a sub-issue only for a piece with its own pull request. Retry a missing receipt without another checkpoint/push; inspect for the same key before posting. --receipt-repo and --receipt-issue are opt-in and still require a proven lookup; omit them and the receipt stays manual. Automatic issue-comment synchronization is not implemented; issue #67 is CLOSED (owner freeze decision 2026-09-25) and its unmet guaranteed-completion acceptance transferred to #110.

Required CI and GitHub auto-merge are mandatory. Where a repository turns GitHub auto-merge off (its `allow_auto_merge` setting), it merges by hand: leave the pull request open, ready and passing, and do not call the work delivered until it merges. Arm auto-merge only on a pull request opened by the owner or a trusted collaborator (the repository's admins, and logins in its `AUTO_MERGE_AUTHORS` variable); anyone else's, a fork's included, waits for the owner's review. Arm auto-merge only after the increment's final push: a later push races the merge window and strands outside accepted history. Verify protection, required reviews/checks on the exact current-base or merge-queue candidate, and auto-merge; missing, failed, skipped, stale or unverified gates fail closed: no completion or cleanup. After CI/merge, the merge receipt carries the exact check results, PR/merge SHA and live issue status and links the parent update; fetch and verify accepted history. Reconcile material doc/status corrections in a new synchronized increment. Receipt-only transitions need no recursive doc commit: docs retain an explicit as-of/pending state and point to the live issue. Never label local-only or merely pushed work delivered. Preserve unsafe resources and keep incomplete issues open.

On a host other than GitHub (GitLab, Gitea or Forgejo, a plain Git server) or without a signed-in `gh`, issue verification, receipts and verified worktree cleanup do not run: continuity keeps Git-only durability (checkpoint commits pushed to origin), a human records scope and progress on that host by hand, and `continuity preflight --root <root>` prints which duties the host carries. SPEC section 8.3 names the four operations a host adapter must provide; only the GitHub adapter exists.
<!-- pcm:github-progression:end -->
<!-- pcm:issue-log-format:start -->
## Issue log format (issue-log-format 1.3.0)

<!-- pcm:policy {"id":"issue-log-format","policy_version":"1.3.0","protocol_version":"0.1.0-draft"} -->

**The issue-log shape is OIO's.** The canonical shape — required fields, lifecycle status, typed relations, and filer provenance — is defined by Observational Issue Ops ([`oio/` in `Pukujan/agent-stack-train`](https://github.com/Pukujan/agent-stack-train/tree/main/oio)): [`ontology/ISSUE_LOG_ONTOLOGY.md`](https://github.com/Pukujan/agent-stack-train/blob/main/oio/ontology/ISSUE_LOG_ONTOLOGY.md) is the semantic definition and [`.github/ISSUE_TEMPLATE/observational-issue.yml`](https://github.com/Pukujan/agent-stack-train/blob/main/oio/.github/ISSUE_TEMPLATE/observational-issue.yml) is the intake form. PCM does not define a competing form; fill OIO's shape and apply the writing rules below. **PCM owns the writing:** plain language, claim-first evidence, no unexplained acronym or bare identifier on first use, diagrams (mermaid), the reader-first pull-request shape, checkpoint and CURRENT projections, and the closing-keyword rule. **What an investigation record must say** (incidents, failures, research, design issues whose cause is not yet proven): numbered symptoms, each with a bold short name and one observable sentence; hypotheses with **Status** (unverified / confirmed / refuted / inconclusive), **Would confirm**, **Would refute**, and **Experiment**; evidence with provenance that names the hypothesis it supports or undercuts, plus a **Counter-signal** when one exists; an honest caveat; problems kept separate from gaps; and a **Proposal** labelled *(proposal)* that says none of it exists unless named as existing. That is guidance on what the record must say, not a second form schema. **Pull requests open reader-first:** problem and consequence, what changes, how to verify, and what stays unchanged; lineage links; evidence and one next action; long logs collapsed or linked; progress-only references use `Refs #<number>`, and a native closing keyword (`Closes`/`Fixes`/`Resolves #<number>`) only when the merge should resolve the issue. **Diagrams (mermaid):** when a record describes a flow with 4+ ordered steps or 2+ branches, add a fenced mermaid diagram *and* keep an adjacent text list or table so the record survives render failure; default to `graph TD` (vertical) because wide `LR` flows shrink to illegible strips on phones — reserve `LR` for 4 or fewer short nodes; cap 8 nodes and 6-word labels; wrap diagrams that may exceed the container width inside `<details>` (GitHub mounts the renderer lazily on expand); preview the rendered diagram before publishing (broken syntax shows a visible parse error) and never cite renderer URLs as standalone sources. **Readability rules:** the explain-the-reference rule is owned by Content Generation Modules, the single source for issue-log prose voice; read [CGM `docs/NARRATIVE_AUTHORITY.md` Rule 2](https://github.com/Pukujan/agent-stack-train/blob/main/cgm/docs/NARRATIVE_AUTHORITY.md#rule-2-explain-the-reference-before-it-carries-weight) rather than a copy here. Write evidence as the claim first, numbers as support (“nothing this change could break failed (263 tests, same six machine-environment failures as before)”), never bare counts; no unexplained acronym or bare identifier on first use in any tier; PR openings and checkpoint Completed/Next lines start with one problem sentence a newcomer can follow; the rule set applies to CURRENT projections and checkpoint entries exactly as to issue logs. No private absolute paths or secrets; link rather than paste long logs. See `docs/ISSUE_LOG_FORMAT.md` for the full format, exemplar, and examples.
<!-- pcm:issue-log-format:end -->
