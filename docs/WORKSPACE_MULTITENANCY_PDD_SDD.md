# ACS Multitenant Workspace, Direct Invites & Scoped Key Broker — PDD + SDD

**Status:** Specification & Implementation Contract (Branch `feat/workspace-multitenancy-key-broker`)  
**Owner Boundary:** Lives strictly inside ACS (`stack_service/` + `acs-constellation` frontend). **`octo-database` stays untouched** as the underlying general workspace and Vault platform.

---

## 1. Problem Observed (PDD)

Founders and small teams collaborating across multiple AI coding apps (`Antigravity`, `Claude Code`, `Codex`, `Cursor`) face three recurring failure modes:

1. **Manual credential handoffs & over-broad blast radius:** Sharing raw project Octo keys or third-party API keys exposes real customer/production data, `delete` permissions, or unrelated workspaces to teammates' AI agents—and revoking a departing collaborator requires rotating shared keys everywhere.
2. **External invite friction:** Inviting teammates in GitHub repository settings first and separately configuring tool permissions creates drift between GitHub membership and ACS roles.
3. **Single-tenant assumption & missing browser review loop:** Different studios or client organizations need clean multi-organization isolation, non-technical teammates need a `reviewer` role for visual PR cards without write/merge authority, and both owners and teammates need one browser hub (`/workspace`) unified with `/mcp`.

---

## 2. Architecture: Octo Untouched + Two-Lane Key Broker (SDD)

Octo already provides per-workspace isolation, role-capped workspace API keys (`read`, `write`, `delete`), and an AES-256-GCM encrypted Vault with 1–72h leases and secret-scrubbing relays. Rather than duplicating Octo or adding custom lock machinery inside `octo-database`, ACS separates **human/team governance** from **Octo storage**:

1. **Two Strict Data Lanes per Project:**
   - **`dev_test` lane (Default Collaborator Target):** Points to the project's **Engineering Ledger (`dev_memory` / `dev_decisions`) and Synthetic / Staging Test Data** Octo workspace (or test Vault relays). Safe for teammates' AI agents to read and write.
   - **`prod` lane (OFF by Default — Owner-Controlled `live_app_data` Switch):** Points to real app data and evals. Disabled by default for every non-owner; when an organization owner explicitly enables `live_app_data` for a `collaborator` or `admin` on a specific project, that teammate can mint short-lived `prod` leases strictly capped at `read` and `write` (never `delete`, never raw keys, never `prod` binding registration) and loses access immediately when the owner switches `live_app_data` back OFF.
   - **`server_management` (Strictly Owner-Only):** Never exposed on any shared web API, teammate toggle, or `/mcp` endpoint.

2. **Server-Side Key Bindings + Short-Lived Scoped `acs_lease_` Tokens:**
   - Raw upstream secrets (Octo workspace keys, test API keys, publishing credentials) are registered server-side in `KeyBroker` (or backed by Octo's encrypted Vault) and **never returned in plaintext** to any teammate or agent.
   - When an owner enables `dev_ledger_and_test_data` / `working_key_lease` (for `dev_test`) or explicitly enables `live_app_data` (for `prod` read+write), that teammate can mint a time-limited, project-scoped `acs_lease_...` token pinned strictly to `(org_id, repo, user, lane, scopes)`—never `delete` for non-owners, never `server_management`.
   - Every broker execution re-reads **live** organization membership and project switches from `WorkspaceStore`, so toggling a switch OFF or revoking a lease/session breaks access **immediately** (including on `/mcp`).

3. **Unified Session Auth Across Web & `/mcp`:**
   - GitHub sign-in issues an `acs_sess_...` token (stored server-side as an unsalted SHA-256 hash, never in plaintext).
   - Signing in automatically claims any matching pending direct invites (`invites`) and applies their pre-armed role and permission switches.
   - `/mcp` accepts `Bearer acs_sess_...` alongside existing `X-GitHub-Token` / `AGENT_STACK_MCP_TOKEN`, resolving live permissions dynamically per repository.

---

## 3. Ten Unbreakable Invariants

| ID | Invariant | Verification Layer |
| --- | --- | --- |
| **INV-1** | **Strict Multi-Org Tenant Isolation:** Members of Org A can never list, view, invite, toggle, lease, broker, or audit Org B resources. | Unit, Property Fuzzer, Metamorphic (M4), Adversarial, Holdouts |
| **INV-2** | **Strict `dev_test` vs. `prod` Lane Isolation:** `prod` access (`live_app_data`) is OFF by default and can only be toggled by an org `owner` for `collaborator`/`admin` (never `reviewer`); non-owners can never register `prod` bindings or mint/execute `delete` on any lane. | Unit, Property Fuzzer, Adversarial, Holdouts |
| **INV-3** | **`server_management` Is Strictly Owner-Only:** No non-owner role can ever receive, mint, or execute `server_management` scopes on any route or `/mcp`. | Unit, Property Fuzzer, Adversarial, Holdouts |
| **INV-4** | **Instant Revocation:** Turning a project permission switch OFF, revoking a lease, revoking an invite, or logging out immediately denies subsequent `/api/workspace/*`, `/broker/execute`, and `/mcp` access. | Unit, Property Fuzzer, Metamorphic (M3), Adversarial, Holdouts |
| **INV-5** | **Zero Raw Secret Leakage:** Raw, URL-encoded (`quote`, `quote_plus`), Base64, and Basic-auth (`:secret`) variants of upstream secrets, session tokens, and lease tokens are scrubbed from all JSON responses, logs, and caught upstream errors. | Unit, Metamorphic (M5), Adversarial, Holdouts |
| **INV-6** | **Fail-Closed Authorization & Input Validation:** Missing, malformed, unknown, expired, or revoked credentials, malformed `owner/repo` strings, or path-traversal inputs fail closed (`400`/`401`/`403`/`404`). | Unit, Property Fuzzer, Adversarial |
| **INV-7** | **Role Hierarchy & Reviewer Safeguards:** `owner > admin > collaborator > reviewer`. Only `owner` grants `owner`, registers `prod` bindings, or toggles `live_app_data`; only `owner`/`admin` manage invites, dev switches, and audits; `reviewer` is strictly read-only on broker writes, never receives `live_app_data` or `publisher`, and cannot `approve_and_merge` PRs (can only `approve_visual` or `request_changes`). | Unit, Property Fuzzer, Adversarial, Holdouts |
| **INV-8** | **Pre-Armed Direct Invite Activation:** Creating an invite pre-arms project switches and triggers the GitHub invite hook; claiming via sign-in activates those exact switches, whereas revoking the invite prevents activation. | Unit, Metamorphic (M2), Adversarial, Holdouts |
| **INV-9** | **Identifier Normalization Invariance:** Handles (`@MayaC`, `mayac`, `  @MayaC `) and repo slugs (`Pukujan/NYC-Map-Agent` vs. `pukujan/nyc-map-agent`) resolve identically across auth, toggles, invites, and `/mcp`. | Metamorphic (M1), Unit |
| **INV-10** | **Complete Immutable Audit Trail:** Every invite, invite revocation, role/permission change, lease mint/revocation, session revocation, binding change, and broker execution appends an audit entry visible to `owner`/`admin` of that org only. | Unit, Property Fuzzer, Holdouts |

---

## 4. Non-Goals

- Does **not** modify `octo-database` code, schemas, or auth middleware.
- Does **not** expose raw upstream Octo keys, Vault secrets, or GitHub OAuth tokens inside browser responses or teammate agent prompts.
- Does **not** expand the hosted `/mcp` JSON-RPC tool count beyond the 6 workflow tools (`stack_start_task`, `stack_file_goal`, `stack_prepare_pr`, `stack_explain_failure`, `stack_record_decision`, `stack_audit_health`).
- Does **not** deploy live infrastructure changes (`komodo/`, `terraform/`, VPS) — Server Management remains owner-only.

---

## 5. REST API Contract (`/api/workspace/*`)

All endpoints return JSON (`Content-Type: application/json; charset=utf-8`, `Cache-Control: no-store`) and pass through secret scrubbing.

- **Auth & Session**
  - `POST /api/workspace/auth/session` — Body: `{"github_handle": "...", "github_token": "...", "org_id": "..."}` -> `200 {"session_token": "acs_sess_...", "user": {...}, "orgs": [...], "claimed_invites": [...]}`.
  - `POST /api/workspace/auth/logout` — `Authorization: Bearer acs_sess_...` -> `200 {"revoked": true}`.
  - `GET /api/workspace/me` — Returns current user, org memberships, active roles per org, and connected AI coding apps.
- **Projects (Multitenant per Org)**
  - `GET /api/workspace/orgs/{org_id}/projects` — Lists org projects with caller's active role badges, pending review count, decision count, and lane labels.
  - `POST /api/workspace/orgs/{org_id}/projects` — (`owner`/`admin`) Registers a repository in the org with optional `dev_workspace_label` and `prod_workspace_label`.
- **Team Roster, Saved Groups, Direct Invites & Role Switches**
  - `GET /api/workspace/orgs/{org_id}/team?repo=owner/name` — Lists members, saved `groups`, pending invites, per-project permission switches, `group_id`/`group_name`, `lease_policy`, and `owner_only_boundaries`.
  - `GET /api/workspace/orgs/{org_id}/groups` & `POST /api/workspace/orgs/{org_id}/groups` — Lists or creates saved org scope groups (`name`, `base_role`, switches, `lease_actions`, `lease_collections`, `lease_ttl_seconds`; `live_app_data` groups stay strictly owner-only).
  - `PATCH /api/workspace/orgs/{org_id}/groups/{group_id}` & `DELETE /api/workspace/orgs/{org_id}/groups/{group_id}` — Updates a saved group live across all assigned members, or deletes it (fail-closed revocation of group switches).
  - `PATCH /api/workspace/orgs/{org_id}/projects/{owner}/{repo}/permissions/{handle}` — (`owner`/`admin`; `live_app_data` is `owner`-only) Assigns/unassigns `group_id` (drag-and-drop move) or sets custom switches, `lease_actions`, `lease_collections`, `lease_ttl_seconds`, and `role`.
  - `POST /api/workspace/orgs/{org_id}/invites` — (`owner`/`admin`; `live_app_data` is `owner`-only) Creates direct invite for `github_handle_or_email` across `repos`, attaching either a saved `group_id` or custom switches + lease scope.
  - `DELETE /api/workspace/orgs/{org_id}/invites/{invite_id}` — (`owner`/`admin`) Revokes pending invite immediately.
- **Coding-App Tokens, MCP Octo Bridge & Repo Governance Bootstrap**
  - `POST /api/workspace/me/mcp-token` — Mints a 30-day personal `acs_sess_...` credential and returns the shared MCP address (`https://acs.design-bakery.com/mcp`) for Antigravity, Claude Code, and Codex.
  - `GET /api/workspace/orgs/{org_id}/projects/{owner}/{repo}/governance` — Inspects whether the repository carries `.github/pull_request_template.md`, `AGENTS.md` live governance instructions, strict review and adopter workflows, before-and-after visual capture workflows, and active default-branch protection.
  - `POST /api/workspace/orgs/{org_id}/projects/{owner}/{repo}/governance/apply` — (`owner`/`admin`) Installs the governance files and `"ACS Governance Gate"` ruleset on GitHub cleanly (opening a pull request if the default branch is already protected and reporting `plan_gated` if rulesets require an upgraded GitHub plan).
  - `stack_get_governance_and_scope` & `stack_octo_request` (MCP tools) — Return live group/policy + strict governance rules for a repository and execute Octo requests through an automatically minted, immediately revoked ephemeral lease.
- **Key Bindings, Scoped Leases & Broker Execution**
  - `POST /api/workspace/orgs/{org_id}/projects/{owner}/{repo}/bindings` — Registers server-side Octo workspace key binding (`lane` = `dev_test` or owner-only `prod`; `allowed_actions` subset of `["read", "write", "edit", "delete"]` defaulting to `["read", "write", "edit"]`; `allowed_collections` list/comma string defaulting to `["*"]`; optional SSRF-safe HTTPS `upstream_url`). Never echoes `upstream_secret`.
  - `GET /api/workspace/orgs/{org_id}/projects/{owner}/{repo}/bindings` — Lists binding metadata (`id`, `lane`, `target_ref`, `secret_fingerprint`, `allowed_actions`, `allowed_collections`, `upstream_url`, never raw secret).
  - `POST /api/workspace/orgs/{org_id}/projects/{owner}/{repo}/leases` & `POST .../leases/auto` — Automatically mints a revocable `acs_lease_...` token from the intersection of the caller's saved team group (or personal lease policy) and the project binding (`scopes`/`collections`/`ttl_seconds` default automatically from policy; explicit overrides can only narrow further).
  - `DELETE /api/workspace/orgs/{org_id}/leases/{lease_id}` — Instantly revokes lease (`owner`/`admin`, or lease creator).
  - `POST /api/workspace/broker/execute` — Accepts `Authorization: Bearer acs_lease_...` or `acs_sess_...`, body `{"org_id": "...", "repo": "owner/name", "lane": "dev_test", "action": "read|write|edit|delete", "payload": {...}}`. Enforces collection/namespace scope, 4-action scope, and live permission switches before forwarding to Octo.
- **Visual Reviews, Decision Ledger & Audit**
  - `GET /api/workspace/orgs/{org_id}/projects/{owner}/{repo}/reviews` & `POST .../reviews`
  - `POST /api/workspace/orgs/{org_id}/projects/{owner}/{repo}/reviews/{review_id}/decision` — Body: `{"decision": "approve_and_merge|approve_visual|request_changes", "note": "..."}`
  - `GET /api/workspace/orgs/{org_id}/projects/{owner}/{repo}/decisions` & `POST .../decisions` (supports `supersedes_id`)
  - `GET /api/workspace/orgs/{org_id}/audit` — (`owner`/`admin`) Returns org-scoped audit log.

---

### INV-11..INV-15: Single-Workspace Collection Scoping, Four-Action Policy & Saved Team Groups

In addition to two-lane (`dev_test` / `prod`) separation, ACS enforces collection/namespace boundaries and saved team group policies **inside a single Octo workspace** using one project Octo workspace key stored on the server:

| ID | Invariant | Verification Layer |
| --- | --- | --- |
| **INV-11** | **Collection/Namespace Isolation Inside One Octo Workspace:** Restricted bindings and leases fail closed on missing, conflicting, spoofed-prefix, or out-of-scope collection/namespace targets (across query strings, request bodies, `filter` objects, and batch document lists) and block unscoped `/rag/documents/<id>` calls. | Quint/BFS Model, Unit, Metamorphic (M6, M8), Adversarial, Holdouts (HLD-W7), Live Octo |
| **INV-12** | **Monotone Lease Narrowing:** A lease's `collections` and `scopes` must be covered by **both** its binding's `allowed_collections`/`allowed_actions` and the teammate's assigned group/personal lease policy; narrowing either immediately restricts existing leases at execution time. | Quint/BFS Model, Unit, Metamorphic (M6–M7, M10), Adversarial |
| **INV-13** | **Explicit Four-Action Policy:** `read`, `write`, `edit`, and `delete` are enforced independently across bindings, group policies, leases, and proxied upstream calls; `delete` is OFF by default on bindings unless explicitly enabled by an owner or admin; `reviewer` remains strictly `read`-only. | Quint/BFS Model, Unit, Metamorphic (M7–M8), Adversarial, Holdouts (HLD-W7), Live Octo |
| **INV-14** | **Saved Team Groups & Automatic Group-Scoped Leases:** Owners and admins can save reusable organization scope groups (`scope_groups`) defining role, permission switches, allowed collections, 4-action scopes, and lease TTL, drag/assign teammates into those groups, and have `/leases/auto` automatically issue working leases equal to the intersection of the teammate's group/policy and the project binding (never allowing an admin to create or assign `live_app_data` groups). | Unit, Metamorphic (M8–M9), Adversarial, Holdouts (HLD-W8) |
| **INV-15** | **Live Group Propagation & Fail-Closed Group Deletion:** Editing a saved group or reassigning a teammate immediately alters broker verdicts on already-issued active leases; deleting a saved group fails closed by revoking permission switches for teammates previously linked to it. | Unit, Metamorphic (M9–M10), Adversarial, Holdouts (HLD-W8) |
| **INV-16** | **Live Group-Scoped MCP Octo Bridge:** `stack_octo_request` executes only through an ephemeral auto-lease intersecting the caller's live group policy and project binding, revokes that lease immediately after the call, and never leaks upstream keys or lease tokens. | Unit, Metamorphic (M11), Adversarial, Holdouts (HLD-W9) |
| **INV-17** | **Strict PR Card, Receipt & Visuals Gate:** `continuity pr-review --strict` still posts the plain review comment and owning-issue receipt, and fails closed when the card, model/tool attribution, required sections, owning issue link, or UI screenshots are missing or mismatched. | Unit (`test_pr_review.py`) |

---

## 6. Five-Layer Verification Map

1. **Layer 1 (PDD + SDD + Formal Spec):** This contract (`docs/WORKSPACE_MULTITENANCY_PDD_SDD.md`), plus `verification/key_proxy/key_proxy.qnt` and exhaustive BFS model checker `verification/key_proxy/check_model.py`.
2. **Layer 2 (Deterministic Unit + Property Fuzzer):** `scripts/test_workspace_system.py` (unit contracts, `/mcp` unified auth, saved scope groups, `/leases/auto`, `/me/mcp-token`, repository governance apply/inspect, `stack_octo_request`, SQLite schema migration, + 250-step seeded state-machine fuzzer enforcing invariants after every random action).
3. **Layer 3 (Metamorphic):** `scripts/test_workspace_metamorphic.py` (`M1–M11` invariance across normalization, invite/login order, toggle paths, multi-org interleaving, multi-encoding secret scrubbing, collection narrowing monotonicity, 4-action scope monotonicity, group vs. direct policy equivalence, group reassignment path invariance, live group narrowing/deletion monotonicity, and MCP group-scoped Octo execution equivalence).
4. **Layer 4 (Adversarial Security):** `scripts/test_workspace_adversarial.py` (privilege escalation, reviewer write/edit/delete/merge traps, cross-org IDOR, cross-org/admin group traps, unauthorized governance apply, MCP secret-leak traps, SSRF URL traps, collection smuggling, prefix spoofing, unscoped doc ID traps, expired/revoked lease replay, secret echo traps, path traversal).
5. **Layer 5 (Black-Box Holdouts + Live Octo Proof):** `scripts/run_workspace_holdouts.py` (`HLD-W1` through `HLD-W9` over real `ThreadingHTTPServer` sockets) and `scripts/verify_live_octo_proxy.py` (end-to-end CRUD + 403 block proof against real Octo API without leaking secrets).
