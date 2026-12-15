# Multi-agent hotload coordination

**Install surface** for agents told to load the agent hot-loader into a working repo. This ACS module does **not** replace PCM, CGM, or OIO. It hot-loads **all four** together:

1. **FULL PCM** — continuity/checkpoints **plus** PR-only workflow, required CI gates, branch-protection + auto-merge preference, fail-closed gates, issue receipts
2. **FULL CGM** — all seven modules + `human_output_contract` (not HSW + writing-direction only)
3. **OIO** — the observational issue-log surface (ontology, issue form, triage workflow, `AGENTS.md` guidance block)
4. **This runtime** — join-order roles, boss lease (**minutes**, default 30), claim-file FIFO claim queue, agent-less watchdog (~10m), proposals, claim → PR (executed by `scripts/seat_protocol.py`)

Component versions are **not** restated here. This pack ships in `agent-stack-train` next to PCM, CGM and OIO, so one checkout of that repository installs them all at one commit; the adopter follows the release train through its own `stack-manifest.json` (an empty `agent-stack-train` pin). See [SPEC.md](SPEC.md) §1. Pin and reference PCM/CGM/OIO only — **do not copy** their source into ACS. A slim subset is an **incomplete install** for ACS and every hotloader adopter.

**Version:** 0.1.0  
**Harness:** `coordination`  
**Path:** `modules/coordination/multi-agent-hotload/v0.1.0/`  
**Owning issue:** [#11](https://github.com/Pukujan/agent-custom-setup/issues/11)

ACS is the source of truth for this pack. Desktop paths are deploy mirrors only — sync **from ACS → mirrors** after an accepted merge.

## Done when (install criteria)

An agent that was told to load this hot-loader into a working repo has finished only when **all** of the following are true:

- [ ] **FULL PCM** from the stack checkout's `pcm/`, used for continuity/checkpoints **and** GitHub governance (PR-only, required CI, protection/auto-merge preference, fail-closed) per [`docs/adopter-enforcement.md`](https://github.com/Pukujan/project-continuity-modules/blob/main/docs/adopter-enforcement.md). Still not the proposal layer.
- [ ] **FULL CGM** from the stack checkout's `cgm/`, with **all seven** module ids + human_output_contract docs. Route README via writing-direction; human-facing prose via hsw (default ON); HTML pages need no writing module; basenames via hon. Not a two-module subset.
- [ ] **OIO** from the stack checkout's `oio/`, installed into the adopter (issue-log surface + `AGENTS.md` guidance block). A component that cannot run is reported **PARTIAL**, never OK.
- [ ] The adopter's `stack-manifest.json` is written with an **empty `agent-stack-train` pin** (follows the train) and a `check_manifest.py` CI step is added.
- [ ] **This runtime** is loaded: [HOTLOAD.md](HOTLOAD.md), [ROLES.md](ROLES.md), [BEHAVIOR.md](BEHAVIOR.md), [PROPOSALS.md](PROPOSALS.md), and a valid assignment with **boss_failover** (minutes + `claim_queue`) + **watchdog** (agent-less) + full `pins.pcm` / `pins.cgm`.
- [ ] `hotload_check` passes (enforces full pin module lists on the assignment example).

Missing any of the four, or using a slim PCM/CGM subset, is an incomplete install.

## Role fill order (binding)

Tool identity (Grok / Claude / Codex / …) **does not** assign roles. **Live join/continue order** does:

1. First agent that opens the hot-loaded working repo and continues = **decision boss**
2. Next continuing agent = **coder1**
3. Next = **coder2**, …

Assignment list may **seed** order; live join/continue order **fills** roles. See [ROLES.md](ROLES.md).

## Boss lease vs agent-less watchdog

| | Boss lease / failover | Watchdog |
| --- | --- | --- |
| Cadence | **Minutes** (default **30**; range **15–120**) | ~**10 minutes** |
| Runner | Agents emit check-in stamps; after vacancy, FIFO `claim_queue` on the claim file | **Cron / GitHub Action / script only** — no LLM, no peer agent |
| Effect | Vacant seat after TTL; **front of queue** takes boss; old boss rejoins at **end** | Liveness flags; may write `vacant` in claim file after lease TTL |
| Must not | Auto-reclaim for returning boss; skip zombie re-read | Make product decisions or appoint a new boss agent |

**Watchdog ≠ failover.** Schema separates `lease_ttl_minutes`, `claim_queue`, `watchdog_interval_minutes`, and `idle_window`.

**Zombie:** on wake, re-read the claim file. If vacant/not you → reject boss actions; worker or re-queue; optional issue comment `lost lease → rejoining queue`; no out-of-band DM.

Progress signals: **GitHub primary** (commits on claim branch, PR updates, dated progress comments, claim/`claim_queue`). Optional local telemetry secondary only.

Logic: fresh heartbeat → noop; stale + recent git/PR → nudge, keep boss; stale + idle past window → at risk; past lease TTL → write vacant; agents enqueue afterward.

Details: [HOTLOAD.md](HOTLOAD.md). Skeleton: `scripts/watchdog_check.py`, `workflow-stubs/watchdog.yml`.

## Install / hotload

**One command prepares and validates the adopter's coordination surface:**

```bash
# From an agent-stack-train checkout at the stack commit your project approved:
python acs/modules/coordination/multi-agent-hotload/v0.1.0/scripts/acs_install.py \
  --adopter-root "$ADOPTER_ROOT"
```

`acs_install.py` is a gated conductor ([SPEC.md](SPEC.md)). It installs from the
agent-stack-train checkout it runs in (or `--stack-root`), reads each
component's version from that checkout and refuses one that is missing a
component, requires the adopter to **already** carry a CGM `.content-system/`
adapter (authoring that adapter is CGM's job, not ACS's), classifies every path
it would touch (refusing to clobber a foreign or hand-edited file, and refusing
a symlinked target), writes `.coord/assignment.json` + `.coord/hotload.lock.json`
+ `stack-manifest.json` (an empty `agent-stack-train` pin — follows the train),
runs `hotload_check.py` with rollback on failure, then invokes OIO's own
installer from the checkout's `oio/`. It never clones, fetches, or vendors.
`--dry-run` shows the plan and writes nothing. When OIO cannot be installed (an
unsupported platform) it reports state **PARTIAL** with a non-zero exit and the
one command that finishes it — never a fake OK. It does **not** enable branch
protection or auto-merge; those stay human GitHub steps (printed at the end).

Then:

1. Ensure agent-stack-train is checked out at the approved commit (`git fetch`, re-read ACS's `POLICY.md` + `registry.json`).
2. Point the agent (or session brief) at this module path.
3. On start, follow **[HOTLOAD.md](HOTLOAD.md)** (PCM → CGM → OIO → this pack).
4. Confirm join order / lease / queue / watchdog config in `.coord/assignment.json` (edit the `agents` seed list and `check_in` to match your seats and issue).
5. Ensure the adopter has `.content-system/` listing all seven modules. CGM is the stack checkout's own `cgm/`.
6. Re-run the validator any time:

```bash
python acs/modules/coordination/multi-agent-hotload/v0.1.0/scripts/hotload_check.py \
  --adopter-root "$ADOPTER_ROOT"
```

`hotload_check` runs `validate_content_system.py` and **fails** unless stdout starts with `VALID`. No HSW-only shortcut.
7. **After VALID:** MUST load modules per [`docs/writing-routing.json`](https://github.com/Pukujan/content-generation-modules/blob/main/docs/writing-routing.json) / [`ACS_VERIFY.md`](https://github.com/Pukujan/content-generation-modules/blob/main/docs/ACS_VERIFY.md) (README/product → writing-direction; PR/issue/docs/commits → hsw (default ON); HTML pages → no writing module (agent-stack-train#81); basenames → hon). Paste `acs_prompt_inject.system_block` (see [`PROMPT_INJECT.md`](PROMPT_INJECT.md)) into the agent system prompt at **boot** (always_on; not per-task). Soft = no NLP CI; language is MUST/APPLY.

## Binding owner rules (summary)

1. **Join/continue order fills roles** (first = decision boss; next = coder1…). Seed list optional; live fill wins.
2. Decision boss **may also do tasks**; deciding wins on conflict.
3. Boss seat is a **lease in minutes** (default 30; 15–120) with check-in stamps; missed check-in past TTL vacates the seat.
4. After vacancy: **FIFO `claim_queue`** on the claim file; front takes boss; returning boss joins at **end**.
5. **Zombie:** re-read the claim file on wake; reject boss actions if not named; worker or re-queue; optional issue comment; no DM.
6. **Watchdog is agent-less** (cron/Action/script, ~10m); agents only emit stamps.
7. Reuse **FULL PCM** and **FULL CGM** as pins — never vendor their trees; never ship a slim subset.
8. Human-readable titles under the CGM stack (README → writing-direction; other prose → hsw).
9. Ticket parent/child notes only — no DAG engine.
10. Never commit secrets; never force-push; never commit straight to `main`.
11. **Working-repo scope (binding):** code, claims, PRs, and boss actions only on the hot-loaded working repo; foreign repos = proposed issue/ticket only (no code/claim/PR/boss there).
12. **External research gate:** see [BEHAVIOR.md](BEHAVIOR.md) (selective MUST/MUST NOT + provenance checklist; not always-on).

## Layout

| Path | Role |
| --- | --- |
| `HOTLOAD.md` | Startup load order + lease vs agent-less watchdog + queue |
| `SPEC.md` | Normative install contract: state machine, per-artifact gate, platform matrix |
| `ROLES.md` | Join-order fill, boss vs workers, failover, zombie |
| `BEHAVIOR.md` | Normative ops summary |
| `PROPOSALS.md` | Propose → ACCEPT/REJECT → claim → PR |
| `README.md` | This file |
| `NOTES.md` | Operator notes |
| `module.json` | ACS multi-setup metadata |
| `pins.json` | Module shape only (CGM module list/count; ACS module id) — not a version pin |
| `schema/assignment.schema.json` | Assignment + boss_failover + claim_queue + watchdog |
| `examples/assignment.example.json` | Example with lease/queue/watchdog/standby |
| `scripts/acs_install.py` | Gated conductor: plan → classify → write → validate → install OIO |
| `scripts/hotload_check.py` | Validate pack + assignment |
| `scripts/check_pins.py` | Fail if the pack's own projections drift |
| `scripts/seat_protocol.py` | Seat state machine: the ROLES.md lease/queue/zombie/history rules as code + CLI |
| `scripts/watchdog_check.py` | Agent-less watchdog skeleton (delegates vacancy + lease check to `seat_protocol.py`) |
| `scripts/board.py` | Task board: add, claim, release and list tasks in one locked `.coord/board.json`; claims are exclusive and forcing is recorded |
| `scripts/dev_root_check.py` | Flag (and optionally clean up) anything in the dev root that is not a single main checkout |
| `scripts/cache_gc.py` | Remove a finished task's cache worktree and scratch folder (`finish`), inspect size/warnings (`status`), or sweep idle entries (`gc`, dry run unless `--yes`), keeping anything with unsaved git work or a running process |
| `workflow-stubs/watchdog.yml` | GH Action stub (copy into consuming repos) |
| `formal/install.tla` | Model-checked state machine (safety + idempotence + fail-closed) |
| `formal/seat.tla` | Model-checked seat protocol (one boss lease, FIFO queue, append-only history, watchdog never appoints) |
| `holdouts/HLD-0001-blind-rubric.md` | Hidden holdout: blind install into a non-empty repo |
| `holdouts/HLD-0002-seat-protocol-blind-rubric.md` | Hidden holdout: blind agents coordinate seats (Pass 3) |
| `holdouts/HLD-0002-harness.py` | Build / prompt / score harness for the HLD-0002 sandbox |
| `holdouts/HLD-0002-run-2026-10-13.md` | Executed HLD-0002 run: raw artifacts + per-criterion score |
| `tests/` | PDD/SDD/TDD/metamorphic/differential tests (see [SPEC.md](SPEC.md) §8) |

## Version source (do not vendor, do not copy pins)

Component versions are **not** listed in this pack. Each comes from the
component's own version file in the same agent-stack-train checkout, and the
release train (`stack-releases.json`) certifies them. The adopter's
`stack-manifest.json` follows the train with an empty `agent-stack-train` pin.
See [SPEC.md](SPEC.md) §1.

## Related ACS docs

- [`POLICY.md`](../../../../POLICY.md) · [`registry.json`](../../../../registry.json) · [`AGENTS.md`](../../../../AGENTS.md)

## Adopter root README (product-only)

Hotload may pin CGM for install. The **working-repo root README** stays product story only (audience, problem, features, evidence). No CGM methodology theater; no image-generation README section (provenance in `.content-system/asset-manifest.json`). CGM / #25; see [README_PLAYBOOK.md](https://github.com/Pukujan/content-generation-modules/blob/main/docs/README_PLAYBOOK.md).
