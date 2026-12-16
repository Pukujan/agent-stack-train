# Collaborator Start Guide

Starting or resuming work on a project takes **two steps**—no settings menus, no internal studio repos to clone, and no extra passwords.

---

## 1. Accept the GitHub Invite (ACS + Studio Kit Auto-Connect)

Once the owner adds you as a collaborator on GitHub and you open the repository in your AI app (Antigravity, Claude Code, Codex, Cursor, or another client), the repo's built-in config automatically connects to `https://acs.design-bakery.com/mcp` using your normal GitHub sign-in (`gh auth login`).

You immediately get:
- **ACS workflows:** active tasks, visual review cards, plain failure explanations, and safe cleanup rules.
- **Studio Kit:** product UX rules, brand tokens, and creative guidelines directly inside your AI session.

## 2. Add the Project's Octo Key (Project Data & Ledger)

When your work touches project memory, issues, or app data, ask the owner for that project's Octo workspace key and save it inside your local git-ignored `.env` file (`OCTO_WS_KEY=...`). Never commit `.env` or share keys in chat.

## Optional: Separate Publishing Token

Publishing live stories and site updates through **Command Center** is locked by default. If the owner assigns you as a publisher for a specific project, they will share a separate per-project publishing token (`COMMAND_CENTER_PUBLISH_TOKEN=...`) to place in `.env`.

---

## Day-to-Day Rhythm

1. **Ask in plain English** to start or resume a GitHub issue—your AI automatically pulls the issue, current decisions, and Studio Kit guidance.
2. **Propose changes on a feature branch** (never push directly to `main`), attach screenshots when UI changes, and open a pull request with a clear visual summary card.
3. **Once approved and merged**, GitHub closes the linked issue, automatically saves the merged summary and decision links into Octo, and your server updates the live app automatically. When wrapping up a long planning or research chat, confirm the AI's short summary so any superseded decisions are recorded cleanly too.

| Studio Surface | Who Gets It | How It Unlocks |
| --- | --- | --- |
| **ACS Workflows & Visual Reviews** | You + every invited GitHub collaborator | **Automatic** via GitHub repo membership |
| **Studio Kit Rules & Brand Tokens** | You + every invited GitHub collaborator | **Automatic** from the same hosted service |
| **Per-Project Octo Data & Ledger** | Anyone with the project's Octo key | Put project `OCTO_WS_KEY` in local `.env` |
| **Command Center Publishing** | Assigned project publishers & owner | Separate per-project `COMMAND_CENTER_PUBLISH_TOKEN` |
| **Server Management (VPS / Rollouts)** | **Owner-only** | Never exposed to collaborators |

For the full studio-wide architecture, see [`STUDIO_GOVERNANCE_AND_PIPELINE.md`](STUDIO_GOVERNANCE_AND_PIPELINE.md).
