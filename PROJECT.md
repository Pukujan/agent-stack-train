# Agent Stack — Project Contract

## Main goal

Maximize what humans and AI agents can build together — keeping AI's full speed while making sure every agent across every person, tool, and device shares the same live goal, with human understanding and collaboration built into the loop.

This repository is a **tool-agnostic human-and-AI collaboration and agent governance layer** (with lightweight coordination) so an owner, senior engineers, junior builders, and non-technical domain experts — each working with different AI assistants in different ways — can understand, trust, and build together on the same project. It is not red tape to slow AI or humans down, and it is not a heavy orchestrator trying to replace coding platforms:

- **PCM** sends every change through a pull request with required checks, plain summary cards, tool-written check receipts, and visual proof, and leaves a record the next session can start from.
- **CGM** sets how anything a person reads on GitHub gets written.
- **OIO** gives problems one issue-log shape, groups work under goals and milestones, and closes an issue when the pull request that fixes it merges.
- **ACS** installs all of it into a project, and lets several agents share one repository without colliding.

This repository holds the four together and ships them as one version, so a change to one component never again needs a pin bump in three others.

## Core operating principles

- **Speed through alignment, not bureaucracy:** Governance exists to eliminate wasted speed — agents acting on stale decisions, colliding on the same work, or flooding reviewers with unreadable changes. Automate bookkeeping behind the scenes, warn before blocking, and cut any ceremony that does not pay for itself.
- **Built for mixed skill levels and mixed AI tools:** People at every technical level work with AI differently. Plain-language cards, visual proof, clear failure explanations, and role-scoped handovers make work intelligible across skill levels; the rules sit above any single coding harness or model.
- **Cloud and GitHub are authoritative; local machines stay lean and disposable:** Work spans multiple devices, harnesses, and agents, so nothing important should live only locally. Every finished task lands on GitHub; rebuildable local state (finished worktrees, throwaway clones, scratch logs) should be cleaned up automatically after push. Prefer strict enforcement on GitHub plus a simple tool-agnostic local sweeper over fragile per-tool local hooks.
- **GitHub holds the record; Octo holds the cleanly separated meaning search, graph, and evidence ledger:** Issue logs and pull requests are the permanent ground truth, while Octo finds related decisions by meaning, traces ripple effects across a dependency graph, and tracks epistemic status (current vs. superseded, proven vs. assumed). Inside a shared project workspace, **project development memory and its graph** stay strictly separated from **operations**, **app storage**, **end-user data**, and **secrets** — both for safety and so coding searches stay sharp and unpolluted.
- **Studio-wide governance boundaries and end-to-end data loop:** See [`docs/STUDIO_GOVERNANCE_AND_PIPELINE.md`](docs/STUDIO_GOVERNANCE_AND_PIPELINE.md) for how **Octo**, **ACS Stack Train**, **Studio Kit**, **Command Center**, and owner-only **Server Management** divide ownership across local, CLI/MCP, hosted cloud, and GitHub surfaces, and [`docs/COLLABORATOR_START_HERE.md`](docs/COLLABORATOR_START_HERE.md) for the 5-minute collaborator setup guide.

## Why

PCM, CGM, ACS and OIO always had to move together, but each lived in its own repository and pinned the other three. Between 2026-09-30 and 2026-10-30, 73 of the 130 pull requests merged in those repositories only moved versions, and the certified train could still not be installed because ACS pinned older PCM and CGM commits than the train certified (#20). One repository cannot have that mismatch.

The release train came first: versions got their own repository so that no component certified its own siblings. That rule still holds inside one repository. The version record lives at the root ([`stack-releases.json`](stack-releases.json)), and no component folder restates another's version.

## What is shipped vs. where the stack is heading

The consolidation into one repository is complete, and the stack is expanding from basic guardrails into a full collaboration, review, and memory system across five active tracks:

### 1. Plain, visual, verifiable pull requests
- **Goal:** Every pull request can be judged from its first screen — who opened it and in what role, whether a person or an AI model wrote it, what is proven vs. assumed vs. not done, tool-written check receipts verified against CI, and visual before-and-after proof when screens or user flows change ([`#134`](https://github.com/Pukujan/agent-stack-train/issues/134)).
- **On `main` (warning-only, not yet certified in a release):** Pull requests open with a plain summary card, `continuity verify-receipt` records checks for CI comparison, visuals are expected by default with safe two-step screenshot publishing, and `pr-review` posts plain-English warnings when a pull request overclaims, drifts into unrelated files, or shows nothing ([`#136`](https://github.com/Pukujan/agent-stack-train/pull/136); see [`pcm/docs/PLAIN_PULL_REQUESTS.md`](pcm/docs/PLAIN_PULL_REQUESTS.md)).
- **Still open:** Structured commit provenance trailers, plain-English explanations when automated checks fail, installer wiring for adopters' workflows, and certifying a release so adopters receive these checks.

### 2. Grouped issue logs, milestones, and project boards
- **Goal:** Replace flat piles of unlinked issues with visible goals so anyone — person or agent — can answer "what is left for this goal?" without reading every issue ([`#137`](https://github.com/Pukujan/agent-stack-train/issues/137), [`#49`](https://github.com/Pukujan/agent-stack-train/issues/49)).
- **Still open:** Defining milestones as visible outcomes with target dates (per adopter, not stack releases), building one filing tool that creates a parent issue and its sub-issues together with native GitHub sub-issue links and project board placement, closing sub-issues and rolling up parents automatically across every adopter, and warning when work is filed outside a milestone or parent.

### 3. Mixed-level human-and-agent collaboration and task handovers
- **Goal:** Let senior engineers, junior contributors, and non-technical domain experts collaborate with their own AI agents on the same repository without losing trust or drowning the owner in review work ([`#134`](https://github.com/Pukujan/agent-stack-train/issues/134), [`#138`](https://github.com/Pukujan/agent-stack-train/issues/138)).
- **Still open:** One standing log issue per contributor, non-binding proposals scoped to role-based priority ranges, clearer task handovers that spell out what is theirs to build vs. propose vs. escalate to the owner, plain-English explanations when checks fail so non-technical collaborators aren't locked out, and contributor timelines with weekly summary reports.

### 4. Measured memory optimization and Octo shared workspace
- **Goal:** Stop agents from loading oversized, stale history files and acting on superseded decisions — keeping GitHub as the source of truth while using Octo as the shared search, graph, proof, and epistemic-ledger workspace ([`#52`](https://github.com/Pukujan/agent-stack-train/issues/52), [`#64`](https://github.com/Pukujan/agent-stack-train/issues/64), [`#138`](https://github.com/Pukujan/agent-stack-train/issues/138); paired with [`octo-database#114`](https://github.com/pukujan-lab-2/octo-database/issues/114), and specified in [`docs/HOSTED_MCP_ARCHITECTURE.md`](docs/HOSTED_MCP_ARCHITECTURE.md)).
- **Done:** Automatic sync of merged memory files from `main` to Octo ([`#60`](https://github.com/Pukujan/agent-stack-train/issues/60)), plus the startup-budget auditor ([`scripts/audit_startup_budget.py`](scripts/audit_startup_budget.py)) measuring `CURRENT.md`, `AGENTS.md` + `CLAUDE.md`, and flat `tasks/` bloat across adopters.
- **Still open:** Moving from copied per-repo rule files to the 6-tool hosted Agent Stack MCP + thin local CLI architecture ([`docs/HOSTED_MCP_ARCHITECTURE.md`](docs/HOSTED_MCP_ARCHITECTURE.md)), measuring startup token cost and stale-decision failures in Phoenix traces before changing defaults; replacing giant startup files with small task-scoped context packs; storing visual proof, hashes, and decisions in Octo for meaning search, dependency-graph traversal, and current-vs.-superseded tracking (with GitHub links so Octo can always be verified and rebuilt from Git); notifying open tasks when a merged pull request supersedes a decision; and pairing with Octo-side area separation (keeping project development memory and its graph cleanly separated from operations, app storage, end-user data, and secrets) plus per-task agent keys.

### 5. Disposable local hygiene and retirement cleanup
- **Goal:** Keep local machines lean and disposable once work is on GitHub, and finish retiring the pre-consolidation repositories ([`#135`](https://github.com/Pukujan/agent-stack-train/issues/135), [`#21`](https://github.com/Pukujan/agent-stack-train/issues/21)).
- **Still open:** Tool-agnostic automatic cleanup of finished worktrees and local scratch cache copies once safely pushed to GitHub (never touching active or unsaved work), moving remaining adopters onto the one-checkout stack, transferring remaining open issues from the four frozen component repositories, and archiving (never deleting) those four repositories.

## Scope

- `pcm/`, `cgm/`, `acs/`, `oio/`: the four components, each with its own history, tasks and tests.
- `stack-releases.json`: the certified version record adopters read. It certifies the whole stack as `agent-stack-train`, and still lists each component for adopters installed before the move.
- `stack-manifest.schema.json` and `scripts/check_manifest.py`: the shape of an adopter's pins and the check that proves they agree with the train.
- `.github/workflows/ci.yml`: one required `gates` check over every component.

## Non-goals

- **Does not own any adopter's product code, issues, or releases.**
- **Does not try to replace vendor AI orchestrators or slow teams down with manual ceremony.**
- **Does not change what each component does.** The move changes where code lives, not how it behaves.
- **Does not delete history.** The old repositories are archived after the combined release transition, never deleted; adopters' pinned commits exist only there.

## Definition of success

- One pull request can change any component, one `gates` check proves the whole stack works, one commit installs it, and [`stack-releases.json`](stack-releases.json) is the single version record every document points at rather than restating.
- Mixed-level teams (technical and non-technical) and mixed AI tools move faster together because everyone shares the same live goal and can judge any pull request from its first screen — seeing who did it, what was verified, and what changed visually — without reading code or raw CI logs.
- Work groups cleanly under milestones and parent goals, local machines stay lean once work is pushed to GitHub, and agents start each task with small, current, unpolluted development context retrieved by meaning and graph.
