# Studio Governance Boundaries & Full Data Pipeline

**Status:** Accepted architectural decision (2026-12-15), verified against the live repositories across `Pukujan` and `pukujan-lab-2`.

This document records the authoritative ownership boundaries, access surfaces, and end-to-end data loop across the studio's repositories so every collaborator and AI assistant operates from the same model.

---

## The Full Data Pipeline Loop

```mermaid
flowchart TD
    A["1. Retrieve from Octo - Logs, Evals and Ledger Data"]
    B["2. Humans plus AI Agents - Optional Studio Kit, Command Center or Server Mgmt"]
    C["3. ACS plus Octo Ledger Update - Visual Review, Receipts and Decisions"]
    D["4. GitHub Updated - Checks Pass, Approved Merge and Clean Laptop"]
    E["5. Server Management Pushes to Live App - Owner Only"]
    F["6. Live App Streams Real Data to Octo - Isolated App Workspace"]

    A -->|"Human Pulls and Files OIO"| B
    B --> C
    C --> D
    D --> E
    E --> F
    F -->|"Quiet Capture - Loop"| A
```

### How each stage works

1. **Retrieve from Octo (on-demand only):** Real app data, logs, evals, and user feedback are captured quietly into Octo; nothing triggers autonomous issue spam. When ready, a human sends an AI assistant to retrieve logs, evals, and decision-ledger context from Octo, decides what matters, and files an official OIO issue on GitHub before any work begins (immediately or later).
2. **Humans + Collaborators + AI Agents (+ Optional Pillars):** Any collaborator (at any skill level) works with their preferred AI assistant against the filed issue, pulling in optional studio pillars *only* when the task touches them:
   - **Studio Kit** *(optional)* — if the work involves product design, brand craft, creative media (videos, carousels, graphics), or Owlswift learning-content rules. This serves as the single design and creative pillar; portable design tooling such as the `design-os` prototype belongs under this unified design pillar rather than fragmenting into competing brand sources.
   - **Command Center** *(optional)* — if the work includes public storytelling, event recaps, marketing, consent-gated profiles, or publishing to public sites (`octo-site`, `nyc-map-site`, `design-bakery`, `owlswift`).
   - **Server Management** *(optional, **owner-only**)* — if the work touches cloud compute, Komodo deployments, Terraform provider policies, or host monitoring.
3. **ACS + Octo Ledger Update:** ACS Stack Train (`acs/`, `pcm/`, `cgm/`, `oio/`, and `stack_service/`) manages the engineering ledger inside Octo (`dev_memory` and `dev_decisions`)—so apps develop better using current decisions retrieved by meaning—while shaping the GitHub proposal with a plain summary card, tool-written check receipts, visual proof comments, and linked issues. **Octo stays untouched as a general workspace data platform:** no custom per-room lock machinery needs to be built inside Octo; each app's own pipeline organizes its tables, collections, namespaces, and workspaces using what Octo already provides.
4. **GitHub App Code & Data Models Updated:** Nobody pushes directly to protected `main`. App code and versioned database schemas/data models move through automated checks and wait for approval (owner or trusted collaborator per repository policy). Once merged, OIO closes completed issues, rolls up parent goals, and the thin local ACS helper safely wipes temporary local scratch and worktree folders *only after* GitHub confirms the work is safely saved.
5. **Server Management Pushes to Komodo (Test Servers or Main — Owner-Only):** Only the owner (via private network and personal admin keys, through Komodo and Terraform) deploys approved releases onto either test/staging servers or main production. Storefronts and product homepages (`octo-site`, `nyc-map-site`, `design-bakery`, `owlswift`) pull their own read-only published feeds from Command Center every minute onto local disk—holding **zero product or editorial write keys**—keeping each marketing storefront cleanly separated from its live app database (while client or standalone apps can run their own independent publishing flows).
6. **Live App Streams Real Data Back to Octo:** Running products (`nyc-map-agent`, `study-os-app`, `first-home-nyc`, `design-bakery`, `command-center`, and future ventures) store live customer and app data, files, search, analytics, traces, and feedback in their own isolated Octo app workspaces—quietly feeding the next human-pulled cycle.

---

## Repository Ownership & Boundaries

| Pillar & Supporting Repositories | Owns | Does Not Own / Key Boundary |
| --- | --- | --- |
| **Octo** (`pukujan-lab-2/octo-database`) | Shared data floor for apps and AI development: provisioned Postgres databases, hybrid text/multimodal search, ArcadeDB property graphs, bitemporal epistemic ledger, DuckLake analytics, file/media storage with encrypted cold backup, Phoenix traces/prompts/evals, Umami UX analytics, and the secret-hiding credential vault. | Stays untouched as a general workspace platform (no custom per-room lock layer inside Octo); each app's pipeline organizes its own tables, collections, namespaces, and workspaces using existing Octo primitives (plus separate disposable dev/test DB for Octo's own repo), and adopters never edit Octo's repo. |
| **ACS Stack Train** (`Pukujan/agent-stack-train`) + `agent-stack-holdouts` + `cross-repo-repairer` + `sessions-board` | Shared governance, cross-harness guardrails, plain visual PR reviews, verified check receipts, OIO issue tracking, managing the engineering ledger inside Octo (`dev_memory` / `dev_decisions`), thin disposable local cleanup, 6-tool hosted MCP service, cross-repo drift inspection, private owner-only holdout evals, and owner session visibility. | Does not own any adopter's product code or marketing voice (`cgm/` governs GitHub prose only); does not deploy servers or override owner authority. |
| **Studio Kit** (`pukujan-lab-2/studio-kit`) + `owlswift-ui` (+ unified portable design tooling such as `design-os`) | Optional UX and design rules, brand craft, rich media production (narrated videos, carousels, social graphics using Octo's vault), Owlswift UI components, and learning-content craft. | Duplicate website event-recap and editorial publishing rules belong in Command Center rather than creating competing editorial pipelines. |
| **Command Center** (`pukujan-lab-2/command-center`) + `octo-site` + `nyc-map-site` + `design-bakery` | Optional end-to-end editorial and publishing engine: fact ingestion, Story Packs, brand-voice drafting with lie-guardrails, local review/publish panel, consent-gated people/partner profiles, public site feeds, and optional social/newsletter distribution. | Saves drafts only until the owner explicitly publishes; open-source apps (`octo-database`, `nyc-map-agent`) never bundle this marketing layer. |
| **Server Management** (`pukujan-lab-2/server-management`) | **Owner-only** live infrastructure control plane: cloud server (`octo-vps`), Komodo container stacks, Terraform policies, local GPU model hosts, daily drift/security checks, and automated 3-day cleanup of finished scratch folders. | Never exposed in shared collaborator CLI/MCP surfaces; CI build/test gates live in GitHub Actions rather than here. |
| **Business Playbook** (`pukujan-lab-2/business-playbook`) | Owner sales, fixed-price offers, proposals, contracts, billing, and Octo-backed delivery pipeline. | Real client records live in Octo (`business-ops`), never committed to Git. |

---

## Where Each Layer Lives (5-Surface Matrix)

| Component | Physical / Owner-Only | Disposable Local (Laptop) | Shared CLI / MCP | Hosted Cloud (Always-On) | Direct GitHub |
| --- | --- | --- | --- | --- | --- |
| **Server Management** | **Only entry path** (owner device, private network, admin keys) | Nothing stored | **Not exposed** to collaborators | Live servers, containers, health monitoring | Private server configs, Terraform, Komodo resources |
| **Octo** | Root admin access and workspace/key minting gate | Workspace-scoped key in ignored `.env` only | Scoped memory, search, files, graph, SQL, traces | Always-on Postgres, Qdrant, ArcadeDB, DuckLake, Phoenix, Vault | Source code, migrations, docs |
| **ACS Stack Train** | Core policy and final merge approvals | Thin local CLI + auto-cleaned worktrees/scratch (`cache_gc`) | 6-tool Hosted MCP (`stack_start_task`, `stack_file_goal`, `stack_prepare_pr`, `stack_explain_failure`, `stack_record_decision`, `stack_audit_health`) | Hosted MCP service beside Octo | Protected `main`, hard merge gates, visual PR cards, OIO issues, milestones |
| **Studio Kit** | Core brand identity approvals | Temporary creative previews/work files | Portable design rules, references, and asset checks | Studio media stored in Octo (`studio` library) | Source of truth for design rules, skills, and component tokens |
| **Command Center** | Final live publishing approval | Local-only publish panel when reviewing drafts | Fact ingestion, Story Pack reads, draft saves from any repo | Editorial web app and feed endpoints backed by Octo (`community-pages`) | Editorial code, brand voice configs, migrations |
| **Independent Products** | Production rollout authority | Temporary checkout, wiped safely after GitHub confirms save | Connects to Octo app workspace and Hosted ACS MCP | Running apps (`nyc-map-agent`, `study-os-app`, `first-home-nyc`, etc.) | Authoritative code, issues, PR reviews, self-hosted releases |

---

## Five Non-Negotiable Governance Rules

1. **Human-pulled feedback loop only:** Logs, evals, and live user feedback flow quietly into Octo; nothing creates automated issues or begins work until a human retrieves the evidence and explicitly files an OIO issue.
2. **Propose only—never push directly to `main`:** Every change moves through a pull request with a plain visual summary card, linked issue, and automated checks before owner (or trusted collaborator) approval.
3. **Disposable local hygiene fails closed:** Local helpers (`agent-stack sweep` / `finish`) never delete uncommitted, unpushed, or active work; cleanup happens only after GitHub confirms the work is safely stored or merged.
4. **Strict owner-only boundaries:** Server Management (`komodo/` / `terraform/` / live hosts), Octo root workspace/secret creation, and Command Center live publishing remain strictly owner-only.
5. **Two-layer Octo isolation per repository:** Every product repository isolates **Dev & GitHub Memory** (`dev_memory`, `dev_decisions`, Phoenix coding traces) from **App-Facing Runtime Data** (live user tables, files, analytics, and secrets), and Octo's own repository develops and tests against a separate disposable database rather than production.
