# Collaborator Start Guide

Welcome! You do **not** need to install five internal studio repositories or memorize complex rules to build on a project here. Everything shared—current goals, past decisions, visual review helpers, and issue templates—lives in GitHub and our hosted **Octo** and **Agent Stack** tools, so your favorite AI assistant (Codex, Antigravity, Claude Code, Cursor, or another client) gets the exact same context automatically.

---

## 1. One-Time Setup (5 Minutes)

1. **GitHub access:** Ask the project owner for collaborator access to the specific repository you are working on, and make sure `gh` is signed in on your machine if you open pull requests from your terminal.
2. **Connect Hosted Agent Stack MCP:** Point your AI assistant at the hosted MCP endpoint (`https://stack-mcp.design-bakery.com/mcp`) using the bearer token shared with you by the owner. This gives your AI the six shared workflow tools (`stack_start_task`, `stack_file_goal`, `stack_prepare_pr`, `stack_explain_failure`, `stack_record_decision`, `stack_audit_health`).
3. **Connect your project's Octo workspace (if working on app data or memory):** Put the workspace-scoped Octo key the owner minted for your task or project into your local ignored `.env` file. Never commit `.env` or print keys.
4. **Install the thin local helper once per laptop:** Install `agent-stack` from `Pukujan/agent-stack-train` so your machine can record verified local test receipts (`agent-stack receipt ...`) and safely sweep finished temporary folders (`agent-stack sweep` / `agent-stack finish`) once work is saved on GitHub.

---

## 2. How Day-to-Day Work Flows

1. **Start from a live GitHub issue (never blindly):**
   Have your AI call `stack_start_task` for the repository and issue you are tackling. It pulls the live GitHub issue together with current project decisions from Octo so you never waste time implementing an outdated idea.
2. **Keep local folders temporary and disposable:**
   Work on a feature branch tied to your issue (for example, `fix/42-clear-button`). **Never push directly to `main`**—GitHub blocks direct pushes so nobody can accidentally break the shared codebase.
3. **Propose work with a plain, visual summary card:**
   When ready, let your tools write the verification receipt (`agent-stack receipt ...`), include before-and-after screenshots if any screen changed, and run `stack_prepare_pr` so any reviewer—technical or non-technical—can judge your proposal from its first screen:
   - Who opened it and which AI model helped,
   - What was actually tested vs. merely assumed,
   - Before-and-after proof and what stays unchanged.
4. **Understand check results in plain English:**
   If a GitHub check fails, have your AI run `stack_explain_failure`. It separates issues caused by your edits from temporary server hiccups so you always know whether something is yours to fix.
5. **Clean up safely once merged:**
   Once your pull request passes checks and the owner (or a maintainer) approves and merges it, OIO closes the linked issue automatically and `agent-stack finish` / `agent-stack sweep` wipes temporary scratch folders *only after* verifying GitHub has your work safely saved.

---

## 3. Clear Boundaries (What Collaborators Own vs. Owner-Only)

| Area | Who owns it |
| --- | --- |
| **Product code, features, bug fixes, visual proposals** | **You + the Owner** (via pull requests and GitHub review) |
| **Design rules & visual craft** | **Studio Kit** (`pukujan-lab-2/studio-kit`) when doing UX or visual assets *(ask the owner if a design brief or brand token update is needed)* |
| **Public editorial drafts & event recaps** | **Command Center** (`pukujan-lab-2/command-center`) for drafts; **final publishing is owner-only** |
| **Live servers, cloud infrastructure, Octo root admin** | **Owner-only** (**Server Management** & Komodo deploys after your GitHub PR merges) |

For the full studio-wide architecture, see [`STUDIO_GOVERNANCE_AND_PIPELINE.md`](STUDIO_GOVERNANCE_AND_PIPELINE.md).
