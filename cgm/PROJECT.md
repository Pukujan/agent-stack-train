# Content Generation Modules — Project Contract

## Main goal

Hold **one versioned contract for GitHub engineering prose**, so that pull requests, issue logs, verification receipts, commit summaries, and repository records are easy for any person—technical or non-technical—to read, verify, and act on without guessing.

## Why

**Technical completeness does not automatically create understanding.** A repository can have working code, careful tests, and valuable research while its pull requests and issue logs still leave reviewers reverse-engineering what changed, why it matters, what was proven, and what stays unchanged.

That failure is the reason this component exists. CGM gives GitHub contributors and AI assistants one plain-language standard, reader-first pull-request and issue-log rules, a routing contract, and deterministic checks.

## What this project is

A **reusable, versioned GitHub narrative contract** — seven modules, writing routing, readability guides, and deterministic checks — inside `Pukujan/agent-stack-train`. CGM owns how engineering work communicates on GitHub; each target repository still owns its own product facts and evidence, while **Studio Kit** (`pukujan-lab-2/studio-kit`) owns product design, brand identity, and creative media, and **Command Center** (`pukujan-lab-2/command-center`) owns public stories, marketing, and live website publishing. See [`../docs/STUDIO_GOVERNANCE_AND_PIPELINE.md`](../docs/STUDIO_GOVERNANCE_AND_PIPELINE.md).

When the evidence is missing, the output must say so. A citation proves traceability, not truth.

## Scope

- Seven module entry points under `modules/` — brand/voice alignment for repo docs, content context, writing direction, human-sounding writing (**hsw**), human-output naming (**hon**), visual direction for GitHub diagrams/screenshots, and asset guidance.
- The writing router: which module a GitHub writing surface must load before drafting (`docs/WRITING_ROUTING.md`, `docs/writing-routing.json`).
- Human-output rules for issue logs, pull requests, receipts, and commit prose (`docs/NARRATIVE_AUTHORITY.md`).
- Deterministic checks — the validator and verify scripts (`scripts/validate_content_system.py`, `scripts/verify_hsw_applied.py`, `scripts/verify_adopter_content.py`).

## Non-goals

- **Does not own product UI design, brand systems, or rich media production.** Those belong to **Studio Kit** (`pukujan-lab-2/studio-kit`).
- **Does not own public product websites, blog posts, event recaps, marketing copy, or HTML demos.** Public editorial publishing lives in **Command Center** (`pukujan-lab-2/command-center`), and legacy HTML-demo rules were retired.
- **Does not define product facts.** Claims, audience, and evidence belong in the target repository.
- **Does not own issue governance.** The observational-issue form and triage live in `oio/` inside `Pukujan/agent-stack-train`.
- **Does not own execution continuity or hosting.** Checkpoints and PR gates live in `pcm/`; server deployment belongs exclusively to owner-only **Server Management** (`pukujan-lab-2/server-management`).
- **Does not approve, push, or merge an adopter's pull request.** A validator pass is not merge readiness.

## How CGM separates from the rest of the stack

| Layer | Component / Repository | Owns |
| --- | --- | --- |
| Ticket logging | `oio/` (in `agent-stack-train`) | Observational issue form, filer stamp, triage, and close-on-merge automation. |
| Execution coordination | `acs/` (in `agent-stack-train`) | Cross-harness guardrails, shared seats/claims, and installer. |
| Continuity & visual PR gates | `pcm/` (in `agent-stack-train`) | Tasks, checkpoints, verification receipts, plain PR summary card checks, and `continuity` CLI. |
| **GitHub prose & readability** | **`cgm/` (this folder)** | **GitHub writing routing, human-sounding PR/issue prose, naming, and visual diagram guidance.** |
| Product design & creative craft | `pukujan-lab-2/studio-kit` | UX design rules, brand tokens, learning-content rules, and creative media (videos, carousels). |
| Public stories & websites | `pukujan-lab-2/command-center` | Fact ingestion, Story Packs, brand-voice articles/recaps, consent profiles, and site feeds. |

## Definition of success

- Any contributor or AI assistant—across Codex, Antigravity, Claude, or Cursor—writes GitHub pull requests, issue logs, and receipts in plain, verifiable language that non-specialists can judge quickly.
- Every important claim cites a verifiable source or test receipt and clearly states what remains assumed or unverified.
- Deterministic checks validate the GitHub narrative contract without overlapping product design (**Studio Kit**) or public marketing (**Command Center**).
