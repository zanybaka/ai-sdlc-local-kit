# ai-task delivery waves playbook

This is the short operator guide for delivery waves. It is the practical companion to `skills/ai-task-teamlead/SKILL.md` and `docs/ai-task.md`.

Use this when you need a fast reminder of how to run one wave safely.

At close, recovery retirement and scratch expiry are separate: an accepted successor can retire old recovery ownership while registered temporary roots wait for expiry. Artifacts, storage and run-history share the same state protections. Continue bounded housekeeping; never delete an arbitrary output directory. Inside an exactly registered eligible reproducible root, cleanup may unlink nested file, directory and dangling links without following their targets. Root/ancestor links and unknown or special objects remain inspection barriers. Logical bytes count the link entries, not their targets. Preserve project-output producer declarations on policy sync.

## Keep a wave moving

For new Codex assignments, use the [stage recommendations](../skills/ai-task-teamlead/reference.md#codex-model-and-effort-by-stage) before dispatch and again when assigning independent review. A wave can mix models and effort levels within its chosen provider. Keep existing attempts on their original settings.

The teamlead owns effort selection, risky first-attempt preparation and response to rework under the [shared delivery procedure](../skills/ai-task-teamlead/reference.md#bounded-delivery-and-slowdown-response). Direct chat and the task implementation and maintainer skills use that same procedure, with the executing agent as owner. Read it before implementation or dispatch; small local work keeps its short path and existing gates.

When a wave or release boundary requires a full checkpoint, first finish every task-scoped configured Verify. Bind one immutable integrated candidate, then order the two gates by candidate readiness. A candidate with known unresolved findings, or one returning after repair, is unproven: retain the findings, change the common repair approach, run targeted checks and configured Verify, then dispatch fresh affected review first and hold the expensive full until review passes on the same revision. On a stable ready candidate, run that checkpoint and the existing final independent review concurrently against it. Wait for both terminal results before one fan-in verdict. Matching boundaries share the checkpoint, so healthy tasks do not repeat it one by one. If either branch fails, collect both branches, create one bounded repair matrix, repair, run targeted checks and configured Verify, then re-prove the new candidate with fresh affected review before its mandatory full. Cancellation or candidate replacement invalidates both old branches. The checkpoint command uses no LLM tokens and no extra reviewer is added.

The operator records this boundary with `wave-checkpoint start <id> --revision <full-sha> --task-ids ... --run-ids ...`. On a stable ready candidate, run `wave-checkpoint review <id> start ...` and `wave-checkpoint full <id> --revision <full-sha> -- <command>` concurrently; on an unproven candidate, start the review branch first and hold the full. Finish the review branch with `pass`, `fail` or `cancel`; on review RED while the full is still unstarted, record `wave-checkpoint cancel <id> --revision <full-sha> --reason <why>` on the pending full branch — a canceled branch is terminal, never a pass — then read `wave-checkpoint status <id>`. Use `start ... --replace-candidate` only after repair. The CLI rejects a result for an older SHA. Plain `status` shows the delivery stage and the raw run status when they differ. For machine-readable evidence use `ai-task status --json --current-attempt`. Read `runs[].delivery_stage`, `runs[].status` and `wave_checkpoints`. Compact `status --json` omits the checkpoint array and delivery stages. Approve opens only when both current branches pass; rework opens when both are terminal and carries one consolidated repair matrix.

The wave plan names this boundary before dispatch. It is the explicit exception to closing final review and verdict after every sub-wave: each sub-wave still finishes task-scoped configured Verify and integration readiness, but no member is approved, completed or released until the integrated candidate completes the readiness-ordered gate pair and one fan-in verdict. Ordinary waves keep per-run verify, review and verdict before the next sub-wave.

Each role updates one executable handoff in place: task/run ids, candidate revision or dirty worktree, stage, unresolved finding ids, next owner/action and stable evidence paths. Raw outputs stay at those paths. On resume, reconcile this handoff with live status once and execute its still-valid next action. A fresh reviewer carries forward accepted coverage of unchanged areas and reopens one only for a recorded invalidation: the candidate or governing invariant changed in that area, shared-consumer or defect-class connection, invalid evidence, or a regression. Final independent review still runs; a new run id alone does not justify another whole-task audit.

A claimed case's RED or GREEN counts only when its probe reaches the producer branch it names: the setup passes every earlier guard on the path to the target invariant, and the fixture's representation selects the claimed branch. A probe stopped by an earlier guard or routed to a sibling branch is inconclusive for the claimed defect. Repair the probe and retain the original evidence; a broken harness alone is not product rework, and independent cases share no contradictory preconditions. Ordinary small tasks need no extra instrumentation. Normative rule: `skills/ai-task-teamlead/reference.md`, Repair probe reach.

Use the shared procedure for Codex effort and repair choices, and executor operations for supported launch settings. After integration, `complete <run-id> --accepted-commit <sha>` reports the interval from the first recorded dispatch to the accepted Git commit’s committer timestamp. It can include retries and waits within that window. Verify, review and integration can finish later. Report the window explicitly and give later release or CI times separately. In direct work name the observed request, commit and publication/check endpoints; unknown effort or timing stays unknown. Calendar gaps do not establish LLM inference time.

When a repository authorizes publication and requires remote checks, run the authorized push through `release <run-id> push -- git push ...` as soon as the accepted SHA's required release artifacts and pre-push checks pass. Follow required CI through `release <run-id> ci --event-id <provider-attempt> -- <project observer>` while optional engagement reports and benchmarks run. Confirm an intentionally local release with `release <run-id> local-only`. These commands observe existing permissions and gates; they grant none. PR delivery retains review, merge and branch-protection gates. A denied or failed push leaves the release pending; reconcile a concurrent branch advance, repeat invalidated checks and follow CI on the replacement SHA. The full rule is in `skills/ai-task-teamlead/reference.md`, Release publication order.

In an ordinary v2 review, use the full SHA of the verified commit.

For an ordinary single run, record `review-session <run-id> start <id> --revision <sha>` on the verified SHA immediately before dispatching an independent reviewer. Recording this event does not launch a reviewer. Record `review-session <run-id> finish <id>` on receipt of the findings, including a rework result. The teamlead records both events for headless and in-session workers. `complete --accepted-commit` prints the calendar breakdown. In the engagement report, each released task carries the individual worker and review intervals under `accepted_timing`.

Record worker-local checks and handoff through their ordinary commands. Use `release` for live push and CI commands; reserve `delivery-event` for exact imported or external boundaries. Stable ids make retries and handoffs safe. The report shows every publication and CI attempt plus whole-task calendar unions. It treats push-to-terminal-CI as observed waiting, keeps unobserved publishing projects unknown, marks confirmed local-only publication and CI not applicable, and leaves optional deployment separate. Worker checks remain nested in worker time. After a CI failure, a terminal retry stays in history; a later repair attempt supplies the repair-dispatch boundary automatically.

## Start or continue without a routine question

An ordinary implement/continue request reuses a valid fresh matching saved scenario, otherwise a valid current policy default. Clear current wording updates the named choice directly. With neither saved choice nor default, use `wave_full`: all eligible tasks, informational wave summaries without waiting, configured verify, independent review and verdict, strict Product handoff, per-policy parallelism/isolation, and finish the current wave then stop on an unresolved failure. Announce once and proceed, including on a first run or stale journal.

Before dispatch reconcile live runs, their stages, leases, actual worktrees and the compact checkpoint/handoff. Monitor live/quota-waiting work, finish incomplete verify/review/verdict/release, and recover interrupted work before a new retry. Never dispatch a duplicate live worker. Continue the original engagement checkpoint. The detailed procedure is in `skills/ai-task-teamlead/reference-operations.md`, Resume reconciliation.

On the first continuation after an ai-task upgrade, preview `policy sync --adopt-retention --dry-run` when the project policy lacks the bounded storage, producer-owned output or run-history tables. The preview separates legacy gaps from explicit project choices. Apply it once only when standing bounded housekeeping is already authorized; the anonymized runtime receipt makes a repeat no-op. Do not infer authorization from an ordinary policy sync, overwrite a deliberate false/zero/custom value or delay delivery for protected unknown data.

When `plan --json` is unexpectedly empty while open work is expected, do one bounded reconciliation from `status --json`, `backlog-order` and that plan result. Classify a terminal queue, live or recoverable work, or one exact eligibility blocker. Resume existing work or route the concrete gap to Product. Do not treat the empty slice alone as success, rerun unchanged planning or ask the owner to diagnose routine state.

Explicit reconfiguration, contradictory material owner choices or missing required authorization can need a focused question. Keep manual gates, Verify, independent review, explicit stop requests and risk/access/public/irreversible approvals. A saved scenario does not renew historical time-limited permission. After a real question is resolved, continue without a separate start confirmation.

Resolve executor mode separately with `executor --tasks N --waves M --json`: explicit current request > current persistent project choice > configured default. A current policy `[executor] default` beats old journal entries; an explicitly `scope=project` executor decision fills an absent setting, otherwise use built-in `headless`. Ordinary requests reuse it without questions, regardless of size, first use or continuation. `--named` overrides one engagement and never saves it. For a standing owner choice, update policy `default`, run `policy sync` and log an `executor:<mode>` decision with `scope=project`. Existing `ask_above_tasks` values are diagnostic; only explicit `confirm = true` opts into confirmation. Host uncertainty, authentication failures and access gates still need resolution before dispatch; never infer vendor-switch authorization. Full procedure: `reference-operations.md`, In-session executor.

## Mental model

The steps W0 to W6 named in this guide are the wave steps of the table in
`skills/ai-task-teamlead/SKILL.md`.

Bulk delivery starts/resumes `engagement start --session-id <stable-chat-id>`. After each completed release, `engagement report --session-id <stable-chat-id>` supplies the first-three notification once; send it and continue without an answer. Later ordinary wave summaries compare matching Size and Verify profiles. Before three releases, name the available observations and unresolved work. Measurement rules: `skills/ai-task-teamlead/reference.md`, **Engagement pace**; field semantics: [compact engagement measurement](ai-task.md#compact-engagement-measurement).

Before dispatch read [wave capacity and the maintenance schedule](ai-task.md#planning-storage-and-maintenance-windows).
Use the allowed batch, split a large task at a saved milestone and postpone
starts when the reserve is exhausted. An existing legacy project needs
[forward-only migration](ai-task.md#manual-migration-during-guaranteed-downtime)
in a guaranteed idle window before its first wave. For both entry points
use ordinary provider runs in Git worktrees. Check the installed
[delivery sequence](ai-task.md#start-or-continue-a-project) and keep the
run IDs and verified commits for each member. Do not equate packet handoff
with execution.

Before launching work, check the project's [maintenance policy](ai-task.md#ordinary-git-worktrees-on-macos).
If downtime is enabled, keep external writers out of Git, all checkouts and
build outputs from the last completion through its report. Maintain the same
pause during explicit wave and close checks.
After integration, the last accepted member requests bounded maintenance.
Stop dispatch at the planned boundary. A deferred result means wait for
writers and call `housekeeping --phase wave --json` again. Report retained
paths and reasons. Use `--phase close` at the end. Incomplete inventory
leaves a cleanup blocker. Never use force or a legacy cleanup path to
circumvent a hold.

One wave is not one command. One wave is a sequence:

1. **Plan a batch** (`plan --batch N` or `plan --auto-batch`).
2. **Split into sub-waves** with `parallel-plan --auto-batch --json` (or `parallel-plan --batch N --json` for a fixed size) for batches of two or more. It selects tasks independently. Compare the task IDs in its waves with the saved batch before dispatch. Replan if they differ.
3. **Run tasks in each sub-wave concurrently** (within `max_concurrent`). Ordinary waves close verify, review and verdict before the next sub-wave; a named checkpoint wave closes task-scoped Verify and integration readiness only.
4. For a named checkpoint wave, integrate all members, order the full checkpoint and final review on one immutable candidate by readiness (concurrent on a stable ready candidate, review-first on an unproven one), then issue one fan-in **verdict -> release**. No member releases earlier.
5. Do wave gate checks (W5/W6): status, wave summary, backlog updates (decision reflect/grading runs once at engagement-end retro).
6. Start the next wave with a fresh plan.

```mermaid
flowchart LR
  A[plan slice batch N] --> B[parallel-plan sub-waves]
  B --> C[run tasks in one sub-wave]
  C --> D[task verify; boundary gates ordered by readiness -> fan-in verdict]
  D --> E[W5 or W6 gate]
  E --> F[next wave plan]
```

## Command cheat sheet

Use these as operator primitives:

```bash
# Pick a wave size from policy (capped by max_size)
ai-task plan --auto-batch

# Compare this independent selection against the IDs saved by the nonempty plan
ai-task parallel-plan --auto-batch --json

# Record why you accepted or overrode the parallel strategy
ai-task decision log --phase parallel --choice parallel_waves --reason "Disjoint files and two available worktrees allow both tasks to run together." --task-ids TASK-001,TASK-002 --signals-json '{"strategy":"parallel_waves","waves":[["TASK-001","TASK-002"]],"policy":{"worktrees_enabled":true,"max_concurrent":2,"auto_dispatch":true},"ask_user":false,"collision_edges":[],"hot_files":[],"overlap_share":0,"expected_roi":"one shared wait for two independent checks"}'
```

Safe multi-run dispatch:

- Run one task id per shell/process.
- Do not start the same task id twice (leases are a guard, not a strategy).
- Keep concurrency at or below `parallel.max_concurrent`.
- In an ordinary wave, close each run through verify, review, and verdict before the next sub-wave. In a named checkpoint wave, finish task-scoped Verify per sub-wave and close every member through the shared boundary verdict before wave close.

## Collision-aware sub-wave packing

`parallel-plan` no longer over-serializes a batch just because tasks have no
explicit path lists. It predicts which files each task will touch, builds a
conflict graph, and packs **maximal disjoint waves** up to
`parallel.max_concurrent`. A wave can include one task touching a shared
file and other tasks whose predicted files do not overlap.

How predictions feed the plan:

1. **Predicted file set per task** (`signals[task_id].predicted_files`,
   sources in `signals[task_id].file_prediction`):
   - explicit path tokens in the task text (`src/ui/Minimap.tsx`); bare file
     names (`Minimap.tsx`) expand to the tracked path via `git ls-files`;
   - CamelCase component hints in prose (`InvoiceTable`, `SidebarMenu`) mapped
     to tracked files with that name, or kept as abstract `component:<name>`
     markers when the repo has no matching file yet;
   - files changed by recent commits (`git log -200 --name-only`) whose
     subjects mention the same components — "git history of similar tasks".
   A task whose only scope evidence is a prose component mention is no longer
   treated as broad scope once predictions found concrete targets.
2. **Conflict graph** (`collision_edges`): one edge per pair that must not
   share a wave, each with the reason it was separated — shared predicted
   files, a bare-name/path match, a directory claim, unknown scope (no
   predictions on either side stays conservative), broad scope, P0 in pair, or
   an in-batch dependency. Same-directory tasks with **distinct** predicted
   files no longer collide.
3. **Packing**: each wave is the largest set of dependency-ready tasks with no
   collision edge between any pair, capped at `max_concurrent` (exact search up
   to 16 candidates, greedy beyond). In-batch dependencies still force later
   waves. `reasoning` reports the packed widths (for example
   `wave packing: widths 3/3/3/1 under max_concurrent 3`).

When the teamlead should still override (`ai-task decision log --phase parallel --choice override_parallel_plan --reason "The plan misses a shared stylesheet. Choose sequential work over parallel dispatch to avoid a merge conflict." --task-ids TASK-001,TASK-002 --signals-json '{"strategy":"parallel_waves","waves":[["TASK-001","TASK-002"]],"policy":{"worktrees_enabled":true,"max_concurrent":2,"auto_dispatch":true},"ask_user":false,"collision_edges":[],"hot_files":["shared.css"],"overlap_share":1,"expected_roi":"avoid a conflict on the newly identified shared file","selected":"sequential"}'`):

- Predictions are **heuristics from task text and history**, not a file lock.
  If you know two "disjoint" tasks meet in a file the text never names (a
  shared route table, barrel `index.ts`, generated artifact, lockfile), split
  them into separate waves yourself.
- Stale history: after a large refactor or rename, `git log` predictions can
  point at files that moved; trust the current tree over the edges.
- Missing hints: a task with empty `predicted_files` collides with everything
  by design. Either accept the serial wave or improve the task text with real
  paths (preferred — the fix belongs in the backlog, not in a repeated manual
  override).
- Cross-file coupling without file overlap (shared API contract, schema,
  i18n keys) is invisible to file-level prediction; keep such pairs
  sequential even when the plan packs them together.

W3 quota-aware dispatch and quota auto-resume:

```bash
# Preflight before a Claude sub-wave (headless dispatch auto-refreshes a stale snapshot)
ai-task quota status --json

# Only for authorized recovery. Replace RUN with an actual detached run ID.
ai-task wait-runs RUN --timeout 60 --resume-on-quota --json
```

- Operator rules — normative: `skills/ai-task-teamlead/reference-operations.md` → W3 quota-aware dispatch (quota-source preflight, sizing the sub-wave to reservations, «a quota-blocked Claude task is not failed work», wait / fallback / smaller sub-wave reporting, `waiting_quota` handling).
- Mechanism — normative: `docs/ai-task.md` → Claude quota reserve (admission control and reservations, `quota_blocked` vs `waiting_quota`, retry budget, resume receipts, limit-pattern cooldowns).

W3 risk confirmation shortcut:

- For a risk preview, match the saved sizing option in `plan --auto-batch --json` or `plan --batch N --json` and compare `review_gates` for the selected IDs with the task packet and backlog. Stop and replan on a mismatch. A JSON preview does not save a batch.
- If a task has `high-priority:P0` or `high-priority:P1` and Task Context contains `Risk: P0, approved` or `Risk: P1, approved`, use the operator-authored/approved line only while its authorization still covers this task. Scenario selection alone grants no approval. Add `--confirm-risk` without asking again.
- Log the shortcut as `ai-task decision log --phase delivery --choice auto_confirm_risk --reason "…" --task-ids TASK-ID --run-ids RUN-ID` with the task id and matching backlog signal.
- If the high-priority gate exists but the task has no `Risk: P[01], approved` line, ask the user once before dispatching with `--confirm-risk`.

Detached run monitoring:

- Save the run ids printed by `ai-task run TASK-ID`.
- Use `ai-task wait-runs RUN --timeout 60 --json` with the target IDs before the options. It performs active supervision and can contact providers. It waits on `running` and `paused`. A missing ID or timeout requires inspection.
- By default a run in `waiting_quota` does not keep the wait open. Only use `--resume-on-quota` when probes and relaunches are authorized. With remaining attempts the helper can wait for reset and retry. Exhausted retries can leave a run in `waiting_quota` even when the wait returns success.
- Read each result. A successful wait can include failed runs. Before configured Verify, check for `needs_review` and `exit_code` 0 in `ai-task status --json --current-attempt`. Reconcile any unknown outcome first.
- If `wait-runs` is unavailable, preserve the IDs and use bounded host supervision while restoring the matching CLI. Read-only status can keep showing `running` after exit. Polling it cannot finalize a detached run. Do not start a duplicate.

In-session runs have no process, so `wait-runs` does not apply to them. Immediately before starting the subagent, the teamlead records `ai-task worker-event <run-id> launch`. The subagent runs local checks from the assigned worktree using the packet command `ai-task --repo /path/to/project worker-check <run-id> <check-id> -- <command>`. Use the primary checkout path, the assigned run ID and a fresh check ID for each execution. When the answer arrives, the teamlead records `ai-task worker-event <run-id> result` and then `ai-task worker-done <run-id> --outcome success|failure` for a final answer. For ongoing activity, a stopped partial result or a confirmed provider limit, follow the [in-session procedure](ai-task.md#in-session-executor). `worker-done` records receipt, so a delay after the result remains visible: the timing report exposes that result-to-receipt interval with its provenance, separate from worker runtime and from the wider result-to-handoff stage, and an unknown or inverted ordering stays explicit partial evidence rather than zero, idle or model reasoning. Supervision stays one authoritative coordinator updating compactly at actual delivery boundaries; no matched GPT-only baseline exists, so do not claim overall GPT-token savings from delegation or invent per-role attribution. See `skills/ai-task-teamlead/reference-operations.md`, In-session executor.

Worktree merge cadence (ai-task runs with `worktrees_enabled`, especially `isolated_worktree_batch`):

- **Before dispatch, run the W2 overlap gate** — normative: `skills/ai-task-teamlead/reference.md` → Overlap gate before parallel+worktrees (threshold, trade-off message, when to ask the user).
- Merge cadence decision rule (immediate vs deferred, switch rule, dependency order) — normative: `docs/ai-task.md` → Worktree overlap and apply cadence. If overlap is discovered mid-batch, inspect the worktrees with the kit’s `scripts/worktree-preflight.py` and switch to immediate merge for remaining runs.
- Parallelism-ROI reflection at engagement-end retro calibrates the overlap threshold — normative: `skills/ai-task-teamlead/reference-journal.md` (`phase=parallel` reflection).

IDE **sdlc-implement-all** uses the main tree only (no per-task worktrees). See `skills/sdlc-implement-all/SKILL.md`.

## Release per task (W4)

Normative contract (who commits, who marks `[x]` and writes the Progress line): `skills/ai-task-teamlead/reference-review-gates.md` → Run release contract.

Finish the backlog, report and index changes before committing the candidate. Verify that commit and record independent review against its SHA. After approval, integrate the reviewed commit. For a shared checkpoint, use the approved integrated revision. A changed candidate needs fresh checks and review.

Set `RUN` to the run ID and `SHA` to the full accepted commit ID. Add `--require-report` to the completion command when the task requires `tasks/<ID>.md`.

```bash
ai-task status --json --current-attempt
ai-task complete "$RUN" --accepted-commit "$SHA"
```

For React/UI tasks and changes gated on cross-origin resources, network-status visibility, or browser-only interactions, apply the **UI-interaction review template** and the **real-browser evidence gate** — normative: `skills/ai-task-teamlead/reference-review-gates.md`.

Use `--wait` only with a supported headless backend. In-session launches reject it. Typical uses include the following.

- Sequential wave (one task at a time).
- Single task execution.
- Debugging one unstable run and watching fallback behavior.

When `--wait` is usually not the right default:

- Parallel sub-wave execution where multiple runs should progress together.

## Delivery-health at wave boundaries

The wave gate and every rework boundary consume the delivery-health signals that already exist (repeated-rework rate, unresolved-run age). A materially worsening repeated return — the same unresolved invariant across attempts — is reported before the next attempt with the task, attempt count, observed calendar age, current stage, the unresolved invariant and what changes; the teamlead then acts on the current editable repair matrix, authorized reasoning or a bounded consultation within existing authority. Healthy runs and explicit quota, access or owner waits stay quiet or honestly classified, and UNKNOWN time is never reported as model reasoning or idle. Lifecycle and durable retry/authorization repairs map the producer, publication and consumer chain first and keep the preserved baseline invariants executable; a green modified test proves preservation only when its original protective assertion still holds. A historical regression claim carries the original failing candidate or an explicit unknown, its execution mode, a stable raw-evidence reference and the reached failure point; a RED on a different, older algorithm does not close the original requirement, and the independent review receives the requirement and the counterexample evidence without author assurances. A change introducing a numeric test bound names the counted operation, unit, owner/generation and aggregation interval, derives the bound from the governing contract, distinguishes upper bounds from minimum progress, and covers cancellation and overlapping-operation schedules; a false positive is not fixed by raising the constant to the last observed value. When the owner requested an ongoing observation journal, one declared project-owned journal is refreshed at safe boundaries from existing attributable records, with the observation cutoff explicit and stale coverage stated rather than presented as current. A status question steers the engagement without cancelling it: the answer is brief, one executable handoff is retained, and a permitted next action continues or the exact blocker, preserved candidate and required decision are named.

## Policy knobs that shape wave behavior

| Knob | Meaning |
|------|---------|
| `batch.default_size` | Default planned wave size when user does not specify one |
| `batch.max_size` | Hard cap for planned wave size |
| `batch.auto_target` | Target size used by `--auto-batch` |
| `parallel.max_concurrent` | Max runs at once inside one sub-wave |
| `worktrees_enabled` | Run each task in isolated git worktree when true |

Glossary:

- **Wave batch size** = how many task ids `plan` selects for this wave.
- **`max_concurrent`** = how many runs can execute at the same time.
- They are different controls. Batch size does not force equal concurrency.

## Product slice vs delivery wave

Product can hand off a "next slice" (usually 1-3 ids) during discovery. That slice is a planning hint, not a delivery limit.

Delivery still uses fresh wave planning, and `plan --auto-batch` may choose up to `auto_target` (commonly 5) when dependencies and policy allow it.

## What the CLI does not do

`ai-task` does not auto-run a whole wave after planning. There is no `run-wave` command.

Teamlead dispatches each run, then closes each run with verify, review, and verdict before moving on.

## Monolithic UX note

Operators can run without user pauses between waves, but delivery still follows wave gates and product handoff rules.

Even in "no pause" mode, product ownership of backlog updates remains required (see the product and teamlead skills).

## Related docs

- Main reference: `docs/ai-task.md`
- Backlog contract: `docs/ai-task-backlog-contract.md`
- Teamlead operational skill: `skills/ai-task-teamlead/SKILL.md`
- Maintainer scope and CLI ownership: `skills/ai-task-maintainer/SKILL.md`


Native adapters use the actual producer parser/renderer or SDK semantics and a small sanitized fixture with provenance before implementation. Echo-only mocks do not demonstrate native compatibility. Share admission, readback and compensation boundary cases across consumers in existing checks; keep independent review. See [native contract evidence](../skills/ai-task-teamlead/reference.md#native-contract-evidence-before-adapter-implementation).

Before a required full checkpoint, prepare the exact run cwd through project-owned `prepare_commands` (see [Verify](ai-task-verify.md)). After a failed full caused by newly prepared runtime inputs, the explicit same-candidate `retry-full` operation preserves the genuine completed review and failed receipts; code repair or cancellation does not qualify. A fresh full PASS is still required. No model or effort selection is changed by these operations.

### External results in a wave

Before issuing an external build, dependency reserve or independent Git
copy, [connect the primary project](ai-task.md#connect-an-existing-project).
Keep the ids with the review. Finish each disposable acceptance package
on its own decision. At W5 check external_results on the last completion
and repeat a deferred window only in guaranteed downtime. At close
inspect growth, skipped entries and retained reasons. Share totals only.
