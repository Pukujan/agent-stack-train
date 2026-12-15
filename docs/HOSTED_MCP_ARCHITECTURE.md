# Hosted Agent Stack MCP and Thin Local CLI — Target Architecture

This specification defines how the stack pivots from copying rule packs and hook scripts into every adopter repository toward **one hosted Agent Stack MCP service**, **central GitHub merge gates**, and **one thin local CLI** installed once per machine.

## Why pivot (observed operational measurements)

A live audit of the ten repositories listed in [`adopters.json`](../adopters.json) on 2026-12-15 showed three places where the copied-file model creates bloat and drift:

1. **Unbounded `CURRENT.md` growth:** `app-builder-automation` reached ~17,000 tokens in `checkpoints/CURRENT.md` alone (over ten times the intended cap, with no monthly archive), while `personal-branding-project` (~5,100 tokens) and `nyc-map-agent` (~3,700 tokens) also exceeded target caps.
2. **Startup rule bloat everywhere:** Even in repositories whose `CURRENT.md` stays under 400 tokens (`octo-database`, `voice-agent-research`, `cross-repo-repairer`), the combined `AGENTS.md` and `CLAUDE.md` bridge files consume ~5,500–6,000 tokens before an agent reads a single line of code.
3. **Flat task piles and upgrade churn:** `nyc-map-agent` (120 task files, 84 open issues), `design-bakery` (113 task files, 38 open issues), and `voice-agent-research` (80 task files, 58 open issues) accumulate flat records, while every stack improvement requires opening upgrade pull requests across ten repositories and maintaining six incompatible desktop hook formats.

---

## Four-layer target architecture

```mermaid
graph TD
  A[Mixed Humans and AI Tools] --> B[Thin 15-Line Repo Stub]
  A --> C[Hosted Stack MCP Service]
  A --> D[Thin Local CLI on Machine]
  C --> E[Octo Search Graph and Ledger]
  B --> F[Central GitHub Merge Gates]
  C --> F
```

| Layer | Lives in | Owns |
| --- | --- | --- |
| **Hosted Agent Stack MCP** | One service beside Octo | Per-task context packs (Octo meaning search + graph), grouped goal/milestone filing, plain failure explanations, decision-change alerts, central Phoenix telemetry |
| **Central GitHub Reusable Workflows** | [`Pukujan/agent-stack-train`](https://github.com/Pukujan/agent-stack-train) | Hard merge gates: plain PR summary cards, tool-written check receipts vs. CI, visual proof, auto-closing & parent roll-up |
| **Thin Local CLI** | Installed once per developer machine | Local check receipts (`verify-receipt`), safe disposable local cleanup (`cache_gc`), optional pre-push unsaved-work guard |
| **Minimal Adopter Footprint (~15 lines)** | Each project repository | Short pointer in `AGENTS.md`, one reusable workflow caller, and project Octo workspace mapping |

---

## The 6-tool Hosted MCP surface (strict anti-bloat cap)

Exposing dozens of granular MCP tools reintroduces startup token bloat. The hosted service exposes **six high-level workflow tools only**:

1. **`stack_start_task`** — Takes `{ repo, issue_or_goal, harness }` and returns a compact (<1,200-token) context pack combining the live GitHub issue, current Octo `dev_memory` decisions retrieved by meaning, and 1-hop graph-linked open tasks. Logs startup token size to Phoenix.
2. **`stack_file_goal`** — Creates a parent goal issue and child sub-issues together with native GitHub sub-issue links, assigns an outcome milestone and project board, and mirrors the structure into Octo `dev_memory`.
3. **`stack_prepare_pr`** — Validates the plain summary card, attaches a local verification receipt, checks for visual before-and-after proof when UI files change, and flags issue/file drift before opening the pull request.
4. **`stack_explain_failure`** — Classifies failed GitHub checks (change-caused failure vs. unrelated runner timeout) into plain English so mixed-level collaborators immediately know what is theirs to fix.
5. **`stack_record_decision`** — Appends a new decision or supersession to Octo's epistemic ledger, updates the dependency graph, and posts targeted notices on affected open tasks.
6. **`stack_audit_health`** — Runs [`scripts/audit_startup_budget.py`](../scripts/audit_startup_budget.py) and inspects Phoenix token-cost / local-cache metrics across adopters.

---

## Security, collaborator access, and offline resilience

- **Public HTTPS access for collaborators:** Hosted over HTTPS with clean authentication (like Octo) so external or non-technical teammates do not need Tailscale to collaborate.
- **Scoped per-task access:** Pairs with [`octo-database#114`](https://github.com/pukujan-lab-2/octo-database/issues/114) so agents hold task-scoped keys and project development memory (`dev_memory` + its graph) stays strictly isolated from `operations`, `app_data`, `end_user_data`, and `secrets`.
- **Graceful local fallback:** If the hosted MCP service is briefly unreachable, the thin local CLI and GitHub reusable workflows still verify receipts, clean local caches, and enforce pull-request gates without blocking local coding.

---

## Phased migration path and validation

| Slice | Scope | How it is verified |
| --- | --- | --- |
| **1. Startup-budget auditor** | [`scripts/audit_startup_budget.py`](../scripts/audit_startup_budget.py) measures `CURRENT.md`, `AGENTS.md` + `CLAUDE.md`, and `tasks/` bloat across local checkouts and `adopters.json` | Offline unit tests in CI + live adopter readout |
| **2. Thin local CLI packaging** | Root [`pyproject.toml`](../pyproject.toml) + [`stack_service/cli.py`](../stack_service/cli.py) exposes `agent-stack` (`status`, `sweep`, `finish`, `budget`, `receipt`, `pr-check`, `validate-octo`, `mcp`) | Offline unit tests in [`scripts/test_stack_service.py`](../scripts/test_stack_service.py) + `HLD-E` clean-sweep holdout |
| **3. Hosted 6-tool MCP service** | [`stack_service/mcp_tools.py`](../stack_service/mcp_tools.py), [`stack_service/mcp_server.py`](../stack_service/mcp_server.py), and [`deploy/`](../deploy/compose.yml) (stdio + Bearer-authenticated HTTP) ready for Komodo deployment beside Octo | Offline unit + HTTP transport tests + live Octo integration + `HLD-B` / `HLD-C` blind holdouts |
| **4. Shrink adopter footprints** | Replace ~15 copied files per adopter with the ~15-line stub while keeping central GitHub gates active | Startup token audit drops below 1,500 tokens per session across all adopters |

All slices are governed by [`VALIDATION.md`](../VALIDATION.md) (fast CI checks, metamorphic transforms, live Octo verification, and the sealed scenarios in `pukujan-lab-2/agent-stack-holdouts`).
