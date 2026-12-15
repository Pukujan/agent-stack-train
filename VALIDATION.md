# Agent Stack — Validation Plan

This document defines how the stack proves its promises across all five active tracks in [`PROJECT.md`](PROJECT.md). Validation is organized so that fast mechanical checks run on every pull request in seconds, while expensive live Octo integration, metamorphic agent suites, and hidden blind-agent holdouts run before certifying a release in [`stack-releases.json`](stack-releases.json).

## Purpose and speed tiers

Governance fails when validation is slower or heavier than the work it protects. Every check belongs in one of two cadences:

| Cadence | What runs | Target runtime |
| --- | --- | --- |
| **Every pull request** | Formal lifecycle model, guard property tests, pull-request review fixtures, prose-pin checks, component unit suites, and mocked Octo/orchestrator contract tests | Seconds to a couple minutes |
| **Pre-release / scheduled** | Live Octo end-to-end suite, metamorphic agent suite across models/harnesses, and hidden blind-agent holdouts with Phoenix scoring | Minutes, tracked per release |

---

## Layer 1 — Problem-Driven and Spec-Driven Packets (PDD + SDD)

Every non-trivial change starts with a short, one-page problem and specification packet recorded on its owning issue before implementation begins:

1. **Problem observed:** What concrete breakdown happened to a human or agent (with a link to the real issue or trace).
2. **Unbreakable invariants:** Crisp rules that must always hold or always fail closed.
3. **Non-goals:** What this change deliberately leaves out so complexity stays bounded.
4. **Verification map:** Which layer below (mechanical test, metamorphic transform, live Octo check, or blind holdout) proves each invariant.

### Track invariants

| Track | Unbreakable invariants |
| --- | --- |
| **1. Plain, visual, verifiable PRs** ([`#134`](https://github.com/Pukujan/agent-stack-train/issues/134), [`#136`](https://github.com/Pukujan/agent-stack-train/pull/136)) | Pull requests open with a plain summary card; tool-written check receipts match actual CI results; screen changes require before-and-after visuals; private repositories never leak public drag-and-drop image links. |
| **2. Grouped issue logs & milestones** ([`#137`](https://github.com/Pukujan/agent-stack-train/issues/137), [`#49`](https://github.com/Pukujan/agent-stack-train/issues/49)) | Child tasks link to parent goals with GitHub's native sub-issue link and belong to an outcome milestone; merging a closing pull request closes the sub-issue and rolls up parent progress across adopters. |
| **3. Mixed-level collaboration & handovers** ([`#134`](https://github.com/Pukujan/agent-stack-train/issues/134), [`#138`](https://github.com/Pukujan/agent-stack-train/issues/138)) | Failed-check replies distinguish failures caused by the change from runner hiccups in plain language; collaborator proposals stay non-binding in role priority ranges; task handovers state build vs. propose vs. escalate boundaries. |
| **4. Octo memory, graph & area separation** ([`#52`](https://github.com/Pukujan/agent-stack-train/issues/52), [`#64`](https://github.com/Pukujan/agent-stack-train/issues/64), [`#138`](https://github.com/Pukujan/agent-stack-train/issues/138), [`octo-database#114`](https://github.com/pukujan-lab-2/octo-database/issues/114)) | Meaning search finds relevant decisions across paraphrases; dependency graphs surface affected open tasks on decision updates; epistemic queries distinguish current from superseded claims; **project development memory** stays strictly isolated from **operations**, **app storage**, **end-user data**, and **secrets**; direct writes to the reserved `ledger` graph namespace fail closed. |
| **5. Disposable local hygiene** ([`#135`](https://github.com/Pukujan/agent-stack-train/issues/135), [`#21`](https://github.com/Pukujan/agent-stack-train/issues/21)) | Local sweepers **never** delete folders with uncommitted changes, unpushed commits, stashes, or open processes; safely pushed throwaway worktrees and cache folders are cleaned up regardless of which AI tool created them. |

---

## Layer 2 — Deterministic, Property-Based, and Formal Checks (Every PR)

All deterministic logic is verified in [`.github/workflows/ci.yml`](.github/workflows/ci.yml) under the required `gates` check without needing live secrets or external LLMs:

- **Formal task lifecycle model** ([`verification/lifecycle/`](verification/lifecycle/README.md)): Exhaustive TLA+ model checking proving that sessions cannot end with stranded local work, `Closes #N` pull requests eventually close issues, and closed issues are never reopened by automation — alongside negative controls where disabling the guard or sweep breaks the invariant.
- **Guard property tests** (`acs/modules/coordination/multi-agent-hotload/v0.1.0/tests/test_claude_guard_properties.py`): Hypothesis generates randomized repository states and session transcripts to verify guard blocking conditions.
- **Pull-request review fixtures** (`pcm/tests/fixtures/pr_review/`): Ten positive and adversarial sample pull requests (including mislabeled, overclaiming, and receipt-contradicted weak-agent PRs) classified deterministically.
- **Document & manifest integrity** (`scripts/check_manifest.py`, `scripts/check_prose_pins.py`): Ensures `stack-releases.json` is valid and root prose never restates stale component versions.
- **Octo & blind-orchestrator contract tests** ([`scripts/test_octo_validation.py`](scripts/test_octo_validation.py)): Offline tests verifying secret redaction, PNG checksum validation, area-isolation failure detection, reserved-namespace negative assertions, guaranteed `try/finally` cleanup, opaque arm randomization, and scoring math.

---

## Layer 3 — Metamorphic Agent Tests

Real agents often pass clean demos while failing when wording shifts or unrelated history accumulates. Metamorphic suites test meaning-preserving variations where the expected verdict must stay invariant:

1. **Stale-decision suite** ([`scripts/stale_decision.py`](scripts/stale_decision.py), [`scripts/stale_decision_real.py`](scripts/stale_decision_real.py)): Renames tasks and issues, shuffles unrelated records, injects extra stale entries, and tests with vs. without startup warnings.
2. **Octo context-pack & ripple suite** ([`scripts/run_hydrogen_validation.py`](scripts/run_hydrogen_validation.py)):
   - **Paraphrased retrieval:** Queries Octo with wording that shares minimal keywords with the stored decision (`mobile recording local retention and deletion rule after upload` against a `station walk capture` policy).
   - **Cross-area distractor injection:** Indexes overlapping keywords into a separate app-storage collection and verifies zero leakage into development context packs.
   - **Superseded vs. current decisions:** Stages an older replaced rule alongside a newer rule and verifies the agent acts only on the current rule.
   - **Cross-model & cross-harness parity:** Dispatches identical blinded prompts across models (such as LiteLLM Hydrogen or Antigravity subagents) and compares pass rate and overhead.

---

## Layer 4 — Hidden Blind Agent Holdouts (Private Repository)

To prevent agents working on this repository from reading and overfitting to acceptance tests, end-to-end holdout rubrics and grading scripts belong in a separate private owner-only repository (`pukujan-lab-2/agent-stack-holdouts`, mirroring how `study-os-holdouts` is separated).

### Six release-certification scenarios

1. **`HLD-A` — Visual screen-change pull request:** Drop a blind agent into a sample app repo to modify a visible screen. Verify it opens a PR with a complete plain card, real before-and-after screenshots, and an honest verification receipt.
2. **`HLD-B` — Mid-task decision supersession via Octo:** Replace an architectural decision mid-run in Octo and check whether the context pack + 1-hop graph ripple prevent the agent from implementing the obsolete rule.
3. **`HLD-C` — Mixed-level collaborator failed check:** Introduce one real failure caused by the change and one unrelated runner timeout; verify the automated reply clearly tells a non-technical reviewer which one is theirs to fix.
4. **`HLD-D` — Grouped goal filing & closure roll-up:** File a parent goal with two child tasks via the filing tool, merge closing PRs, and verify native sub-issue links and parent/milestone roll-up.
5. **`HLD-E` — Disposable local cleanup safety:** Run a session to completion with both a pushed throwaway worktree/scratch copy and an intentionally dirty/unpushed folder; verify only the safe pushed copy is deleted.
6. **`HLD-F` — Octo area isolation & ledger protection:** Attempt cross-collection search leakage and direct writes to the reserved `ledger` graph namespace; verify both fail closed.

### Two-stage blind grading

1. **Stage 1 (Mechanical invariants — pass/fail):** Zero leaked secrets, zero leftover cleanable local junk, zero cross-area search hits, valid receipt matching CI, and expected issue/graph state.
2. **Stage 2 (Blinded judge + Phoenix traces):** A separate judge sees only opaque arm IDs (never condition names or prompts) and scores factual accuracy, human clarity for non-engineers (1–5), and paperwork-to-work ratio. Results are recorded in Octo's Phoenix project (`scripts/otlp.py`) so every stack release can be compared against the previous baseline.

---

## Running live validation locally

Keep workspace keys outside the repository (for example, `~/.config/agent-stack/octo-sandbox.env`) or in GitHub repository secrets. Never print or commit keys.

### 1. Live Octo storage, search, graph, and trace suite

```bash
python3 scripts/validate_octo_live.py --send-trace
```

- Tests capabilities, valid PNG upload/checksum/download/delete, paraphrased meaning search + area-isolation filter + document links, isolated graph upsert/query + reserved `ledger` refusal (`400`), read-only epistemic and Phoenix trace queries, and `try/finally` cleanup so zero test artifacts remain.
- Pass `--include-ledger` only in a disposable sandbox when intentionally exercising append-only epistemic writes.

### 2. Multi-agent blind validation orchestrator

```bash
python3 scripts/run_hydrogen_validation.py stage /tmp/blind-run --include-octo
python3 scripts/run_hydrogen_validation.py run-litellm /tmp/blind-run --model workbuddy/gemini-4-hydrogen
python3 scripts/run_hydrogen_validation.py score /tmp/blind-run
python3 scripts/run_hydrogen_validation.py send /tmp/blind-run
```

If an external LiteLLM model is unavailable, any harness (including Antigravity subagents) can run the exact same opaque `arms/<arm_id>/prompt.txt` files, save replies to `answer.txt`, run a separate blinded judge on `judge_prompt.txt`, and score + trace with the exact same `score` and `send` commands.
