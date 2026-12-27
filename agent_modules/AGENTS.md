# Equip a project with Agent Modules

Use this guide when someone asks you to equip a repository or use the team's guidance. The **target** is the project they work in. Keep the **installer** in a separate trusted checkout. Follow the target's own instructions and permission boundaries. A request to inspect the setup is read-only.

## 1. Find the right project and tools

Read the target's instructions, README, relevant source and any existing `agent.json`, `agent.lock` or `stack-manifest.json`. Check the active branch and local changes. Keep the existing build, CI, ACS and coding app settings intact. If the target already declares modules, use [Existing projects](#existing-projects).

Select the smallest set that fits the user's work. Read the approved [catalog](catalog.json). Do not install everything by default.

| What the person needs | Choose | When it appears | Try saying |
| --- | --- | --- | --- |
| Clear commits and PR descriptions | `github-writing` | `writingTask`, `reviewTask` | “Polish the commit message” |
| Evidence for a UI change | `visual-review` | `uiChanged`, `reviewTask` | “Review the pull request” |
| A structured issue log | `issue-form` | `issueTask` | “Triage this bug report” |
| A checklist for resuming work | `handoff` | `handoffTask` | “Pick up where we left off” |

**Optional design guidance.** Use `studio-ux` for `designTask` only with an independently approved catalog that contains it and authorization for the source and receiving app. Its reference module is resolved through dependencies. Use that catalog consistently. The public catalog has no private pins. Never put a private lock or catalog in a public project. If a requested module is absent, name the gap. Visual review alone cannot supply Studio UX.

These modules supply text. They cannot grant access, claim issues, record decisions, take screenshots, commit work or publish. Use the project's existing automation for those jobs.

## 2. Preview a new project

Use a copy of this repository from the owner-approved revision. When given a GitHub file link, check out that exact commit in a separate location and enter `agent_modules/`. If a branch link was supplied, identify its reviewed commit before running it. A trusted extracted bundle works too. The program requires Python 3.9 or newer. Downloads use GitHub CLI with existing access. No ACS account or Octo key is required.

For a pinned GitHub link, copy the full commit from the link into REVIEWED_COMMIT. Run this from a trusted parent directory outside the target. Skip this checkout if the trusted installer is already available.

```sh
git clone --no-checkout --single-branch --branch codex/21-agent-onboarding https://github.com/Pukujan/agent-stack-train.git agent-tools
git -C agent-tools checkout --detach REVIEWED_COMMIT
cd agent-tools/agent_modules
```

Check the actual HEAD against the approved revision. Stop if checkout failed or the revision differs.

From the installer directory, set the target to its actual absolute path. Substitute the modules selected above. The example is for a team that writes PRs and reviews screens.

```sh
TARGET="/absolute/path/to/their-project"
CATALOG="$PWD/catalog.json"
python3 -I app init --project "$TARGET" --catalog "$CATALOG" --use github-writing visual-review
```

The preview writes nothing. Inspect its project path, events, publishers, dependency list and exact sources. Confirm the target can store that information. If the user already authorized setup, apply the reviewed proposal within that scope. Otherwise stop at the preview. Replace PROPOSAL with the exact `proposal` field and repeat the same selection.

```sh
python3 -I app init --project "$TARGET" --catalog "$CATALOG" --use github-writing visual-review --accept PROPOSAL
```

This creates only [agent.json](example/agent.json) and [agent.lock](example/agent.lock) in the target. A changed target, selection or resolution requires a new preview. A matching repeat makes no edits.

## Existing projects

- **Both files present.** Keep the current versions. Verify them with `install` below. Use `report --catalog "$CATALOG" "$TARGET"` to inspect updates. Apply upgrades only within the requested work.
- **Only agent.json.** Keep the owner's choices. Preview `python3 -I app lock --project "$TARGET" --catalog "$CATALOG"`. After review, repeat with `--accept PROPOSAL`.
- **Only agent.lock.** Find the matching manifest in the project's history. Avoid inventing a replacement.
- **Adding a capability.** Preserve existing entries and triggers. Review the edits with `python3 -I app update --project "$TARGET" --catalog "$CATALOG"` and inspect every changed dependency. Apply with `--accept PROPOSAL` only when authorized. Restore both files from the same reviewed revision for a rollback.

## 3. Verify the download and routing

```sh
python3 -I app install --project "$TARGET" --catalog "$CATALOG"
```

Compare the verified names and sources against the reviewed proposal or the project's trusted lock. Keep the approved `lockSha256` outside the project. A digest supplied by an unfamiliar checkout cannot establish trust. Use the approved value for LOCK_DIGEST below. Test each selected module with a matching phrase from the table and one unrelated prompt.

```sh
python3 -I app brief --project "$TARGET" --trust-lock LOCK_DIGEST --prompt "Polish the commit message"
python3 -I app brief --project "$TARGET" --trust-lock LOCK_DIGEST --event uiChanged
python3 -I app brief --project "$TARGET" --trust-lock LOCK_DIGEST --prompt "Count the rows"
```

For the example, expect the writing guide, the review guide, then no guidance. If a download, hash or dependency fails, report the failing check. Never bypass it, request secrets in chat or silently fall back to a different package.

## 4. Connect the coding app and report the result

```sh
python3 -I app hooks --app codex --project "$TARGET" --trust-lock LOCK_DIGEST
```

Choose the actual app from `codex`, `claude`, `gemini` or `vibe`. This **prints** settings. Keep the installer at its trusted permanent path. The app owner controls whether the settings are enabled. Preserve existing hooks. Only make configuration changes when specifically authorized. A reviewed lock change requires a fresh approval. In a new session, use an ordinary matching request and verify that the host supplied the expected guide before reporting automatic routing.

Hand back the selected modules and reasons, changed paths, checks that actually ran, whether the app is connected and any missing access. Keep the two project files together in the ordinary review workflow. Leave repository permissions, publication and merging to the authorized workflow.

For an ongoing project, [the short agent note](ADOPTER.md) can be added to the target's existing instructions when that change is in scope. Keep this full installation guide with the installer.

## Maintaining this component

Read [the guide](README.md) and [current task](TASK.md). From this folder run `python3 -B -m unittest discover -s tests` and `python3 -B tests/check_mutations.py`. Keep the public example reproducible from the public catalog alone.
