# Agent Modules

Give a coding agent [the setup guide](AGENTS.md) and the name of the project. For example, you can say the following.

> Equip this project for clear commits and visual pull request reviews. Follow the Agent Modules setup guide, keep our existing rules and show me what works.

The agent selects guidance, previews the two files your project would gain, and verifies each download. Once you enable the trusted coding app connection, people can ask for ordinary work like “Polish the commit message.” The app then supplies the relevant guide. No ACS account or Octo key is required.

```mermaid
flowchart LR
  M["Choose tools<br/>agent.json"] --> L["Review versions<br/>agent.lock"]
  C["Trusted catalog"] --> L
  L --> G["Verify GitHub files"]
  G --> H["Enable the app connection"]
  H --> D["Commit request<br/>Writing guide"]
  H --> V["UI file edited<br/>Visual review guide"]
  V --> R["Human review"]
```

## 1. See what a project asks for

[agent.json](example/agent.json) names the modules, acceptable versions and triggers.
[agent.lock](example/agent.lock) records each selected version, dependency, GitHub repository ID, exact commit, file path and checksum. It also covers the triggers. Keep both files together. Keep credentials, assignments and conversations elsewhere.

| When this happens | What the example supplies |
| --- | --- |
| Someone asks for a commit message or changelog | GitHub writing guidance |
| The app reports an edit to HTML, CSS, JSX, TSX, Vue, Svelte or SCSS | A reminder to capture comparable screens and describe the change |
| Someone asks for a PR review | Writing and visual review guidance |
| An unrelated prompt arrives | No extra guidance |

You can also select `issue-form` for issue triage or `handoff` to resume a task. A separate, authorized catalog can add Studio UX for design tasks. The [public catalog](catalog.json) includes only public guides. Prompt routing uses English keywords. An edit outside a supported app event can go unnoticed.

## 2. Verify the example

Use Python 3.9 or newer and a trusted copy of this directory. Run these commands from here. The first download uses GitHub CLI (`gh`) with your existing GitHub access. The example is self-contained within the public repository.

```sh
python3 -I app report --catalog catalog.json example
python3 -I app install --project example --catalog catalog.json
```

Review the sources, document hashes and triggers. The install result lists the two verified documents and a **lockSha256**. Keep the approved checksum outside the checkout and replace APPROVED_DIGEST below with that value.

```sh
python3 -I app brief --project example --trust-lock APPROVED_DIGEST --prompt "Polish the commit message"
python3 -I app brief --project example --trust-lock APPROVED_DIGEST --event uiChanged
```

The first command should return the writing guide. The second should return visual review guidance. Files are cached under `~/.cache/agent-modules` by digest. A warm cache supports `install --offline --trust-lock APPROVED_DIGEST`. Losing access to a private source cannot erase files already cached. Protect those like a private checkout.

## 3. Connect a trusted coding app

```sh
python3 -I app hooks --app codex --project example --trust-lock APPROVED_DIGEST
```

This prints a settings fragment for review. Nothing is installed in the coding app. Keep the trusted program outside the adopting project and use its permanent path before generating hooks. An administrator or user must enable the reviewed fragment in the host. Choose only an app and provider allowed to see the selected references. Once enabled, a matching prompt or edit supplies context automatically. The project cannot approve its own changed lock.

Codex, Claude, Gemini and Vibe have adapter formats. The offline tests replay events for all four. There is a separate native Codex check. The hooks read cached text, execute no package code and provide no authority to publish. A failed hook can leave an app without guidance. Enforcement still needs host or CI policy.

## 4. Compare the screens

Have the app or a test runner capture four PNGs in `example/evidence/`. Use `before-mobile.png`, `after-mobile.png`, `before-desktop.png` and `after-desktop.png`. Keep each pair the same size and each file below one megabyte.

```sh
python3 -I app review --project example --trust-lock APPROVED_DIGEST --html review.html
```

Open the new local HTML file. Check readability and interactions yourself. The tool checks structure, dimensions and different file bytes. It cannot establish that a visual change is an improvement or that a screenshot came from the right page.

## 5. Review a version change

The catalog owner reviews [sources.json](sources.json) and runs `python3 -I app build sources.json new-catalog.json` to verify upstream bytes. The pilot uses local package versions for real source revisions. Tool owners have yet to publish these as releases. A remote catalog needs a trusted HTTPS URL and an independently obtained `--catalog-sha256`. HTTP is restricted to loopback tests.

```sh
python3 -I app report --catalog catalog.json example --html versions.html
python3 -I app update --catalog catalog.json --project example
```

Pass multiple project directories to `report` to see them together. The report is a snapshot. An update previews the entire proposed lock and a proposal checksum. The included example may already be current. Use `lock` in place of `update` for a new project containing only an agent.json. Exact, caret and tilde ranges support stable three-part versions.

After reviewing a proposed change, repeat the preview command with `--accept PROPOSAL_DIGEST`. A changed proposal needs another review. Reinstall and approve the new lock before enabling the new hooks. To roll back, restore both project files from the same reviewed Git revision and use the previously approved digest. No command creates commits or opens pull requests.

## Repeat the checks

```sh
python3 -B -m unittest discover -s tests
python3 -B tests/check_mutations.py
```

In the full stack checkout on macOS, `python3 -B tests/check_codex.py --offline` reuses the stack's loopback responder. It runs an installed Codex CLI with temporary settings, synthetic guidance and a scripted HTML edit. No model account is involved.

This pilot covers independent distribution and a local catalog report. Shared claims, Octo permissions, publishing through Command Center and human approval remain with the services that own them. A hosted catalog, scheduled updates, automatic screenshot capture and cross-machine coordination are outside this pilot.
