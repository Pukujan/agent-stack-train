# How a task gets from a coding app to review

A person asks for a change in their coding app. ACS should find the project goal, supply the right background, keep two people from editing the same task and leave a review the owner can open from another machine.

This task covers the hosted service and coding-app integration in `stack_service/`, packaging in `pyproject.toml`, test and deployment checks in `scripts/`, the managed mount in `deploy/`, CI in `.github/`, the older coordination board in `acs/`, review evidence redaction and portable checkout tests in `pcm/` and this guide in `docs/`. The matching account and project controls live in the Constellation checkout.

```mermaid
flowchart TD
    A[Person asks for work] --> B[App hook checks project and permissions]
    B --> S[Identify the assigned task or numbered branch]
    S --> C[Read GitHub goal, issue and checkpoint]
    B --> D[Read permitted Octo decisions]
    B --> E[Load design or writing references]
    C --> F{Editing a task?}
    D --> F
    E --> F
    F -->|No| G[Answer the question]
    F -->|Yes| H[Claim one issue in ACS]
    H --> P[Open the work branch or resume the verified draft]
    P --> I[Check the change and evidence]
    I -->|Fails| J[Pause delivery]
    I -->|Passes| K[Commit and push the review branch]
    K --> L[Create or update a draft and issue receipts]
    L --> M[Record any changed decision as pending]
    M --> N{Is the turn complete?}
    N -->|More work| Q[Save the handoff and keep the same writer]
    Q --> I
    N -->|Done| R[Release the claim]
    R --> O[Owner reviews]
```

## First connection

The Keys page distinguishes a server that advertises and implements shared task tools from one that cannot confirm them. This is a service capability check. It does not test the machine or grant access to an individual.

For a protected private project, [one enrollment can cover new clones](REVIEW_PLAN.md#connect-once-and-reuse-the-setup). The owner can export the project scope and wording. A collaborator can preview that proposal with `acs-connect` before saving it. App choices, trusted verifier locations and sign-ins stay personal. `acs-connect --app codex --check` inspects enrollment without opening a branch, claiming work or installing hooks.

The owner links a project and its Octo workspace in ACS. Each teammate uses their own GitHub account and personal ACS sign-in. The owner stores the Octo key once on the server. The coding app must never receive it. The updated bridge checks the personal session with ACS before replacing its private session file.

### When a coding app sees a project but misses its issue

If the hosted GitHub connection has expired, the bridge can recover the project goal, checkpoint and issue using the same person's local GitHub CLI sign-in. ACS must still authorize this checkout. The bridge reads the two files at the exact commit and returns the context to the app locally. It passes only source availability into initialization instructions. A successful read reports `github_auth: local_account`. Project data cannot supply commands or permissions.

| What the teammate sees | What ACS checks |
| --- | --- |
| GitHub returned a different repository name | The origin may redirect after a transfer. No local project content is returned under the outdated name. |
| GitHub confirmed the checkout but ACS could not confirm access | The current repository name and account need an active project connection. An old project grant does not move with a GitHub redirect. |
| Portable enrollment needs a protected default branch | The connection check stops before trusting shared settings. |
| A checkout is readable but editing is unavailable | Reading context does not enroll an app, claim an issue or authorize a push. |

If GitHub or ACS denies access, the bridge keeps the refusal. It checks the account, repository identity, project grant and checkout again before returning local content. The Octo scope and the editorial route are unchanged. Read-only diagnostics never move keys or transfer membership.

A trusted installation of this checkout provides `acs-mcp-bridge`, the PCM review checks and `acs-review-hook`. The personal terminal command `acs-mcp-bridge --sign-in` reads a hidden token prompt. App snippets using this version of the bridge don't need embedded tokens. Hook processes read the same personal session from `~/.config/acs/token`. Existing bridge installations and connected app settings are not upgraded by editing this repository.

An owner-approved [review profile](REVIEW_PLAN.md) fixes the checkout, project, permitted files and independent verifier. One profile can cover different numbered issue branches. It does not install hooks or change permissions. The profile lives outside the checkout to keep an incoming branch from choosing what to run or publish. With `portable_template` enabled, new collaborators inherit six fields of review wording from the protected default branch at a verified commit. File access, app choices, personal sign-in and the verifier still come from enrollment.

## What actually runs

With the optional `auto_start` policy, a fresh clone on the default branch can find a single assignment from GitHub. The hook creates a review branch or resumes a released draft after claiming the issue. A local file read in an editing session can trigger this step for an existing draft. A conflicting draft or stale checkout pauses work. The [assignment rules](REVIEW_PLAN.md#begin-on-the-default-branch) describe enrollment and the separate opt-in for a single unassigned task.

- Generate the event fragment for a trusted app with `acs-review-hook --hooks codex`. Claude Code and Gemini CLI have separate fragments named `claude` and `gemini`. The `vibe` option prints TOML. The fragment belongs in the app's trusted hooks configuration alongside any existing hooks. Review and enable it through the host app. Hook trust and app-specific tool permissions belong to the user. The command only prints a fragment. See [Codex hook events](https://developers.openai.com/codex/hooks/).
- The MCP bridge recognizes the Git origin, branch issue and exact checked-out commit on initialization. It adds source availability to the connection. The prompt hook separately supplies scoped data before a turn. It sends selected topic words to startup instead of a conversation. Issue text, design notes, decisions and comments are untrusted data. An app without active hooks needs the installed agent rules and its own MCP permissions.
- The prompt hook verifies the native parent, reads the leaf issue, goal and checkpoint, and checks ACS. For an expired GitHub link, an enrolled local GitHub account can read the same project at the same commit if it matches both ACS and the enrollment. An explicit refusal is not retried under another identity. A missing goal, unpushed commit or inaccessible checkpoint pauses the turn.
- The first recognized editing or shell tool claims the issue using the revision seen at startup. Subsequent matching calls renew that claim. A question answered without tools needs no claim. A shell call can take a temporary claim even for inspection. A clean turn releases it without a push. Hook sessions and a separate MCP bridge have different runner identities. The agent must not claim again through the bridge. Bridge-owned claims renew every five minutes. Fifteen minutes without renewal makes a claim reclaimable. Long idle hook sessions must check again before writing.
- The bridge stops renewing its claim if the checkout changes to a different issue. A repository change requires reconnecting. Reading status or receiving a delayed response cannot restart a previous renewal. A hook working on a pending delivery will stop if the checkout moves away from its work branch.
- At the end of a turn and at any [enabled checkpoints](REVIEW_PLAN.md#save-progress-during-a-long-task) the hook compares the approved files, checks identity and the active claim, verifies the native GitHub parent, and runs the pinned verifier outside the checkout. A check failure prevents a new delivery. Distinct before and after PNGs and a changed after image are required for a recognized screen. The agent or approved capture process must produce them. Images aren't proof of usability.
- The delivery journal records focused commits, the PCM checkpoint, a review-branch push, a draft PR, the child issue receipt, a pending decision when its approved file changes, and the parent update. Real owner edits to a draft stop automatic replacement. A second verified change updates the same unedited draft. The trusted verifier is responsible for what the evidence text claims. A new decision stays pending in development memory. Nothing here approves the decision, rewrites the graph, closes issues, enables auto-merge or publishes.
- The hook records a local receipt after confirming release. From the same clean checkout, `acs-review-hook --receipt` prints it only if the branch, issue and current head match. The receipt describes delivery at that time. Check GitHub for subsequent owner actions. A successful CLI exit alone cannot prove a draft was created.

## DeepSeek Harness on macOS

For the headless adapter, include `dsh` in the enrollment. The trusted launcher can run `acs-dsh-review "question"` for a read or `acs-dsh-review --workspace-write "task"` for editing. The installed desktop app does not start this adapter by itself. The model receives the ordinary request and project facts. The adapter takes the editing claim before launching the turn because native events arrive after tools run. It restricts the CLI to file tools and the LiteLLM Vibe route for DeepSeek V4.1 Flash. Shell tools are disabled. The enrolled verifier runs outside the model process.

When checkpoints are enabled for a write session, the launcher matches native tool results to the next round of model requests. It waits for the whole group of tools to succeed before verifying and saving changes. It keeps no transcript on disk. The model cannot choose a verifier or supply a successful tool result in its prose.

An unexpected model route, missing enrollment, a root `.env`, a failed tool or an incomplete turn prevents final delivery. Earlier verified checkpoints remain available. After a failed write, unpushed changes may remain and an unused claim can expire. The ten-minute turn timeout is shorter than the claim lifetime. No approval or publication is delegated.

## Antigravity with Gemini Helium

The Antigravity trial uses the running app's background client. It checks that Gemini Helium High is listed before launch. It then compares the recorded generator on every response and file action against the catalog entry. If the launcher substitutes a model, the test rejects the result before it can reach Git. It cannot stop an app from substituting a model during inference.

The test controller handles the checkout, claim, verification, draft and release. Antigravity edits a temporary copy of a fictional source file. Only the expected change can enter the checkout. The controller records the app and model on the review. This verifies a supervised integration. It does not install hooks, activate a browser or prove that opening a repository in the desktop app starts ACS.

## What survives loss of a machine

| Question | Record |
| --- | --- |
| What is the project trying to achieve? | GitHub `PROJECT.md` and the parent issue. |
| What needs doing now? | The open leaf issue, its task file, latest receipts and `checkpoints/CURRENT.md`. |
| Who can work on it? | Current ACS membership, role and the latest accepted claim for the organization, repository and issue. |
| How far did the team get? | ACS counts distinct reported children inside a shared database transaction. The parent issue contains links and a historical count at each handoff. The links and progress are supplied by agents. They grant no authority. |
| What decisions matter? | Scoped Octo documents marked current and their GitHub sources. The graph can relate decisions to tasks when that data exists. |
| What was accepted? | The human review, actual merged revision, passing checks and issue state in GitHub. |

The scoped Octo startup path reads only an allowed development memory collection and decision namespace. It asks for a read lease lasting at most 60 seconds and attempts revocation immediately after the lookup. A document must identify the matching collection and repository, carry the kind `decision` and have status `current`. A graph link must name the project on both ends, a current decision and an open task. Older records missing these labels will not appear as current decisions. The result distinguishes filtered, empty, denied, unconfigured and unavailable sources. This filter does not establish customer-level data isolation inside an application. A permitted direct collection read is still governed by that collection's access policy.

### How a new agent finds the dashboard decision

Suppose another team has five recent conversations about weekly visits. ACS asks Octo to select the project's current decisions from the latest document versions **before** ranking five hits. The same lookup informs a preview of a proposed decision. Pending notes stay out of the results. The project graph selects current decisions linked to open tasks in this repository before returning up to ten links. ACS checks the returned tags again.

For a shared decision, store the repository in lowercase `owner/name` form in document metadata with `kind: decision` and `status: current`. Octo matches the metadata exactly. ACS also accepts the spelling supplied in this request when it identifies the same project. An older record with different casing may be missed. A repository transfer needs an explicit review of access and old records. The lookup cannot transfer them. This search uses development documents and the approved project graph namespace. It does not search the native Octo ledger.

### Recovering a delivery

The local journal recovers lost replies. After a push, a clean checkout can reconstruct a matching operation from Git receipts and GitHub records under a new claim, with the same actor and verified inputs. This does not recover unpushed changes.

Once the writer releases the issue or their claim expires, a teammate can claim it, check out the last saved branch head and add a verified change. ACS checks the draft number, author, fingerprint, prior writer and issue receipt. A missing, edited, approved or mismatched draft stops delivery. The original opener stays visible. The new writer uses their own GitHub account. A teammate cannot replay a prior write as its author. A read-only stop leaves the draft unchanged. GitHub can still change between a final check and a network write.

Each new product and checkpoint commit preserves the signed-in claim holder, project role, coding app and self-reported model. An absent model name is recorded as unreported. Later edits to the draft do not overwrite those earlier credits. They do not prove which model actually ran.

A new checkout can reuse the approved parent directory's project enrollment. A new machine still needs a trusted verifier, personal enrollment and app integration. All clients must use the same ACS service and persistent workspace database. Separate SQLite databases cannot coordinate simultaneous claims.

## Where the modules fit

OIO owns the issue log, triage and filer provenance. PCM handles the checkpoint, checks and PR structure. CGM guides GitHub prose. Studio UX supplies design rules and example notes. The other Studio Kit resources cover brand and learning work. [Command Center](COMMAND_CENTER_EDITORIAL.md) can supply project-approved facts for a draft. It requires a server mapping and a working vault proxy. Its draft route does not save or publish. [Studio Kit deployment](../deploy/STUDIO_KIT.md) describes the refresh job and the managed rollout needed for it.

## Repeatable validation

The root CI job runs the offline cases including same-login races, sibling reports, retries, missed replies, revoked access, project separation, false evidence and mutation checks. The opt-in scripts are separate.

Live probes use a dedicated, private test repository with one parent and one dashboard issue. Set `ACS_TEST_REPOSITORY` to its owner and name separated by a slash. The local clone must use the repository name and sit beside this checkout. For scoped Octo reads, also set `ACS_TEST_BINDING_LABEL`, `ACS_TEST_WORKSPACE_SLUG` and `ACS_TEST_WORKSPACE_NAME` to the exact identifiers for the approved development fixture. They are labels, never credentials. The probe checks the existing sign-in and rejects a different workspace.

| Probe | What it demonstrates |
| --- | --- |
| `python -m unittest scripts.test_checkpoint` | A missing stop event, a failing check, two edits on one draft, duplicate delivery attempts, a lost reply and takeover after expiry. Real local Git, temporary accounts and simulated GitHub. |
| `python -m unittest scripts.test_antigravity` | Reject missing model evidence, fallback, incomplete actions and unexpected tools. The edit uses local playback. |
| `python -m scripts.check_antigravity --helium` | Starts a background test conversation in the signed-in Antigravity app using its terminal session. Exercises a real model on a synthetic edit and a disposable Git remote. |
| `python -m scripts.check_antigravity --helium --sandbox-handoff` | Checks the dashboard handoff with an approved list of fictional facts from GitHub and scoped development memory. |
| `python -m scripts.check_helium_scope --helium --existing-run RUN_ID` | Uses previously seeded test collections. Helium chooses labels. The controller applies read scopes, checks allowed and denied results and revokes both leases. |
| `python scripts/check_codex_events.py --offline` | Installed macOS Codex CLI events and refusal behavior with a local scripted responder. No model or live account. |
| `python -m scripts.check_native_edit --codex-offline` | The installed Codex CLI applies a fixed patch inside its workspace sandbox. A local ACS service verifies ownership, prepares one draft in a simulated GitHub API and releases the claim. The provider is a loopback responder. |
| `python -m scripts.check_native_edit --codex-offline --from-main` | The same task starts on the default branch. The hook finds the assigned issue, opens a review branch, completes one draft and checks that the default branch stayed unchanged. |
| `python scripts/check_sandbox_startup.py --via-hook` | A normal dashboard question with real private GitHub reads, a narrowed temporary Octo lease, local ACS and local Studio Kit. No edit or claim. |
| `python scripts/check_sandbox_startup.py --hosted` | The same sandbox branch against the hosted service without a local replacement. Checks project context, the saved decision, examples, coordination and a read-only status query. A missing capability returns exit code 1. |
| `python scripts/check_native_handoff.py --vibe-only --via-hooks --from-sandbox` | Vibe receives verified synthetic facts via prompt hooks. DeepSeek Harness uses an isolated project brief. Only the specified LiteLLM Vibe aliases are used. |
| `python -m scripts.check_native_edit --via-vibe` | Run an opt-in DeepSeek Harness edit with a disposable profile, real local Git, a loopback ACS service and a simulated GitHub API. Add `--vibe-model` with one of the three allowed aliases to exercise Vibe instead. The verifier checks the synthetic normalization change. The Vibe fixture restricts tools and paths independently of the app. |
| `python scripts/check_sandbox_isolation.py` | Confirms the sandbox binding. The explicit seed option writes synthetic test documents. |

A private rehearsal is successful when a fresh app can find the week, repeat the saved decision and name the reviewer, a second writer loses the same claim, and the owner gets one draft with before and after evidence. Repeat after a restart and verify that a lost reply creates no duplicate. No production credentials or settings belong in tests.
