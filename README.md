# Agent Stack

> **One repository for the agent stack.** Continuity, narrative, the install surface, and the issue log ship together, so they live together and move as one version.

[Try Agent Modules](agent_modules/README.md) to load writing, review, issue and handoff guidance from GitHub without an ACS account. For a coding agent, start with [the setup instructions](agent_modules/AGENTS.md).

The stack is four components that have always had to move together. Each used to live in its own repository and pin the other three, and most pull requests only moved those pins. The components now sit side by side in this repository, with their history. The plan of record is [#21](https://github.com/Pukujan/agent-stack-train/issues/21).

## What is here

| Folder | Component | Owns |
| --- | --- | --- |
| [`pcm/`](pcm/) | Project Continuity Modules | Execution continuity: tasks, checkpoints, push receipts, required PR gates, and the `continuity` CLI. |
| [`cgm/`](cgm/) | Content Generation Modules | Narrative and style: writing routing, human-sounding writing, output naming, visual direction, image generation. |
| [`acs/`](acs/) | Agent Custom Setup | The install surface: the hot-loader that wires PCM, CGM and OIO into a project, plus the coordination runtime. |
| [`oio/`](oio/) | Observational Issue Ops | The issue log: the issue form, the filer stamp, triage, and the close workflows adopters call. |
| root | Release train | [`stack-releases.json`](stack-releases.json), the certified version record adopters read today, and the checks in [`scripts/`](scripts/). |

Each folder keeps its own README, AGENTS.md, tasks and tests. Read the folder's own files before you change it.

## Where the move stands

1. **Freeze.** Done. The open pull requests in the four old repositories were merged or closed. The workflows that kept their pins in step (the mesh and the train refresh) were turned off and are now removed from this repository: one repository has one commit, so nothing needs syncing.
2. **Combine.** This repository now holds all four components with their history. One `gates` check runs every component's tests.
3. **Switch install.** Done. ACS's installer takes one checkout of this repository and installs PCM, CGM and OIO from its folders, all at that checkout's commit. OIO's reusable close workflows live in this repository's root [`.github/workflows/`](.github/workflows/), and the callers OIO installs name `Pukujan/agent-stack-train`.
4. **Release.** Partly done. Stack 1.0.0 is tagged [`v1.0.0`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.0). Release 1.0.1 ([`v1.0.1`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.1)) added the `OIO_RUNS_ON` runner setting. Release 1.0.2 ([`v1.0.2`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.2)) made Claude Code load and enforce the stack's rules: a `CLAUDE.md` bridge, guard hooks, and a required owning-issue check on pull requests. Release 1.0.3 ([`v1.0.3`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.3)) added issue logs for changes made straight through GitHub, reader-first pull requests checked in CI, a size limit on `CURRENT.md` with a monthly archive, and checkpoints that publish from component folders. Release 1.0.4 ([`v1.0.4`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.4)) added a startup warning when a task record is behind its issue, a Stop hook that refuses to end a session while work is only local or a pushed branch has no pull request with auto-merge, and archiving an oversized `CURRENT.md` at checkpoint time. Release 1.0.5 ([`v1.0.5`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.5)) made the Stop hook also blocks a retried stop and checks every branch the session committed to, the guard runs for Codex, Cursor and Gemini as well as Claude Code, HTML pages no longer need the human-sounding-writing skill, and a TLA+ model of the task lifecycle runs in CI. Release 1.0.6 ([`v1.0.6`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.6)) made agents ask for auto-merge only where a repository allows it, and only on pull requests from the owner or a trusted collaborator (a repository admin, or a login in its `AUTO_MERGE_AUTHORS` variable). Release 1.0.7 ([`v1.0.7`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.7)) made the guard run in WorkBuddy and DeepSeek Harness too, blocked an issue log stamped with another agent's session, and shipped a shared task board (`board.py`) and an issue-log record writer (`oio_record.py`) so adopters no longer write their own. Release 1.0.8 ([`v1.0.8`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.8)) made the guard read a repository's auto-merge setting correctly, and an agent taking the boss seat no longer blocks other sessions. Release 1.0.9 ([`v1.0.9`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.9)) made agents push at every stop but open a pull request only when the work is done or the branch reaches a size or age limit, post issue receipts at milestones instead of after every push, and are blocked from polling GitHub faster than once a minute. Release 1.0.10 ([`v1.0.10`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.10)) made the guard no longer asks for auto-merge in a repository whose default branch requires no check, so a pull request is not merged before CI runs, and it finds pull requests that GraphQL hides. CGM now helps with GitHub prose only: its always-on rule no longer tells agents how to write a project's own README, product pages or sites, its sales-arc route and its `html-demo` module are deleted, and it has seven modules. Release 1.0.11 ([`v1.0.11`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.11)) let an adopter's upgrade pass when its CGM adapter still lists the deleted `html-demo` module, which made every upgrade in 1.0.10 fail. Release 1.0.12 ([`v1.0.12`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.12)) made `--priority` in the issue-log writer resolve to the ontology's concept ID and stopped the OIO installer refusing a managed file that already holds what it would write, so voice-agent-research could upgrade. Release 1.0.13 ([`v1.0.13`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.13)) made the guard block deploying to the VPS by hand, refuse a task worktree on another task's branch, and stop holding sessions to old uncommitted changes in checkouts they only looked at, while teaching worktree cleanup to accept task branches whose slug differs from the task file and telling every session how to keep a VPS project warm. The current release, 1.0.14, is tagged [`v1.0.14`](https://github.com/Pukujan/agent-stack-train/releases/tag/v1.0.14): every pull request opens with a plain summary card, tool-written verification receipts, and visual-change warnings; `PROJECT.md` and `VALIDATION.md` establish the collaboration, Octo workspace, and four-layer validation system with live Octo and blinded multi-agent suites; and `cache_gc.py` adds tool-agnostic local cache cleanup and size/disk warnings. The train certifies it as `agent-stack-train`, so a manifest from the new installer passes `check-adopter`. Still to do: move the old repositories' open issues here, and archive the old repositories (never delete them).
5. **Move adopters.** Not done. Old pins keep working until each adopter moves. Once an adopter is on the one-checkout stack and listed in [`adopters.json`](adopters.json), the `upgrade-adopters` workflow opens its upgrade pull request for every new release. It needs the secret `STACK_UPGRADE_TOKEN` (scopes `repo` and `workflow`); without it, it only reports.

## Run the checks

[`ci.yml`](.github/workflows/ci.yml) runs these on every pull request and push to `main`. Each component's checks run from inside its folder. Every pull request into `main` from a branch of this repository has squash auto-merge armed automatically by [`auto-merge.yml`](.github/workflows/auto-merge.yml), and merges once `gates` passes.

```bash
(cd pcm && pip install -e ".[dev]" && PYTHONPATH=src python -m unittest discover -s tests)
(cd cgm && python scripts/validate_content_system.py --root . && python -m unittest discover -s tests)
(cd acs && python -m pytest modules/coordination/multi-agent-hotload/v0.1.0/tests -q)
(cd oio && pip install -r requirements.txt && python -m unittest discover -s tests)
python scripts/check_manifest.py --self
```

## The release train

Adopters still pin the stack through the train, as before the move.

| Document | Lives in | Owns |
| --- | --- | --- |
| [`stack-releases.json`](stack-releases.json) | **this repository** | The certified versions: one entry per component, with version, commit, and role. |
| `stack-manifest.json` | **each adopter** | That adopter's pins: which train it follows, and either `agent-stack-train` alone (installed from one checkout of this repository) or one pin per component (installed before the move). |

The adopter manifest shape is [`stack-manifest.schema.json`](stack-manifest.schema.json). Versions are not copied into this README; [`stack-releases.json`](stack-releases.json) is the one answer. The train was last refreshed from the old repositories' default branches when they were frozen. Nothing refreshes it now; a pull request changes it.

To check an adopter's pins in CI:

```bash
python scripts/check_manifest.py --manifest stack-manifest.json \
  --train-url https://raw.githubusercontent.com/Pukujan/agent-stack-train/main/stack-releases.json
```

The check fails closed: a missing component, a version or commit that disagrees with the train, a manifest that pins a component the train does not certify, or an `agent-stack-train` pin next to component pins all exit non-zero.

**A stack document may not restate a current component version or commit.** It points at `stack-releases.json` instead. `scripts/check_prose_pins.py` fails this README, `AGENTS.md` or `PROJECT.md` when one states a pin the certified set does not name.

## License

Everything in this repository is licensed under the Functional Source License, Version 1.1, ALv2 Future License (FSL-1.1-ALv2). Each version becomes available under the Apache License, Version 2.0 two years after it is published. FSL is source-available, not OSI open source. Commits published under the Apache License, Version 2.0 before the move stay available under it. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).
