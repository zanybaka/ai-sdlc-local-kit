# ai-task

`ai-task` is an opt-in local orchestrator for repositories that want managed multi-agent backlog execution. It does not replace `BACKLOG.md`, `AGENTS.md`, Cursor commands, or Claude Code skills.

Use it when a repo needs more control than `/sdlc-implement-task`: prioritized batches, task packets, run state, backend fallback, review queues, cleanup records, and user notes during active work.

Do not use it when IDE chat or `/sdlc-implement-task` in one tool is enough. `ai-task` does not replace agent intelligence; it routes backlog work to vendor CLIs.

## Start or continue a project

Run `ai-task lifecycle status` in the primary Git checkout. An empty project
starts in v2 with `ai-task init`. A legacy project requires [one explicit
migration](#manual-migration-during-guaranteed-downtime) before delivery
or writing to the decision journal. The presence of `.ai-task/` alone
does not establish v2 readiness.
The CLI has no legacy creation or reverse conversion command. Never delete
an existing state or run init in another checkout to bypass a hold.

With worktrees enabled, use Git with reflogs and `git show-ref --exists`.
Both a new project and a completed migration use the same commands.

```bash
ai-task plan --strict --batch 2
ai-task status --json --current-attempt
ai-task parallel-plan --batch 2 --json
```

The first command saves a nonempty selection. Adding `--json` to `plan`
only previews it. If planning fails or selects nothing, stop. A previous
`last_batch` can still appear in the detailed status. Compare the selected
IDs with `last_batch` and the IDs in the independently computed parallel
waves. Replan on any difference. Two is a limit, not a required count.

Dispatch only the current sub-wave, using `ai-task run TASK-ID` for each
selected task with its authorized backend. Record the run IDs. Wait for the actual workers and their reports.
The teamlead checks each diff and commits the task in its assigned worktree.
A packet alone cannot demonstrate execution. Verify a clean committed candidate with
`verify --run-id ID`, `review ID` and an independent reviewer. For an
integrated wave, use `wave-checkpoint` on a commit containing every verified
member. Record both review and full checks against that revision. Approve
with `verdict ID approve`, integrate the same commit, then use
`complete ID --accepted-commit SHA` and the normal release command per
member. A single verified commit can use a finished independent
`review-session` on its revision. An edited candidate needs new evidence.

The review packet names the original issuance and compares the issued base
with the candidate commit, index, working copy and untracked files. Check each
member before assembling the candidate.

The last completion reports a bounded maintenance pass. Stop dispatch
between waves. If a writer remains active, wait and retry
`housekeeping --phase wave --json`. Keep every unconfirmed copy, report
its path and reason, and check free space again. A successful delivery can
still have `cleanup_health_blocker`. Read the full held list before close.
`--issue-only` remains an optional [manual handoff](#accepting-a-local-v2-commit).

If you chose manual handoff by mistake, first confirm the person or process
using that checkout has finished. Keep the original result. In an ordinary
v2 Git project use the exact `transition_id` from the issuance response.

```sh
ai-task supersede R1 --manual-issuance "$transition_id" --reason "Retained the manual draft for a new worker"
ai-task run OPEN-001 --run-id R2 --backend codex_subagent
```

The explicit return releases scheduling for a new attempt. It keeps R1,
its checkout, evidence and existing maintenance holds. It grants no acceptance,
cleanup permission or credit towards dependencies. The new worker needs its
own checks and review. R1 cannot later be replayed or accepted. An identical
retry leaves any new lease alone. A pin, an accepted result, a worker issuance
or a mismatched receipt blocks the change. Stop and inspect any refusal.
Continue using a CLI that understands this return record after writing it.

### Recover an interrupted worker launch

In the primary v2 Git checkout, check `ai-task status --json` and the
original launch request. Confirm that the launcher exited and no worker
started. Keep the checkout and inspect it for drafts. For a cancelled
check on a previous worker, record its finish with the original check ID
only after it exits. Confirm any late activity with
`ai-task worker-event PREVIOUS stopped` after that worker stops.

A snapshot preparation error or an unconfirmed in-session launch can
include the run ID. Keep the checkout and inspect that ID before retrying.
A write error can occur even after the state reached disk.

If you omitted `--run-id`, an interruption can prevent the CLI from
printing the generated ID and block status. Run `git worktree list`
and look for `.ai-task/worktrees/<ID>`. Check the corresponding
`.ai-task/runs/<ID>/issuance.log` for the same ID, the task you requested
and the word `worker`, in that order. For example, `R1 OPEN-001 worker`
identifies run R1 for task OPEN-001. Use the exact ID in place of R1
below. If the evidence is missing or several attempts could match, stop
and retain them all. Never choose by timestamp.

If a worker attempt R1 shows `prepared` without a lease, use its original
run ID below. The same command can finish an interrupted journal entry
when status reports `pending or stale state transition` or
`state version needs verification`. Check the result before continuing.

```sh
ai-task supersede R1 --reason "Checked the interrupted launch and retained the draft"
ai-task status --json
```

The CLI checks the original packet, issuance log and Git registration.
It preserves the checkout and records `superseded` without starting a
worker. Repeating the same command leaves any later lease alone. If the
launch already reached `running`, the command refuses. For an in-session
attempt, confirm the subagent has stopped or never started before using
`ai-task stop R1`. Keep conflicting evidence intact for inspection.

After a return or stop, keep the original ID, branch and directory. If no
issuance can be confirmed, retain the directory and investigate. Do not
reuse its ID. A saved text plan or a successful stop alone cannot confirm
that all writers have left. Before retrying, follow the
[ordinary launch recovery steps](#ordinary-interrupted-launches-on-macos).
Use a fresh ID once the inventory is complete.

```sh
ai-task run OPEN-001 --run-id R2 --backend codex_subagent --no-provider-probes
```

## Codex and ZCode stage usage

No Claude subscription is needed for these measurements. Native headless Codex
and ZCode workers automatically record an observation for each completed attempt,
including failures and detached completion. The optional Codex review pass records
its own independent_review observation. Collection launches no extra model calls
and does not change routing, model, effort, quota reservations or verdicts.

The collector reads Codex exec JSONL turn.completed.usage and ZCode JSON
usage with source=provider. Codex JSONL records are delimited by line feed
only: the Unicode separators U+0085/U+2028/U+2029 are legal characters inside
JSON string values and never split a record. CRLF record endings
and an optional final newline are accepted; a blank line means supported JSON
ASCII whitespace only, and a malformed actual record — a standalone separator
record included — refuses the import, never silently skips. It preserves input, output, cache and reasoning
breakdowns without adding them to their parent totals. A missing native summary
stays missing. ZCode projection.totalTokenCount measures context occupancy and is
never a substitute for usage. Multi-turn ZCode summaries and combined Codex exec
invocations are refused because their attribution is ambiguous. Failed invocations
with reported counters remain partial; their known counters still appear in sums.

For planning, external independent review and in-session implementation, use a
separate session devoted to one task and stage, then import its native output:

```sh
ai-task usage import --provider codex --stage planning --task-id TASK-1 \
  --attempt-id plan-1 --isolated-stage --source planning.jsonl \
  --cli-version 0.166.0 --requested-model example-model --requested-effort high
ai-task usage import --provider zcode --stage independent_review --task-id TASK-1 \
  --run-id <run-id> --attempt-id review-1 --isolated-stage --source review.json
ai-task usage report --task-id TASK-1
ai-task usage report --provider codex
```

Both commands return JSON. The version in the example is an observed CLI version,
not a required upgrade; supply the version of the binary that produced the source.
--isolated-stage confirms that the whole source belongs to the named task and
stage. Never apply it to a mixed-role conversation. Native session/turn identifiers
prevent double counting and attribution to another task or stage. A replay keeps
one observation; a conflicting source or attribution is refused. Without a native
session id, an import requires --session-id and also deduplicates its source hash.
Each real retry uses its own --attempt-id and native invocation. --run-id links
the observation to the delivery run without requiring a run for early planning.

Codex desktop rollout JSONL is also accepted for a whole isolated session. The
collector takes the last cumulative total_token_usage once; it never sums repeated
snapshots or substitutes last_token_usage. CLI version, effective model and effort
come from native session_meta/turn_context. A mixed model/effort session or reset
counters are refused. An unfinished snapshot is partial. Import the final snapshot
under the same task/stage/attempt with --finished-at and an observed timezone-aware
finish time to finalize it. A later cumulative snapshot can replace a partial one
only with the same identity, selection and non-decreasing counters. Sources are
limited to regular files of at most 16 MiB; the collector never searches personal
session directories. A host without a native usage export remains unmeasured.

Requested settings and effective native settings are separate. Effective model,
effort, CLI version, elapsed time and exit code stay unknown when the source or
explicit observed metadata does not supply them. Optional --started-at,
--finished-at and --exit-code describe observed boundaries. An import of the same
native source can fill missing version, requested settings or timestamps without
creating another sample. The ledger stores identifiers, numeric counters and a
source hash, never prompts, answers, tool output, source paths or credentials.

Keep `.ai-task/usage/` out of Git. The collector stores observations in
`.ai-task/usage/usage.sqlite3` with private file permissions and transactional
replay protection. It sets no Git exclusions. Check `git status --short --untracked-files=all -- .ai-task/usage/`
before staging, especially in a repository marked `own`. Observations survive run pruning and are
retained for calibration; storage audit includes their namespace. A collection
failure leaves a compact unavailable receipt and never fails delivery. Reports read
at most 10000 observations, mark truncation and show per-counter coverage, failed
attempts, repeated implementation invocations, and current runs without observations.
Unrecorded stages and pruned historical runs remain unknown. Elapsed sums are
invocation time, including overlaps; use engagement report for time through the
accepted commit, review findings and retry outcomes. Monetary cost and subscription
quota remain null: token counts do not establish either. An empty report is not
proof of free delivery.

For calibration, first collect ordinary work at current settings. Compare repeated
tasks of comparable size and risk within one provider, changing one stage setting
at a time. Include implementation retries and independent review through acceptance,
and retain sample counts, missing data and quality outcomes. Fixtures and tiny live
probes validate the collector, not model quality or savings. Reopen a model-policy
task only when attributable measurements identify a concrete saving opportunity;
collection alone does not authorize a policy change. Claude measurement can wait.

## Offline historical review after in-place migration

Use this only for an ordinary macOS Git project before any native v2
attempts or preservation operations. Stop other work, ensure exclusive
local control and save the complete journal, Git metadata and reports.
Rehearse on an independently bound copy. Do not copy a live binding.

Independently verify the archive digest and hash each original report
directly from that archive. Supply a private regular JSON file (0600)
by absolute path with these four required fields.

- `archive_sha256` records the verified archive digest. The operator
  provides this evidence. The CLI does not open or extract the archive.
- `reports` maps every imported run with a Verify report to the SHA-256
  of that file in the archive, including unsuccessful attempts.
- `commits` maps reviewed run IDs to full commit IDs. Select at most one
  approved, completed attempt per task without an original digest. Confirm
  the revision independently. When no acceptance SHA was recorded, check
  the subject and committer time against the task and execution interval.
  The subject can start with the task ID or `Merge JOB-001`. In a
  Conventional Commit, put the exact ID first in the description
  (`fix(web): JOB-001 correct the label`) or use it as the entire scope
  (`feat(JOB-001): add a filter`). Supported types are build, chore, ci,
  docs, feat, fix, perf, refactor, style and test. An optional `!` may
  precede the colon. Use the complete ID. For example, `JOB-001-123`
  identifies a different task from `JOB-001`. In any of these formats,
  a second, different ID immediately after the first fails validation,
  even with punctuation as in `fix(JOB-001): JOB-002, update labels`.
  A later mention alone cannot establish the match. The CLI flags inferred
  revisions and checks the newest 50,000 commits reachable from HEAD.
  Omit uncertain approvals. A recorded acceptance SHA still takes precedence.
- `sessions` lists the exact IDs of all unconfirmed ordinary workers.
  Git writers, active sessions, resource owners or recorded children
  prevent the operation.

If old checkout cleanup marked a reviewed attempt `superseded`, update
all readers before opting in. Older clients reject the extra evidence.
Keep existing reviews unchanged unless you explicitly revoke and replace
one. To include retired attempts in a new review, add an optional
`superseded` array of distinct imported run IDs. Check each ID in the
preview. Include all their report hashes in `reports` as usual. The worker
must have exited successfully before the verdict, with no recorded
completion or acceptance SHA. Check that the imported run records
`exit_code` as the JSON integer `0`. The CLI rejects `false` and `0.0`.
Check the original timestamps and the
commit history, including the actual closure of the card. A cleanup
note or the time of retirement cannot establish acceptance.

- For an approved attempt with a passing report, include its commit in
  `commits`. It must be the only attempt for the task, with no successor.
  The reachable commit must name the task and fall between `finished_at`
  and `verdict_at`. This counts as an inferred revision.
- For an earlier `rework` with a failed report, omit its commit. Include
  the later approved `done` attempt for that task in `commits`. Its start
  must follow the rework verdict. Any recorded successor must match it.
  The failed report remains a failure.

Omitting the array keeps the previous rules. A new review never changes
the imported runs or grants permission to run, release or remove anything.

For an already checked card with a recorded approval, inspect the archive
and the Git change that closed the card. Two optional evidence fields can
explain a retained hold in the read-only closure count. Upgrade all readers
first. Keep `sessions` empty and include the approved run in `commits`.
The worker must have exited successfully before approval. Its recorded
acceptance SHA and time must match a reachable Git commit after approval
and by completion. Inferred revisions cannot explain these holds.

- `post_commit_checks` maps approved run IDs to the SHA-256 of their
  archived `review-findings.md`. Read the findings and check the recorded
  full command. Use this only for a single-member checkpoint created after
  acceptance on the exact commit, with both branches passed before
  completion and no combined verdict. The CLI checks the command digest,
  zero exit code and matching completed review session. A previous rework
  must predate the approved attempt.
- `earlier_quota` lists distinct earlier run IDs stopped by quota for
  those cards. Inspect their worktrees and keep any local changes. Each
  stop must have a worker result and receipt, exit code 1, no review,
  Verify or acceptance, and finish before the approved attempt began.

Select both records when both apply. Additional real attempts, unanswered
reviews on that card or conflicting checkpoints prevent this reconciliation.
Check the selections in the preview and `historical_review.checked_holds`
after application. The original holds remain visible in `legacy_history`.
The CLI rechecks the evidence at each read. There is no new verdict,
permission to reuse Verify, or release for an open dependent. A reopened
card remains held.

```bash
ai-task --repo "$ROOT" lifecycle reconcile-history --offline --evidence "$FILE" --plan
ai-task --repo "$ROOT" lifecycle reconcile-history --offline --evidence "$FILE" --apply "$PLAN_ID"
ai-task --repo "$ROOT" resume-plan --closure-first --json
```

Inspect the preview before applying its exact digest. Application creates
`.git/ai-task-history-review.json` and leaves the worker barrier intact.
During a hold, `historical_review.consistent_closed` is a diagnostic count.
The handoff stays blocked. Only checked tasks can use this evidence, including
an earlier rework followed by an approved attempt. The original verdicts,
review queue and quota holds stay in place. Every subsequent review checks
the evidence again. No report gains Verify reuse or ownership rights.

Before any stop, revoke a pending decision with
`ai-task --repo "$ROOT" lifecycle reconcile-history --offline --rollback "$PLAN_ID"`.
This retains a private revoked copy. If the inventory changes, stop and
inspect the difference before proceeding.

For staged workers only, after the next normal reboot of the same Mac,
restore exclusive downtime and run
`ai-task --repo "$ROOT" lifecycle reconcile-history --offline --finish "$PLAN_ID"`.
Keep the recorded snapshot intact in between. The command records the
boot observation separately, rechecks identities and updates exactly the
selected rows together. An interruption before commit leaves all workers
held. Repeat the same finish command to confirm a committed result.
Inspect lifecycle status and resume-plan again before any further work.
See [manual migration during guaranteed downtime](#manual-migration-during-guaranteed-downtime).

### Using a closed prerequisite after an interrupted attempt

The archive review alone never releases a dependency. Before the first
native v2 run, an owner can make a separate decision for one closed task
in an ordinary in-place macOS project. Stop all writers in every copy
for the entire operation, including the preview. Inspect both attempts,
the interrupted checkout and any uncommitted output for unique work.
Keep the hold if anything is uncertain.

```bash
ai-task --repo "$ROOT" lifecycle reconcile-history --offline --allow-dependency "$TASK" --plan
ai-task --repo "$ROOT" lifecycle reconcile-history --offline --allow-dependency "$TASK" --apply "$DECISION_ID"
ai-task --repo "$ROOT" resume-plan --closure-first --json
ai-task --repo "$ROOT" plan --json
```

Inspect the attempt IDs, approved revision, Verify profile and exact
`affected` list before using the preview's `plan_id` as `DECISION_ID`.
The prerequisite must have no predecessors. It must have exactly one
`needs_recovery` attempt followed by one reviewed approval with matching
packets, title, Verify profile and committed delivery report. The initial
attempt must have empty logs and no recorded changes except an optional
untracked ignored `node_modules` directory. Both checkouts and branches
must be absent. Queued work, other unresolved operations and a base review
with worker sessions are outside this procedure.

Only one decision can be active. It lives in
`.git/ai-task-history-dependency.json`. Read `historical_review.dependency_only`
in the JSON continuation plan. The prerequisite stays disputed and directly
held. Other holds, deferred status, Verify reuse rules and retention stay
unchanged. Planning and issuance recheck the evidence and exact affected
dependency links. Changes can stop admission. Inspect the difference and
revoke the decision during downtime before revoking the underlying review.
Revocation retains a private copy and remains possible after a missing
report. It does not undo work that has already started.

```bash
ai-task --repo "$ROOT" lifecycle reconcile-history --offline --allow-dependency "$TASK" --rollback "$DECISION_ID"
```

## Read-only continuation

Run `ai-task resume-plan` in the primary Git checkout before deciding how to
continue. Use `--json` for the inventory. You can compare the plan in legacy
before migration with the plan in v2 after migration. A fresh v2 project with
worktrees supports the same reader. It never dispatches, signals, probes a
provider, refreshes state, creates a packet, migrates or cleans up. Existing
`resume RUN` and `session-resume RUN` retain their separate lifecycle gates.

In ordinary v2, inspect `generation`, `epoch` and `writer_barrier`. An attempt
with `source: legacy_history` preserves prior evidence for inspection. It cannot
grant ownership or serve as a Verify reuse source. On a checked card with a
pending imported review, a confirmed checkout can still show the expected
profile and policy from current settings. A profile without required inputs
shows `inputs: null`. A profile requiring inputs omits that field. The reader
never resolves historical test paths or marks imported Verify current.
A native attempt shows
`source: v2` and the issued `worktree_generation` when present. An unresolved
writer holds the plan with `unresolved_writer` and no handoff. A stale state
export, conflicting journal or interrupted transition can stop the command
before it prints a report. Preserve all copies and resolve the conflict first.

After an in-place migration, a failed history check stops `resume-plan`
with exit code 1 and a reason on stderr, even with `--json`. Keep every
copy. The CLI reports the first check without retrying or printing project data.

- `history read denied` means the system denied access. Check local permissions.
- `source mismatch` means the saved journal differs from the original.
- `project binding mismatch` means the project differs from the migration receipt.
- `history binding mismatch` means the journal matches but the complete history
  no longer matches the receipt. Inspect the retained metadata.
- `cannot verify whether historical state changed` means the scan stopped before
  it could confirm a match. Check for active writers and incomplete evidence.

Check `legacy_attempt_ids` in a handoff for historical attempts. A missing
or changed Verify report with a recorded proof raises
`unconfirmed_legacy_verify`. If two attempts could claim the same short
branch name, `ambiguous_branch` prevents attributing a newer tip to an
imported run. Reconcile the affected task before its dependents.

If another registered checkout contains `.ai-task/state.json`, stop delivery and preserve all copies. To identify conflicts, pass the exact primary legacy checkout explicitly.

```bash
ai-task --repo /path/to/primary resume-plan --handoff --json
```

A conflict exits 1. Expect `status: "conflict"`, `handoff: null`, empty tasks and order, and all affected paths in `conflicting_worktrees`. For one nested checkout and two external checkouts, verify all three paths in the same response. Omit `--json` for journal paths. Check the coordinator and reciprocal Git registrations, then compare runs, leases and review queues under separate authority. The diagnostic reads no linked journal contents, selects no state and grants no permission to edit, merge or delete files. Even an empty journal blocks writers and `index-preflight`. A linked root, implicit root, v2 project, unsafe registration or ambiguous primary state can stop the command without a report. Never infer safety from missing output.

Each task shows the recorded attempts, verdicts, leases in conflict, local branch tip, commits ahead of the inspected HEAD and counts of staged, unstaged and untracked paths. Counts can overlap. A missing count means unknown. The reader checks the managed path, reciprocal Git registration, branch and any creation receipt. It leaves external checkouts untouched and lists unmatched registrations and integration branches for reconciliation. It cannot attribute shared-root edits or ignored outputs. Check actual liveness and ownership before acting. Stop requests and release gates still apply.

Review readiness requires a version 2 Verify receipt matching the checkout, current default policy, task profile, recipe and inputs. A legacy approval has no revision binding. Reconcile it even after a later green Verify. A red result requires rework. A verdict alone never proves integration. The report treats an approved, completed run with an accepted SHA reachable from HEAD as a part on an open card. Only the backlog checkbox records full closure. Progress alone leaves readiness unknown.

Coordinators can add these optional single-line fields to a task. Repeat Accepted part for separate revisions. Use a full commit ID. Omitted remaining work stays unknown. Keep private details out of the report.

```text
Accepted part: <full-sha> Parser
Remaining DoD: Check the import on an empty database
Blocked by: Test account unavailable
Return when: The fixture account works
```

The human report omits inactive completed and canceled cards. The JSON includes their active-store rows. Archived work supplies dependency status without a probe per historical attempt. Inspect `issues`, `blockers` and unmatched entries even on exit zero. An ambiguous inventory cannot supply a safe assignment.

### Plan from closure and hand off

Run these commands at the same coordinator on each return. The second command focuses on a fixed list of initially open cards. Keep that list in the existing delivery handoff so retries and new subtask IDs cannot increase the count.

```bash
ai-task resume-plan --closure-first --json
ai-task resume-plan --handoff --original-id APP-001 --original-id APP-002
```

The optional order starts with verified reviews and reconciliation of approvals. Reconcile older approvals against HEAD before repeating checks. Then inspect pending Verify, repairs, accepted parts and reachable prerequisites. The `for` list names the original goals each action serves. The reader skips unrelated new work. A cycle, deferred dependency or missing dependency blocks that route. A Progress-only card can prompt reconciliation. It never grants readiness. Dry runs are informational. Ordinary `plan` and `run` keep their existing selection rules.

`--handoff` shows the next owner, action, attempt, candidate, evidence links, remaining DoD and holds. The text summarizes holds, manual tasks and unmatched branches by count. Add `--json` for their IDs and all return conditions. A null handoff means there is no available closure recommendation. With no action, `reconcile` points first to a pending approval, then disputed ownership, an undecided candidate or a return condition for started automatic work. This hint carries no command. Check the named holds and all unmatched worktrees before continuing. A lifecycle refusal can stop the command before any report.

For a pending check, `handoff.verify` names the profile and selected inputs. Resolve `select_inputs` before verifying. Check permissions and use the same coordinator, run ID and explicit `--profile`. A single matching prior proof appears under `compare_with` for comparison using `--reuse-from`. Only the configured Verify command can actually reuse a result. It checks declared inputs and origin, runs affected checks fresh on changes or missing proof and keeps other required checks. A failed Verify requires repair and fresh verification. The report executes none of these commands.

Add `Owner question:` and `Recommendation:` on separate lines in an open card for a mandatory decision. The report groups identical pairs, lists the affected IDs and holds them. Only an explicit question enters this group. A missing recommendation defaults to holding. Open `Agent: human` tasks stay out of automatic delivery and appear separately in `manual_ids`. Recommendations grant no external permission.

Questions and holds follow the selected original IDs and their unresolved dependencies. Repeated `--original-id` values count once. The count and dependency checks share the same rule for active and archived cards. A completed checkbox with active ownership, missing predecessors or remaining work stays disputed. It measures the backlog declaration. It cannot certify unrecorded DoD evidence. Missing originals appear separately. Without the list the report makes no baseline claim. Keep using `engagement status` for measured releases and elapsed time.

## Compact engagement measurement

Bulk delivery uses one `.ai-task/engagement.json` checkpoint through `engagement start --session-id <stable-chat-id>`. Start resumes by default; `--new` explicitly replaces the previous engagement. It records origin timestamp/timezone and HEAD, baseline released ids, undated historical approvals, carry-in run ids, session starts, explicit waits and compact observed release facts. The file uses the existing state lock and atomic writer, and does not change `state.json` or policy. Historical approved tasks with unknown release dates are excluded conservatively from new releases. Recorded release facts survive run pruning.

`engagement status --session-id <id>` is read-only. `engagement report --session-id <id>` records newly observed release facts and emits `first_three_report_due: true` once when at least three new unique tasks have completed approval. Its `baseline` ends at the third completion, independent of observation time; before that it is null. Later calls retain the origin, baseline and notification marker. The teamlead calls report after each completed release, sends that notification and continues without an answer. JSON output is the same for all engagement commands. A notification is an advisory event and adds no delivery gate.

The `observations` and `baseline` expose released ids, tasks per calendar hour, released-task attempts/reworks, observed unresolved attempts, pre-existing attempts, task full-cycle dates, recorded session calendar time, configured Verify command seconds and post-worker calendar intervals. Wave-gated tasks also expose `wave_gate_checkpoint_ids` plus shared gate and full-checkpoint calendar unions counted once across member tasks. Timing scope labels distinguish full task cycles from intersections with the engagement and session. Calendar intervals union overlaps; Verify command seconds sum invocations and are labelled separately. `phase_timing` retains its accumulated fields and adds exact `intervals` for new commands. Legacy accumulated stamps cannot reconstruct those intervals, so union timing is partial or unknown. Missing dates remain unknown and no file scan supplies activity estimates. Calendar time includes unrecorded waits and never measures active work.

The CLI records the first-three notification marker after it flushes the report. An interruption during housekeeping leaves the notification due. The marker records CLI emission. A process exit between emission and marker persistence can cause a repeat.

`engagement wait --kind quota|access|owner --started-at <offset-date> [--ended-at <offset-date>]` records an explicit wait. Omitting the end means ongoing until observation. Repeating the same kind/start updates its end. Waits are clipped to the reporting window and unioned across kinds, whose individual totals can overlap. The command does not infer historical waits or subtract them to produce an active-work rate. Comparison rows use only matching known task Size and terminal Verify profiles, with median full-cycle calendar time and sample counts. All commands require existing `.ai-task`; ordinary IDE work keeps the equivalent facts in its existing session checkpoint.

Implementation: `ai_task/engagement.py` owns the compact checkpoint and measurement, above `decisions`, `runs` and `state`; `cli.py` owns the command shell. See `scripts/ai_task/__init__.py` for the engagement functions available directly from `ai_task`. There are no new data globals to register. Existing policy and CLI commands retain their behavior. This optional runtime file needs no migration; rollback can leave it unused. Teamlead reporting/comparison rules are normative in `skills/ai-task-teamlead/reference.md`, **Engagement pace**.

### Independent review and timing through the accepted commit

Run the following at the reviewer boundaries on every attempt, including rework. A stable id within the run identifies one uninterrupted interval. Supply the SHA of the reviewed candidate when known. An uncommitted diff has a null revision.

```sh
ai-task review-session <run-id> start review-1 --revision <sha>
# Dispatch the independent reviewer. On receiving its result:
ai-task review-session <run-id> finish review-1
```

The teamlead can replay either boundary with its original id after a handoff. Use `--at <timezone-aware timestamp>` when the host provides the observed event time. Use `interrupt` for an observed interruption and a new id on the next invocation. An open start remains unfinished until an observed end is available. The optional `review --codex` subprocess records its own intervals automatically.

When a named wave boundary requires the full checkpoint from the delivery plan, bind both branches to one full candidate SHA. The review commands below write the same canonical `review_sessions` receipt as `review-session`; they do not start another reviewer. The full command uses an argv vector directly, without shell evaluation.

```sh
ai-task wave-checkpoint start wave-7 --revision <full-sha> \
  --task-ids TASK-1 TASK-2 --run-ids <run-1> <run-2>
ai-task wave-checkpoint review wave-7 start review-1 \
  --revision <full-sha> --run-id <run-1>
# Run this concurrently with the existing reviewer:
ai-task wave-checkpoint full wave-7 --revision <full-sha> -- <full-checkpoint-command>
ai-task wave-checkpoint review wave-7 pass review-1 \
  --revision <full-sha> --run-id <run-1> --evidence <findings-path>
ai-task wave-checkpoint status wave-7
```

The full command checks that its checkout is clean and at the declared SHA before launch and before recording a pass. A nested `verify --run-id` checks its own resolved checkout against the same SHA. A successful command with checkout drift records a failed checkpoint, retaining the original producer exit code.

The checkpoint id stays stable across a repair. `start ... --replace-candidate` archives and cancels unfinished branches of the old generation, then binds the new SHA. A late result must carry its revision and is refused after replacement. Review supports `pass`, `fail` and `cancel`; `wave-checkpoint cancel` cancels the full command branch after an observed interruption. `verdict approve` is refused until both current branches pass. `verdict rework` waits until both are terminal, so simultaneous findings become one `repair_matrix`. One approve or rework verdict is recorded for every member run. Runs outside a wave checkpoint keep the existing verdict path.

`complete <run-id> --accepted-commit <sha>` prints the breakdown and saves it with the approved run. `engagement status` and `engagement report` include it under each released task's `accepted_timing`. Full worker and reviewer intervals retain attempt ids and dates. The first worker and subsequent worker totals include local checks and pauses in their recorded intervals. In-session workers use dispatch through the reported outcome. Waited backend invocations have individual timestamps across fallback and quota resume. Missing historical invocation boundaries stay unknown.

Stage calendar totals use the part of each interval between first dispatch and the Git committer timestamp. `configured_verify` uses exact Verify command intervals. `verify_recorded_command_seconds` sums available full command timers and can include time outside the commit window. Packet preparation keeps its existing CLI timer. `overlap_seconds` counts elapsed time covered by two or more intervals once. `uncovered_seconds` is the calendar window minus the union of all known worker, Verify and reviewer intervals. It stays classified as unknown rather than inferred waiting. Null values and `missing_evidence` identify older, interrupted or pruned records.

`accepted_timing.wave_gate_timing` reports the union and overlap of the checkpoint and review branches. `required_full_checkpoint` is a separate stage calendar total, while `full_checkpoint_command_seconds` is the command timer. The review span comes from its canonical review session and is never added twice. Membership is resolved per immutable generation — a legal candidate replacement may change members — and a generation links to a task through its own member run ids or member task ids, so a pruned predecessor attempt does not sever the link and a member joining a later generation inherits no earlier branch evidence. The applicable generation is the current one that binds the accepted commit SHA or carries the fan-in approve verdict recorded before that commit; earlier generations and member-linked candidates that never gated the accepted commit stay under `superseded_candidates` with their member sets, branch statuses and dates, without granting acceptance. `checkpoint_ids`, `candidate_revisions`, `accepted_candidates` and `same_candidate` retain the group identity; a verdict-bound gate whose candidate differs from the accepted commit reports `same_candidate: false` and names the gap in `missing_evidence`. Task Verify attribution needs explicit invocation identity rather than boundary geometry: `wave-checkpoint full` passes the checkpoint id, generation, revision and full invocation number to child processes, and `verify --run-id` records that identity together with the verified run id on the interval. A member run's verify interval carrying the same recorded identity is the shared invocation observed through the verify command and leaves the task-scoped `configured_verify` and `verify_recorded_command_seconds`. Equal, nested or overlapping timestamps alone never prove attribution, so a coincident task Verify stays task-scoped and legacy intervals without provenance keep their association unknown. Engagement observations union each member task's accepted gate spans under `wave_gate_checkpoint_ids`, `wave_gate_calendar_union_seconds` and `wave_gate_full_checkpoint_calendar_union_seconds`, so the shared full is counted once across the wave rather than once per member. Records created before `wave_checkpoints`, and saved rows whose members were pruned before any gate link existed, report the measurement as not applicable and partial with null durations. They never manufacture a zero.

Workers now record ordinary local checks while they run instead of reconstructing them after delivery. Each run packet gives the appropriate `worker-check` invocation for validation commands. The wrapper preserves the command's exit code and records start, finish, outcome and a command hash. Repeating a completed id with the same command returns the recorded result. An intentional retry uses a new id. Parallel coordinator-recorded wrappers remain overlapping intervals and the report unions them inside the worker-check category.

For an active detached Codex run, use the exact packet command from the prepared worktree. The global `--repo` option points to the primary checkout, shown here as `/path/to/project`. Replace the run ID and choose a fresh check ID.

```sh
ai-task --repo /path/to/project worker-check --workspace-receipt <run-id> <check-id> -- <command> [args...]
```

This mode stores advisory evidence and a log inside the writable checkout. The default preview is 20 lines. The coordinator retains valid receipts and logs before removing that checkout. Configured Verify runs independently. See [Detached Codex worker checks](ai-task-verify.md#detached-codex-worker-checks) for replay and interrupted attempts.

For a reproducible native package built by a managed detached worker, the project can opt in to [packaged worker scratch](#packaged-worker-scratch).

For long output, use the exact packet command with `--tail <N>` after the check ID. Keep `--repo` pointing at the primary checkout and keep `--workspace-receipt` when the packet supplies it. The wrapper runs the argv directly (no shell), captures merged stdout/stderr, saves a per-check log, prints a bounded preview followed by the receipt and exits with the producer's own status — a failing check followed by a successful `tail` stays failed. Do not wrap a check as `sh -c '<check> | tail'`: the inner pipeline returns tail's exit code and masks the failure (the shell's status is what gets recorded, so this is an unsafe wrapper, not a misread status). Where a shell pipeline is genuinely needed, use a status-preserving form — `bash -o pipefail -c` / `sh -c 'set -o pipefail; ...'`, or on a plain POSIX `sh` without pipefail the saved-status form `cmd > log 2>&1; s=$?; tail -n <N> log; exit $s`. A project can opt into a diagnostic for the known unsafe shape with `worker_check_pipe = "warn"` or `"fail"` under `[verify]` (default `off`). The recognizer proves one closed form and does not certify arbitrary shell syntax or track inner shell state. The check is positional: only argv[0] is inspected — a bare or path-qualified `sh`/`bash`/`zsh`; a shell-shaped string passed to `printf` or any other program is data and is ignored, and launcher argv (`env`, `command`, `exec`, `nohup`, `nice`, `stdbuf`, `timeout`) is never scanned past argv[0] because option operands like `env -S '<split string>'` are data, not a command position. The proven unsafe form is exactly `shell -c SCRIPT` — the literal flag `-c` and no other option or operand — where SCRIPT is exactly two flat literal stages `PRODUCER | TERMINAL` joined by a single `|` and the terminal stage's lead resolves by basename to `tail`/`head` (a `/usr/bin/tail` spelling counts): `"warn"` prints it, `"fail"` refuses it. Everything else touching a shell or a launcher is reported as visibly unclassified on stderr — any shell option (`-o`/`+o`, `-n`, `--help`, `--version`, `--rcfile`), any launcher prefix, a `|&` pipe, a third stage (`x | tail | setopt pipefail`), `set` directives at any level (a stage-local `set` really toggles zsh's owning shell, so it is never treated as a no-op), `&&`/`||`/backgrounding, redirections, glob/expansion characters, option-like script operands, compound commands, `( )`/`{ }` groups and subshells, substitutions, negation, quoting, escapes, comments, assignments, `exit`/`$PIPESTATUS` forms and control or reserved control words, state-changing stage words and whitespace other than space/TAB, and quoted nested `-c` wrappers. An unclassified check still runs with its own argv status, is never claimed safe, and `"fail"` refuses only the proven unsafe shape. The retained `output_log` path is recorded on the finished event and shown in the timing report.

If you interrupt the initial Git revision check with Ctrl+C, `worker-check`
exits with code 130 before claiming the check ID or running the command.
After the claim, the CLI stops and waits for any direct child it started and
records `cancelled` with exit code 130. A broken output stream leaves that
cancellation intact.
With `--tail`, the log keeps bytes the child already flushed, including output
written before the CLI started reading. The CLI reads at most the last 64 KiB
for the preview. On POSIX and Windows, cancellation drains the bytes queued
when the child exits even if a descendant holds the pipe open. The CLI leaves
descendants alone. If the CLI cannot read or save all those bytes, it reports
`output incomplete` on stderr and keeps the cancellation status. The retained
log may contain only part of the output.
For ordinary checks without `--tail`, the child inherits the output streams and the CLI keeps no log. Workspace receipts enable capture even when you omit `--tail`.

Every finished check states `output_retained` explicitly, and a captured receipt
also binds the worktree revision it tested (`candidate_sha` plus a
`candidate_dirty` flag — the bounded checkout identity, never a whole-workspace
hash). The producer executes in the run's own checkout, the receipt binds the
PRE-command revision together with that checkout (`execution_cwd`), and a
revision change during the check is recorded as `candidate_drifted` instead of
silently claiming the new HEAD. Ordinary run-history removal keeps the compact
proof of an evidence-bearing check — what was retained, the tested revision and
the boundaries — and marks the raw log's expiry explicitly (`output_expired`)
instead of silently claiming retained output. Evidence-bearing checks follow this rule: a
RED-before/GREEN-after repair claim is reproducible only when both receipts
kept their raw output, so each side runs with `--tail` under its own check id
(for example `repair-red-1` and `repair-green-1`) and the receipts bind the
baseline and the repaired revisions. A receipt without retained output is
never presented as a reproducible RED claim, and absent output alone never
implies a check did not run: the start and finish events prove the run, and
the packet guidance tells the worker the same rule.
A project may declare its check selection once in the policy so the worker packet and each worker-check record carry the same boundaries:

```toml
# Optional, off by default; the bundled template carries it commented out.
[worker_check]
selection = "task-scoped pytest files named in the task plan"
preparation = "use .venv/bin/python inside the run worktree"
addressed = [[".venv/bin/python", "-m", "pytest", "tests/test_a.py"]]
allowed_broad = [[".venv/bin/python", "-m", "pytest", "tests", "-q"]]
known_broad = [[".venv/bin/python", "-m", "pytest"], ["pytest"]]
on_unauthorized_broad = "warn"
```

Each shape is an argv prefix matched against the command after `--`. The wrapper classifies a check as `addressed`, `allowed_broad`, `unauthorized_broad` (a known broad shape outside the declared boundary) or `unclassified`, and stores the class on the check record and in the delivery report. In the packet the contract keeps three visibly different things apart: the required selection (the free-text checks this task must run), the preparation, and the permitted argv shapes, which the packet labels an allowlist and never a checklist. An allowed command is not a request to execute it; with no declared selection the packet reports the required selection as unspecified instead of inventing one from the allowlist. A known broad invocation that contradicts the declaration prints an actionable warning to stderr before it still runs, or exits 1 without running or recording anything when `on_unauthorized_broad = "refuse"`. An unrecognized command stays `unclassified` rather than certified. `policy sync` preserves the whole table as a local choice. A run keeps the identity of the policy selected at dispatch, and `worker-check` applies that declaration unless the invocation names another policy with `--policy`; each classified check also stores a normalized snapshot of the declaration it ran under, and the delivery report carries it. The classification is metadata for the report: it never substitutes for task checks or the separately required full checkpoint, and `allowed_broad` authorization stays the only way a broad worker check runs without complaint. Projects without the table see no packet block, no field and no refusal.

For an in-session worker, the teamlead runs `worker-event <run-id> launch` immediately before starting the subagent and `worker-event <run-id> result` when its answer becomes available. `worker-done` records the teamlead receipt itself. This separates run creation, actual launch, result availability and receipt. A late `worker-done` without an observed result keeps result-to-receipt unknown. It does not use the receipt time as the missing result and manufacture a zero. For a normal `run --wait` completion, the controller records the final attempt result and its receipt. A detached POSIX wrapper writes the exit code to `exit_status`. Active supervision such as `wait-runs` reads that result after the wrapper exits and records the receipt during finalization. The result uses the file modification time when available, falling back to receipt time. In that fallback a zero interval cannot establish immediate delivery. V2 `status` never records a receipt.

When the worker or host supplies exact boundaries, `delivery-event` remains available for imported or external evidence with stable ids. Replaying the same event is idempotent. A different boundary under an existing id is refused.

For ordinary checks, use the primary checkout path from the packet. These examples assume a project with `tests/run_unit.py`. Choose one form for the first check. To rerun it, use a fresh ID. Adding `--tail` to a finished ID with the same command only replays the receipt.

```sh
ai-task --repo /path/to/project worker-check <run-id> unit -- python tests/run_unit.py
ai-task --repo /path/to/project worker-check <run-id> unit-tail --tail 50 -- python tests/run_unit.py
```

The coordinator records the following events from the primary checkout at the corresponding real boundaries. Substitute the actual IDs and observations.

```sh
ai-task worker-event <run-id> launch
ai-task worker-event <run-id> result
ai-task delivery-event <run-id> handoff result observed --at <timestamp>
ai-task delivery-event <run-id> push main success --sha <sha> --at <timestamp>
ai-task delivery-event <run-id> ci actions-123 failure --sha <sha> --at <timestamp>
```

On the ordinary release path, observe the real command instead of adding its timestamps later:

```sh
ai-task release <run-id> push -- git push origin main
ai-task release <run-id> ci --event-id actions-123 -- <project CI wait command>
ai-task release <run-id> local-only
```

Run `complete <run-id> --accepted-commit <sha>` first. `release push` accepts only a `git push` command and requires the accepted SHA at current `HEAD`; it does not grant push permission or replace repository gates. `release ci` passes `AI_TASK_ACCEPTED_SHA` and `AI_TASK_RUN_ID` to the project's existing bounded CI observer. Both wrappers stream the command, preserve its exit code and record start, terminal outcome, SHA and command hash. Use a stable `--event-id` for provider retries. Failed and successful attempts remain in the report. `release local-only` is an explicit confirmation and is refused after remote release evidence exists.

The push wrapper uses Git's porcelain output to identify updated destinations and checks that a destination ref now points to the accepted SHA. A dry run, an update to another SHA or unavailable remote evidence records `unverified` with the original Git exit code. Unverified attempts do not establish a publication timestamp.

Each attempt in `accepted_timing.delivery_followup.attempts` shows run creation, actual worker launch, observed worker-local checks with outcomes, worker result to handoff, every publication attempt, accepted commit to successful push, and every terminal CI result. The attempt row also carries the worker result-to-receipt interval (`worker_result_to_receipt_seconds` with `worker_result_to_receipt_started_at`, `worker_receipt_at` and a `worker_result_to_receipt_provenance` cell): its start is an observed worker endpoint — the explicit `worker_result_at`, the `worker_finished_at` stamp or a recorded `worker:result` event — and the provenance names which one was used; a generic run `finished_at` alone leaves the start unknown, because that stamp is not a worker endpoint. The interval sits separately from worker runtime and from the wider result-to-handoff stage (whose own fallback semantics are unchanged) and is never summed into a total, because it nests inside that stage whenever the handoff was observed at or after the receipt. A missing endpoint or a receipt preceding the result keeps the cell unmeasured with its reason in the provenance cell — explicit partial evidence, never zero, idle, quota wait or model reasoning, and repeated reports or ordinary run-history retention reproduce the equivalent value from the same endpoints. A CI failure retains a later terminal retry or links to the first later task attempt and reports failure to repair dispatch. The whole-task `task_calendar_union_seconds` unions parallel checks, jobs, retries and repeated SHA events inside each category. Category totals are not additive. Worker-local checks remain nested in the worker interval and are never added to it as extra work. Only successful-push-to-terminal-CI intervals contribute to `waiting_calendar_union_seconds`; missing handoff, publication and CI evidence stays in `unknown_evidence`. Publication and required CI are `not_applicable` only after an explicit local-only confirmation. Deployment remains a separate optional stage.

The `publication_link` on an accepted attempt can point to a successful push recorded by a different run. It retains the accepted and published SHAs, the original run and push event ID, and terminal CI IDs for the published SHA after the observed push. This link requires a push at or after the recorded acceptance time and either the same commit or local Git proof that the accepted commit is its ancestor. The report uses the earliest demonstrated publication, and a historical engagement report stops at its requested time. Missing Git objects, unsuccessful publication, missing endpoints or an absent terminal CI keep the affected stages unknown. Calendar unions count a shared push-to-CI interval once. The link leaves the original events and the candidate approval unchanged.

The original first-dispatch-to-accepted-commit fields remain at the top level. A later accepted repair becomes the current accepted window, while each attempt retains its own accepted commit and CI sequence. Engagement pace still counts the task's first completed approval once. Historical records need no migration: absent release observation produces null stage values and explicit unknown evidence, not manufactured waits. Confirmed local-only releases report publication and required CI as not applicable.

## SDLC skills (recommended UX)

You do not need to learn CLI flags. Use two skills:

| Skill | When |
|-------|------|
| **`ai-task-product`** | PRD, TECHSPEC, backlog tasks, priorities, Definition of Ready |
| **`ai-task-teamlead`** | Plan, run, verify, review, verdict, merge, cleanup |

Full flow: [ai-task-teamlead-sdlc.md](ai-task-teamlead-sdlc.md).

Operator quick guide for wave delivery: [ai-task-delivery-waves.md](ai-task-delivery-waves.md).

Teamlead examples:

- «Тимлид, статус backlog и агентов»
- «Прогони все открытые задачи через ai-task»
- «Запусти следующую задачу и дождись»

The teamlead runs `ai-task` internally in **iterative waves** (default): `plan --auto-batch` (or `plan --batch N`) → repeat the sizing option in `parallel-plan --json` and compare the selected IDs → execute sub-waves in order → per-run verify/review/verdict → re-plan after backlog changes. Not a single `backlog-order` + run-all unless the selected delivery scenario says so. For Cursor-native sequential batches in the **main working tree** (chat subagents, no git worktree per task), use **sdlc-implement-all**. For batch **git isolation**, use teamlead scenario **`isolated_worktree_batch`** with `worktrees_enabled`.

### Delivery scenarios (routine resolution)

For ordinary bulk implement/continue, the teamlead applies clear current wording and reuses a valid fresh matching `delivery_scenario:*`; otherwise it uses valid current policy `[scenario] default`, then conservative `wave_full`. That default delivers all eligible tasks with informational wave summaries without waiting, full configured verify, independent review and verdict, strict Product handoff, per-policy parallelism/isolation, and finish the current wave then stop on an unresolved failure. Announce the choice once and log a new/changed choice with its source. First runs and stale journals do not require an interview.

Before dispatch, reconcile run stages, worker liveness, leases, actual worktrees and the compact checkpoint/handoff. Monitor existing live/quota-waiting runs, complete unfinished later stages and recover interrupted work before retrying. Never launch a duplicate live worker. Reuse the original engagement checkpoint. Details: `skills/ai-task-teamlead/reference.md`, Resume / continue rules.

Explicit reconfiguration or contradictory material owner choices may require one focused question. Clear new wording updates the named setting directly. Keep manual gates, Verify, independent review, explicit stop requests and actual risk/access/public/irreversible approvals; historical time-limited permissions stay historical.

### CLI scenario resolution

`scenario check`, `plan --bulk` and `run --bulk` (without a task id) resolve a valid fresh saved scenario, current policy default or conservative `wave_full`. A missing, stale, malformed or unknown saved choice falls back without a picker. The compatibility helper `check_bulk_scenario_confirmed` retains its name and tuple contract; selection no longer needs routine confirmation. The CLI does not interpret natural-language conflicts, recover runs or grant authorization; the teamlead must do those before dispatch.

```bash
ai-task scenario check
ai-task scenario check --json       # {ok, reason, choice, at}; choice/at are saved history
ai-task plan --auto-batch --bulk
ai-task run --bulk
```

`reason` names the effective selection; `choice` and `at` in JSON retain the latest journal entry for compatibility and may describe stale history rather than the effective fallback. `--no-bulk-check` remains a compatibility override, with no permission effect.

Policy `[scenario] default = ""` means no configured default, so routine selection uses conservative `wave_full`. A valid scenario id supplies the project default; an invalid value warns and behaves as unset. `stale_days = 7` controls saved-choice freshness; `scenario check --max-stale-days N` overrides it for that call. A fresh valid explicit saved choice wins over policy; current request matching belongs to the teamlead. No policy synchronization overwrites local scenario choices.

### Delivery artifact consistency guard

`scripts/check-delivery-artifacts.py` looks up recognized task IDs from commit subjects in `BACKLOG.md`, active cards, archived cards and rotated backlog indexes. Only IDs marked complete (`[x]`) also need a mention in `CHANGELOG.md`. In a split store the kit checks the generated index for drift.

Prefixes come from `backlog/id-registry.toml`, active and archived task filenames and checkbox lines in current and archived indexes. Tokens with unknown prefixes are ignored. If no task IDs match and the index check passes, the checker prints `WARNING: 0 task ids recognised` to stderr and exits 0. The Stop hook of the profile (`--stop-hook`) uses the same prefixes.

```bash
# Check last 20 commits (default)
python scripts/check-delivery-artifacts.py --repo /path/to/repo

# Check last N commits
python scripts/check-delivery-artifacts.py --since 50

# Check specific commits
python scripts/check-delivery-artifacts.py --commits abc1234,def5678

# Machine-readable output
python scripts/check-delivery-artifacts.py --json
```

Failure output names the missing task ids and target files. Exit code 1 when any mapping is missing. Wire into verify profile or CI by adding this command to the verify command list in `.ai-task/policies/default.toml`.

## Doc ownership — where rules live

**One normative home per SDLC topic; every other file points to it instead of restating.** When changing a rule, edit the owning file and keep the pointers as one-line pointers («Normative: `<file>` → `<section>`»).

| Topic | Normative home |
|-------|----------------|
| Wave lifecycle (W0–W7 loop), who decides what, scenario picker, escalation | `skills/ai-task-teamlead/SKILL.md` |
| Per-run stage gates, verdict checklist, parallelism + overlap gate, persist/resume | `skills/ai-task-teamlead/reference.md` |
| W4 review gates (UI-interaction template, real-browser evidence), run release contract, DoD evidence rules, W6 product handoff | `skills/ai-task-teamlead/reference-review-gates.md` |
| W3 operator rules: quota-aware dispatch, detached run monitoring, auto-confirm-risk, run health / status template | `skills/ai-task-teamlead/reference-operations.md` |
| Journal discipline (judgment template, when the full template is required, grading, retro cadence), `report` handoff | `skills/ai-task-teamlead/reference-journal.md` |
| CLI mechanism semantics: commands, statuses, policy keys, quota admission control / auto-resume machinery, worktree apply cadence | `docs/ai-task.md` (this file); code lives in the `scripts/ai_task/` package (domain modules: `usage`, `zcode`, `sessions`, `backlog`, `backlog_store`, `index_guard`, `index_preflight`, `scheduling`, `resume_plan`, `runs`, `run_history`, `retention`, `accepted_successors`, `run_snapshots`, `quota`, `decisions`, `engagement`, `delivery_timing`, `workspace_worker_checks`, `analytics`, `policy`, `policy_edit`, `preservation`, `restore_objects`, `worktree_capture`, `candidate_seed`, `capture_refs`, `capture_ref_transaction`, `worktree_maintenance`, `worktree_lock`, `worktree_cache`, `artifacts`, `legacy_artifacts`, `maintenance_archives`, `project_outputs`, `housekeeping`, `storage`, `worktree_inventory`, `local_storage`, `project_mode`, `resource_journal`, `runtime_state`, `wave_delivery`, `worker_retirement`, `wave_retirement`, `wave_outputs`, `writer_barrier`, `profile_channel`, `profile_children`, `profile_disk`, `profile_confinement`, `profile_exchange`, `profile_git`, `profile_launch`, `profile_owner`, `profile_storage_owner`, `profile_owner_writes`, `profile_queries`, `profile_receipt_copy`, `profile_volume`, `profile_worker`, `profile_writers`, `profile_scope`, `profile_registry`, `profile_recovery`, `profile_cli`, `profile_receipts`, `profile_commands`, `profile_transition`, `mac_isolation`, `mac_coordinator`, `mac_generation`, `issuance`, `publication`, `host_candidate`, `host_delivery`, `run_acceptance`, `tree_archive`, `archive_retirement`, `branch_retirement`, `checkout_outputs`, `tree_release`, `generation_files`, `generation_guard`, `generation_pages`, `generation_queue`, `generation_release`, `maintenance_budget`, `state_index`, `v2_inventory`, `v2_housekeeping`, `v2_commands`, `migration`, `migration_commands`, `migration_copy`, `inplace_migration`, `inplace_history`, `inplace_access`, `interrupted_writers`, `interrupted_launch`, `external_worktrees`, `worktree_finalization`, `writer_history`, `retained_history`, `retained_link`, `external_results`, `result_copies`, `inplace_outputs`, `history_fingerprint`, `history_review`, `history_reconciliation`, `history_dependency`, `history_refs`, `dependency_retirement`, `dependency_tree`, `legacy_outputs`, `legacy_reserve`, `legacy_retirement`, `legacy_trees`, `migration_linked`, `migration_plan`, `migration_shadow`, `state`, `state_files`, `init`, `verify`, `verify_reuse`, `review`, `review_queue`, `codex_review`, `claude_settings`, `claude_attempt`, `packets`, `notify`, `lifecycle`, `cli`, `id_prefixes`, plus the shared helpers in `_shared`) behind a 27-line `scripts/ai-task.py` shim |
| Decision journal CLI semantics: `decision log/result/reflect/analytics` flags, auto-stub triggers, SLO machinery | `docs/ai-task-decisions.md` |
| Review procedure: fresh-context bug-finding passes, three-pass structure, `review-findings.md` contract, verdict handoff | `skills/ai-task-reviewer/SKILL.md` |
| Post-release operations: signal watch (heartbeat/capacity/expiry/error-budget), incident triage, incident→backlog intake, post-mortem handoff, ops-feedback loop | `skills/ai-task-ops/SKILL.md` |
| Backlog format, metadata ownership (incl. `Source:`/`Incident:` provenance) | `docs/ai-task-backlog-contract.md` |
| Shared-contract rebuild invariants (label/n8n/endpoint/env/wire -> rebuild doc): the contract-class table, DoR imprint heuristic, verify completeness check | `docs/ai-task-backlog-contract.md` (Shared-contract rebuild invariants); levers in `scripts/ai_task/backlog.py` `SHARED_CONTRACT_CLASSES`, `skills/sdlc-verify-dod` |
| Agent CLI integrations and version checks | [Vendor contract](vendor-contract.md) |
| Worker permissions, untrusted input and skill supply chain | [Threat model](threat-model.md) |
| Verify profiles and gates | `docs/ai-task-verify.md` |
| Operator command cheat-sheet for waves (commands + pointers, no normative prose) | `docs/ai-task-delivery-waves.md` |
| Skill-authoring conventions: what does not go into a skill (values of a foreign layer, case paragraphs) | `docs/skill-authoring.md` |

## Lean scope

`ai-task` is intentionally a **lean orchestrator**: backlog router, CLI launcher, run journal, and backend policy.

| You need | Use |
|----------|-----|
| Fast answer in chat, one task, one IDE | Cursor or Claude Code directly |
| Shared `BACKLOG.md`, same workflow in Cursor and Claude | `ai-task backlog-order` without init; `plan` / `run` after `init` |
| Rate-limit fallback across CLIs | Opt-in via `routing.limit_fallback_order` in `.ai-task/policies/default.toml` (off by default) and `run --wait` |
| Rich streaming UI and tool approval in the loop | IDE (not `ai-task`) |

**Non-goals:** second agent brain, autonomous daemon, semantic progress tracking, replacing background agents, auto-editing backlog without agent output.

## Install

Run profile setup once from `ai-sdlc-local-kit` ([SETUP.md](../SETUP.md)): `link-symbolic-folders` installs `ai-task` into `~/.local/bin`. Then:

```bash
ai-task --help
```

If `command not found`, add `export PATH="$HOME/.local/bin:$PATH"` to your shell profile, or call `scripts/ai-task.sh` by full path.

On Windows:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\ai-task.ps1 --help
```

## Initialize a Repo

Run this inside the target repository:

```bash
ai-task init
```

This creates `.ai-task/`:

```text
.ai-task/
  config.toml
  state.json
  inbox.jsonl
  policies/default.toml
  runs/
  packets/
  cleanup/
```

Repositories that do not run `ai-task init` are unaffected.

### Resource journal rollout

Use the local Git worktree for development, verification and integration.
The normal provider executes on the host. A manual `run --issue-only`
does not launch a worker. Finish or reconcile it before dispatching that
task again. Neither delivery nor migration requires a virtual machine.

With [planned windows](#planning-storage-and-maintenance-windows), completing
a task can leave a worktree on disk after a successful merge. A zero active
count does not rule out an open file. If exclusive control is unproven,
keep the original and report the hold. A protected copy cannot authorize
removal of the original.

`ai-task lifecycle status` checks the project mode without advancing any queues. For a new project init creates a private SQLite journal and `current.json` in `.ai-task/lifecycle/`. Git projects also keep `ai-task-lifecycle.json` in the common Git directory. Outside Git the independent binding lives in `.ai-task/config.toml`. Those projects and projects initialized with `--no-worktrees` can record artifacts without allocating worktrees.

In v2, `ai-task lifecycle status` also reports `writer_barrier`. The `open` phase admits issuance and publication. Any other phase blocks both, including retries and changes to the current output. The `active` count includes writers whose descendants or open files remain unaccounted for. Keep the project intact if a barrier blocks a command. An older experimental v2 journal without the writer, state publication or maintenance tables requires inspection. There is no automatic upgrade.

In a working v2 project, `status --json` reads the verified snapshot without
provider probes. `plan --json` previews eligible work without changing the saved
batch. A live writer can block planning. A `maintenance_hold` records
unconfirmed Git or worker sessions. The project can qualify for a complete
inventory and individual releases during [guaranteed downtime](#ordinary-git-worktrees-on-macos).
The hold still applies outside that window until the journal confirms
[the end of retention](#ending-writer-holds-after-worktree-retirement).
Text and filtered v2 status also use the published snapshot. They skip reaping,
state publication and provider probes. Use `wait-runs` for supervision.

In ordinary v2 worktrees a text `plan` saves packets and the selected batch
as a file publication. It uses recorded cooldowns without probing providers.
With `--strict`, backlog validation precedes publication. A rejected backlog
does not create a writer. Bulk planning keeps the worker guard because it
can run quota commands. Existing holds survive both kinds of planning.
Use `plan --strict --json` for a read-only eligibility check.

#### Interrupted file publications and workers

##### Ordinary interrupted launches on macOS

This procedure covers first-generation v2 projects with ordinary Git
worktrees. First [return the interrupted launch](#recover-an-interrupted-worker-launch).
For an in-session launch that reached `running` before dispatch, use
`stop` only after independently confirming the worker is absent. Leave
that attempt stopped. Do not supersede it. A recorded worker launch,
progress, result or unfinished check requires separate investigation.

Keep an independent backup and arrange [guaranteed downtime](#ordinary-git-worktrees-on-macos).
Stop all writers, including detached hooks, workers, editors and other Git
clients. Keep the project idle throughout inspection and application.
If downtime was disabled at issuance, the only allowed policy change for
this recovery is inserting `guaranteed_wave_downtime = true` on its own
line immediately below `[cleanup]` in the same policy. This keeps the old
checkout in place.

```sh
ai-task lifecycle reconcile-writers --plan
ai-task lifecycle reconcile-writers --apply PLAN_SHA256 --owner-approved
ai-task plan --strict --auto-batch --json
ai-task housekeeping --phase wave --json
ai-task housekeeping --phase close --json
```

Before applying, inspect every ID in `runs`, its draft and the reported
open sessions. After a handled write error the CLI may already have marked
both sessions `unknown`. A preview with `open_sessions: 0` still requires
approval for the listed runs. The CLI must verify both Git process groups
before it records retention for that pair.
Replace `PLAN_SHA256` with that preview's `plan_id`. Only
the owner can confirm no worker or detached writer remains. If you cannot
confirm this, stop. A changed plan requires fresh inspection. On older
installations an open Git session can lack the first process group. In
that case wait for a normal reboot of the same Mac, restore downtime and
preview again. The CLI verifies that the launch predates this boot and
lists affected IDs in `missing_git_observations`. An occupied PID or
process group, including reuse, or ambiguous records block recovery.

The operation retains every checkout, draft and branch. Open launch
sessions become `unknown`. Repeating the same approved apply makes no new
changes. A JSON plan can still report `maintenance_hold`. Require both
housekeeping reports to show `complete: true`, `status: clean` and zero
`eligible_leftovers`. A successful command exit alone is insufficient.
Only a separately accepted attempt can be released under its normal checks.
Keep the journal intact on refusal.

##### Interrupted writers after in-place migration

After an in-place migration on macOS, a read-only preview can show the
next batch while retaining interrupted writers. It checks the confirmed
project state, idle work, writer records and absence of the affected
owners. An occupied PID, even a reused one, blocks this path. An open
barrier is required. Existing unknown Git and worker sessions stay held.

During guaranteed downtime, keep an independent backup of the current
state and journal, including the migration history. Run
`ai-task lifecycle reconcile-writers --plan`. Review the number of file
channels and workers. With the project still idle, pass the returned
`plan_id` to `ai-task lifecycle reconcile-writers --apply PLAN_SHA256`.
The command rechecks the owners and fingerprints the journal and state
inside the transaction. This requires SQLite serialization and a journal
up to 64 MiB. On refusal retain the backup and investigate before retrying.

Only interrupted file-only publications without resources or recorded
children change from `unknown` to `closed`. This describes closed handles
and says nothing about publication success. Interrupted workers move from
`open` to `unknown` because descendants can outlive them. No checkout,
history, approval or permission to delete is issued by this operation.
Verify with `ai-task plan --strict --json` and compare the affected rows
with the backup. Never replace a live journal with an older copy.

On macOS, an ordinary generation-one v2 project can reopen after APFS assigns
a different device number. Both lock stamps must agree on the change. The
volume UUID, directory identities, lock file IDs and change times must still
match. When only the device number in the state index differs, the reader
also checks the full file against its confirmed digest. It keeps both
markers, the index and pending reviews intact.

After a reboot during Verify, stop all work and inspect `status --json`.
During guaranteed wave downtime, if the only open writer is an ordinary
worker from before this boot, run
`ai-task lifecycle reconcile-worker --session ID` with its exact
`open_worker_session`. The process must be absent and no attempt may hold
a lease. This records an unknown exit. The maintenance hold stays in force.
For an ordinary worker that started before a verified reboot, macOS can
confirm PID reuse through libproc. The new process must have started
after the boot second and no later than the observation. Releasing a
checkout still requires the Git child and its group to be absent.

During guaranteed downtime, a generation-one v2 inventory also checks
pre-reboot owners of Git sessions, including an owner shared with a worker.
If libproc returns no record for the occupied PID of either owner, the
inventory requires one matching row from `/bin/ps` in UTC with a start
strictly after the boot second. A partial libproc record or conflicting
times block closure. With a reused Git owner PID or a check based on
`ps`, the inventory cannot supply removal candidates. The coordinator
still checks every Git child and its group separately.

On macOS a system process may take a former worker's PID during the
same boot. During guaranteed downtime an ordinary v2 inventory may
confirm a later start using the system process table in UTC. A start
in the same second is ambiguous. Missing or conflicting evidence blocks
closure. The inventory cannot use this check to supply candidates
for removal or change the recorded writer phase. For [already absent
external trees](#ending-external-worktree-retention), a separate journal
decision can use verified historical owner exit as described below.

The same retention check covers a recorded Git child that led its own
process group. The Git session owner check still applies. The inventory
checks the child's PID and group ID together in the macOS process table.
The new process must have started in a later second during the same boot.
The old group number must be unused or belong to that new process alone
as group leader. A surviving group without a leader, any other member or
conflicting observations keep the inventory incomplete. If a checkout
qualifies for removal, the inventory with a reused PID stops before
passing any candidates to maintenance.

Recheck the plan, inspect the saved checkout and repeat any verification
that lacks a finished report. A new review interval needs its own ID.
Keep the original data if any check fails.

The coordinator registers issuance before checkout and preserves the original
packet and issuance log. Mutable delivery records live under `lifecycle_runtime`
in the same state file. Use the CLI to read the current run. An interrupted or
ambiguous launch cannot authorize a duplicate worker. The private experiments
below describe storage isolation, outside ordinary host delivery.

The protocol trial separates the launcher, owner and coordinator. It starts three CLI processes in an empty directory for the initial request, replay and status check. Each client needs its own local socket on standard input. The internal `--profile-trial-client` entry accepts only a canonical trial request and deadline. Each exchange uses at most 60 seconds of the remaining session and command budget. The client never resolves a project or runs a legacy command. A confirmed response, including a replay, has exit code 1 and `held=simulation_only`. A missing channel or invalid request gives code 2 without a result. An unconfirmed effect blocks further writes even under a new operation ID. Operation receipts last only for this trial. The separate registry persists an open interval before attachment. The owner checks the slot against an independent authority before granting access and again before committing closure. A missing confirmation, an unexpected file identity or a failed sync blocks another admission. The owner also verifies the complete chain of previous grants and closure acknowledgements against an independent record. If a previous slot is missing or has been replaced, leave the interval on hold. A directory copy or a historical receipt cannot authorize recovery. The storage adapter refuses real projects until the platform can prove continuous control and revocation. No command or setting grants a native profile.

The recovery trial covers a stable v2 project. The successor holds the registry lock while an independent witness prevents the old environment from restarting and confirms revocation, including access through existing file handles. The successor compares both markers, Git, the journal and all retained files with the recorded versions. The barrier must be open with no active writers or pending project operations. An exact prior state allows cancellation of a pending intent. A complete change needs its own matching evidence. Partial writes, an interrupted migration or uncertainty about shutdown leave the project on hold. Only a second consistent inspection allows closure and a new admission. The trial grants status access only and never repeats a write.

The profile coordinator asks the platform to attach the registered project before accessing the checkout. It checks both directory identities and the live admission separately from the migration lease. This path does not invoke the earlier single-process acceptance program. The private Mac trial measures the entire installed runtime, the separate APFS volume, the registered Git directory and the project root. It compares all four identities again after reattachment. The launcher waits for the owner's decision on the exact command and process incarnation before releasing the process. A Git decision also covers its working directory. An observed fork, lost control connection or missing terminal wait leaves the interval open.

The coordinator can request only the approved sequence of installed clients. The owner copies an external intent before the corresponding effect and a result before acknowledging it. After the coordinator exits, the owner compares both sets of receipts. After detaching the volume it checks only its independent copy. A tracked backlog guard blocks fresh trial initialization before the first receipt, preserving its local contents.

The Git trial splits checkout into a prepared branch transaction, registration without checkout, creation of a temporary index and population of the empty tree. Each stage requires a separate decision and a check of the actual effect. Queries read from a fixed list under a read-only sandbox. The ordinary CLI cannot start these processes. The previous single-process launcher refuses the new layout before reserving an attempt. A successful child exit by itself cannot authorize cleanup, migration or a new admission.

The [disk diagnostic](../scripts/ai-task-macos/README.md) uses a separate one-MiB test disk. The first guest writes the early and delayed bytes. The second guest checks that the disk is unavailable. Neither guest receives a host directory. The launcher checks both stop notifications, channel closure and the disk identity and contents. Failed attempts retain the disk. The external owner journal records `vm.intent` before admission and `vm.observed` after the launcher report and byte checks. Ordinary diagnostics leave revocation pending. A registered owner must confirm revocation independently, recheck the disk and preserve `vm.rechecked` before its registry can close. This diagnostic runs separately from the project. Its result cannot release a worktree or reopen a previous admission.

The private Mac registration trial runs three separate clients for init, plan and lifecycle status. It checks the complete initial writer barrier, the plan fields and each client's acknowledgement. The trial uses the installed Python entry point with a fixed argument list. A client reports code 1 and `simulation_only` even when its exchange succeeds.

A separate issuance trial accepts only initialization followed by a single approved isolated run. The owner binds four one-use Git channels to the launcher, interval and command before starting the coordinator. It checks the dedicated guest slot before the run intent. Each Git process and the gated VM runner must match the pending request, worktree registration and journal. The launcher waits for the owner's final Git inspection. Missing evidence stops the exchange.

A normal process exit can leave the run on hold. The owner compares `hold.intent` and `hold.observed` with the command, candidate and guest receipt. Only after independent revocation may it read the preserved disk again. The held path leaves the registry open, the barrier held and the command result unset. Neither a successful disk comparison nor another invocation authorizes cleanup. Retain all copies and receipts for recovery.

The owner performs branch format and symbolic reference checks for the exact planned branch. The coordinator cannot spawn Git. After the last writer exits, the owner scans the entire small fixture twice, including ignored files, Git and SQLite. An independent installer must preserve this digest before detaching the volume. The diagnostic refuses links, ambiguous paths and unsupported metadata. Its limits of 4,096 entries, 64 MiB of file data and 32 directory levels apply only to this trial.

An independent reader can compare the held installation with the original package, process waits, coordinator identity, init receipts, Git and VM journals and retained disk. Comparing the project itself also requires a read-only mount and the original external snapshot. The reader checks the actual checkout and the pending command using a read-only SQLite connection without running Git. It repeats the checks under the registry lock after the last witness callback. Missing evidence leaves the interval open. A matching snapshot does not authorize another writer.

A separate recovery preview checks the original registration, installation and command against the independent launchers' waits and a fresh response from the platform. This response must bind the old interval and attest the six supervised exits, stopped descendants and guests, denial of prior access and retention of every version. A missing or replayed response blocks the preview. Neither a process count nor a successful read substitutes for these checks.

The preview uses a private in-memory copy of the small fixture's SQLite journal. It compares all tables, row IDs and schema against the expected result of updating just four rows. Those rows hold the run result, two writer sessions and the barrier. A failed check discards the copy. Only fingerprints leave the preview. The installed journal stays unchanged and the command stays on hold. There is no public recovery command or new admission.

A separate installation test stages an isolated journal outside the project. Each step needs the original checkpoint, the authenticated wait log and fresh proof of revocation under the registry lock. The installer first records the intended change. A second reader reproduces the four-row change and preserves the candidate database. A fresh reader must compare the exact bytes after the source volume has been detached and mounted read-only again. The installer can then retain the readback receipt. A repeated check must leave all three files unchanged. A missing phase, conflicting bytes or an unconfirmed external pin blocks progress. The test never replaces the project journal or releases a worktree.

The disposable APFS test can take a further step. It protects the original database and an external intent before one confined writer applies the same four changes in place. The inode stays bound to both project markers. Two independent readers compare the resulting database, the rest of the checkout and all retained evidence across separate read-only mounts. A lost reply never authorizes another write. If the result is in doubt, keep the journal, any sidecar, both copies and the original reservation.

A separate process can confirm the first trial interval only after detach, authenticated terminal waits and two matching observations. It verifies the old opening record before and after the installer records the closure. A competing owner, a missing confirmation or unexpected registry files block continuation. Closing the interval does not accept a run, authorize removal or open a second session.

A separate status trial follows a confirmed first interval. The installer checks the prior receipts against the protected copies, the installation and the whole project before authorizing one new coordinator. Its sandbox can read the project and create one empty receipt directory outside it. The only request is `lifecycle status` for the same project and epoch, admission 2 and state revision 1. The displayed writer barrier describes the journal. An open barrier with zero active writers does not accept a run or allow removal. The CLI still reports a held trial. A second command or a stale admission fails.

The command trial uses the installed `bin/ai-task` and its ordinary parser in a separate process for each request. The private `--profile-trial` entry accepts only a fixed set of command arguments on an inherited channel. It cannot choose a checkout or execute a legacy handler. The client receives a bounded result and replay flag. It prints only a receipt with a digest, `held=simulation_only` and exit code 1. Malformed input and missing authorization do not produce a success report.

Within the trial, the owner binds one external receipt directory to the active project and admission. Before the first init, migration, first dry run in a transition or rollback, it records the intent outside both versions. It confirms the observed change before replying. A retry during the same interval must match the original command and current evidence. A lost response can be retried. A missing receipt, incomplete action or lost owner requires inspection. The owner checks the receipts again after revocation before sealing the interval. Reopening a directory cannot restore authority.

Only the fresh Git fixture uses the profile variant of v2. Both mode markers and the database binding include `profile=1`. Its first generation has a separate exact SQLite schema with a `profile_commands` table and at most one unfinished command. The coordinator issues the run itself and requires Verify and review evidence for the same candidate before accepting it. Repeated close checks current inventory. A historical receipt cannot report current health. The transition fixture uses generation 2 and the migration phase journal. An explicit plan or a configuration preview leaves the source in legacy. An open writer, conflicting state files in linked checkouts, a changed plan or a break in continuous control blocks the switch. After a confirmed switch the previous external receipt must agree with the journal and both retained versions before the next change. On disagreement, keep the original, both copies and the evidence for inspection. No read selects one conflicting checkout on the operator's behalf. Opening either profile variant requires its live coordinator. Existing databases keep their modes. The installer cannot grant a fresh project a protected profile by changing the init default.

A separate acceptance program on a disposable Mac installation keeps one live coordinator from initialization through the second inventory. This earlier program executes isolated run, acceptance, migration and rollback in a single process. The VM scenarios use one checkout and either two or 28 fixed output generations. A separate scenario admits only two built-in producers and no guest. It checks the original Git and worker identities again before certifying closure. Losing the process, its private evidence or the protected installation ends the trial. A new process cannot resume the grant from disk. There is no user setting to turn this on.

In this program only, `lifecycle migrate --from-config` reads the sole key `target_mode = "v2"` under `[lifecycle]` in `.ai-task/config.toml`. It returns the same preview as `--plan`. The coordinator checks the configuration against the plan inventory and reads it again before returning. Applying a specific plan still requires `--apply PLAN_ID`. Changed inputs invalidate that plan. Ordinary init and policy sync never request a transition through this setting.

The large trial monitors 513 files from publication until their generation is released. It checks the remaining names and file count between passes. A missing monitor, a changed file or an unexpected filesystem event stops release. The separate `outputs` trial starts with 28 generations from one publisher and two from the other, then adds three more between passes. It runs without any worktrees or external writers. The final audit opens each file relative to its verified parent directory, checks the bytes and rechecks each name and version before returning. It verifies every publication against the live session, including the three later arrivals. Only one owner may advance per pass. This fixed APFS test cannot authorize removal of arbitrary project directories.

If the coordinator loses exclusive access, keep the project intact. The trial can report `PROCESS_MISMATCH` with the failing UID inventory, counts of unexpected, missing or duplicate entries, or an incomplete response. It does not log process names or identifiers. Even if the next inventory looks normal, the interrupted coordinator cannot certify closure.

Keep legacy packets, Verify reports and worker logs in their own directories. Each destination must be a regular file with one link. The CLI refuses redirected directories, symbolic links and shared hard links before truncating a file. It checks both stdout and stderr destinations before creating either log. Before launch it checks both descriptors against the named files again before truncating either one. If validation fails, the caller retains both prepared streams with their buffers intact. Inspect the project paths before retrying.

Use the following commands in a fresh v2 project. Supply a distinct run id for each attempt. Start it with an ASCII letter or digit and use at most 96 letters, digits, underscores or hyphens. To retry a lost response, repeat the same command with the original id and inputs.

```bash
ai-task run OPEN-001 --dry-run --run-id preview
ai-task run OPEN-001 --issue-only --run-id R1
```

Both commands keep a separate packet and issuance log in `.ai-task/runs/<id>/`. The preview records the expected checkout in the plan only. The second command prepares a checkout if worktrees are enabled. It applies the normal task readiness and risk gates, including `--confirm-risk` when required. Its JSON result reports `prepared` with the resource ids and state transition id. No provider starts. After an interruption the coordinator compares the Git registration, directory identities, branch reflog and independent operation receipt. It checks the original state revision and expected change before acknowledging a write to `state.json`. A failed hook or missing proof can leave a branch and directory for inspection. Keep them intact.

For publication, prepare a separate source directory and a nonempty JSON object mapping every relative file name to its lowercase SHA-256 digest. Keep the manifest outside the source. Supply an existing destination parent and a fresh destination directory name. For example, with a configured output named `build` and a prepared run `R1`, test the two producers separately.

```bash
ai-task project-outputs publish --name build --path out/v1 --attempt build-1 --generation 1 --source staged --manifest files.json
ai-task artifacts register --run-id R1 --path .ai-task/runs/R1/tmp/v1 --kind temporary --expires-at 2030-01-01T00:00:00Z --reproducible --attempt build-1 --generation 1 --source staged --manifest files.json
```

Publication keeps the source. Reuse the same attempt, generation and manifest for a retry. The coordinator checks any configured companion receipt during publication. If the manifest, current generation or receipt conflicts, preserve both results for inspection.

In a fresh v2 project, `ai-task artifacts pin --run-id R1` protects the run's surviving artifacts and checkout. Add `--clear` to remove that pin alone. Both commands require an open barrier. A failed command leaves the previous decision in force. Wait for the coordinator to reconcile an admitted effect before trying again. A legacy artifact registry in a v2 fixture requires inspection, even if its list of pins looks empty.

The internal acceptance step records an explicit decision separately from the original issuance. The original run stays unchanged. Worktree release requires that decision, removal permission in the same policy and continuous exclusive access. It checks the raw index, staged objects, HEAD, ignored and untracked files and private Git records against a separate reconstruction under `.ai-task/lifecycle/<operation>.restored`. The branch, checkpoint refs and recovery objects survive removal. Keep the reconstructed repository and receipts intact. Inspect partial results before any retry.

The v2 publisher now writes a paged manifest alongside the original manifest. A disposable output needs an explicit `reproducible = true` and `keep_generations` in its active `[project_outputs.outputs.<name>]` policy. A temporary artifact needs acceptance and expiry, including at least 24 hours since completion. The current generation, protected evidence and paths covered by `cleanup.keep_ignored` remain protected. The internal release tests use APFS and a synthetic host that attests continuous control and a stable snapshot. Ordinary checkouts and the single-use macOS writer profile cannot authorize removal. No public cleanup command enables these test capabilities.

A linked checkout, including one selected with `--repo`, uses the registered primary checkout. Init refuses an unbound linked checkout or a second state. Adding Git to a v2 project requires explicit reconciliation. A missing marker, mismatched project, incomplete init, unknown schema or unreadable journal blocks writes. Stop other writers and preserve both copies for inspection. Running an older CLI, copying a database from another clone or deleting a marker cannot safely restore ownership. A successful explicit migration opens the same workflow as a fresh init.
The journal reserves fully qualified branch references and rejects conflicting
claims. Retain all copies when ownership is uncertain.

#### Accepting a local v2 commit

This path is available in fresh, unprofiled v2 projects with worktrees.
Keep the primary checkout at the issued base
until verification and review finish. Use Git with `show-ref --exists` and
local reflogs. A missing exact ref check blocks issuance. The tested client
used Git 2.50.0.

1. Run `ai-task run OPEN-001 --issue-only --run-id one`. Give the returned
   packet and worktree to the local worker. The worker leaves the changes
   uncommitted and returns a report. The teamlead checks the full change
   and creates one nonempty commit directly on the issued base in that
   worktree. Set `oid` to its full commit ID. Keep both tracked trees and
   indexes at their respective commits.
2. Run `ai-task lifecycle host-candidate --run-id one --commit "$oid"` with the
   full 40-character commit ID. The reply contains the candidate digest and
   two report paths relative to the primary checkout. The command checks
   issuance, policy, Git registration, refs, reflogs, objects and tracked
   bytes. It supports bounded SHA-1 trees with regular tracked files.
   Symlinks, submodules, extra commits, unsupported Git configuration,
   changed indexes and exceeded limits require inspection.
3. Run the project checks directly on that commit. The managed worker
   command `verify --run-id` does not accept a manual issuance.
   Have an independent reviewer
   check the commit and the exact verification report. Store the two JSON
   objects below in `verify_report` and `review_report` respectively. Use
   owner-only regular files (0600, at most 65536 bytes each). Replace all
   placeholders. Use different author IDs (1–96 lowercase ASCII letters,
   digits, dots, underscores or hyphens, starting with a letter or digit).

```json
{"stage":"verify","candidate":"<candidate>","commit":"<oid>","author":"builder","verdict":"pass","summary":"<checks and results>"}
```

```json
{"stage":"review","candidate":"<candidate>","commit":"<oid>","author":"reviewer","verdict":"approve","verify_sha256":"<sha256 of exact verify file>","summary":"<review findings>"}
```

4. Obtain the lowercase SHA-256 of the review file directly from the
   reviewer. Check both reports and their authors before merging. The CLI
   checks the evidence chain. Only the operator can authenticate the authors
   and confirm that the checks actually ran.
5. In the primary checkout run `git merge --ff-only "$oid"` followed by
   `ai-task lifecycle host-accept --run-id one --commit "$oid" --review-sha256 "$review_sha"`.
   Keep the reports with the run. If the reply was lost, retry the same
   acceptance before advancing either branch. A conflicting decision or
   missing evidence blocks the retry. Inspect the retained state on failure.

`status --json` shows the accepted run as done. Backlog completion remains
separate. Reports, ignored and untracked files and the original worktree
remain in place. The Git writer stays unconfirmed. A read-only plan can
continue with a maintenance hold. The close remains blocked. No host decision grants permission to release
a tree or temporary artifacts.

#### Managed outputs on an isolated Mac

A VM is unnecessary for a reproducible output when the owner controls its
entire lifetime. The installed trial starts with an empty output directory
on a protected volume. A coordinator publishes two generations of `build`.
Only the previous generation qualifies for removal during `close`. The
owner keeps the source, producer manifest, current generation and receipts.
A second close checks the inventory again without writing. An operator
recreates the retired file outside the checkout and compares its path,
mode and bytes with the original.

This trial requires one fresh admission, the expected Git base, closed
publication sessions and an uninterrupted owner. A changed input, an
unexpected writer or missing evidence stops acceptance. A held client
acknowledgement never proves a clean close. The operator checks both
reports, the independent snapshot, writer exit and volume detach.
The installer must use Darwin `CLOCK_UPTIME_RAW` for the shared absolute
deadline. The system Python 3.9 monotonic clock starts at process launch.
The installed Python uses machine uptime. An expired deadline stops admission.
The installer waits until all three roles authenticate their channels before
sending each one a start confirmation tied to its exact approval. Missing
or mismatched confirmation stops the role before any project command.

The larger trial admits one fixed queue. The installed storage owner
checks the installer, package, private channels and Git base before it
accepts the first client. The coordinator publishes 28 generations of
`build` and five of `feed`. Evidence protects `out/v1`. The two current
outputs are `out/v28` and `feed/v5`. Only the other 30 can be reclaimed.

A bounded pass can report `unresolved_lower_bound` even after the last
release. Inspect the remaining work and require a complete inventory.
The final close and two read-only repeats must agree on the retained
set. Compare the rebuilt files outside the project with their original
paths, modes and bytes. A missing reply or failure to confirm detach
keeps the session on hold. Never reissue a destructive operation to
resolve a missing reply.

The private trial cannot be enabled by editing a project's policy.
Ordinary worktrees and existing projects keep their current protections.

The output-only test installation includes a measured `managed-outputs.v1`
file and omits the VM runner, guest kernel and boot image. Mixed packages
are rejected. The launcher supplies an empty environment and a private
socket to a fresh `bin/ai-task` process. The wrapper replaces itself with
the installed, isolated interpreter. The client cannot fork or open the
checkout. Both the client and coordinator reject model commands during
the trial. Only the trusted owner can confirm the result after shutdown.

#### Manual migration during guaranteed downtime

Stop work in all local copies and background integrations. Keep them idle from
planning through confirmation, including retries. Set ROOT to the primary
Git checkout on a supported local volume. Inspect the plan before applying it.

```bash
ai-task --repo "$ROOT" lifecycle migrate --offline --plan
ai-task --repo "$ROOT" lifecycle migrate --offline --apply "$PLAN_ID"
ai-task --repo "$ROOT" lifecycle status
```

Use the exact `plan_id` as PLAN_ID. Review `required_bytes`, `blockers` and
`holds`. A local request with `target_mode = "v2"` under `[lifecycle]` can
be previewed using `--from-config` in place of `--plan`. Configuration
and policy sync cannot apply a migration. Conflicting state files, even empty
ones, require inspection. Never pick or remove a journal automatically.
For registered worktrees, first compare `git worktree list --porcelain`
with your own list of expected checkouts. Inspect any conflicts from
`resume-plan --closure-first --json`. Keep the primary and every linked
checkout idle. Pass one `--include-linked` per linked checkout with its
absolute canonical directory. Exclude the primary itself. For example,
with one nested checkout and one external checkout on the same volume:

```bash
links=(--include-linked "$ROOT/.ai-task/worktrees/past" --include-linked "$PEER")
ai-task --repo "$ROOT" lifecycle migrate --offline --plan "${links[@]}"
# Inspect linked_worktrees, holds, blockers and required_bytes before applying.
ai-task --repo "$ROOT" lifecycle migrate --offline --apply "$PLAN_ID" "${links[@]}"
```

Keep the same list on every retry. A missing, extra or duplicate checkout,
an unsafe registration or a nonempty secondary journal blocks migration.
Only explicitly listed, verified empty secondary states can coexist with
the primary journal. They remain in place and their digests are recorded.
Keep working from the primary. Do not run Git from the backups. Restored
Git pointers can still name original paths. The CLI compares staged entries
and HEAD using the restored Git administration data.

Compare `resume-plan --closure-first --json` before and after the transfer.
Check the pending task, staged, unstaged and untracked paths, and recovery
instructions. Historical worktrees, saved originals and both restored and
backup copies count towards later inventory limits. Leave them in place.

Repeat an interrupted apply with the same plan while downtime still holds.
A confirmed `active-v2` result permits normal delivery. Older trial phases
cannot authorize a worker. Preserve originals, backups, trial restores and the
transition journal. Subsequent retries must leave new work intact. There is
no rollback command. Same-volume copies cannot protect against volume loss.

#### Migrating in place with limited free space

On macOS, use `--in-place` when the full copies above would not fit. Stop all
writers, including Git, in every checkout. Keep downtime through retries and
confirmation. Build the same `links` array as above, one canonical path per
registered worktree. Use an empty array for a single checkout. If you also
need to reclaim dependencies first, finish the separate procedure below
**before** generating the migration plan.

```bash
LIMIT=167772160  # example allowance for extra bytes
ai-task --repo "$ROOT" lifecycle migrate --offline --in-place --max-extra-bytes "$LIMIT" --plan "${links[@]}"
# Inspect required_bytes, free_bytes, linked_worktrees, blockers and holds.
ai-task --repo "$ROOT" lifecycle migrate --offline --in-place --max-extra-bytes "$LIMIT" --apply "$PLAN_ID" "${links[@]}"
ai-task --repo "$ROOT" lifecycle status
ai-task --repo "$ROOT" resume-plan --closure-first --json
```

Use the reviewed plan ID and the same limit and paths for retries.
`--max-extra-bytes` bounds the space estimate used for admission. It does
not reserve disk space or impose a filesystem quota. The CLI also checks
free space. Only an explicit plan can select this strategy. It leaves Git
objects, indexes, branches, working files and outputs in place. Under
`.git/.ai-task-transition/`, keep both the original `saved-state.json` and
the verified, independently readable `trial-state.json`. The new state
separates imported history from current runs. The SQLite journal starts
with fresh authority. Wait for `active-v2` before resuming work. If a
partial file fails verification, preserve it and the source for inspection.

On macOS, moving the original state or either lock into the recovery
directory can clear the document tracking flag (`UF_TRACKED`). During
in-place migration the CLI restores that flag on the saved originals
and verifies the result. It requires the same files, contents, remaining
metadata and migration plan. If an earlier version stopped at this step,
keep every checkout idle and repeat the original `--apply` command with
the updated CLI. Leave the file attributes and progress record intact.

In-place migration accepts one boolean `extensions.worktreeConfig` setting
in the shared Git config when no checkout has its own `config.worktree`.
Even an empty override, a dangling link or a pending Git lock stops the
transfer. A change to the shared config invalidates the plan before switching.
Keep the config intact and inspect the specific blocker. Never discard a
lock based on age. Full-copy migration still rejects the extension.
For retirement see [ordinary Git worktrees on macOS](#ordinary-git-worktrees-on-macos).

Read `legacy_history` in the resume report. Check `counts`, `holds`,
`blocked_tasks`, `dispatch_blockers` and `output_roots`. An old review
queue, interrupted operation or unresolved attempt remains evidence.
It cannot authorize a worker, an acceptance or a deletion. A held task
and its dependents stay out of dispatch, even through archived cards.
Unrelated work can proceed if the global checks pass. An incomplete
inventory or an unresolved hold can still prevent a clean close.

After an in-place migration on macOS, planning and status can distinguish
an unrelated process using a finished attempt's PID. The system process
table must show a start strictly later than the final activation receipt.
If macOS denies the signal-zero check with EPERM, the PID counts as occupied.
The same start-time evidence is required for a protected process.
A same-second start, an unreadable process or a changed history still blocks
the check. The exception covers only the attempt's own PID. Controllers,
pending attempts, review processes and unfinished operations still require
absence. An ordinary `run TASK` applies the same test at selection and again
under the maintenance lock before issuing the worker. If either check fails,
no worker is issued. Historical holds on tasks and their dependencies still
apply. Automatic dispatch, manual handoff, migration and removal retain their
separate admission checks. Keep the original worktrees on any discrepancy.

Use `resume-plan --handoff --json` to identify a next step. If populated,
`handoff.legacy_attempt_ids` points back to historical evidence for that
step. Do not send these IDs to `worker-done`. For
`interrupted_output_cleanup`, retain the listed output roots and receipts.
For `pending_review_queue` or `unresolved_checkpoint`, inspect the saved
review and checkpoint before treating any task as finished.

#### Reviewing retained history after migration in place

Use the primary ordinary v2 checkout with guaranteed downtime enabled.
Stop writers for each pass. Store the report privately outside the project.
It lists historical paths, task IDs and Git object names.

```bash
ai-task --repo "$ROOT" housekeeping --phase close --json --history-review plan > "$PRIVATE/plan.json"
```

The plan always blocks close. Review `history_review.inventory` against
the original records and independent recovery evidence. Check each path,
file count, byte count, digest, saved reference and unfinished operation.
If the inventory is absent or evidence is missing, keep the data and
investigate the reasons. Never pipe a plan directly into confirmation.
For a verified inventory set `REVIEWED_SHA256` to its `history_review.sha256`.

```bash
ai-task --repo "$ROOT" housekeeping --phase close --json --history-review "$REVIEWED_SHA256"
```

Both passes hold the maintenance lock. Each defaults to 180 seconds,
500,000 entries and 16 GiB. For large inventories pass `--max-entries 2000000`
on both commands. Lower limits can leave a partial result.
Only a matching recomputation in that protected pass accounts for
retained history. Check `complete`, `close_status` and `eligible_leftovers`
separately. A matching digest cannot resolve unfinished removal, unknown
ownership, missing evidence or interrupted output cleanup. An old review
or checkpoint can remain frozen in storage and still block task dispatch.
Neither command writes an approval, deletes files, changes delivery,
requeues a task or changes subsequent ordinary checks.

#### Retiring interrupted outputs after migration in place

This is a manual operation on the primary Mac checkout during guaranteed
downtime. It cannot remove historical worktrees. Keep worktrees enabled,
set `cleanup.guaranteed_wave_downtime = true`, and use the original enabled
output declaration with its producer, root, companion receipt and explicit
`keep_generations`. A new v2 producer can use another name and a disjoint
root. An unpublished nested root can be absent while its nearest existing
ancestor is readable and stable. Historical roots stay reserved. Keep the
original registry unchanged.

```bash
ai-task --repo "$ROOT" lifecycle retire-legacy --offline --in-place-outputs --plan
# Review the exact generation, held paths and plan ID before applying.
ai-task --repo "$ROOT" lifecycle retire-legacy --offline --in-place-outputs --apply "$PLAN_ID"
```

One plan covers at most one interrupted, superseded generation. Each pass
checks the registry sealed at migration, current directory and receipt,
retention, evidence, Git and journal claims, ignored paths, idle writers,
open files and the remaining data. The old cleanup cursor is evidence of
an interruption. It never supplies a deletion path. Protected, changed,
unsupported and unknown objects stay. The root Finder file stays in its
original directory. A different group or OS provenance can prevent a
lossless restore. Check `held` and continue with other eligible generations.

The plan binds the nonempty current generation, including file hashes,
identities and permissions. If a producer lists `inputs` or `outputs`,
both lists must be complete and nonempty with a ready receipt. Each
`{path, sha256}` entry must match exactly one file under its section.
Without those lists, an unchanged snapshot only establishes continuity
from planning. It cannot prove the original bytes at publication.
A changed current generation blocks application, resumption and clean
close. Completed reserves remain available for independent recovery.

By default, file and subdirectory times must predate the producer's
publication second. The registered root has its own identity because
partial cleanup and Finder can change its times. A cleanup cursor alone
never authorizes a changed subdirectory. For a manual decision about
entries dated within the publication second, add
`--reviewed-timestamps` to **both** commands. Inspect the returned
`review_manifest` and confirm only that exact snapshot using its own plan
ID. The manifest identifies remaining bytes, paths and permissions. It
does not reconstruct previously removed files. Later changes stay
protected in both modes. Normal wave cleanup never applies this option.

Before moving the generation, the CLI verifies an independent ZIP and
trial extraction. It checks the original again in a private slot before
committing. Keep `.git/.ai-task-transition/output-retirements/` and each
completed plan's `reserve.zip`. On interruption repeat the exact apply
during downtime. Repeating a finished ID reports zero new releases,
updates `remaining` and lists the paths still held. A partial packing
directory stays for inspection and can
block only its own generation. Never edit or remove recovery records.
To export completed reserves, use a new absolute destination under a
private directory (mode 0700) outside the project and linked checkouts.

```bash
ai-task --repo "$ROOT" lifecycle retire-legacy --offline --in-place-outputs --restore-into "$NEW_PATH"
# Example finite budget for a large set of verified archives.
ai-task --repo "$ROOT" housekeeping --phase close --json \
  --max-entries 250000 --max-bytes 2147483648 --max-seconds 30
```

Repeat planning after each successful apply until `outputs` is empty.
`remaining` includes held interrupted generations. `released` counts newly
confirmed payloads. Compare `planned_payload_bytes` with `reserve_bytes`
and measure actual allocated space including receipts. A same-volume ZIP
cannot protect against volume loss. The historical status stays immutable.
A protected close reports `legacy_output_retirement.verified` and
`remaining` after rechecking the reserves. The optional ordinary v2 close
budget `--max-bytes` accepts 1 through 4294967296 bytes (default 256 MiB)
and counts uncompressed data. Running out of bytes, entries or time leaves
the inventory incomplete. Unresolved unrelated holds still block clean.

#### Reclaiming duplicate dependencies during downtime

This optional, one-time operation has its own plan. Use it on the primary
with worktrees enabled. Keep all copies idle as above. Before migration,
explicitly authorize the legacy operation with `--before-migration`.
After an in-place migration, omit that flag and enable both
`guaranteed_wave_downtime = true` and `retire_dependencies = true`
under `[cleanup]` for a new plan. In either case list every linked checkout.

```bash
ai-task --repo "$ROOT" lifecycle retire-dependencies --offline --max-extra-bytes "$LIMIT" --before-migration --plan "${links[@]}"
# Inspect worktrees, held, required_bytes and reserve_bytes. Use this plan's ID.
ai-task --repo "$ROOT" lifecycle retire-dependencies --offline --max-extra-bytes "$LIMIT" --before-migration --apply "$DEPENDENCY_ID" "${links[@]}"
# After migration, export to a new absolute path outside all checkouts.
# Its existing parent must be private (0700).
ai-task --repo "$ROOT" lifecycle retire-dependencies --offline --max-extra-bytes "$LIMIT" --restore-into "$NEW_PATH" "${links[@]}"
```

The primary supplies a reference and stays intact. At least two registered
copies directly under `.ai-task/worktrees/` must match. The CLI checks
the tracked `package.json` and one lockfile (`pnpm-lock.yaml`,
`package-lock.json` or `yarn.lock`) against HEAD, index and disk. It compares
the ignored, untracked `node_modules` contents and checks recovery metadata.
External copies, secondary journals, busy files, unsafe links and divergent
contents stay in place. A failed global check stops the operation.

Keep `.git/ai-task-dependencies/` with the verified reserve and receipts.
Only the matching directories' contents are removed. Checkouts and the
empty directories remain. No package installer runs. To export while still
in legacy mode, include `--before-migration`. On interruption, repeat the
same apply under downtime. Verified entries can be reused. Preserve any
unverified partial data for inspection. Report allocation across the
whole project including the reserve. Planned payload bytes alone cannot
predict how much free space the filesystem will return.

Read `held` for the path and reason for each excluded copy. The `worktrees`
list identifies the original targets even on a retry. A finished plan with
`changed: false` and `released: 0` means the invocation did no new work.
Count each plan once. Compare restored file contents and link targets with
the reference before reusing the export.


#### Retiring historical copies after migration

This procedure requires the full-copy migration. In-place migration does
not produce its recovery copies. After verifying `active-v2` and the handoff,
the owner can authorize one separate retirement in the primary checkout.
This requires [guaranteed downtime](#ordinary-git-worktrees-on-macos).
Keep all copies, Git and producers idle through the final report and retries.
Do not start a wave during this window. Allow space for the compressed
reserve in addition to the existing trial copies.

```bash
ai-task --repo "$ROOT" lifecycle retire-legacy --offline --plan
# Review worktrees, outputs, temporary, held and the new plan_id.
ai-task --repo "$ROOT" lifecycle retire-legacy --offline --apply "$RETIREMENT_ID"
ai-task --repo "$ROOT" housekeeping --phase close --json
```

Use the retirement plan ID, distinct from the migration ID. The command
requires a closed task in both the migration snapshot and current backlog,
then checks each accepted internal checkout against its creation receipt, Git
index, actual files and integration history. It keeps branches and refuses
dirty, pinned, busy and ambiguous worktrees. External checkouts and copies
with secondary journals remain in place. It also checks legacy generation
ownership, protection and retention against both policy and the snapshot.
Files changed in the publication second have ambiguous ordering and stay.
The older registry cannot prove file contents at publication time.

For an older output declaration, check the enabled producer, explicit
`keep_generations` and the registered current generation. If the declaration
predates `reproducible`, the generation must also be ignored by Git in the
original and active copies. Ignoring a path alone never makes it eligible.
An explicit `reproducible = false` keeps the generation. The original
registry stays intact, including entries for retired generations. The
retirement receipt identifies the paths that should now be absent.

The approved list is fixed. Resolve any unexpected holds before applying.
There is no second sweep of the remaining historical items. A repeat with
the same ID reports completion without removing or counting anything again.
Routine wave maintenance continues to process newly issued v2 resources.

Keep the transition directory under Git intact. Retirement checks every
file in `retirement/reserve.zip` against the original migration manifest
before removing redundant copies. External backups remain separate.
On interruption preserve all files. If the archive is complete, repeat
the same apply during downtime. If packing stopped mid-write or a path
changed, inspect the retained data before proceeding. A partial inventory
cannot certify clean.

To inspect the historical primary, choose a **new absolute path** under a
private directory (mode 0700) outside all checkouts. This exports data only.
Keep Git and ai-task out of the export because historical Git pointers can
still reference live paths.

```bash
ai-task --repo "$ROOT" lifecycle retire-legacy --offline --restore-into "$NEW_PATH"
```

Measure allocated blocks over the primary and external copies before
migration and after retirement. Include Git, archives and retained data.
`planned_payload_bytes` is logical data selected for retirement. It cannot
predict space returned by APFS, particularly with shared blocks or snapshots.

#### Planning storage and maintenance windows

Stop dispatch at the planned boundary. Let agents finish writing. Run
`ai-task housekeeping --phase wave --json` between waves and use
`--phase close` at the end. An open writer returns `deferred: true`
before a file scan. Wait outside the command and retry after the writer exits.
On an ordinary checkout read `held_resources` for up to 32 paths, kinds and
reasons, `held_omitted` for further entries, and `reasons` for gaps in coverage.
To revisit accepted trees later, run the same command in the next pause.
When available, `recheck_worktrees` lists up to 32 held worker checkouts
with their path, run ID, issuance, resource ID and accepted revision.
`recheck_omitted` counts additional matches. The CLI rebuilds this view
from the journal and the confirmed state each time. It grants no permission
to remove the checkout. The list excludes pinned runs and does not increase
`eligible_leftovers`. A missing list cannot establish that all work is done.
If inspection cannot start, only the blocking reason may be available.
Treat `cleanup_health_blocker` as incomplete. Preserve the files. A read-only
plan may proceed when the original checkout is retained after acceptance.
Ordinary worktrees stay in place by default.

##### Ordinary Git worktrees on macOS

Before issuing work, the owner can add `guaranteed_wave_downtime = true`
under `[cleanup]` in the active project policy, normally
`.ai-task/policies/default.toml`. Leave `maintain_terminal_worktrees` and
`remove_worktree_on_complete` enabled. Changing policy after issuance holds
the old checkout. No global setting enables this for other projects.

Enable this only if you can keep external writers out of the project's
checkouts and Git from the last `complete` through its housekeeping result
and throughout explicit `housekeeping --phase wave` and `--phase close`
calls. Include build outputs and all historical checkouts in the pause.
This includes editors, background builds, Git clients and other automation.
The OS still allows a late open. SQLite coordinates ai-task operations.
It cannot lock unrelated applications out of Git or the filesystem.
No administrator prompt, daemon, separate volume or VM is needed.

If the open-file check over all retained worktrees needs more than 30
seconds, keep the same downtime and request a longer inventory for this call.

```bash
ai-task housekeeping --phase close --max-seconds 180 --json
```

In an ordinary first-generation v2 project on macOS, a value above 30
and up to 180 seconds selects a read-only close. The deadline covers the
entire invocation. The aggregate worktree check gets the remaining time.
The inventory requires retained worktrees and no eligible resources or
checkout candidates. A missing control descriptor, an open file or an
expired deadline still blocks closure. Check for `complete: true`,
`close_status: "clean"`, `read_only: true` and `changed: false`.
This option leaves the policy, default duration and wave limits unchanged.

The pass waits for completion by deferring while workers are active.
It rechecks issuance, Verify, independent review, integration, pins, Git
metadata and open handles. A failed admission check keeps the checkout.
Use a local SHA-1 worktree on APFS with regular files. Unsupported
metadata, links, an incomplete scan or a budget limit can leave work on disk.

After a finished review and a `rework` verdict, `supersede` keeps the
original checkout and its evidence. During guaranteed downtime the scan
checks each attempt against its own Verify and review revision. It checks
the shared task packet against the latest issuance. An open task can also
continue after delivery of a pinned part. Each earlier checkout for that
task must pass its own retention checks before a newer issuance can own
the shared packet. A missing handoff, changed branch or unknown file
still blocks a complete inventory.

On ordinary macOS v2, either native or migrated in place, once a later attempt of that task
has passed review, integrated and completed, the next wave can also
preserve reviewed rework. Each attempt keeps its own branch and verified
revision, including commits absent from main. The journal binds its
preservation to the later acceptance. It never grants approval to the
rejected attempt. Pins, failed handoffs and unverified outputs still hold
the affected checkout. Use the same CLI version for inventory and recovery
after release. Older clients cannot validate the new rework receipts.

The scan retains recorded worker logs, `preparation.md` and matching
`review-findings.md` as supplemental evidence without an original digest.
They cannot establish approval. The scan also keeps recognizable Finder
metadata in the roots of `.ai-task` and `.ai-task/worktrees` in place.

For an in-session worker already recorded as a failure, keep its original
`worker-event RUN result`, `worker-done RUN --outcome failure` with a
nonempty final answer, and `supersede RUN --reason ...`. Do not replay
these events to fill a gap. The handoff records the answer digest but
does not identify the commit. During guaranteed downtime, compare the
full commit ID with an independent record such as a verified backup.
If you cannot establish that ID, leave the attempt blocked.

For an already superseded failure on ordinary v2, confirm the checked
commit once. This works even after a later pinned delivery of the task.

```bash
ai-task supersede RUN --retain-failed-revision SHA --reason "Checked the draft commit against the backup"
ai-task housekeeping --phase close --json
```

Confirmation requires an idle queue, the original registered clean
checkout at that commit, matching final answer and ordered handoff events.
It preserves the original reason, exit code 1, evidence, checkout and
branch. Repeating the same confirmation is safe. A different commit or
reason is refused. No Verify, review or approval is recorded. Use a fresh
run ID for a retry. Wave and close inventory still check writers, open
files, branch tips, snapshots and packet ownership. Unknown files or
changed evidence block a complete result. This attempt stays outside
the release queue.

On a failed handoff, `worker-done` uses `review.lock` to protect the final
answer and records its use in the handoff event. Keep that private, empty
file in the run directory after any later stop confirmation. Older
handoffs without this marker must remain free of this lock, even after
a late report. A busy lock, an unexplained
`verify.lock` or late worker activity blocks a clean inventory. Confirm
that the worker and its checks have stopped before recording
`ai-task worker-event RUN stopped` for late activity.

To keep an accepted checkout intact for evidence, use
`ai-task artifacts pin --run-id RUN`. The idle scan verifies the pin,
approval and integration and checks for open handles. The checkout
stays registered and outside the release queue. To end that protection
use `ai-task artifacts pin --run-id RUN --clear` during downtime.
The next wave checks release eligibility again. Keep the pin while
the original evidence is needed.

One read-only open-file check covers all retained worktrees together.
It shares the remaining inventory deadline. The three-second cap still
applies to each release probe. A timeout or an open file blocks a clean
result. Repeat the inventory in a quiet window.

An ordinary wave accepts one boolean `extensions.worktreeConfig` setting
in the shared Git config. Keep that file unchanged throughout retirement.
Even an empty `config.worktree` or dangling link in the main checkout or
any linked checkout prevents release with this setting. The same check
applies to ordinary output cleanup. Do not remove a lock or change a
checkout's configuration to force a release.

The archive allows 4,096 entries in the working tree including its root
and directories, plus 4,096 in the Git administration directory.
HEAD (including subtrees) and the index together may have up to 8,192
entries. The source and its private Git metadata must fit in 128 MiB.
Up to 4,096 checkpoint refs under `refs/ai-task/capture` are checked
alongside the issued branch. These bounds do not override the checks
on Git objects, stored receipts or the independent restore.

The last `complete` and an unrestricted `housekeeping --phase wave` take
one maintenance lock for the entire queue found by the initial scan.
Wait for the report before starting the next wave. The CLI tries each
candidate once, including those beyond the 32 rows shown in the report.
It can skip a busy checkout and release the others. A loss of ownership
or an unresolved operation stops the window. SQLite records each confirmed
removal separately. A later window checks the remaining candidates afresh.
`--phase close` and `storage audit` cannot release ordinary worktrees.

Each checkout has its own time and resource limits. Allow up to 180 seconds
per candidate plus two 16-second inventories by default. After migration
in place, an ordinary full wave with guaranteed downtime and archived
output generations reserves up to 30 seconds, 250,000 entries and 2 GiB
of uncompressed data for each inventory. This applies both after the last
`complete` and with `housekeeping --phase wave`. The initial scan verifies
the reserves before selecting checkouts. After a release the final scan
checks them again. An incomplete scan blocks clean status. The larger
inventory limits do not increase the budget for a release or the number
of candidates. A window of ten checkouts can take several minutes.
Use `--max-runs N` to try at most N candidates.
Short windows rotate past held candidates. With a single attempt and both
outputs and checkouts waiting, successive windows alternate between them.
Setting `--max-seconds` or `--max-entries` instead selects a single
shared budget for the command, including reserve checks.
That short pass defers checkouts exceeding 1,024 entries in either
directory before it starts preservation. To try one large checkout,
use `housekeeping --phase wave --max-runs 1` during downtime.
Read `usage` for the total across stages and `progress.released` for the
confirmed count. Check held paths and reasons even after a successful release.

Before Git removes the checkout, ai-task pins the archive in local Git,
restores an independent copy and checks its contents. After Git removes
the registration, ai-task verifies the trial again and removes only those
verified temporary files. Keep the branch, project journal and receipts.
Keep the Git refs under `refs/ai-task/preserved/` until
[archive retirement](#retiring-internal-worktree-archives). If an operation is interrupted,
preserve the remaining files and inspect the operation ID. A later pass
cannot assume the original window still holds. A release can coexist with
`cleanup_health_blocker` and `unresolved_writer` in `resume-plan`. The latter
withholds a handoff and omits inactive attempts on closed cards. Use `plan`
to check eligibility for the next wave.

##### Preserving reviewed retries

During guaranteed downtime, run the following from the primary project.
After a normal final `complete` the first pass already ran automatically.
These commands also work on accumulated attempts.

```bash
ai-task housekeeping --phase wave --json
ai-task status --json
ai-task resume-plan --json
ai-task housekeeping --phase close --json
```

Check `progress.released`, `writer_holds_ended` and `reasons`. Admission
reports the remaining and required amounts for each shortage. The SQLite
estimate counts the measured integrity and foreign-key scans once per
connection and reserves extra steps for variable queries. Every step
still consumes the same budget. Usage sums the independent checkout turns
and inventory passes. Repeat the wave after resolving a hold. A clean
repeat reports zero releases and `changed=false`. Require a complete
close without a lower bound and check [writer status](#ending-writer-holds-after-worktree-retirement)
separately. For each run, [export a recovery copy](#recovering-an-accepted-worktree)
to check HEAD, the index and unique files.

###### When Finder changed registered dependencies

Ordinary cleanup refuses altered installations. For one superseded,
reviewed attempt with an accepted successor, the owner can approve an
independently restored snapshot. Keep the full backup, Git branches and
restore directory private. Stop changes to both the project and the
restore throughout the procedure. Verify backup checksums and Git bundle
recovery separately. Set `restore` to an absolute, separate directory
containing both `.ai-task/worktrees/RUN` and `.git/worktrees/RUN` with
original files, links, flags and attributes. Supply the actual run ID.
Do not start Git in the restored tree. Its pointers still name the original.

```bash
ai-task --repo "$project" lifecycle preserve-rework --run-id "$run" --backup "$restore" --plan
```

Check `run_id`, `rework.revision`, `rework.successor`, `accepted_revision`,
`registered` and `backup`. The latter binds both snapshots, the restored
location, dependency counts and optional Vitest result hash. Check the
original and restored copies of any unexpected files yourself. Counts and
sizes alone cannot identify changes to the original installation.
The command compares all supported data against the independent restore.
It permits extra Finder files in dependencies and at the checkout root,
and one Vitest results file in its cache with the empty temporary directory.
It verifies the build against the original receipt. Finder flags and
FinderInfo must match. A new provenance attribute on a restored Finder
file must match its parent. The plan binds each side separately.

Apply only the reviewed SHA-256 after independent recovery and owner
approval. Plan the next run after the previous apply changes the journal.

```bash
ai-task --repo "$project" lifecycle preserve-rework --run-id "$run" --backup "$restore" \
  --apply "$plan_id" --owner-approved --restored
```

Expect `released=1`. Replaying the same apply after confirmation returns
`changed=false` and `released=0`. Keep the independent backup for the exact
installation, Finder files and Vitest data. The internal archive contains
their verification evidence and preserves the remaining checkout and Git
data. After the last apply run the ordinary wave again to settle writers,
then repeat the checks above. Subsequent inventory does not need the
external directory mounted. A held barrier after interruption requires
inspection of the preservation operation before further work.

##### Retiring internal worktree archives

Use this only for an ordinary first-generation v2 project on macOS with
`cleanup.guaranteed_wave_downtime = true`. Stop all writers, including
external Git clients, throughout inspection and application. Update every
client first. Older versions require the original archive. Keep a separate
copy if you need the exact raw index, private Git metadata or generated
files later. Retirement is irreversible. It keeps every worker branch,
including intermediate rework, and leaves object reclamation to Git.
[Branch retirement](#retiring-worker-branches) needs separate approval.

By default archives stay available. To opt in for **future issuances** add
the following table to `.ai-task/config.toml`. Omit the second option unless
the registered Verify build exclusively produces disposable TypeScript
build information next to each registered `dist` directory.

```toml
[archive_retirement]
automatic = true
typescript_build_info = true
```

Only the exact settings recorded at issuance enable automatic retirement.
Set `automatic = false` to stop it. A full wave window after acceptance or
`housekeeping --phase wave` checks writer settlement and the complete
inventory before attempting a batch. Explicit time or entry limits defer
this step. Close and status never retire archives. Check
`archive_retirement.retired` and `archive_retirement.blocked` when present.
The checkout release count and freed bytes exclude archive retirement.

For **existing archives**, first check the branches and
[export any copies you need](#recovering-an-accepted-worktree). Configure
the TypeScript option before planning if applicable. It also works with
`automatic = false`. Use the primary checkout.

```bash
ai-task --repo "$project" lifecycle retire-archives --plan
```

Read `runs` keyed by worktree resource ID. Check each run, its branch,
verified head, accepted successor and the SHA-256 values in `generated`.
Review the reasons in `blocked` separately. The plan selects up to ten
eligible archives, newest first. The count in `deferred` covers the
remaining unexamined archives. Each command has a 180 second deadline
and a 512 Git call limit. A new batch needs its own plan. To select a
specific worker, pass `--run-id RUN` on both plan and apply. The complete
inventory and all protection checks still apply.

The original restoration must have verified the raw index and all files.
The CLI checks its receipt and reads the archive objects again. Staged
paths, modes and blob IDs must match the commit. Working files must match
its contents and executable bits. Pins, declared results, unknown files
and extra directories protect data. The TypeScript option covers only
`tsconfig.tsbuildinfo` next to registered builds with valid producer
evidence. Automatic retirement requires fresh files with matching Verify
hashes. For older archives without those hashes, inspect the restored
files before authorizing their exact contents. An earlier
`preserve-rework` decision remains in the journal. This command never
reads or removes an external backup.

After owner approval set `plan_id` to the reviewed SHA-256 and run

```bash
ai-task --repo "$project" lifecycle retire-archives --apply "$plan_id" --owner-approved
ai-task --repo "$project" resume-plan --json
ai-task --repo "$project" status --json
ai-task --repo "$project" lifecycle finalize-writers --plan
ai-task --repo "$project" housekeeping --phase close --json
```

Expect the planned `retired` count, no remaining writers, unchanged
branch heads and complete clean inventory with `retired_archives`.
Replay the same apply for `changed=false`. After interruption check
`writer_barrier.pending_archive_plan`, inspect the plan again and repeat
the same apply during downtime. If SQLite needs crash recovery before
the plan ID is known, run `lifecycle retire-archives --recover-journal`
and inspect the plan again. This only reopens the database for rollback.
Keep remaining files and refs
intact. A changed plan or conflicting evidence requires inspection.

##### Retiring worker branches

Use the primary checkout on local `main` in an ordinary first-generation
v2 project on macOS. Update all clients first. Older clients expect the
original branch names. Stop all writers and Git clients for the entire
window and keep `cleanup.guaranteed_wave_downtime = true` in the selected
policy. Wait for a complete clean inventory and settled writers.

Branch retirement permanently removes the selected local names and
their reflogs. Keep independent copies of any reflog metadata you need.
The command accepts only released worktrees covered by
`finalize-worktrees` or `retire-archives`. Keep both external receipts
and the original journal. The external backup directories can stay
offline after finalization.

For existing issuances, inspect the read-only plan first.

```bash
ai-task --repo "$project" lifecycle retire-branches --plan
```

Check each run ID, `ref`, `head`, source decision and `retained_ref` in
`runs`. The plan covers up to 100 names per pass. Check `deferred` for
another batch and `unique_commits` for the number of distinct commits
outside main. Git keeps ancestors through main and other tips through
local `refs/ai-task/retained-commits/<commit>` refs. Identical tips
share one ref. The command creates no branches or copies of objects.
Preserve those private refs when transferring the repository. A normal
clone may omit them. Use the recorded head to read a revision with
`git show "$head"`.

Pins, active work, a changed head, unrecognized refs or reflogs, a
symbolic alias, branch configuration or a commit held only by a reflog
block retirement. Inspect the cause before trying again. After the owner
approves the exact plan, use its `plan_id` during the same downtime.

```bash
ai-task --repo "$project" lifecycle retire-branches --apply "$plan_id" --owner-approved
ai-task --repo "$project" resume-plan --json
ai-task --repo "$project" housekeeping --phase close --json
```

Compare `retired` and every entry in the apply result's `runs` with the
approved plan. In Git, check that each original `ref` is absent and that
each `head` remains reachable from its `retained_ref`. The complete clean
inventory reports the cumulative count in `retired_branches`.
`resume-plan --json` shows `branch_status=retired` only for attempts it
lists. It omits inactive attempts on completed and canceled tasks.
Replaying the same apply returns `changed=false` and `retired=0`.
Request a new plan for the next batch.
If interrupted, keep the project idle, inspect `writer_barrier.pending_branch_plan`
in `status --json`, repeat the plan and apply its original ID. If SQLite
needs rollback, run `lifecycle retire-branches --recover-journal` before
inspecting the plan. Never edit the journal or recreate retired names.
Use distinct run IDs that produce new branch names.

For future workers enable both options in `.ai-task/config.toml` before
issuance. Keep the optional TypeScript setting only for the registered
[build outputs](#retiring-internal-worktree-archives).

```toml
[archive_retirement]
automatic = true
typescript_build_info = true

[branch_retirement]
automatic = true
```

A full wave after acceptance or `housekeeping --phase wave --json`
checks the settings again after archive retirement. Check
`branch_retirement.retired` for the number of branches removed.
Setting `branch_retirement.automatic = false` stops future automatic
deletions. It cannot undo completed decisions. Close and status only
inspect branch retention.

##### Registering pnpm and Verify outputs on macOS

For **new ordinary v2 workers** you can let Git remove generated files
with an accepted checkout after the independent restore succeeds. First
check that the install and build are reproducible outside the project.
Use a pinned pnpm version and a frozen lockfile. Keep the packages available
for recovery. Each producer must be the only writer to its outputs during
creation. Keep unique files, reports and editable data outside these paths.
Do not enable this option if the hook or Verify can import unrelated files.
The CLI checks their identity and output, it cannot infer what a script does.

1. Enable the [guaranteed downtime window](#ordinary-git-worktrees-on-macos)
   before issuance. Keep the existing policy and Git protections in place.
2. Keep the executable Git `post-checkout` hook identical to a tracked
   file named `post-checkout`. For example, on initial checkout it can run
   `pnpm install --frozen-lockfile --ignore-scripts` synchronously and
   propagate failure. Use a copy or clone import method to avoid hard links.
   Check its digest with `shasum -a 256 scripts/post-checkout`.
3. Configure the named Verify profile to build all listed directories
   from scratch. They must be absent when Verify starts. Use a fresh
   execution without reuse or a command runner. Use `builds = []` for
   installations alone.
4. Add this optional table to the primary `.ai-task/config.toml`, replacing
   the example paths, profile and digest. List exact ignored directories
   and all tracked install inputs, including workspace manifests, hook
   helpers and pnpm configuration. Keep them unchanged through release.

```toml
[checkout_outputs]
post_checkout_sha256 = "<64 lowercase hex characters>"
dependencies = ["node_modules", "packages/app/node_modules"]
inputs = ["package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml",
          "packages/app/package.json", "packages/lib/package.json", "scripts/post-checkout"]
verify_profile = "node"
builds = ["packages/app/dist", "packages/lib/dist"]
```

Git starts in an empty issued directory. The issuance receipt binds the
installation to the hook, Git inputs, run and resource. Another index hook
or checkout filter prevents registration. Verify binds builds to its
commands, report, attempt and exact checkout. Links inside dependencies
may point to registered dependencies or declared workspace packages.
Build links, hard links, changed entries, missing receipts for a declared
producer and overlap with `keep_ignored` hold the checkout. The scanner
allows up to 90,000 entries and 2 GiB per group. It verifies all files and
links again before Git removal. The remaining files still have the archive
limits of 4,096 checkout entries and 128 MiB including Git metadata.

Use the final `complete` or `housekeeping --phase wave --max-runs 1 --json`.
Full handle checks of registered worktrees and trial restores share the
180-second candidate deadline, including probes longer than 30 seconds.
The estimate for Git removal includes both groups. If it exceeds Git's
30-second command timeout, the checkout stays in place before sealing.
Short passes defer these trees. A separate inventory of pinned trees can
still time out. For retained trees in generation 1 use the read-only
`housekeeping --phase close --max-seconds 180 --json` during downtime.
Check `progress.released` and Git registrations. A clean inventory can
report zero releases. The byte count credits only archived content.

After [recovery](#recovering-an-accepted-worktree), run the tracked install
recipe and the same build commands inside the restored directory. The CLI
never runs project code during restoration. Old trees without registration
still require full preservation. Changing configuration cannot adopt them.
To disable the option, finish pending windows first, then remove the table.
Keep the receipts and pins after any manual Git removal. The resulting
missing registration requires inspection and cannot prove a release.

Before accepting a new worker, check the two receipts after Verify while
the checkout is idle. From the ai-sdlc-local-kit checkout, set `project` to the
primary checkout and `run_id` to the new attempt. This read-only check
also compares the products with their recorded digests. A missing or
unverified producer means the full copy still needs protection.

```bash
PYTHONPATH=scripts python3 -c 'import sys, time
from pathlib import Path
from ai_task import checkout_outputs as outputs, runtime_state
from ai_task.resource_journal import Journal
root = Path(sys.argv[1]).resolve(strict=True)
store = Journal(root, indexed=True, timeout=0)
raw = runtime_state._snapshot(store).state
key = sys.argv[2]
run = {**runtime_state.project_view(raw)["runs"][key], "worktree_resource": raw["runs"][key]["worktree_resource"]}
proof = outputs.registration(store, run)
if not proof:
    sys.exit("no checkout output registration")
outputs.check(root / run["worktree_path"], proof, run["verify_checkout_receipt"]["checkout"]["revision"], time.monotonic() + 180)
print(proof["installation"]["dependencies"], proof.get("build", {}).get("builds"))' "$project" "$run_id"
```

Record hashes of representative build files. After automatic removal,
use [recover_worker](#recovering-an-accepted-worktree) outside the project.
Check HEAD, the index and unique ignored files before running the tracked
hook's install command and the same Verify build commands there. Compare
workspace link targets and build hashes. Use the manual comparison above with Git, Node and pnpm on PATH.

##### External retention after manual Git removal

Check an independent backup before manual removal. Stop all writers and
keep the same guaranteed downtime throughout. Run the following on the
primary checkout with the complete reserve described below.

```bash
ai-task --repo "$project" lifecycle reconcile-worktrees --backup "$backup" --plan --before-removal
```

This read-only preview requires every worktree in the manifest to remain
registered. It rejects pins, protected runs, open files, unknown extended
attributes, ACLs and differences in file bytes, modes or link targets,
including ignored files and Git administration data. Restore independently
and check macOS provenance, all local data and backup integrity. Keep the
plan ID. The preview cannot grant deletion or prove that writers stay away.
Immediately before each removal, check the clean checkout, branch, locks
and open files again. Preserve every branch. Stop on any change.

Use the regular plan and apply below **only after** the owner has removed clean, ordinary v2
worker checkouts through Git, retained their branches and successfully
restored the full backup elsewhere. No manual removal is part of the CLI
procedure. Keep the primary checkout, journal, state, evidence, pins and
backup unchanged during guaranteed downtime. Use macOS, local APFS and
Python 3.14 with zstd. One immutable decision covers 1 to 50 runs.

The independent directory contains the following files.

* `records.json` maps each exact run ID to its branch and full lowercase
  checkout commit. An example is
  `{"run-one":{"ref":"refs/heads/ai-task/item-one","head":"0123456789abcdef0123456789abcdef01234567"}}`.
  The short branch form `ai-task/item-one` also works. A wave's integration
  commit can differ from the checkout commit.
* One self-contained Git `.bundle` includes every named branch at that tip.
* One `.tar.zst` per run contains both `.ai-task/worktrees/RUN` and
  `.git/worktrees/RUN` relative to the project root, including the Git
  pointers, index and unknown or ignored files. Keep directory entries
  before children. Paired macOS AppleDouble metadata is supported.
* `SHA256SUMS` lists the bundle, every archive and any supporting files
  with lowercase SHA256, two spaces and a relative path, for example
  `archives/run-one.tar.zst`. The command also binds both manifest files.

```bash
ai-task --repo "$project" lifecycle reconcile-worktrees --backup "$backup" --plan
# Review the exact runs, worktrees, pinned count and independent restore.
ai-task --repo "$project" lifecycle reconcile-worktrees --backup "$backup" --apply "$plan_id" --restored
ai-task --repo "$project" housekeeping --phase close --json
```

Use the absolute backup directory. Both commands rehash all listed files,
restore Git objects in an empty private repository, check connectivity,
compare the archived index and every tracked blob, and verify reciprocal
registration evidence. They never extract archive paths or execute
backup code. Allow up to one hour per command. Use `--restored` only after
independent recovery of the complete data, including unique files that Git
cannot identify. The operator confirms the backup's provenance and
completeness. Checksums alone cannot establish either.

The plan ID must match the preview. After registration, `resume-plan`
identifies these attempts as `external`. They cannot supply a checkout for
further work. On migrated in-place projects the external backup check may
verify a later start for a reused worker PID or a Git child with a verified
process group. A Git owner may share the full identity of exactly one worker.
In that case the external inventory checks the later start for both records
and still requires the separate Git child and group checks. A Git owner
without recorded children cannot use this exception.
This never ends writer holds or authorizes automatic removal.
Earlier missing worktrees still require separate evidence.
Outside the external inventory, an occupied PID on a migrated project
still blocks retirement before any migration lookup.

The CLI supports reviewed deliveries, superseded reviewed rework and
superseded failures with a prior retained-revision receipt. An active
writer, a moved ref, missing proof or a conflicting Git registration blocks
the decision. Preserve all evidence and inspect the reason. Never clear
a pin, change a receipt or remove a lock to make the check pass.

Apply creates `.git/ai-task-external-worktrees.json` once. The journal
continues to retain the original issuance and pins. No acceptance or
release is recorded. Repeating the same decision reports `changed: false`.
Keep the reserve at the same path until a [confirmed switch](#retiring-the-full-external-backup).
Idle inventory rechecks the decision,
manifests, file identities and change times, refs and absence of the old
checkouts. Repeat the plan for full content verification. A complete close
reports `external_worktrees` separately from `progress.released`. Check
other holds independently, including any historical migration review.
An older client will still report missing registrations.

##### Retiring the full external backup

Use the same guaranteed downtime, macOS and Python requirements as for
[external retention](#external-retention-after-manual-git-removal).
Stop writers and keep both directories unchanged throughout the switch.
Use absolute paths to separate local directories outside the project.
Neither directory may contain the other. The CLI never deletes a backup.

1. Copy the original `records.json` and Git bundle byte for byte. Keep one
   tar.zst per run with the same two directory trees. Preserve all Git
   administrative files, unknown and unique data, and every file under
   `.ai-task/evidence`, including nested `dist` directories. Retain the
   original supporting evidence. Only omit exact paths the owner has
   approved as reproducible, including their paired AppleDouble metadata.
   A global filter by directory name can lose evidence.
2. Independently restore the compact archive into a separate directory.
   Compare the recovered files, links and metadata with the full backup.
   Account for every difference. Save the exclusions and recovery evidence
   with the compact copy. Regenerate `SHA256SUMS` over the final files,
   including that evidence and excluding the checksum file itself.
3. Run the plan and inspect `original_plan_id`, both paths, the runs and
   pin count. Compare `checksums` with the SHA256 of the compact
   `SHA256SUMS`. Use the new `plan_id` only with owner approval of this
   exact switch and a successful independent restore.

```bash
ai-task --repo "$project" lifecycle retire-worktrees-backup --backup "$compact" --plan
ai-task --repo "$project" lifecycle retire-worktrees-backup --backup "$compact" \
  --apply "$plan_id" --restored --owner-approved
ai-task --repo "$project" housekeeping --phase close --json
```

Before switching, both commands recheck the original decision and hash
all listed files in both directories. They run the Git and tar recovery
checks above on the compact copy. The operator confirms the completeness
of untracked data and the approved exclusions. Git cannot verify these.

Apply publishes `.git/ai-task-external-worktrees-retirement.json` once.
Keep both receipts permanently. Keep the compact directory until
[finalization](#ending-external-worktree-retention). The
original decision, journal, branches, pins and history remain unchanged.
After interruption keep both backups and repeat the same apply. Before
publication the full backup remains mandatory. After publication the
same command rechecks the compact copy and returns `changed: false`.
A damaged receipt blocks verification. Never edit either receipt.

Only retire the original directory after `applied: true`, a matching
`original_backup`, a clean complete close and a successful repeat.
Check for unrelated files there before removal. Run close again after
removal. For subsequent full verification use the new plan command.
This is a one-time switch. Older clients still require the full backup.

##### Ending external worktree retention

After the compact switch, use this optional last step only when the owner
can give up recovery from both directories. Update all clients first.
Older clients cannot validate the new journal operation. Use the same
ordinary macOS v2 project and Python 3.14 as above. Guarantee downtime for
all checkouts and stop writers. Keep the compact directory intact.

```bash
ai-task --repo "$project" lifecycle finalize-worktrees --plan
```

Check the project, both earlier plan IDs, compact path, checksums and
local `refs/heads/main` commit. If main is absent, the CLI also accepts
a checked-out local master. Planning and first apply both check the
archive contents, Git bundle and each issued attempt, including Verify,
review or a retained failure. On a generation-one Mac, finalization checks
historical owners before and after archive verification. A worker PID can
belong to a later process in the same boot. A worker or Git owner from a
previous boot needs a confirmed later start after the boot second. The
[process checks](#interrupted-file-publications-and-workers) reject ambiguous
observations. A Git child and its group must be absent unless the PID
now leads a new one-member group. This requires a strictly later start
in the same boot, a matching group probe and a complete process table
with no other member. This exception applies only to already absent
external copies. It cannot remove a live checkout or change writer phases.

Allow up to an hour per command. A changed
plan needs fresh approval. Inspect every entry in `runs` by run ID.

* `ancestor` means the tip is reachable from main.
* `equivalent` means every remaining commit has a matching patch according
  to `git cherry`. Review the actual result in main, including later edits.
* `exception` needs an individual decision. Check replacements and omitted
  work. This group also covers merges skipped by Git and histories with
  more than 10,000 remaining commits. A passing Verify alone grants no consent.

Restore and verify important data independently outside both backups.
Include evidence and untracked files. Keep the recovery record and the
owner's approval of this exact plan. Review each pin and its issuance.
Ending a run pin also removes that protection from surviving artifacts
of the run during future maintenance. If any decision is pending, stop here.

Supply the reviewed `plan_id` and the run IDs in `end_pins`, `accept_equivalent`
and `accept_exceptions` as comma-separated lists without spaces. Omit the
corresponding flag for an empty list. This example has all three.

```bash
ai-task --repo "$project" lifecycle finalize-worktrees --apply "$plan_id" \
  --owner-approved --data-preserved --end-pins "$pins" \
  --accept-equivalent "$equivalent" --accept-exceptions "$exceptions"
ai-task --repo "$project" housekeeping --phase close --json
```

Apply records the decision, changes the selected resources to `released`
and ends the approved pins in one SQLite transaction. Both Git receipts,
branches, attempts, reviews and issuance records remain required. After
interruption keep the archive and repeat the **same apply**. SQLite can
recover an interrupted transaction on apply. Never edit the journal or
receipts. Once committed, the decision is permanent. Repeats verify the
recorded plan and branch tips without opening either directory. Main can
advance while retaining the approved commit.

Only remove the named backup yourself after `applied: true`, a repeat with
`changed: false` and `released: 0`, and a [complete clean inventory](#complete-inventory-during-downtime)
with `external_worktrees: 0` and `finalized_worktrees` matching the plan count.
Check for unrelated files first. Repeat close and the same apply after
removal. Preserve independent copies and both receipts. The CLI never
deletes a backup or counts this decision as ordinary wave cleanup.

##### Inspecting missing in-place worktrees

After an in-place migration, use the primary checkout to inspect live v2
resources whose issued directory and matching Git registration are both
absent. A surviving conflicting registration still stops inspection.

```bash
ai-task --repo "$project" resume-plan --closure-first --json
ai-task --repo "$project" resume-plan --closure-first --json --worktree-evidence "$inventory"
```

`missing_worktrees` lists the run, task, resource, path and verified revision
when available. For the optional comparison, independently restore or inspect
each backup and record its full lowercase commit ID. Supply an absolute path
to a local UTF-8 CSV file of up to 4 MiB with unique `run_id,commit` columns
and exactly one row per missing run. Extra columns are ignored. Duplicate,
missing or unexpected runs stop comparison.

Check `worktree_comparison` and each row's `comparison`. A `match` confirms
equality with the revision in the checked Verify receipt. Investigate
`mismatch` and `no_verify` individually. The CLI trusts the supplied CSV
for this comparison only. It cannot certify uncommitted changes, ignored
files or the backup itself. All three outcomes retain the resources and
writer holds. The continuation plan offers no handoff while trees are missing.

##### Keeping pre-wave worktrees after an in-place migration

Use this one-time operator decision on an ordinary Mac project only after
updating all clients. It applies to the old random group identifiers.
Keep the full project, the SQLite journal, its binding, all worktrees,
branches, separate backups and prior review records. Test restoration
before applying. Leave the project idle as required for wave cleanup.
Close or reconcile interrupted commands separately. Do not edit the database.

```bash
ai-task lifecycle finalize-writers --retain-existing --plan
# Review the counts and the exact plan_id. Keep the same downtime.
ai-task lifecycle finalize-writers --retain-existing --apply "$plan_id" --owner-approved
ai-task plan --strict --json
ai-task storage audit --json
ai-task housekeeping --phase close --json
```

Read `checkout_holds` in the plan and in the housekeeping report during
downtime. Each affected entry gives the checkout path, the reasons to keep
it and the next step. A shared review can name a different commit from the
one Verify checked in a superseded worktree. Compare the two SHAs in the
reason. The wave review alone cannot prove an individual rework review.
An accepted task can also have earlier worker checks without a finish.
The report counts these checks even if another checkout failed inspection
first. Keep the original observations. Never supply a successful result
to clear a hold. Automatic cleanup skips a checkout with unfinished checks
even if the original attempt has no `in_session` field or sets it to false.
Cleanup checks the events again before acting on a previous selection.

Compare `selected_worktrees` with the paths you intend to retain. This
list includes ordinary completed copies in the selected group. A supplement
lists just the additions. The two lists have independent limits of 32 entries.
Check `selected_worktrees_omitted` and `checkout_holds_omitted` before
approval. If a list is incomplete, use the full original inventory to check
the selection and stop if you cannot account for it. A preview grants no
authority. Only a successful apply records the decision. Afterward, a clean
close can still list earlier holds as already retained.

If another wave finished after the initial inventory, the default plan
inspects its worktrees in place and leaves their holds untouched. To keep
those worktrees and sessions permanently alongside the earlier inventory,
add `--include-completed` to **both** commands before confirming the one-time
decision. Compare `pre_wave`, `completed`, `selected` and `retained` with the
approved inventory. An accepted or superseded checkout must still exist
at its verified revision. This option never approves a review or produces
a missing worker result.

If the first receipt covered only the pre-wave rows, the owner may
separately retain the completed rows **already present in that snapshot**.
Update all clients first. Older clients that expect one receipt will stop
when they see two. Repeat the two commands above with
`--include-completed` on both, inspect the new plan and obtain separate
approval for that exact ID. The original ID cannot authorize the supplement.
The second preview counts only the additional sessions in `selected`,
`workers`, `git` and `children`. The `retained` count covers both sets.
The command reconstructs the original journal digest without changing
any rows and rechecks the full inventory. Any intervening journal change,
new issuance or change of the original evidence stops the operation.
Only the remaining sessions change state. Both receipts remain readable,
and replaying either approved ID with its original flags does nothing.
There is no third decision.

The aggregate handle check accepts a read descriptor on the worktrees
container itself. An open child, a writer, an unknown access mode, a
missing witness or an incomplete observation still blocks the decision.
The individual checkout removal checks are unchanged. During the initial
retention inventory and its replay, a PID from a terminal legacy attempt
can be attributed to a different process only if its start strictly
postdates migration. This does not apply to controllers, incomplete runs,
legacy removal or the exit checks for new workers.

The plan checks original issuances, terminal states, Git children and
process groups. A manual issuance may lack a paired worker only when
the journal proves it was returned unused. A later PID requires positive
start-time evidence. For an old Git child, check the entire original
group even when the new process belongs to a different group.
The owner confirms exclusive downtime. The receipt records that descendant
exit has not been independently established.

Applying the exact plan marks only the matched old sessions historical.
An interruption before commit leaves the decision pending. Repeat the same
apply to recover and verify it. Later retries never capture newer sessions.
Other issued work must still pass its own acceptance and preservation gates.
The default finalize-writers command keeps its normal release requirements.

Read retained_history alongside the close status. Historical roots are
kept in place as opaque data. Their contents remain outside automatic
release. Missing worktrees remain visible in resume-plan. Retention does
not reconstruct missing files or provide a handoff, Verify approval or
permission to delete backups. An old linked external checkout can remain
detached at exactly its imported commit. Legacy dispatch holds still apply.

Only dedicated whole-wave turns with verified retained history get a
size-based SQLite allowance, capped at 256 million steps per checkout.
Time, transaction and file limits still apply. Short calls keep the original
budget. If a limit is reached, inspect the reported shortage before retrying.

Before commit, cancel by discarding the preview. After commit, preserve the
receipt and use a compatible client. To suspend further automatic retirement,
disable the downtime setting between waves. Older clients cannot validate
the receipt. Never revert individual rows or restore a stale database over
new work. Recover the full consistent backup offline in case of corruption.

##### Reconciling an archived detached external checkout

On an idle Mac with guaranteed downtime and a retained in-place inventory,
use this recovery command if a **previously present external** checkout and
its Git registration have already been removed. Keep all other worktrees
and the original receipts. A managed branch, a checkout missing at adoption
or a checkout with a different revision or index is outside this procedure.

Use the original absolute checkout path and an independent local backup
directory with a SHA256SUMS file. Give both file names relative to that
directory. The standalone bundle must advertise a branch at the imported
commit. The zstd tar must contain the original checkout under its basename
and its Git administration under `.git/worktrees/<admin>`. Restore separately
and verify all important ignored and untracked data before confirming.

```bash
args=(--checkout "$OLD_PATH" --backup "$BACKUP" --bundle history.bundle --archive copy.tar.zst)
ai-task lifecycle reconcile-link "${args[@]}" --plan
# Compare the commit, manifest digest and plan ID with the verified backup.
ai-task lifecycle reconcile-link "${args[@]}" --apply "$plan_id" --restored
ai-task housekeeping --phase wave --json
ai-task housekeeping --phase close --json
```

Both commands rehash the two files, unbundle into a temporary bare repository,
run Git fsck and check the archived index, pointers and tracked files.
Apply adds one private `.git/ai-task-retained-link-<digest>.json` receipt.
Repeating the exact apply verifies it without rewriting it. No branch or
checkout is released. Preserve that file and the backup in place. Regular
inventory checks the receipt, manifest and file identities. A changed backup,
a returning checkout or a returning registration blocks cleanup. Stop and
inspect on mismatch. Older clients will still report a missing registration.

##### Ending writer holds after worktree retirement

In an ordinary native or in-place v2 Git project on macOS, use this command
after all worker worktrees have been retired. Update all clients first.
Keep guaranteed downtime throughout inspection and application. The active
policy must already enable `cleanup.guaranteed_wave_downtime`. Leave Git,
the journal, receipts and state intact. Allow 180 seconds per command.

```bash
ai-task --repo "$project" lifecycle finalize-writers --plan
```

Check `read_only=true`, `changed=false`, the project ID, HEAD, worktree counts,
`sessions` and `checkout_sessions`. Each Git session must match an issued
checkout and a worker with the same owner. Expect two recorded children per
Git session and `remaining` equal to `workers` plus `git`. Only the exact
reviewed `plan_id` authorizes the following step with explicit owner approval.

```bash
ai-task --repo "$project" lifecycle finalize-writers --apply "$plan_id" --owner-approved
ai-task --repo "$project" status --json
ai-task --repo "$project" plan --json
ai-task --repo "$project" resume-plan --closure-first --json
ai-task --repo "$project" housekeeping --phase close --json
```

First apply reports `ended` and `remaining=0`. After interruption repeat the
same apply in downtime. A committed decision returns `changed=false` and
`ended=0`. A changed snapshot requires a new plan and approval. A fresh plan
with no holds returns a null ID. An incomplete audit, active attempt,
unreleased worktree, other live output, pin, linked registration, open writer
or ambiguous process history blocks the whole group. Keep all evidence on
refusal. Never edit the journal to undo or complete a decision.

The receipt covers only released worktrees. It preserves observations and
sets `descendants_confirmed=false`. No file is deleted and no process is
signalled for termination. The journal keeps `stopped` sessions counted as
`writer_barrier.historical`. Check for zero `active`, an open barrier, no
`maintenance_hold` or `unresolved_writer` and a complete clean inventory.
Other blockers remain independent. Old clients cannot check the new receipt.

Keep attempts covered by an external finalization receipt immutable. Recording
a later delivery event on one of those attempts changes its signed-off history
and blocks inventory. Record release events on the new wave instead.

For new ordinary waves the same check runs after successful retirement
during guaranteed downtime. Look for `writer_holds_ended` in the wave report.
Run each CLI command in a separate process from the start of the wave.
Earlier holds of a shared live process remain active even after a clean
inventory. Multiple worker registrations with the same process identity
remain ambiguous even after that process exits.
A later `release push` or `release ci` runs an external command and can create
another hold. Use `housekeeping --phase wave --json` in the next guaranteed
window. This command can also retire eligible worktrees. Use the separate
owner plan above for old native registrations or a newly finalized external group.
After in-place migration, only new wave groups qualify. A single older
unidentified group blocks the whole set, including manual finalization.
An audit with only migrated reserves and no issued worktrees leaves
writer sessions untouched.
An earlier offline history review keeps its own separate receipt. Preserve
the original observations. Updating clients or enabling downtime later
cannot establish who owned an old group.
`release local-only` records a file publication. Reading status, the wave
checkpoint or quota diagnostics creates no worker.

##### Complete inventory during downtime

Use `ai-task housekeeping --phase close --json` while the project is idle.
Check for `close_status: "clean"`, `complete: true`, `lower_bound: false`
and `eligible_leftovers: 0`. Verified retained resources can remain on disk.
The inventory compares Git refs and registrations, run and review files,
input snapshots, packets and historical evidence. It checks writer identity
and exit again each time. This does not change the stored session status.
Outside the window, `storage audit` alone cannot certify this inventory.

An unrecognized file or ref, an unresolved operation, missing proof on an
older run or a limit reached mid-scan can block close. Missing hashes on an
old v2 run cannot be reconstructed by trusting the files found today.
If the Git inventory times out after a release, `progress` still reports
confirmed work. Repeat the inventory during downtime. Read `reasons` and
`next_action` even if the command returned zero. Preserve unknown data.
If eligible generations remain, use another wave pass during downtime.
The close phase cannot release ordinary checkouts or ordinary outputs.

##### Reproducible project outputs

Before publishing, declare a dedicated output root in the active policy.
Keep `[project_outputs]` enabled. For example:

```toml
[project_outputs.outputs.build]
producer = "builder"
root = "out"
reproducible = true
keep_generations = 1
```

Keep sources outside the output root. Create the root first. Supply a JSON
object mapping source-relative file names to SHA-256 digests and choose a new
generation and destination for each publication. For example:

```bash
ai-task project-outputs publish --name build --path out/v1 \
  --source source --manifest files.json --attempt build --generation 1
```

To keep evidence, add `--evidence out/v1/file` when publishing that file.
At the next wave boundary, only superseded generations with matching v2
receipts, producer, policy and verified remaining files can be released.
The queue gives each eligible producer a bounded turn. A large generation
may need several wave passes. Check the remaining count after each pass.
Current, protected, modified, busy and unknown data stay in place.
Legacy registrations remain historical evidence. Migration alone never
authorizes their removal. Keep the sources and the means to reproduce the
results. A manifest verifies contents and cannot recreate missing bytes.

##### Recovering an accepted worktree

This helper needs an internal preservation archive. For a tree released by
`finalize-worktrees` or marked `archive_status=retired` by `resume-plan`,
use the surviving branch and independently saved files.

To inspect an internally preserved tree, run this from the ai-sdlc-local-kit checkout
with Python on its normal PATH. Supply the primary project path, the run ID
and an existing private directory outside the project. The helper creates
a new directory there, verifies the restored shallow Git checkout and
prints its path. It leaves the source project unchanged.

```bash
PYTHONPATH=scripts python3 -c 'import sys
from ai_task.wave_retirement import recover_worker
print(recover_worker(*sys.argv[1:]))' "$project" "$run_id" "$recovery_parent"
```

##### Capacity planning

Read `wave_capacity` in `plan --json` and `parallel-plan --json` before dispatch.
For large projects, estimate the peak bytes of a checkout, build, preservation and
test restore together. Put this positive integer in `[storage] wave_task_bytes`.
Set `wave_reserve_bytes` in the same table to the nonnegative headroom to leave
on the project volume. With a task estimate the reserve defaults to zero.
Use the normal policy review and sync procedure. An alternate policy cannot
reduce the configured project limits.

The plan reports `free_bytes`, `reserve_bytes`, `per_task_bytes`, `requested`,
`active`, `allowed` and `status`. The requested size already accounts for task
eligibility and the batch cap. Subtract the reserve, divide by the estimate,
round down, then deduct one slot per running, paused, quota-waiting or
unaccepted prepared run. The CLI clamps the result between zero and the
requested size. A smaller batch has reason `storage_reduced`. A blocked plan has
reason `storage_blocked` and no new work. With no estimate the status is
`unknown` and the requested size stands unless the reserve is exhausted.
Failure to measure with any budget configured blocks new starts. This estimate
cannot reserve blocks or predict unrelated writes. Replan after every pass.

Budgeted clients serialize admission until the active run is visible.
Retry a busy admission after the other start or maintenance finishes. The CLI
checks free space again for dispatch, native continuation and quota wake-up.
A confirmed v2 issuance can still replay its recorded result. A preview or
dry run cannot guarantee space for a later checkout.

In v2, schedule an explicit window between waves, at a saved milestone of a
large task, and at close. Stop new starts and wait for writers. Use
`housekeeping --phase wave --json` or `housekeeping --phase close --json`
where the entry point supports it. A private profile restricted to close
keeps that restriction. If a writer session is still open, v2 returns
`deferred: true` before scanning files. The team lead waits outside the
lock and retries the same phase once the writers finish. The next call
checks ownership again. Keep all versions if the window is unavailable.
The coordinator requires independent evidence of ownership and stopped
writers before maintenance. Only accepted recoverable checkouts and registered
reproducible generations outside retention can qualify. Keep current, pending,
reviewed but unaccepted, pinned, unknown and unique data. Inspect
`progress.known_freed_bytes`, `cleanup_health` and `next_action`. Count only
confirmed work. For a worktree, the byte count is the logical size of the
files and Git metadata in the release receipt. Check free space on the volume
separately. Recovery data can still occupy space. If the last ownership check
fails, a confirmed operation can show checked entries but contributes neither
a released tree nor bytes. A damaged host review report keeps the verified
checkout in the retained count. Never use an engagement report as permission
to delete.

Legacy projects cannot run maintenance. Inspect the state and prepare a
migration in a planned window. Never use a cleanup command to bypass a hold.

#### Bounded maintenance in isolated v2 projects

Run `ai-task lifecycle status` for the binding and writer count. Run `ai-task storage audit --json` for a read-only inventory. Neither command advances a checkpoint. Issuance records the file version, digest and protection index with the confirmation of the state transition. A replaced state file suspends trust. Only a byte-identical version can regain it, in 64 KiB portions during housekeeping. A change to the checked prefix invalidates the continuation.

`ai-task housekeeping --phase close --json` returns the existing `cleanup_health` and `close_status` fields. Accept closure only after a successful command with `close_status` equal to `clean`. A successful report with `cleanup_health_blocker` is a request for further work. Inspect `reasons`, `eligible_leftovers`, `retained`, `lower_bound` and `next_action`. A lower bound of zero leaves the project open. Additional state files, unknown outputs, unfinished operations and unconfirmed writers all prevent closure. In the isolated profile a session can leave the unknown count only with independent proof of permanent termination. A temporary access revocation is insufficient.

A full inventory also needs the host to certify that outside writers could not change any source during the scan. An ordinary installation cannot provide this guarantee. Expect a blocker even for an empty v2 project without that protection. Repeated reads of file metadata alone cannot detect a write after the last check. Both lock files belong to the project binding. A missing or replaced lock requires inspection. Never create it by hand.

The default v2 housekeeping limits are 16 seconds, 30,000 entries, three turns and 512 Git calls across the pass. Adjust `--max-seconds` up to 30, `--max-entries` up to 250000 and `--max-runs` up to 100. Only the active policy is accepted. A file tree without a trustworthy snapshot must fit one protected inventory. Increase the reported limit for a new check. If it cannot fit, keep the data for inspection. Reported SQLite bytes reserve two database lengths per validation. They estimate metadata work. The operating system may cache these reads.

`engagement start` and `engagement report` return a read-only deferred maintenance result. Explicit adoption and terminal phases also defer. Their delivery analytics still read the run history separately. After correcting a suspended resource's preflight failure, use `ai-task lifecycle retry --resource <id>` to return that resource to its queue. Retry cannot override an interrupted effect, a pin or an isolation requirement. No public switch grants permission to release data.

### Own and foreign repositories

Start with `ai-task lifecycle status`. Run `ai-task init` only when the project owner opts in to a new runtime. On first setup, init decides ownership from the `origin` remote and prints the mode and reason. In an existing v2 project it checks the journal and returns without changing files, even with `--force`. An existing legacy project stays read-only until [offline migration](#manual-migration-during-guaranteed-downtime).

The remote is reduced to `host/owner/repo` (https, ssh and the `user@host:owner/repo` form all work, a trailing `.git` is dropped) and matched against the glob patterns in `own_remotes`. A pattern without a wildcard covers everything below it: `github.com/your-name` means every repository of that owner. The list is operator data, so it lives in the profile checkout and not in any target repository: `ai-task-profile.local.toml` in the profile root (local only), with the tracked template `ai-task-profile.example.toml` beside it. `AI_TASK_PROFILE_CONFIG` points init at a file elsewhere.

| Case | Mode | What init does |
|------|------|----------------|
| origin matches `own_remotes` | own | As before. Tracking `config.toml` and `policies/` is the operator's choice. |
| origin does not match | foreign | Writes `/.ai-task/` into `.git/info/exclude` (local, never committed, shared by all worktrees of the checkout). Leaves `.gitignore` alone. Existing tracked files stay tracked. |
| no origin, a local-path origin, or no `own_remotes` | foreign | Same local exclusion in a Git repository. Review tracked files separately. |

Choose `--ownership own` or `--ownership foreign` at first setup to override detection. Check the resulting Git exclusions before committing anything. A later init cannot change ownership, worktree support or the bootstrap files.

### Bootstrap delivery docs

On first setup, `ai-task init` copies the documents listed in `BOOTSTRAP_DOCS` in `scripts/ai_task/init.py` from the kit into `.ai-task/docs/`. In a foreign Git repository, init excludes `/.ai-task/` locally. In a repository marked `own`, check `git status --short --untracked-files=all -- .ai-task/` and set local exclusions for the docs and helper scripts before staging files.

- source `docs/ai-task-backlog-contract.md` → dest `.ai-task/docs/ai-task-backlog-contract.md` — backlog task format / DoR contract.
- source `docs/ai-task-verify.md` → dest `.ai-task/docs/ai-task-verify.md` — verify stack profiles reference.

Existing files keep their contents. For current instructions use the documents in the kit checkout. Bootstrap copies reflect the version installed at first setup.

### Bootstrap helper scripts

On first setup, `ai-task init` copies the helpers listed in `BOOTSTRAP_SCRIPTS` in `scripts/ai_task/init.py` into `.ai-task/scripts/`.

- source `scripts/backlog-id-registry.py` → dest `.ai-task/scripts/backlog-id-registry.py` — per-prefix id floors for **sdlc-backlog-rotate** / **sdlc-backlog-add** / **sdlc-backlog-decompose**.
- source `scripts/ai-task-quota-statusline.py` → dest `.ai-task/scripts/ai-task-quota-statusline.py` — Claude Code `statusLine` helper that writes `.ai-task/quota-snapshot.json` for quota supervision.
- source `scripts/backlog-store.py` → dest `.ai-task/scripts/backlog-store.py` — the file-per-task backlog store CLI (`split` / `regenerate` / `check` / `rotate` / `guard`). Unlike the two helpers above it is not self-contained: it is a thin shim over the `ai_task` store modules, so init vendors the module subset with it — `scripts/ai_task/_shared.py`, `scripts/ai_task/backlog.py`, `scripts/ai_task/backlog_store.py`, `scripts/ai_task/index_guard.py` land under `.ai-task/scripts/ai_task/`, deliberately without the facade `__init__.py`. The shim detects the missing `__init__.py` and registers a synthetic parent package anchored on the vendored directory, so `ai_task.*` imports resolve against the vendored copies from the consuming repo's own tree, with no ai-sdlc-local-kit path anywhere.

A project with a file-per-task backlog also gets a tracked `scripts/backlog-index-guard.py` for CI. Keep the helper scripts in `.ai-task/scripts/` local. From the project root, a complete, current bootstrap can run `python3 .ai-task/scripts/backlog-id-registry.py scan --json`. If a helper or its modules are missing or outdated, use the kit directly as shown below. The quota helper writes the project snapshot to `.ai-task/quota-snapshot.json`.
On an existing v2 project, even `init --force` checks the journal and leaves files alone. To update a policy, review `ai-task policy sync --dry-run` before applying `ai-task policy sync`. Neither operation migrates an existing project.

For global statusLine wiring, the profile also ships `scripts/ai-task-quota-statusline-dispatch.py`. It is intentionally **not vendored** into target repos. Install that dispatcher on PATH (for example `~/.local/bin`) and use `ai-task quota setup-statusline --global` to print a repo-agnostic snippet for global Cursor/Claude settings.

### Runtime exclusion from lint discovery

Git ignores keep runtime files out of commits; they do not configure ESLint flat
config. For JavaScript/TypeScript scaffolds, the profile owns the additive snippet
`skills/ai-task-init/templates/eslint-runtime-ignore.mjs`. Include its separate
global object in the project's exported flat-config array:

```javascript
{ ignores: ["**/.ai-task/**"] },
```

Do not add `files`, `rules` or other keys to this object: that would make the
ignores scoped instead of globally excluding runtime directories. The pattern
covers root runtime scripts, nested `.ai-task/` directories and worktree sources;
the project's parser and ordinary source checks stay in place.

Init prints one advisory for each detected ESLint project at the root or one
level below it. `lint_runtime_advisories` in `scripts/ai_task/init.py` reads config
names and package metadata only. Existing flat, legacy and dynamic configs have
`unknown` coverage, even when their text mentions the pattern: imports and object
scope determine its effect. Custom `--config` targets require checking that actual
config. Legacy ESLint uses `ignorePatterns: ["**/.ai-task/**"]`. No config or
dependency is rewritten, no tool or network probe runs, and this is no new gate.

Use an installed local ESLint to confirm invalid JS/TS under both root and nested
`.ai-task/` is ignored while the same invalid ordinary source fails. Use a
disposable project copy. If ESLint is unavailable, report the check as untested.
For other tools inspect their exclusions separately: Ruff normally respects Git
ignores unless disabled; TypeScript `exclude` controls root-file discovery but
does not prevent imports. There is no universal `.gitignore` lint contract.

### Consumer adoption runbook: file-per-task backlog

The [backlog store](ai-task-backlog-contract.md) works independently of runtime setup or migration. From the root of the consuming project, set `KIT` to the absolute path of a trusted kit checkout. Review existing edits and stop concurrent backlog writers before converting an inline backlog.

```sh
python3 "$KIT/scripts/backlog-id-registry.py" --repo . scan --json
python3 "$KIT/scripts/backlog-id-registry.py" --repo . update
python3 "$KIT/scripts/backlog-store.py" --repo . split
python3 "$KIT/scripts/backlog-store.py" --repo . regenerate
python3 "$KIT/scripts/backlog-store.py" --repo . check
```

Run `split` once on an inline backlog. Skip it when `backlog/index-skeleton.md` already exists, even if `backlog/tasks/` contains only `.gitkeep`. In that case add the next task with `backlog-store.py add` and keep `BACKLOG.md` generated. The registry reads `BACKLOG.md`, archived indexes under `backlog/archive/` and task filenames in `backlog/tasks/` and `backlog/archive/tasks/`. An update writes `backlog/id-registry.toml` and can refresh the ID header in `backlog/index-skeleton.md` or the inline index. After editing a card, skeleton or registry, regenerate and check `BACKLOG.md`. Review the diff and commit the index, cards, registry, skeleton and generated CI guard together.

### The tracked index guard

`split` writes the guard. Use the same kit version to check the script against its generator after an upgrade.

```sh
python3 "$KIT/scripts/backlog-store.py" --repo . guard --check
```

If the generated script is missing or stale, review the target path, run `python3 "$KIT/scripts/backlog-store.py" --repo . guard`, inspect the diff and repeat the check. In a clean CI checkout with Python 3, `python3 scripts/backlog-index-guard.py check` checks the tracked index against the task files. CI needs no kit or project runtime for this check.

## Core Commands

From the primary Git checkout of an ordinary v2 project with worktrees, start with read-only checks.

```sh
ai-task lifecycle status
ai-task status --json
ai-task plan --strict --auto-batch --json
ai-task status --json --current-attempt
ai-task quota status --json
```

The JSON planning preview leaves the saved batch and packets alone. It refuses dispatch options such as `--bulk`. To save a batch, use `ai-task plan --strict --auto-batch` and run `ai-task parallel-plan --auto-batch --json`. With bundled defaults the parallel planner takes one eligible task when no sizing option is given. For a fixed size pass `--batch N` to both commands. It selects tasks independently. Compare the task IDs in its waves with the saved batch before dispatch. Replan if they differ. Follow the [worker and review steps](#ai-review-verify--review--verdict) for each selected task. Bulk planning may contact live quota sources.

Without a runtime, `ai-task backlog-order --json` lists the queue. A legacy runtime permits limited diagnostics and requires migration before delivery. Commands shown by `--help` include historical options. The dispatcher checks the project mode before allowing them.

## Risk gates

Headless `run` blocks tasks with review gates (P0/P1 priority or risk keywords in the backlog block) unless you pass `--confirm-risk`. Teamlead should ask before using that flag.

When policy sets `ask_before_weaker_fallback_for_risky_tasks`, `cursor_auto` is not added to the backend order for risky tasks unless `--confirm-risk` is set.

## Status summary

All forms of v2 status read the published snapshot. They never reap workers, release leases or probe providers.

| Command | What it answers |
|---|---|
| `ai-task status --json` | Which tasks and runs are recorded? Read `backlog`, `runs`, `delivery_health`, project identity, generation and `writer_barrier`. |
| `ai-task status` | What needs attention? Read the text summary and operator alerts. |
| `ai-task status --json --task OPEN-001` | How would this task route? Substitute an actual task ID. Inspect `routing` when available. |
| `ai-task status --json --current-attempt` | What evidence is available? Read the detailed schema with `summary`, `leases`, `backend_credentials`, `delivery_health`, `quota`, `quota_reservations` and per-run `current_attempt`. |
| `ai-task quota status --json` | Is the local quota snapshot available and fresh? |

Use the detailed views in the primary v2 Git project with worktrees. Missing fields in the compact response do not imply zero usage or success. Task reports are optional.

### Agent View vs ai-task state

Claude Code's native **Agent View** (`claude agents`, v2.1.139+) is one dashboard for sessions you dispatch through Claude Code itself: what's running, what needs input, what's done. Use it for **ad-hoc parallel sessions** — a bug fix, a review, and an investigation as three rows — with no backlog ceremony. It knows nothing about `BACKLOG.md` metadata, leases, verify profiles, review verdicts, or quota reservations.

Use ai-task for delivery waves with task leases, verification, independent review and acceptance tied to a revision. The session dashboard cannot establish delivery.

## Task leases

A started run leases its task in this clone. Identify the owner in `ai-task status --json --current-attempt` before scheduling more work. Coordinate across machines separately. Resolve a stopped or failed attempt through its supported lifecycle commands and retain its worktree. Never edit lease files to release work.

## State file concurrency

The v2 journal verifies the published state. Keep the Git registration, journal, state and run evidence together. Stop competing writers before recovery. Inspect `ai-task lifecycle status` for holds and follow the [planned window procedure](#planning-storage-and-maintenance-windows). Editing `state.json` directly can invalidate the publication.

Reads, saves and backup checks validate the state structure before applying defaults.
The runtime requires a `runs` map with an object for each run. A partial save leaves omitted
top-level fields unchanged, including leases and the review queue.

<details>
<summary>Pre-v2 conflict files and locking</summary>

> **Historical record. Do not execute these commands.** The legacy reader allows inspection only. Ordinary v2 rejects state-files commands. Preserve all copies and inspect the lifecycle status.

### Alternate and conflict-copy state files

`state.json` is the only canonical ledger. Sync clients and operating systems can leave immediate siblings such as `state (Laptop's conflicted copy 2026-11-17).json`, `state copy.json` or `state (1).json`. ai-task recognizes only state-prefixed conflict/copy/duplicate/backup/numbered names under `.ai-task`; arbitrary JSON and names such as `state-metrics.json` stay unrelated.

```text
ai-task state-files doctor
ai-task state-files inspect --path ".ai-task/state (1).json"
ai-task state-files adopt --path ".ai-task/state (1).json" --yes
ai-task state-files discard --path ".ai-task/state (1).json" --yes
```

Doctor and `storage audit` scan only bounded immediate directory metadata. They report path, byte size, mtime, parse status, schema version, run/review/lease counts and ownership divergence from the canonical ledger. A JSON object without the state `runs` shape is reported as an unrecognized schema rather than adopted as ai-task data. The commands never print task ids or task content, follow symlinks, parse files above 4 MiB or change state. A concurrent canonical replacement makes the scan incomplete and requires a retry. Ordinary `status` does not run this scan.

An ownership-divergent, malformed, oversized or symlinked alternate blocks destructive lifecycle work such as prune, completion cleanup, housekeeping and enabled retention. An alternate with the same run/review/lease ownership is informational and does not block. Inspect first. Explicit adoption accepts only a local bounded valid object, saves the previous canonical file under `.ai-task/maintenance/state-files/`, atomically writes the candidate and leaves the alternate in place. Explicit discard requires `--yes`, records a content-free receipt under `.ai-task/cleanup/state-files.json` and removes only the named local sibling. Neither path automatically merges unknown ledgers.

Both operations validate their shared recovery journal before changing state or removing the alternate. After adoption, the same journal accepts a subsequent discard of the retained copy.

Mutation gates (`complete`, prune, cleanup, housekeeping, enabled retention
and capture-ref resolution) prove ownership safety in two bounded passes: the
interactive default scan (256 immediate `.ai-task` entries, 1 second), then —
only when that scan ends incomplete without an observed conflict or canonical
race — a single re-proof inside the audit's supported envelope (10000
immediate entries, 30 seconds, the same bounds `state-files doctor
--max-entries/--max-seconds` accepts and `storage audit` already spends).
The deadline applies through the final entry and canonical-state check.
Unrelated history inside that envelope never forces manual relocation. A
refusal reports scan exhaustion separately from an observed conflict: an
incomplete proof is a lower bound (entry/time exhaustion or a directory
listing interrupted mid-scan — retry, resolve the listed alternates, or
archive unrelated `.ai-task` history first), while a recognized ownership
barrier names `inspect` then `adopt`/`discard --yes` as the supported
recovery. The two passes form one continuous canonical-identity proof, not
per-pass verdicts: `state.json` is fingerprinted before the first pass and
compared again at the admit decision, so a rewrite landing during either
pass, in the gap between them, or after the final pass but before the
decision is refused alike. An internally changed canonical snapshot is never
used as admission — callers may already hold a state snapshot loaded before
the gate — and the supported recovery is to retry the whole command. Beyond
the supported envelope the gate stays fail-closed.

</details>

## Data durability

Treat ignored runtime data as local. Inventory tracked configuration separately. A copy of `.ai-task/` alone cannot restore the v2 Git registration or establish the identity of a project. The following inventory describes local files.

Keep the journal, Git registration and project configuration with local run evidence. Preserve decision history, policy edits, notes and logs according to project rules. An ignored checkout or runtime can contain unique results. If any evidence goes missing, stop writers and inspect the hold. A new initialization cannot reconstruct a lost registration.

<details>
<summary>Legacy backup format</summary>

> **Historical record. Do not execute these commands.** These examples describe older file archives. Restoring those files over a v2 project can invalidate its journal.

### Backup helper (`scripts/ai-task-backup.sh`)

Use this helper only with trusted legacy archives. It checks the source before copying and rejects unknown state or config versions, lifecycle markers and linked files before restoring. Older archives can omit files and version fields. Only unversioned archives may store a list of runs. Restoring that format over a runtime map is blocked even with `--force`. A partial archive cannot prove that its creator included all project data. Never use it to migrate or recover a v2 journal.

```text
# archive one or many repos into a timestamped tar (default target ~/Backups/ai-task)
scripts/ai-task-backup.sh ~/Src/repo-a ~/Src/repo-b
scripts/ai-task-backup.sh --target /mnt/usb/ai-task ~/Src/repo-a

# restore (refuses a non-empty .ai-task without --force)
scripts/ai-task-backup.sh --restore ~/Backups/ai-task/ai-task-backup-20260613-101500.tar.gz --repo ~/Src/repo-a
# multi-repo archive: name the subdir
scripts/ai-task-backup.sh --restore <archive> --repo ~/Src/repo-a --from repo-a__proj-a --force
```

- Read-only on sources; bash 3.2-compatible. Target dir is `--target`, the `AI_TASK_BACKUP_DIR` env var, or `~/Backups/ai-task`.
- Per-repo subdir inside the tar: `<basename>` or `<basename>__<project_id>` when `config.toml` has a readable `project_id`. Repos without `.ai-task` are skipped with a notice.
- A pooled telemetry file configured via an **absolute** `[quota] telemetry_path` lives outside `.ai-task/` and is not picked up — back that file up separately.

</details>

## Two operators (multi-user readiness)

The system was built for one operator. With a second person (own machine, own clone, shared git remote) every coordination surface was audited against the actual code. Verdicts: **works** (safe today), **degrades** (functions, but loses information or relies on manual discipline), **breaks** (silent collision possible).

| Surface | Behavior with two operators today | Verdict |
|---------|-----------------------------------|---------|
| Task leases | The `leases` map in `ai-task status --json --current-attempt` identifies local holders. Other clones have independent leases. | Coordinate owners across machines before dispatch. |
| `state.json` locality | Keep state and locks local to each clone. Check Git exclusions before staging. Copying another operator’s state can import stale leases and process IDs. | Operators must coordinate across machines. Local status shows only local runs. |
| `decisions.jsonl` journal | Per-clone; every writer funnels through `new_decision_entry` (`scripts/ai_task/decisions.py`) — manual `decision log`, auto anomaly rows, and ingest stubs alike. Rows stamp an `operator` field; legacy rows aggregate as `unknown`; `decision analytics` prints an operators breakdown. Merging two journals is a manual line-union (append-only JSONL, unique ids — safe), but nothing automates it. | **degrades** — attribution fixed, sync/merge stays manual; analytics on one machine see only that machine's rows |
| `BACKLOG.md` concurrent edits | Changes to different task files can conflict in the generated index. Reconcile the task files and skeleton before regenerating it. In an inline backlog, resolve conflicts in the task blocks themselves. | Git cannot prevent two operators in separate clones from starting the same task. |
| Profile divergence | A pull updates the kit checkout. The per-skill links under `~/.agents/skills` point through `~/.claude/skills` to the kit. When configured, the Claude Code and ZCode session-start hook refreshes those links. A Codex-only workflow needs a manual relink after skills are added or renamed. | Follow [Keeping a second machine in sync](../SETUP.md#keeping-a-second-machine-in-sync) on each machine to refresh the rest of the profile. |
| Shared telemetry pooling | An absolute `[quota] telemetry_path` pools samples across repos; each sample carries `repo_id` but no operator or account identity. `append_quota_telemetry_sample` (`scripts/ai_task/quota.py`) is a plain single-line append — atomic on local POSIX filesystems, not guaranteed on network mounts. Quota windows are per-Anthropic-account, so pooling samples from two operators' accounts feeds `quota calibrate` mixed-account deltas. | **works** for one operator across repos (the designed case); **breaks** if two operators share one telemetry file — keep telemetry per-operator until samples carry account identity |

New decision rows and runs record an `operator` when available. Older rows count as `unknown` in decision analytics. The operator label helps identify local work. It cannot lock a task on another machine.

**Duplicate starts across machines.** Each clone manages its own leases. Two operators can start the same task independently. Agree on assignments before dispatch. A Git conflict may expose overlapping edits later, but it cannot prevent a duplicate start.

With a second operator, backlog blocks are no longer self-authored: treat them as untrusted input — follow the «Untrusted backlog input» checklist (in the scope-guard section) and set `[scope_guard] mode = "require_ack"`. The shipped default stays `warn` because the solo flow gains nothing from gating self-reviewed edits.

## User notes

`note` records into `.ai-task/inbox.jsonl` and prints so on stdout; it does not inject into a live CLI process on any backend (Claude, Cursor, Devin), so storing a note is never delivery to an active process. The delivery vehicle is the next generated packet: pending notes whose `--task-id` (or `--run-id` resolving through the run's task) matches are appended under "Pending user notes" by `run` and `packet refresh` alike, kept in order with outer whitespace stripped and duplicates preserved, and never consumed, so every later packet repeats them. A note with neither id is stored but unreachable. Rebuild without running: `ai-task packet refresh <task-id>` (`Included N pending inbox note(s)`). For a Devin/ZCode run that ended in `quota_blocked`, `backend_unusable` or `failed` status and is no longer running, `session-resume <run-id> --prompt` continues the exact retained native session under its admission guards — that is the supported feedback path after such an attempt ends. No supported path injects a note into a running `devin -p`; see `docs/vendor-contract.md` (Devin) for the verified ACP surface and its `isLocked` ownership marker.

## Worktrees

First setup enables worktrees by default in Git projects. An ordinary delivery wave requires the primary checkout with worktrees enabled. A project created with `--no-worktrees` cannot enter that path through another init.

Keep each worker checkout through verification and independent review. Integrate the exact approved revision before `ai-task complete RUN --accepted-commit SHA`. Read the resulting maintenance report and retain every held checkout. [Planned windows](#planning-storage-and-maintenance-windows) describe what can safely be released.

If a report is mandatory, include the report gate when completing the integrated revision.

```text
# If the task requires a report, use: ai-task complete <run-id> --require-report --accepted-commit <full-sha>
```

<details>
<summary>Earlier checkout receipts and recovery</summary>

> **Historical record. Do not execute these commands.** Ordinary v2 does not support legacy cleanup or restoration. Keep the original and inspect holds through the journal.

**Creation recovery.** Before Git or its checkout hook starts, `runs.py` atomically writes `.ai-task/runs/<run-id>/worktree-creation.json`. This bounded receipt records the intended branch/path, creator and Git pids, directory identity, creation phase and rollback outcome. Successful creation becomes `ready`; failure, SIGINT, SIGTERM or timeout becomes `needs_recovery` with `retained_for_inspection`. The receipt is independent of `state.json`, so an interrupted launch remains visible even before its run record was saved. It never authorizes deletion of an unregistered directory.

**APFS mount renumbering.** A new ready receipt on local APFS records the volume UUID, directory inode and birth time for the checkout and its Git administration directory. It also binds the reciprocal Git pointers. Cleanup checks these facts when a device number changes and checks the same live identity and receipt immediately before native removal. The removal receipt ties the device and inode observed at dispatch to the exact creation receipt for later capture reconciliation. The usual branch, protection and preservation checks still apply. A rejected Git registration or a symlinked process log is reported before native removal. An unlaunched attempt with a verified APFS receipt leaves no pending native-removal journal. Explicit recovery inspects the local Git pointer and registration, then verifies the stored APFS identity before retrying native removal. Inventory reports each ownership refusal independently of a failed Git worktree inspection, which blocks all removals. Use `ai-task cleanup --maintain --dry-run --run-id <id>` to inspect an older receipt. If the device number changed and the receipt lacks volume proof, cleanup retains the checkout and explains the refusal. A current matching inode alone cannot supply the original volume identity.

Creation waits at most 300 seconds; optional `worktree_creation_timeout_seconds` in `.ai-task/config.toml` sets a finite positive bound. On POSIX, Git and its synchronous hooks share an owned process group. Cancellation and timeout terminate that group and wait for Git; cleanup uncertainty is recorded and prevents a successful launch. A hook that deliberately creates a separate session escapes that group and must manage its own lifecycle. On Windows, native `taskkill /T /F` handles interrupted plain creation; an installed `post-checkout`, `post-index-change` or `reference-transaction` hook (including its `.exe` form) is refused before launch because its descendant ownership cannot be guaranteed. Explicit relative `core.hooksPath` and conditional Git includes are also refused on Windows: checkout can materialize hooks or activate configuration absent from the source context. Default or absolute hook directories without those installed hooks, unrelated hooks and sample files do not block creation. SIGKILL or a machine crash cannot write a final outcome: the original `creating` receipt remains for inspection.

Every ordinary `cleanup` report includes `worktree_inventory`, reconciling receipts, state records, Git registration/locks and immediate directories under `.ai-task/worktrees/`. An unrecorded receipt identifies an owned orphan only while its directory identity matches. Missing receipts, replacements and foreign directories are reported without adopting or deleting them, including with `--force`; repeated inspection is idempotent. Failed Git/root inspection blocks worktree removals. To recover, inspect the receipt, creation logs, `git worktree list --porcelain`, branch and checkout contents; stop a live creator before repair. For an unregistered directory, retain its files and establish ownership before using Git's manual repair/removal commands. Legacy state-only runs keep their existing cleanup behavior. Run pruning does not automatically remove an unrecorded creation receipt.

Inventory, artifact retention and worktree recovery read only bounded local regular metadata files. A special object or invalid creation receipt is reported and keeps its checkout out of native removal. ESLint adoption reports unavailable package metadata as unknown and leaves the project configuration in place.

**Receipt-owned recovery of prepared checkouts without a run row.** A refusal or interruption between successful preparation and the durable run publish leaves a `ready` receipt, a registered checkout and no run row. A retry's source-side seed admission (the source's own state checks and record situation) now runs before the retry checkout is created, so those refusals leave nothing behind; destination-side refusals that need the checkout can still leave one. Standing `cleanup --maintain` reconciles exactly that class: a valid `ready` receipt with `rollback = not_attempted`, its exact path and dev/inode identity, registration on the receipt's own run branch of this repository, a dead creator, no task lease and no review claim support recovery without a fabricated run row or manual state adoption. The receipt itself must be a readable regular local file, opened without following symlinks and read through that exact descriptor with a bounded payload: a FIFO or a symlink is a named refusal, never a hang. Maintenance checks Git administrative locks and the target branch ref lock. Immediately before deletion it reloads ownership and compares the creation receipt with the one used at admission. A late lock or changed receipt keeps the checkout. A later pass captures the current contents again because the earlier snapshot may be stale. Discovery rotates over active Git registrations with a persisted cursor and reports its continuation in `receipt_scan_continuation`. It samples a bounded number of on-disk checkout paths for additional diagnostics. An explicit `--run-id` or `--retry-run` reads the selected receipt directly. `--dry-run` lists candidates. Recovery preserves the checkout's unique tracked and ignored content into `.ai-task/preserved/<run-id>/` before releasing the checkout and branch, and the creation receipt, packet and process logs stay as evidence; a second pass is a no-op. Every substitution stays a named barrier: a missing or invalid receipt, a changed directory identity, a live creator, a remaining task lease, a locked or unregistered checkout, a detached or re-branched HEAD, a foreign repository, Git locks and a receipt whose run row later exists (the ordinary run path owns that checkout). Recovery is bounded by the same pass limits, adds no unconditional deletion, no whole-workspace archive and no provider call.

**Historical completion without planned windows.** Legacy projects are read-only. In v2 neither `complete --remove-worktree` nor `--force` overrides persisted cleanup settings. The following two paragraphs describe the old behavior. Completion saves the terminal run and resolves its own review-queue entry and lease. It then runs one bounded pass for that checkout. `complete <run-id> --remove-worktree` uses the same pass. Both forms preserve staged and raw working files, including changes hidden by index flags, and ignored output such as generated packets and evidence. A large checkout can take several passes. A refusal prints `worktree kept: <reason>` and completion still succeeds. An ahead branch keeps its original commits. Set `[cleanup] remove_worktree_on_complete = false` to retain checkouts on ordinary completion. An explicit `--remove-worktree` overrides that setting for the named run. Setting `maintain_terminal_worktrees = false` disables preservation and release through both forms. Policy sync preserves both choices, including with `--force`. The separate destructive `complete --force` path retains its manual semantics.

Removing a worktree also deletes the run branch when it holds no commits the base lacks; an unmerged branch is kept and reported (see "Review, cleanup, and prune" for the guards).

</details>

**Run release contract:** normative: `skills/ai-task-teamlead/reference-review-gates.md` → Run release contract (implement run vs teamlead W4 — who commits, who marks `[x]` and writes the Progress line).

**Task reports (on demand):** the required record of a closed task is its `Progress:` line under the title, the `CHANGELOG.md` entry and the commit. A report at `tasks/<TASK-ID>.md` is written only when there is something to keep beyond them: measurements, a live probe log, the reason for a decision. The run packet asks for the Progress line and names the report path as optional. `complete` prints the path and whether the file is there, and reminds about a missing `[x]` or Progress line; `complete --require-report` exits non-zero when the report is missing.

Policy (`.ai-task/policies/default.toml`):

```toml
[handoff]
task_report_dir = "tasks"
task_report_pattern = "{task_id}.md"
```

A policy that still holds the old bundled default `{task_id}-report.md` gets the new one on `ai-task policy sync`. Any other pattern is the project's choice and stays. Until the sync runs, the old value only changes the path the packet names.

Use the [ordinary wave procedure](#core-commands) for projects initialized with worktrees.

### Worktree overlap and apply cadence (ai-task runs)

**sdlc-implement-all** runs in the **main working tree** (one commit per task, sequential). It does not create per-task git worktrees and does not need merge/apply cadence between IDE subagents.

For **ai-task** batches with `worktrees_enabled` (especially parallel sub-waves or scenario **`isolated_worktree_batch`**), use a decision rule when merging finished runs into `main`:

- **Immediate merge (default):** merge each finished run before starting the next when tasks touch shared control files (`BACKLOG.md`, `CHANGELOG.md`, `docs/ai-task*.md`, `skills/ai-task-*`, `scripts/ai-task.py`, core tests) or when dependencies are tight.
- **Deferred merge (optional):** keep worktrees separate until the end only for clearly disjoint file sets or when the user explicitly asks to review branches first.
- **Switch rule:** if overlap appears during the batch, switch to immediate merge for remaining runs.
- **Always merge in dependency order** from the primary checkout branch (`main` unless repo policy says otherwise).

**Preflight overlap analyzer.** From the consumer repository, set `KIT` to the absolute path of the kit checkout and run:

```bash
python3 "$KIT/scripts/worktree-preflight.py" --repo .
# For machine-readable output
python3 "$KIT/scripts/worktree-preflight.py" --repo . --json
```

This compares only staged, unstaged and non-ignored untracked paths in linked worktrees. Add `--include-main` to include the primary checkout. Exit 1 means at least one path overlaps. Shared control files receive a separate warning. Exit 0 means no overlap was observed, even if the checkouts were clean or unavailable. A failed probe can miss changes. Two clean branches can have conflicting commits.

Treat `deferred` as a hint about uncommitted changes. Inspect the committed diff of every branch against its base separately. The `apply_order` list sorts alphabetically by extracted task ID or, failing that, path. It reads no dependencies. Check the backlog and integrate in dependency order.

## Parallel safety layers

Do not conflate git merge safety with runtime state safety. They are separate layers:

| Layer | Protects | Mechanism | Notes |
|-------|----------|-----------|-------|
| **Git content isolation** | Concurrent file edits and merge safety | Per-run git worktrees (`worktrees_enabled`) | Lets multiple runs edit code concurrently without sharing one dirty tree. |
| **Runtime state metadata** | `.ai-task/state.json` consistency (`runs`, `last_batch`, cooldowns, leases) | State file lock helper + task leases | Lock serializes metadata writes; leases prevent duplicate `task_id` runs. This does not force code execution to be sequential. |

The state lock helper is owned by **ai-task-maintainer** scope.

## Backlog Selection

Scheduling mode: **explicit-deps** (see `docs/ai-task-backlog-contract.md`). `ai-task plan` reads `BACKLOG.md`, skips `- [x]` and `- [~]`, honors `Depends on`, and sorts eligible tasks by **priority first**, then file order as tie-break.

### Wave sizing (plan + parallel-plan)

`plan` and `parallel-plan` use the same batch-size resolver:

- `--batch N` → `min(N, max_size, eligible_count)`.
- `--auto-batch` → `min(auto_target, max_size, eligible_count)`.
- No batch flag → `min(default_size, max_size, eligible_count)`.

Bundled policy defaults in `[batch]` are `default_size = 1`, `auto_target = 5`, `max_size = 5`.

- `default_size = 1` is a deliberate single-task default for debug or focused runs.
- For normal bulk delivery waves, use `--auto-batch`.
- `parallel-plan` independently selects its batch from the current backlog, policy and capacity, then splits it into sub-waves using `[parallel].max_concurrent`. Match the sizing option from `plan` and check the task IDs.
- `plan --json` and `parallel-plan --json` include `batch_size`, `eligible_count`, and `batch_reasoning`.

An empty `plan --json` preview returns `batch: []`. Inspect `blocked_by_deps`, `owner_only_task_ids` and `wave_capacity`. Open owner-only tasks can also appear in `owner_only_task_ids` when the batch contains other tasks.
- A successful text `plan` with a nonempty selection saves `state.last_batch`. A JSON preview or empty selection leaves the previous batch unchanged. Dispatch only a fresh selection that matches `parallel-plan`.

**Repos without `.ai-task`:** `/sdlc-implement-task` and **sdlc-implement-all** use **`ai-task backlog-order`** (deps → priority → file tie-break; no init). Do not call `plan`, `dor`, or `run` until `ai-task init`. `plan --strict` without init exits with an expected error (not an IDE workflow failure). `backlog-order --strict` still requires init (DoR checks).

### Definition of Ready (CLI)

```bash
ai-task dor              # all open tasks
ai-task dor --task-id TASK-001
ai-task dor --json
ai-task plan --strict    # exit 1 if any open task fails DoR
```

Checks: task id format on every task-shaped checkbox line (`PREFIX-123` with a digit-only suffix and title; see `docs/ai-task-backlog-contract.md`), required metadata lines (`Priority`, `Size`, `Depends on`, `Agent`), valid values, dependency ids exist, P0/P1 blocks include a `Risk:` acknowledgment in Task Context.

The readiness check for the whole queue or one task resolves dependencies against active cards, archived cards in `backlog/archive/tasks/` and legacy `backlog/archive/BACKLOG-*.md` files. After rotation, a completed predecessor still satisfies the dependency. A canceled predecessor remains known and keeps the task blocked. An unknown ID still fails readiness.

An invalid ID such as `BUG-B1` never enters the queue. For this error, `ai-task dor --json` exits with status 1 and includes `field: Task id` and `action: fix_task_id_format` in `gaps`. On readiness failure, `ai-task plan --strict --json` exits with status 1 and prints text. Check the exit status before reading a plan as JSON.

`Size:` accepts only `S`, `M`, or `L`. XL+ is not normalized to `L`: `dor --json` reports invalid sizes with `action: "split_required"` so product can split the parent into S/M children before teamlead delivery.

`ai-task run` applies the same checks for the selected task and refuses `Agent: human` (coordination only; do not `run`).

#### Detected stacks and risk class at DoR

`dor --json` stamps every open task with what review will key on later, so risky and stack-specific work is visible at plan time instead of after implementation. Nothing new is authored in `BACKLOG.md` - the stamp is derived from heuristics that already exist:

| Field | Meaning | Derived from |
|-------|---------|--------------|
| `detected_stacks` | registry stack ids predicted from repo markers and Task Context keywords (`review_stack` keeps its old name as an alias) | `detect_stacks_predictive` in `scripts/ai_task/review.py` |
| `risk_class` | one coarse label: `high-priority`, `shared-contract`, `risk-keyword`, or `plain` | `risk_gates` plus the contract-class detector |
| `risk_gates` | the raw gate strings the run path enforces (`high-priority:P0`, `risk-keyword:schema`, …) | `risk_gates` |
| `contract_classes` | shared-contract classes the task text signals | `rebuild_invariant_reminders_for_task` |

Precedence for the coarse label: a priority gate wins (it needs an explicit `--confirm-risk` approval), then a shared-contract class, then a bare risk keyword, then `plain`. Plain `dor` prints it inline on the `Review plan …` line as `risk=<class>`.

The same two lines land in the generated packet header, so the backend sees at dispatch what the reviewer will check afterwards:

```
Detected stacks: python
Risk class: high-priority (high-priority:P1, risk-keyword:contract)
```

Best-effort and additive: with no review registry reachable the stamp is empty and the packet is unchanged.

#### Autonomous / headless selection skips `Agent: human`

`Agent: human` marks owner-only, coordination work that an agent cannot deliver. **Autonomous/headless selection therefore never picks it**, so an unattended runner drains `Agent: auto` work instead of spending a run on a task that by definition needs the owner. This is a single lever (`autonomous_skip_reason`), so the same rule can later also defer review-gated tasks — one chokepoint, not per-command special cases.

Where the gate applies and how to trigger it:

| Command | Autonomous when | Effect on `Agent: human` |
|---------|-----------------|--------------------------|
| `backlog-order` | `--autonomous` | Dropped from the ordered queue; listed separately as an `owner-only remaining: …` note on **stderr** (JSON/stdout stays a clean dispatch list). |
| `plan` | always | Excludes owner-only tasks from every batch. The v2 `plan --json` preview lists their open IDs in `owner_only_task_ids` on stdout without an `owner-only remaining` notice. Text planning prints that notice on stderr when such tasks remain. |
| `parallel-plan` | always (wave dispatch) | Excluded from waves; `owner-only remaining` note on stderr. |
| `run` (no task id) | always (default = headless dispatch) or `--autonomous` | Never selected; if nothing else is eligible, the error names the owner-only ids. |
| `run <id>` (explicit) | never | Addressable by the operator; an owner-only id still hits the coordination-only refusal above. |

`dor` prints a soft `owner-only remaining: …` note (stderr, not a DoR gap) so the operator sees which tasks a headless wave will skip. A headless runner should call `backlog-order --autonomous` (or `run` with no id) so `Agent: human` tasks never enter its queue.

**Read/monitoring paths never hard-fail on a pinned owner-only `last_batch`.** The run-only refusal (`… has Agent: human — complete work manually; do not use ai-task run`) lives in `choose_backend_order`, which read paths also called through the status routing preview. So when a task reclassified to `Agent: human` was pinned in `state.json.last_batch` (or was simply the top open task), bare `ai-task status`, `ai-task wait-runs <id>`, and plain `ai-task plan` errored — the runner's monitoring and detached-run waiting became unusable until `last_batch` was cleared by hand. Now the status routing preview resolves the next *dispatchable* task (skips owner-only), `plan` excludes owner-only from every batch, and `choose_backend_order` returns an empty backend order (rather than refusing) when a read/planning caller passes it an owner-only task. Only the actual run path (`run`, packet dispatch) still refuses.

### Execution order (all open tasks)

```bash
ai-task backlog-order              # deps → priority → file tie-break (all open tasks)
ai-task backlog-order --json
ai-task backlog-order --strict     # with DoR check when .ai-task exists
ai-task backlog-order --autonomous # headless: exclude Agent: human; note owner-only on stderr
```

Without a local `.ai-task`, ordinary and autonomous ordering read the current checkout's
backlog with the default priority order. An explicit `--repo` selects that directory.
A linked checkout can show its own queue even when the main checkout uses v2.
This read-only path never loads the coordinator policy. Explicit `--policy`, `--strict`
and commands that write project files still use the runtime checks.

Use for **sdlc-implement-all** preview and optional full-queue display. **Teamlead default** uses `plan --auto-batch` each wave, not full `backlog-order` every time. Works without `.ai-task` for ordering only; `--strict` requires init. Add `--autonomous` for headless dispatch queues (see the autonomous-selection note above).

Task metadata inside each backlog block:

```md
- [ ] TASK-123 Example task
Priority: P1
Size: M
Depends on: TASK-100
Agent: auto
Task Context
...
Task DOD
...
```

Parser defaults when lines are missing: `Priority: P2`, `Size: M`, `Agent: auto`. **`plan --strict` and `run` require explicit lines** (DoR).

Product fills metadata after decomposition; see `skills/ai-task-product/SKILL.md` post-decompose pipeline.

### `Agent:` routing

| `Agent:` | Backend order (when `--backend auto`) |
|----------|--------------------------------------|
| `auto` | Explicit project order, otherwise host inference when enabled; no fallback unless configured |
| `claude` | `claude` first |
| `cursor` | `cursor_codex`, then `cursor_auto` on limits (opt-in per task) |
| `codex` | Native `codex` CLI in new policies; legacy policies preserve the Cursor alias |
| `devin` | `devin` (opt-in) |
| `human` | No `run` — manual/owner-only work; excluded from autonomous selection, refused by explicit `run` |

Override per run: `ai-task run TASK-001 --backend claude`. Override for a whole wave: `ai-task pin <backend>` (see Wave-level backend pin). Custom map: `[routing] agent_map` in policy TOML.

### `Source:` / `Incident:` provenance

Optional lines that mark where a task came from, so post-release/ops work is machine-distinguishable from planned delivery. Owned by the **ai-task-ops** post-release stage; full contract in `docs/ai-task-backlog-contract.md`.

| Field | Values / format | Notes |
|-------|-----------------|-------|
| `Source:` | `planned` (default) \| `incident` \| `monitoring` \| `owner` \| `retro` | Missing line ⇒ `planned`, so existing backlogs stay valid |
| `Incident:` | `<ref> <sevN> (<signal + impact>)` | Required when `Source: incident`; severity→Priority by convention (`sev1→P0 … sev4→P3`, `INCIDENT_SEVERITY_PRIORITY`) |

DoR (`dor` / `plan --strict` / `run`) fails an unknown `Source:` value and a `Source: incident` task with no `Incident:` line (`action: add_incident_ref`). The run packet surfaces a `Source: … · Incident: …` line so the agent sees the provenance. Parser defaults: `Source: planned`, `Incident:` empty.

## Runtime Router

The default policy:

| Role | Backend | CLI command (summary) |
|------|---------|------------------------|
| Claude worker | `claude` | `sonnet`, `--effort high`, `--print`, auto mode with no prompts (see Headless Claude permissions), `CLAUDE_CODE_DISABLE_1M_CONTEXT=1` |
| Codex worker | `codex` | `codex exec --model gpt-6.3-astra --json --sandbox workspace-write`, high effort, approvals disabled |
| Limit fallback (opt-in) | `cursor_auto` | `cursor-agent --model auto --print --trust --yolo` — **off by default**; set `limit_fallback_order = ["cursor_auto"]` to enable |
| Opt-in Codex | `cursor_codex` | `gpt-5.3-codex-high` — **not** in default auto routing; use `Agent: cursor` or `run --backend cursor_codex` |
| Opt-in Devin | `devin` | `devin --model swe --permission-mode bypass --respect-workspace-trust false -p <prompt>` — **not** in default auto routing; use `Agent: devin` or `run --backend devin` |
| Opt-in ZCode | `zcode` | `zcode --cwd <run-directory> --mode yolo --json --no-color --prompt <packet>`; select with `Agent: zcode`, `run --backend zcode` or `pin zcode` |
| In-session Claude | `claude_subagent` | no process: a fresh Claude Code subagent of the teamlead session; `run --backend claude_subagent` or `pin claude_subagent` |
| In-session Codex | `codex_subagent` | no process: a fresh Codex subagent of the teamlead session; `run --backend codex_subagent` or `pin codex_subagent` |

**Routing order:** new projects use `routing.default_source = "host"`. After a wave pin, explicit `--backend`, task `Agent:` and custom project orders, the runner infers Codex from `CODEX_THREAD_ID` or Claude Code from `CLAUDECODE` / `CLAUDE_CODE_ENTRYPOINT`. Conflicting or missing markers use the project order. `routing.selection_reason` in `status --json --current-attempt` and run records explain the choice. Set `default_source = "policy"` to always use the configured orders. The bundled `limit_fallback_order = []` prevents automatic vendor switching. Opt-in fallback remains available; a pin suppresses it.

**Opt-in Codex:** backlog `Agent: cursor` or operator `run --backend cursor_codex` after explicit approval. Codex draws from Cursor **API pool** (monthly billing cycle), not short session resets.

**Recovery:** Claude — probe after cooldown expires. **Cursor backends** (`cursor_codex`, `cursor_auto`) — cooldown stays until `ai-task cooldown clear <backend> --force` (no timer auto-clear; `status --json --current-attempt` shows `sticky: true`).

### Headless Claude permissions

The bundled `[backends.claude] extra_args` launch the worker with `--permission-mode auto --permission-prompts none --settings <json>`. Auto mode decides each tool call. Whatever would wait on a permission prompt is denied, in subagents too, and the turn goes on. The settings JSON (`CLAUDE_HEADLESS_SETTINGS` in `scripts/ai_task/policy.py`) configures permissions, the sandbox and environment variables.

- `permissions.denyInsteadOfPrompting` and `permissions.blockWritesOutsideWorkingDirectories`: the Write, Edit and NotebookEdit tools refuse paths outside the worktree.
- The Bash sandbox: `sandbox.enabled`, `failIfUnavailable`, `allowUnsandboxedCommands = false` and `network` with `strictAllowlist`, `allowedDomains` and `allowMachLookup`. A shell command writes only inside the worktree and the temp folder. It reaches only `github.com`, `*.github.com`, `*.githubusercontent.com`, `pypi.org` and `files.pythonhosted.org`. Any other host is denied without a prompt, so a task that needs another domain fails and the teamlead reports it. A command cannot ask to run outside the sandbox. When the sandbox cannot start, claude exits with an error instead of running without it.
- `env`: the sandbox refuses the package caches in the home folder, so `UV_CACHE_DIR`, `UV_TOOL_DIR`, `UV_PYTHON_INSTALL_DIR`, `PIP_CACHE_DIR` and `npm_config_cache` point to `.ai-task/cache/` of the worktree (`CLAUDE_SANDBOX_CACHE_ENV`). These paths are relative to the working directory. In a foreign project, `init` adds `/.ai-task/` to Git’s local exclusions. That rule covers only the root directory. Run package commands from the worktree root or check nested cache paths with `git check-ignore` before staging files. Each run starts with a cold cache and downloads its packages again.

Claude Code 2.1.319 or newer is required: `--permission-prompts` arrived in 2.1.259, `blockWritesOutsideWorkingDirectories` in 2.1.314, `denyInsteadOfPrompting` in 2.1.319; the sandbox keys are older. On macOS the sandbox blocks the trust service that pip and `gh` use to verify TLS certificates, and they fail with OSStatus -26276; `allowMachLookup = ["com.apple.trustd.agent"]` opens that one service. On Linux the sandbox needs `bwrap` (bubblewrap) and `socat` on PATH, and Ubuntu's AppArmor restriction on user namespaces can still keep bubblewrap from starting; then every run fails at start, and the run log names the cause.

The settings travel in argv. A project `.claude/settings.json` would not do: since 2.1.257 Claude Code ignores `defaultMode` auto or bypassPermissions there, and the worker can edit that file inside its worktree.

`quota doctor` has a `permissions` check, and `--json` carries it under `permissions` (`mode`, `ok`, `cli_version`, `min_version`, `sandbox`, `why`). It reuses the version the `login` check read. The check fails in two cases: the policy asks for this mode and the local Claude Code is older than 2.1.319, because every run would stop on an unknown option; or the sandbox is on, the host is Linux, and `bwrap` or `socat` is missing. A policy that still carries `--dangerously-skip-permissions`, or argv of its own, is reported with mode `bypass` or `custom` and passes.

In print mode Claude Code silently ignores a settings file that fails validation, so a key that a later Claude Code retypes or renames would drop the whole JSON: auto mode and the no-prompt flag would stay, the write block, the sandbox and the cache env would go, and runs would keep passing. A settings canary (`claude_settings_canary` in `scripts/ai_task/claude_settings.py`) checks this without a model call. It runs `claude --settings <file> doctor` with the inline JSON of `[backends.claude]` written to a file of its own, so an invalid user or project settings file is not blamed on the worker, and looks for every key name of the JSON outside `env` in the Claude Code binary (or `cli.js` of an npm install), because the validator lets an unknown key through. A control file with `sandbox.enabled = "yes"` must be flagged by the same doctor run; when it is not, the canary reports that it cannot tell. The check takes about two seconds.

- `quota doctor` has a `settings` check, and `--json` carries the report under `settings_canary` (`checked`, `ok`, `undetermined`, `cli_version`, `invalid`, `unknown_keys`, `last_passed_version`, `last_passed_at`, `why`). It fails on an invalid or unknown key, and when the canary cannot tell. The line names the Claude Code version the canary last passed on.
- `ai-task run`, and the auto-resume of a `waiting_quota` run, refuse to launch a claude worker on an invalid or unknown key. When the canary cannot tell, they print a warning and launch, so a changed doctor output does not stop every wave. A pass is remembered per Claude Code version and settings hash in `.ai-task/claude-settings-canary.json`, so the check runs once per new CLI version.
- `AI_TASK_CLAUDE_SETTINGS_CANARY=0` skips this settings check. A skipped check provides no evidence about CLI compatibility.

A key that keeps its name and type but loses its effect passes the canary. Only a live run with one model call catches that (see docs/vendor-contract.md).

On `policy sync` a local `extra_args` equal to an old bundled value is replaced with the current list: `["--dangerously-skip-permissions"]`, the first no-prompt list without the sandbox, and the sandbox list before the cache env. Any other local `extra_args` is the project's choice and stays whole (see Policy sync).

The bundled list fits Python projects. For other stacks `read_policy` adds entries to the run argv by the markers of the repository (`detect_sandbox_stacks`, `CLAUDE_SANDBOX_STACK_EXTRAS` in `scripts/ai_task/policy.py`); the policy file keeps the bundled list, so `policy sync` is unaffected.

| Stack | Marker | Added to the sandbox |
|---|---|---|
| node | `package.json` at the root or one level below, outside `node_modules` and dot folders | `registry.npmjs.org` in `network.allowedDomains` |
| xcode | `*.xcodeproj` or `*.xcworkspace` at the root, `*.xcodeproj` one level below, or `Package.swift` | `filesystem.allowWrite`: `~/Library/Developer/Xcode/DerivedData`, `~/Library/Caches/org.swift.swiftpm`, `~/Library/org.swift.swiftpm`, and the per-user temp and cache folders of macOS, which xcrun writes and which differ per user, so ai-task reads them with `getconf DARWIN_USER_TEMP_DIR` and `DARWIN_USER_CACHE_DIR` at launch |

`[backends.claude] sandbox_stacks = ["node"]` in the policy replaces detection, and an empty list turns the additions off. `quota doctor` names the stacks it added (`stack additions: node`), and `--json` carries them under `permissions.sandbox_stacks`. A stack with no row here runs with the bundled list only; a worker that needs another host or folder fails, and the teamlead reports it.

What the boundary does not stop: reads. A worker can still read any file the OS user can, credentials included, and send it to an allowed domain, for example in a GitHub gist or issue. `git push` to GitHub works if the host has credentials. Behind an LLM gateway or with telemetry off, auto mode denies the calls its server-side check cannot reach, and `claude -p` exits 1.

### Native Codex CLI

Requires `codex` on PATH, codex-cli 0.131.0 or later, and an existing `codex login`; check with `codex --version` and `codex login status`. 0.131.0 is the first release that has every flag of the policy, read in the Codex release tags on 2026-11-14; the launch contract was confirmed live with codex-cli 0.167.1. New policies enable the backend and map `Agent: codex` to it. An explicit `run --backend codex` works from either teamlead application.

For Codex implementation and independent review, the teamlead can choose the latest available Luna, Terra, Sol or Astra and low, medium or high effort separately for each assignment. The default is `gpt-6.3-astra` with high effort. Honor the owner's current request and explicit project choices first. Check availability in the selected executor's model list. Pass the exact ID and effort, for example `ai-task run OPEN-001 --backend codex_subagent --codex-model gpt-6-luna --codex-effort low`. These options apply only to this new Codex dispatch. An omitted setting comes from the effective project recipe. The CLI validates the ID format. In v2, `status --json` exposes the request, the recorded model and effort, their source and any reported mismatch. A request alone cannot establish what ran. For in-session work, set the same values when creating the agent and check the native record before reporting what ran. Reviewers created outside `run` use the native agent controls directly.

The bundled default above applies when no choice is supplied. For each new assignment use the [stage recommendations](../skills/ai-task-teamlead/reference.md#codex-model-and-effort-by-stage) from backlog creation through retrospective. For example, routine implementation starts at Sol medium and its independent review at Sol high. The main teamlead session and high-risk work default to Astra high. An explicit project or owner choice takes precedence.

After the task's approved changes are committed, `ai-task complete <run-id> --accepted-commit <sha>` records the resolved SHA, committer timestamp, earliest recorded dispatch for this task across attempts and elapsed calendar seconds in `accepted_commit`. Dry runs are excluded. Missing start times and negative intervals yield an unknown duration. Engagement reports include this measurement when present. Existing release-cycle statistics end at completion.

The runner passes the assigned packet on stdin to `codex exec`. The bundled recipe selects `gpt-6.3-astra` and `model_reasoning_effort="high"`. In-session Codex workers request the same model from the backend recipe. `ai-task policy sync` updates a recipe that exactly matches the previous bundled default and keeps customized recipes. `--json` preserves events in the run's stdout log, `--output-last-message` writes `final.md` in the run directory, and the run's `final_message` field links it. Model and effort are recorded from the launch arguments. `--ephemeral` avoids an extra persistent CLI session.

Codex uses the workspace-write sandbox with `approval_policy="never"`. Operations outside its permissions fail without asking for interactive approval. If a task needs broader access, the teamlead reports the denied operation and applies the project's existing approval rules before changing permissions. Claude's permission flags remain separate. Workers have inherited parent session markers removed and receive `AI_TASK_WORKER_BACKEND` identifying the selected executor.

The plain workspace-write sandbox refuses the package caches and DerivedData in the home folder and has no network, so a Codex worker could not run `scripts/lint.sh` of a uv project or build an Xcode project. With `worker_sandbox = true` in `[backends.codex]` ai-task adds the settings of the Claude worker as `-c` arguments at launch (`codex_sandbox_args` in `scripts/ai_task/runs.py`). `shell_environment_policy.set` points `UV_CACHE_DIR`, `UV_TOOL_DIR`, `UV_PYTHON_INSTALL_DIR`, `PIP_CACHE_DIR` and `npm_config_cache` to `.ai-task/cache/` of the run directory, as absolute paths. `sandbox_workspace_write.network_access=true` with `features.network_proxy={enabled=true, mode="full", domains={...}}` starts the managed proxy of Codex, which lets through only the GitHub and PyPI domains of `CLAUDE_SANDBOX_ALLOWED_DOMAINS`; a direct connection that skips the proxy is refused by the sandbox. The stacks found by `detect_sandbox_stacks` add their `CLAUDE_SANDBOX_STACK_EXTRAS` entries: node adds `registry.npmjs.org` to the domains, and Xcode adds DerivedData, the two SwiftPM caches and the two per-user folders of `getconf DARWIN_USER_TEMP_DIR` and `DARWIN_USER_CACHE_DIR` as `sandbox_workspace_write.writable_roots`. `sandbox_stacks = [...]` in `[backends.codex]` replaces detection, and an empty list turns the stack additions off. The caches moved into the worktree, and the home caches stay closed, because a worker that can write the shared uv or pip cache could plant a package that later runs in the owner's own tools; the price is a cold cache and a download on each new worktree. The `[review.codex]` pass keeps its read-only sandbox and gets none of this. The settings come from the Codex sources (`network_config.rs` applies the domain list in workspace-write mode since 0.131.0) and were confirmed live on codex-cli 0.167.1. `network_proxy` is an experimental Codex feature: on a new CLI version, repeat the negative probe (a host off the list must be refused), because a proxy that silently stops filtering would leave the worker with open network.

The worktree is a separate checkout, so files the repository keeps out of git do not come with it. For the shared rules this matters in a public repository, where `AGENTS.md` and `AGENTS.conventions.md` are ignored local copies: worktree creation copies each of them from the repository root into the new checkout (`copy_ignored_agents_md` in `scripts/ai_task/runs.py`). Only an ignored copy is copied — a tracked one is already in the worktree, and an untracked one that is not ignored could be committed by the run — and a file already present is left alone. A private repository carries both as tracked files, so nothing extra happens there.

The worker reads its rules from the worktree, and Codex loads them differently from Claude. In each directory Codex takes the first existing file of `AGENTS.override.md` and `AGENTS.md`, so in a repository with an override it loads the override and not the canon. Every override therefore opens with the fixed line from the canon (Project-specific overrides) that sends the agent to `AGENTS.md`, and `scripts/propagate-agents.sh` reports an override without it. All instruction files share `project_doc_max_bytes`, 32768 bytes by default. A large override with the canon on top can exceed it, and then Codex cuts the override. The policy passes `-c project_doc_max_bytes=262144`, so a large override fits in full and the canon still fits when the agent opens it. `policy sync` replaces a local `args` list that still equals an earlier template (the empty placeholder and the two earlier argv lists) with the current one; a policy that chose its own `args` keeps them whole (see Policy sync), and the operator adds the new items there by hand. Interactive Codex on the same machine needs the same value as a top-level `project_doc_max_bytes` in `~/.codex/config.toml`.

A personal Codex config does not change a worker run. The policy passes `--ignore-user-config`, so Codex does not load `$CODEX_HOME/config.toml`: its model and effort, MCP servers, plugins, `notify` command and project trust table stay out of the run, and login still comes from `CODEX_HOME`. `--strict-config` stops the run at start when a `-c` value or a project's own `.codex/config.toml` carries a key this Codex version does not know. Everything the worker needs arrives in argv. The model, effort, sandbox, approval policy and instruction budget are flags of `args`. The hooks of `$CODEX_HOME/hooks.json` still load, but their saved trust sits in the ignored config, and Codex skips untrusted hooks. With `hook_trust_from_home = true` ai-task reads the `hooks.state` entries of that one file from `$CODEX_HOME/config.toml` at launch and passes them as one `-c hooks.state={...}` argument; hooks a project carries in its own `.codex` folder get no trust. Without a readable config the argument is left out and the hooks do not run. Execpolicy `.rules` files under `CODEX_HOME` still load. A worker in workspace-write that finds no trust entry for its directory writes `[projects."<repository root>"] trust_level = "trusted"` into the personal config, the ignored one included, as a live run showed. With `trust_run_directory = true` ai-task passes `-c projects={"<run directory>"={trust_level="trusted"}}`, the same trust Codex would grant itself, and the run leaves the personal config alone.

The headless worker returns a JSON report with three fields: `outcome` (`success`, `failure` or `limited`), `final_answer` (the Markdown report for review) and `note` (the cause of a failure). ai-task writes the schema to `worker-done.schema.json` in the run directory and passes it with `--output-schema`, so Codex holds the final message to it. After a clean exit ai-task checks the message again: a valid report leaves its JSON in `final.json` and its `final_answer` in `final.md`, and the run records `worker_report` with the outcome and note. A reported `failure` makes the run `failed` with the worker's note. A reported `limited` puts the backend in cooldown only when the current attempt's own log carries a limit text; otherwise the run is `failed`, because a real Codex usage limit ends the process with an error. A prior attempt's limit text in run history is not corroboration. An invalid report is recorded as `worker_report.valid = false` with a warning in `status_note`, and the run stays `needs_review`, since the work in the worktree may still be good.

Codex loads no instructions at all in a project marked untrusted: a `[projects."<path>"]` table with `trust_level = "untrusted"` in `~/.codex/config.toml`, looked up by the working directory first and then by the repository root. A worktree under `.ai-task/worktrees/` with no entry of its own and no untrusted entry for the repository loads them, as a live probe confirmed. The worker now ignores that file and gets its trust from ai-task, so an untrusted entry in the personal config no longer stops a worker; a policy that must keep Codex off a repository disables the backend instead. An interactive Codex session still reads the entry.

Codex has no configured quota telemetry; routing reports it as unavailable. It never reserves Claude quota or uses Claude reset times. Usage limits trigger Codex cooldown and `quota_blocked`, including when a detached process exits before the monitor sees it. This does not consume a task failure; the teamlead waits or makes an explicitly authorized vendor choice. No automatic resume time is invented. Command availability is checked before launch, and failed authentication reports `codex login` through the existing credential-dead path. Account access restrictions also produce `backend_unusable` rather than failed work.

### Upgrade an existing project

`policy sync` preserves routing orders, disabled backends and `default_source`, including with `--force`. A policy without `default_source` gains `"policy"` so updating does not change its worker. It also gains a legacy `agent_map.codex = ["cursor_codex"]` unless a mapping already exists. Unupgraded policies retain that alias when read.

To adopt native Codex, sync the runtime and policy first. If the project still has the old disabled Codex placeholder (`args = []`, `workload = "future"`), remove that backend table and sync again to install the current definition; preserve any deliberate custom backend instead. Remove `codex` from `routing.disabled_backends` and ensure the backend is enabled. Set `default_source = "host"` to enable inference, and remove the legacy `agent_map.codex` entry when task metadata should select native Codex. Review `policy sync --dry-run` before applying. To roll back routing, select `default_source = "policy"` and pin the desired backend.

**Opt-in Devin:** backlog `Agent: devin` or operator `run --backend devin`. Requires the `devin` CLI on PATH and `devin auth login`. Headless dispatch uses `-p` (print) mode with `bypass` permissions and `--respect-workspace-trust false` (a non-interactive run cannot show the workspace-trust prompt). Devin bills per ACU and is **not** quota-gated — no quota source exists, so admission control does not apply. Cooldown clears on the timer (`cooldown.default_seconds`), not the sticky Cursor rule. When `ai-task run` itself is launched from inside a Devin/Windsurf agent session, the runner strips the inherited `ACP_BACKEND` variable for the spawned devin — otherwise the nested CLI authenticates against the session's ACP backend and dies "Not logged in" despite valid credentials.

**Per-run Devin model:** For an eligible task such as `OPEN-001`, `ai-task run OPEN-001 --run-id devin-1 --backend devin --devin-model swe-2-high` starts a real worker. Substitute the task and a fresh run ID. The override replaces `--model` in that dispatch's argv only — the policy file, its `swe` default and every other run are untouched. A local recipe spelling `--model` more than once across `args`/`extra_args`, or in `--model=` form, is normalized to a single canonical `--model <id>`; a `--model` missing its value is consumed without eating the next option. The recorded `model`/`effort` is read back from the recipe in either flag form. `swe-2-high` and `swe-2-max` are opaque model ids, not an effort scale; the value must be a single argv-safe token and the flag may be given once, so a non-Devin or in-session worker, a repeat or a `--codex-effort` combination is refused. An authorized live dispatch prints the requested choice before launch (`model: swe-2-high (requested via --devin-model)`). The run record and `status --json` include `requested_model`, `requested_from`, `model_source: requested` and the model from the launch arguments. These fields describe the request and do not prove which model answered. V2 `--dry-run` and `--issue-only` reject worker options such as `--backend devin` and `--devin-model`. To preview the task without dispatching a worker, use `ai-task run OPEN-001 --run-id preview-1 --dry-run` with a real task and a fresh run ID. This records a preview without resolving a Devin model. Native continuation keeps the model of the run's bound argv recipe — a new choice applies only to an explicitly new `run`.

**Devin provider error:** a headless `devin` can end with exit 1 and a terminal stderr frame `Error: Agent error: The model ended its turn without a response…` carrying a typed JSON envelope (`cognition.ai/errorKind: "empty_response"`, `cognition.ai/retryable`). On a nonzero exit, waited and detached finalization and native continuations record it as bounded `provider_error` evidence — `kind`, `retryable`, `source: devin_cli_stderr`, `exit_code` and the `stderr` log path. Only a complete envelope read from the attempt's **stderr** counts, and only as the last terminal frame: a truncated, fenced, embedded or superseded frame stays unclassified, a missing retryable is recorded as unknown rather than false, and stdout that merely prints the signature is never evidence. The typed envelope is the authoritative terminal report, so quota and auth classification keep precedence only when the same attempt's stderr carries those signatures — worker stdout that happens to print "429 tests passed" or "not logged in" never invents a cooldown or a credential-dead reroute for a recognized provider failure, while a genuine stderr quota or auth report still classifies first. Limit, auth and typed-provider classification of the current attempt reads only that attempt's own streams in every phase — running supervision, waited and detached finalization, native continuations and worker-report corroboration: earlier attempts and run-directory history stay available for activity, blocked, audit and recovery, but can never re-block a healthy current attempt or re-arm a cooldown from an ended one. The run record's active identity — backend, command, stream paths and exit code — belongs to the same current attempt: a quota resume publishes them together with its live pid, and a native continuation starts with no exit code of its own, so exit-gated limit classification never inherits the ended attempt's code. A synchronous controller (a `run --wait` process, a quota resume, a native continuation) owns its attempt while it is alive: status neither reaps its startup, fallback or finalization intervals nor releases the task lease; a controller that dies requires active supervision or recovery. The run keeps `failed` status and its real exit code — an absent final message proves nothing about the work in the worktree, so nothing claims "no edits". Inspect the run logs and worktree, then launch a fresh attempt under the owner-chosen model: no automatic retry, resume, verdict or vendor/model switch is taken from `retryable`. Keep the failed checkout intact. Follow the v2 continuation procedure only when the operator chooses it. A kept or continued candidate is still only a candidate — it passes the configured verify and the independent review before acceptance, like any other attempt. A later finalization or continuation replaces the diagnosis; the original evidence stays in attempt and log receipts, and the continuation's `native_continuations` entry keeps the prior diagnosis under `prior_provider_error`. `status --json --current-attempt` carries `provider_error` per run, and run-history compaction retains the same bounded fields.

### In-session executor

A teamlead can deliver tasks without headless workers, so delivery keeps working when the headless CLI token is stale or missing.

The backends `claude_subagent` and `codex_subagent` have `in_session = true` and no command. For either backend, `run` checks readiness and prepares the lease, worktree, run record and scope snapshot. The host starts the worker separately. The run stays `running` with `in_session: true`, no pid and the note "awaiting in-session worker". The teamlead gives the run's `packet.md` and worktree to one fresh subagent of its own session; `run` prints absolute paths for the packet and for `final.md`, both in the run directory of the main checkout, so the subagent can write its answer there from the worktree. A relative `--final-file` resolves against the current directory first and then the repository root. When the subagent answers, the teamlead records the outcome:

```bash
ai-task worker-done <run-id> --outcome success --agent-id <agentId> --final-file <path>
ai-task worker-done <run-id> --outcome failure --note "<cause>"
ai-task worker-done <run-id> --outcome partial --worker-stopped
ai-task worker-done <run-id> --outcome limited --worker-stopped --limit-signal rate_limit
```

While work or checks continue, use `ai-task worker-event <run-id> progress`.
It records an observation and keeps the existing lease and quota reservation.
The in-session timeout uses the run’s `started_at`, set when the CLI creates the run record. If that field is absent, it uses `created_at`. Time spent waiting for the native worker to start counts toward the timeout. Neither `worker-event <run-id> launch` nor a progress update resets it. Check the native worker before acting.
After a confirmed stop with incomplete work, keep the checkout and report
`partial`. This yields `needs_recovery`. Inspect the changes, save the draft
and use `supersede <run-id> --reason "draft preserved"` before a new attempt.

Only attest `limited` when the provider stopped this worker with an explicit
`rate_limit` or `quota_exhausted` signal. The host checks the original evidence.
The CLI accepts the category and stop confirmation only. Omit the agent ID,
model, effort, report and note. Never pass a raw response or credentials.
Update older callers to include both flags. Without them the command fails
and an active run keeps its rights without a cooldown. On rollback avoid
reporting limits with older clients, which lack these checks. No state
migration is needed.

An unfinished in-session worker check blocks `stop`, `worker-done`,
`supersede` and `worker-event <run-id> stopped` for that run. Wait for the
check to finish. If its result was lost, verify on the host that it stopped
and record its actual outcome under the original check ID. For a confirmed
cancellation use
`ai-task delivery-event <run-id> worker-check <check-id> finish --outcome cancelled`.
Then retry the handoff.

After a terminal handoff, report new activity with `worker-event <run-id> progress`.
A new worker check is refused and a late report cannot replace the original
answer. `status` and `status --json` flag `late_worker_activity`. While
`worker_ownership_pending` is true the task cannot be issued again, even with
`--take-lease`. Inspect the old worker and any new owner. Confirm the old
worker and its checks stopped, preserve their changes, then use
`ai-task worker-event <run-id> stopped` on that old run. This resolves the
hold without changing another run's lease or clearing a backend cooldown.
The hold and unfinished checks apply to every attempt of the same task,
including `resume`, `session-resume` and `wait-runs --resume-on-quota`.
Retry the blocked command after reconciliation. If a later attempt remains
`prepared`, [recover the interrupted launch](#recover-an-interrupted-worker-launch)
before assigning the task again.

`worker-done` finalizes through the same path as a detached run, so verify, review, verdict, `complete` and cleanup see an ordinary record. Success becomes `needs_review` with exit code 0 and needs a final answer, which is stored as `final.md` in the run directory. Failure becomes `failed` with the note. A confirmed provider limit becomes `quota_blocked`, puts the backend in cooldown and consumes no task failure.

**Model and effort.** `run` records `requested_model` and `requested_effort` from the headless backend of the same vendor (`[backends.claude]` for `claude_subagent`, `[backends.codex]` for `codex_subagent`, after `model_override`) and prints them on a `subagent:` line. The teamlead passes them as the Agent tool's `model` and `effort` parameters (Claude Code 2.1.292 and later); without them the subagent inherits the teamlead session's model and effort, or `CLAUDE_CODE_SUBAGENT_MODEL` and `CLAUDE_CODE_SUBAGENT_EFFORT`. `worker-done --agent-id <agentId>` then reads the subagent's Claude Code transcript, `projects/*/*/subagents/agent-<agentId>.jsonl` under `CLAUDE_CONFIG_DIR` or `~/.claude`, and records the model that answered and the effort of its last turn with `model_source: transcript`. A gap to the request lands in `model_mismatch`, and `worker-done` prints it as a warning. Without a readable transcript the run records `--model` and `--effort` as `reported`, and with neither the requested values as `requested`. `status --json` carries `model_source`, `requested_model`, `requested_effort` and `model_mismatch` per run. The transcript layout is not a published Claude Code contract, so a miss degrades to the fallback with a warning and never blocks the outcome.

`run --wait` is refused for these backends, and they never appear in auto routing or fallback orders: the teamlead selects them with `--backend` or `pin`. With the bundled policy, `claude_subagent` uses `quota_pool = "claude"` and follows Claude reservation rules when quota control has fresh data. `codex_subagent` uses `quota_pool = "none"` and takes no quota reservation. A quota block or a cooldown never moves the task to another vendor, and an in-session run never enters `waiting_quota`, because auto-resume would launch a headless worker; it ends as `quota_blocked` and the teamlead starts it again after the reset. Supervision skips these runs, so they never get the `stalled` signal. Only use `stop <run-id>` after stopping the native worker. It closes the run record and frees the task. There is no local process to pause or resume. An active sweep may move an in-session run still awaiting `worker-done` to `needs_recovery` after `[executor] in_session_timeout_seconds` (default 7200, 0 disables). A late answer after this timeout can still be recorded if the task has no other owner. Reading v2 status never advances this timeout. `summary.awaiting_in_session_count` in `status --json --current-attempt` counts runs waiting for a worker.

`ai-task executor --tasks N --waves M` resolves explicit current request > current persistent project choice > configured default. `--named headless|in_session` selects this engagement only and never changes policy or the journal. The current policy's `[executor] default` is the standing project choice and overrides historical journal entries. If absent, the latest `executor:<mode>` decision with `signals.scope = "project"` supplies the standing choice. Without either, the configured built-in default is `headless`. Unscoped legacy rows and `scope = "engagement"` rows never become standing choices. Selection is advisory: the teamlead applies the result through existing backend/pin commands, after reconciling live runs and explicit task routing.

A valid choice yields `ask = false` on first use, continuation and any batch size. `ask_above_tasks` (default 3) and `large_batch` remain compatible diagnostic fields and never cause a question. Only explicit `[executor] confirm = true` opts into confirmation, independent of size; `--named` or an explicit `--no-questions` intent resolves that prompt. New policies have `confirm = false`; legacy policies that only set `ask_above_tasks` already gain the new behavior without flags. `policy sync` adds the missing `confirm = false`, adopts an explicitly persistent journal choice when `default` is absent, and preserves local executor values even with `--force`. To restore deliberate confirmation, set `confirm = true`.

To change the standing mode, edit `[executor] default = "in_session"` (or `"headless"`) in the selected `.ai-task/policies/<policy>.toml`, review it and run `ai-task policy sync --policy <policy>` to rebaseline. For an explicit standing request to use in-session workers, run `ai-task decision log --phase plan --choice executor:in_session --reason "Owner selected in-session workers for this project" --signals-json '{"source":"request","scope":"project"}'` for provenance. A temporary request uses `--named` and a `scope = "engagement"` row instead. A fresh teamlead reads the same policy; it does not interview the owner again. Invalid explicit policy values are reported rather than silently replaced.

Compatible JSON fields include `mode`, `recommended`, `source`, `ask`, `tasks`, `waves`, `large_batch`, `ask_above_tasks`, `in_session_backend` and `reason`. Additive `selection_source` preserves the underlying request/policy/decision/default provenance when `source = "intent"`, `decision_id` links a journal fallback, `scope` distinguishes engagement/project/default, and `confirmation_required` reports the policy opt-in. `capability_ready = false` exposes an in-session selection with missing/conflicting host markers; resolve the actual host before dispatch. The mode never grants authentication, tool access, another vendor or weaker permissions. Routing, task Agent choices, wave pins, requested model/effort and real auth/access failure handling stay in force.

### Wave-level backend pin

`ai-task pin <backend>` pins one backend for the whole wave. The pin is recorded in project state and applies to every `run`/`plan` until `ai-task pin --clear`. The teamlead uses it to turn a chat-level "use Devin for this wave" into runner state instead of editing `Agent:` on every task.

Precedence while pinned:

1. The pin wins over per-task `Agent:` metadata and over `default_order`/`simple_order` — every task routes to the pinned backend.
2. An explicit `run --backend X` that disagrees with the pin is a hard error, not a silent override. `--backend <pinned>` is a no-op.
3. `Agent: human` still refuses to run — the pin overrides backend selection, not the owner-only gate.
4. **No substitution:** limit fallback (`limit_fallback_order`) and quota fallback are both suppressed. If the pinned backend is cooled down, credential-dead, or missing from PATH, the run refuses (`backend_unusable` / "no available backend") — it never moves work to another vendor. Wait for it or `pin --clear`.

`pin` takes a backend name (`claude`, `codex`, `cursor_codex`, `cursor_auto`, `devin`, `zcode`, `claude_subagent`, `codex_subagent`); "use Cursor" means `pin cursor_codex`. `pin auto` resolves the next eligible task's worker once and keeps an existing pin. Before using it, the teamlead groups planned tasks with different explicit Agent choices into separate waves. At the end of a wave it clears the pin, then resolves the next wave. `pin` with no argument shows the current pin; `status --json --current-attempt` exposes `pinned_backend` at top level and in `routing` when available.

### Credential-dead backends

"Binary on PATH" is not "backend can work". A fallback that is installed but never authenticated used to be advertised as `available`, get dispatched on the first limit, die in about a second, and finalize the run as `status: failed` with zero work done — an operator-configuration fault reported as a task failure.

| Concept | Meaning |
|---------|---------|
| `available` | The backend's command exists on PATH (unchanged) |
| `usable` | Enabled **and** available **and** not known credential-dead |
| `auth_patterns` | Per-backend substrings that mean "not authenticated"; policy default covers `Authentication required`, `agent login`, `CURSOR_API_KEY`, `invalid api key`, … (append-only on `policy sync`) |
| `auth_fix` | Instructions for restoring access, such as running `cursor-agent login` or setting `CURSOR_API_KEY` |
| `backend_unusable` | Terminal run status: **not** a task failure, no attempt consumed |

**What happens on an auth failure.** Detection is lazy — no probe on the dispatch hot path — and gated on a **nonzero-exit** attempt, so a run that merely mentions authentication while succeeding is never reclassified. The CLI checks for a limit before classifying authentication failures.

1. The backend is remembered as **credential-dead** in `state.json` → `backend_credentials` (sticky until fixed, unlike the timer-based `backend_cooldowns`).
2. After an authentication failure, `run --wait` tries the next permitted backend if one is available. The bundled `limit_fallback_order = []` adds no fallback.
3. When the chain ends, quota handling takes precedence. Otherwise, `backend_unusable` requires at least one authentication failure and every other attempt must have failed authentication or hit a limit. The CLI reports how to restore access without charging a task failure. If every attempt hit a limit, the result can be `waiting_quota`, `quota_blocked` or `failed`, depending on the provider evidence and resume settings.
4. A **detached** run cannot fall through in-process; it finalizes as `backend_unusable` and the credential-dead memory routes the *next* auto dispatch past that backend.
5. Auto routing skips credential-dead backends; an explicit `--backend NAME` still dispatches to it (that is how an operator who just authenticated proves it works — a clean attempt clears the mark).

**Where you see it.** `status` **Operator alerts** name the backend, reason, and fix; `status --json --current-attempt` carries `backend_credentials` plus `usable` / `unusable_reason` / `fix` per backend in `backends`; `policy backends` prints `available=yes usable=no … [fix: …]`; `self-test` warns for every enabled-but-unusable backend (missing binary or credential-dead) without probing. Clear it with `ai-task cooldown clear <backend> --force` after authenticating, or just let a successful run on that backend clear it.

### Model and context notes

- **Claude:** alias `sonnet` with `--effort high`: coding runs on Sonnet, review and verdict stay with the teamlead session. Extended 1M is `opus[1m]` or env overrides; ai-task keeps `CLAUDE_CODE_DISABLE_1M_CONTEXT=1` for the standard window.
- **Which model ran.** Check the run record for `requested_model`, `requested_effort`, effective `model` and `effort`, and their source. A preview or assignment establishes intent only. Report confirmed values per stage and mark unknowns explicitly.
- **Cursor Codex:** pinned to `gpt-5.3-codex-high` so Cursor does not pick a newer non-Codex model via `auto`. Check `cursor-agent --list-models` and edit policy if your account differs.

Edit `.ai-task/policies/default.toml` in each target repo to match the actual CLI flags and model ids on that machine. Tune `[cooldown] default_seconds` and `gpt-5.3-codex-high` if your Cursor account exposes different model names (`cursor-agent --list-models`).

Detached runs fall back only on backend availability before launch. Waited runs (`ai-task run --wait`) also inspect output for configured limit patterns — and for credential failures (see "Credential-dead backends" above) — and try the next backend in policy order.

In ordinary v2, `ai-task status --json` returns a compact snapshot. For the recorded `exit_code`, process liveness, supervision signals and operator context, use `ai-task status --json --current-attempt`. Plain `status` prints operator alerts. Detailed JSON can also show `routing` for an eligible task. Use `--task TASK-ID` for a specific routing preview. All status views leave the run state unchanged.

Plain `status` leads with the delivery stage and shows the raw run status when it differs. In `status --json --current-attempt`, read `delivery_stage`, `status` and `wave_checkpoint_id` on each member and inspect the top-level `wave_checkpoints` array for the branches, `failed_branches`, `repair_matrix` and `verdict_ready`. Compact `status --json` omits these checkpoint details.

**Process identity and logs.** On POSIX a detached run records the PID of the wrapper shell. A waited launch records its child PID when available. An in-session worker has no CLI child PID. `pid_alive` tests the recorded PID at inspection time. Even a live wrapper does not establish worker progress. For a proven direct Claude launch, `current_attempt.pid` identifies the Claude process itself.

The bundled Claude and Cursor recipes use `--print`, Codex and ZCode use `--json`, and Devin takes the prompt with `-p`. Log output and buffering vary by backend. Quiet logs alone cannot distinguish a healthy worker from a blocked or exited process.

## Supervision (lean)

Configure in `.ai-task/policies/default.toml` under `[supervision]`:

- `stall_timeout_seconds` sets the silence threshold. Zero disables it. For a running or paused process, a supervision check can report `stalled` when both elapsed and idle time reach the threshold and PID liveness cannot be confirmed.
- `auto_stop_on_stall` can terminate a waited worker once the output timer expires, even when its process is alive. Keep it off for workers that can stay quiet for long periods.
- `blocked_patterns` identifies possible prompts in the logs. Inspect the actual worker before treating a match as an input request.

### Current Claude attempt

Machine readers can request `ai-task status --json --current-attempt`. This adds `current_attempt` to each run row in schema version 1. Ordinary `status --json` keeps its existing fields and does no attempt evidence probes. Older installations may reject the new option. A reader that falls back to ordinary status must treat missing evidence as unknown.

A proven row has `status: "proven"`, `provider: "claude"`, `attempt_id`, `session_id`, `cwd`, `worktree_identity`, `pid`, `started_at` and `wait`. The IDs are the same fresh UUID for these direct launches. `cwd` is the canonical launch directory. The opaque `worktree_identity` changes when the directory or its Git marker is replaced. `pid` identifies Claude itself, including under the detached wrapper. `started_at` is the UTC timestamp when the controller bound that attempt's process. Use these fields together to select only that attempt's evidence. Discard it on unknown, an absent row, or a change in identity.

The bundled unattended Claude recipe can supply proof on macOS and Linux. The controller resolves the native executable and checks that it declares the session option before adding a fresh `--session-id` to waited, detached or quota-resumed launches. Shell and Node launchers and unrecognized binaries retain their original invocation. Status verifies the owned process generation, executable and launch worktree. It reads at most 64 KiB and eight lines from the exact fresh journal. The first primary `user` row must corroborate the session UUID, canonical working directory and launch time. Status exposes only the listed identity fields. The check covers a canonical ASCII path with a directory encoding of up to 200 characters and the default Claude config directory or an absolute `CLAUDE_CONFIG_DIR`. Other directory layouts, including an explicit Claude project-directory name override, return unknown.

A row with `status: "unknown"` supplies a bounded `reason` and `wait` without identity fields. Startup, end of attempt, worktree replacement, PID reuse, unavailable metadata, legacy runs, in-session workers and custom recipes all lose or lack proof. The first running record of a quota relaunch has no live binding until the new process and journal are confirmed. Extra probes stop at 64 eligible rows or after one second between checks. Rows skipped by this budget report unknown.

Quota controllers can probe independently. Before launching a worker, one controller claims the due schedule and its lease under the state lock. PID publication and completion require the same persisted generation. The controller reads scope and checkout evidence outside the lock and appends audit findings for its generation only after the terminal save succeeds. A controller that loses ownership discards its pending state edits and findings.

`wait.status` is currently `"unknown"` with reason `"no_typed_host_event"`. The bundled recipe uses `--permission-prompts none` and has no permission host. The coarse `blocked_on_user` signal is still a log match and provides no current input or permission wait evidence. A tool call without a result likewise proves neither kind of wait. [Claude Code vendor contract](vendor-contract.md#claude-code)

### Local status and in-session preparation without provider calls

```sh
ai-task status --json --no-provider-probes
ai-task run <task-id> --backend codex_subagent --no-provider-probes
```

Check `ai-task status --help` and `ai-task run --help` on the installed CLI for the exact flag before using either command. Older versions reject the flag. For a caller that requires this mode, a missing flag means the command is unavailable.

In v2 all status variants skip provider probes. The compact response is read-only. Request `--current-attempt` with `--json` to add local evidence to the detailed view.

Run requires an explicit enabled in-session backend with an empty or omitted command and effective quota pool `none`. It rejects `--wait` and still checks the task, active lease, cooldown and wave pin. A successful run without `--dry-run` creates the normal packet and run lease, and creates a Git worktree when configured. The host decides separately whether to start its worker.

During run preparation, `--no-provider-probes` skips live quota refresh and outcome notifications during reconciliation. For status, read-only behavior applies even without the flag.

### Idle vs stalled vs dead/orphaned vs blocked

Detailed status computes `pid_alive` for the recorded PID but reads `status`, `signals` and `idle_seconds` from the saved run and supervision records. The idle value measures seconds from the latest log modification to the observation, falling back to run start if no log timestamp was available. It can be stale or missing. A fresh status call does not refresh these measurements.

| Signal / field | Meaning | What to do |
|----------------|---------|------------|
| `idle_seconds` low | A recent log timestamp or launch at the last observation | Check the current worker and result |
| `idle_seconds` high, `pid_alive: true` | Log silence was recorded and the recorded PID is live now | Check progress with the host and continue bounded supervision |
| `stalled` | The last supervision check could not confirm a live PID after prolonged silence | Inspect logs, controller and checkout before recovery |
| `status: needs_recovery` | The attempt needs reconciliation, for example after an exit without a usable result | Preserve the checkout and inspect changes and leases before deciding on a retry |
| `blocked_on_user` | A configured pattern matched the log | Check whether a real prompt needs attention |
| `limit` | A limit signal was recorded | Inspect cooldown and any pending quota wait |
| `status: backend_unusable` | The backend needs attention | Read `backend_unusable_reason` and resolve the specific cause before retrying |

When a later run has already delivered the task, the operator closes the stale `needs_recovery` or `failed` record with `ai-task supersede <run-id> [--by <run-id>] [--reason <text>]`. The record gets the terminal status `superseded` with `superseded_at`, `--by` is stored as `superseded_by` and `--reason` as `status_note`, and the task lease and quota reservation of that run are released, so the record stops counting in `needs_recovery_count`. The command refuses a `running` or `paused` run: stop it first.

A detached run can still appear as `running` after its process exits. Use `ai-task wait-runs RUN --timeout 60 --json` for active supervision. Supply one or more run IDs before the options. This can reconcile runs and contact providers. Missing IDs and timeout require inspection. A successful wait means the selected runs are no longer active for this wait, even if a worker failed. Read each returned status, then use `ai-task status --json --current-attempt` to check `exit_code` and any recovery evidence. Require `needs_review` and exit code 0 for ordinary worker verification. Keep unresolved work and reconcile unknown exits. In-session workers report through `worker-done`.

### Recent delivery health

`status --json --current-attempt` includes `delivery_health`, computed from existing run records without a network request or a workspace scan. `attempts_total` excludes dry runs. `released_tasks_total` counts distinct tasks with a completed `approve`; a worker success or an unfinished approval is not a release. Counts cover retained run records, so pruning history limits totals. `recent_rework_rate` describes the last six dated verdicts, separately from the seven-day SLO. It is an observation, not a cross-project speed target.

In v2, both `ai-task status --json` and `ai-task status --json --current-attempt` show `delivery_health.reworks_total` across retained runs. A return counts once per affected run, including each member of a wave checkpoint. A task can reach two consecutive returns in one run or across runs. Approval ends the streak and leaves the total intact.

A manual handoff returned with `supersede --manual-issuance` stays in the run list and `attempts_total`. It has no worker start or verdict. The CLI skips it when computing the retry streak and elapsed time for the next worker.

Look at `delivery_health.tasks[].phase` to distinguish a failed check (`verify_failed`), a fresh review awaiting a decision (`review`) and a return for repair (`rework`). Only the teamlead's explicit `verdict rework` adds a return. At the second return, compare the [recorded reasons and finding IDs](ai-task-decisions.md#record-a-return) to identify a shared cause and revise the repair plan. The CLI counts decisions without trying to infer causes from text.

Each unresolved task reports its latest run, backend, phase, `consecutive_reworks` and calendar `elapsed_seconds` across its current retry cycle. Missing or invalid dates make the order and duration unknown and set `partial`. Two consecutive reworks produce `repeated_rework` even when old successes keep the aggregate rate low. A running, review or recovery attempt at least two hours old produces `long_unreleased_attempt`; this says nothing about whether the worker is idle. Current paused, quota, access/input and deferred/escalated waits suppress warnings, including the supervisor's `blocked_on_user` signal while run status is still `running`. Historical waits remain in calendar duration because the record does not measure all wait intervals.

Plain status prints these warnings in Operator alerts. A real `run` also prints a current-task warning on retry, so detection does not depend on remembering a separate analytics command. The warnings are advisory and never kill a worker, force a retry, call Product, change a gate or require an acknowledgment. The teamlead changes the repair plan and removes redundant evidence work, using Product only for an actual scope or metadata decision. A healthy delivery gets no additional process step. See the bounded delivery procedure in `skills/ai-task-teamlead/reference.md`.

### Rate limits and cooldowns (troubleshooting)

- **Cooldown duration:** `[cooldown] default_seconds` in policy (default 1800). `cooldown_until` is stored in `.ai-task/state.json`.
- **Do not edit `backend_cooldowns` by hand** to bypass limits. Finished runs no longer re-arm cooldown on `status`. A running limit or `run --wait` attempt still sets cooldown — but only from the current attempt's own logs: a prior attempt's limit in run history never re-arms a cooldown over a healthy continuation. Vendor APIs may still rate-limit after a manual clear.
- **Probe.** Dispatch or supervision can check a provider after cooldown. Text and JSON status stay read-only. An ordinary non-bulk plan uses recorded cooldowns.
- **Fallback:** off by default (`limit_fallback_order = []`). When configured — e.g. `["cursor_auto"]` — a cooled Claude gets `cursor_auto` appended for that run (not `cursor_codex`). Risky tasks (P0/P1 or risk keywords) need `run --confirm-risk` when `ask_before_weaker_fallback_for_risky_tasks` is true.
- **Codex opt-in:** `cursor_codex` is never default for `Agent: auto`. Use `Agent: cursor` or `--backend cursor_codex`. Cursor API pool resets monthly; sticky cooldown until `cooldown clear --force`.
- **Wait vs switch:** use `routing.earliest_ready_at` to wait, or `run --backend cursor_auto` / `--confirm-risk` when `routing` shows fallback available.
- **Pinned wave:** while `ai-task pin` is active, cooldown on the pinned backend means the run refuses — fallback is suppressed by design. `pin --clear` releases the wave.
- **Optional:** `ai-task cooldown clear <backend> --force` removes the state entry only (stderr warning); does not remove vendor limits. It also clears a **credential-dead** mark, and is accepted when only that mark exists.
- **Authentication failures.** A failed login can trigger a permitted fallback. Check the final run status and `policy backends` for the affected backend and recovery instructions. See "Credential-dead backends" above.
- **Quota reserve:** separate from reactive cooldowns, `ai-task quota status` reports Claude subscription quota windows and a reserve stop line *before* you hit a hard limit (see "Claude quota reserve" below). Without a fresh source, cooldowns still apply and `run --wait` can use a reset hint from a Claude limit message. Run `ai-task quota setup-statusline --global` to print the recommended Claude Code statusLine wiring. When a wave hits limits anyway, run `ai-task quota doctor` first — it explains, check by check, why admission control did or did not gate.
- **Policy sync:** run `ai-task policy sync` (or `--dry-run`) to merge bundled defaults into `.ai-task/policies/default.toml`. The template wins for `supervision.stall_timeout_seconds`, `cooldown.default_seconds`, and Claude backend `args` and `reasoning`. A project keeps its Claude model through `model_override`. Pattern lists append missing entries. Recipe lists keep local sequences whole, including with `--force`: verify commands, backend args except Claude args, and routing orders and disabled backends. `routing.default_source` also stays local in both modes. Sync also keeps local retention limits, protected paths and warning budgets. Missing keys follow the compatibility rules below. Sync writes `default.toml.bak` before applying.

### Policy sync

```bash
ai-task policy sync --dry-run           # side-by-side local vs bundled (green = will apply, yellow = kept as-is)
ai-task policy sync --dry-run --force   # preview forced sync with local protections
ai-task policy sync --force             # apply; backup at default.toml.bak
ai-task policy sync --adopt-retention --dry-run  # preview standing bounded-retention adoption
ai-task policy sync --adopt-retention            # adopt it and write an anonymized receipt
```

Sync edits the policy file in place. A key it adds goes into its table after the nearest bundled neighbour, with the template's comment block above it. A changed value is replaced on its own lines, and the indent, list layout and a trailing comment stay. A missing table is appended at the end of the file, copied from the template with its comments. Every other line of the file stays byte for byte, so the diff after sync shows only what sync changed. When a change has no safe place in the text, for example a value written as an inline table, a dotted key or an array of tables, sync rewrites the file from the merged data as before: the report says so, and the previous file is in `default.toml.bak`.

Default sync applies the listed supervision, cooldown and Claude model fields. Forced sync replaces more bundled values. Both modes preserve local choices for recipes, routing, execution, retention, storage budgets and `cleanup.keep_ignored`. Keys and backends that exist only locally are kept. An invalid table type for cleanup, artifacts, run history, project outputs or storage stops sync before any write.

Existing opt-in policies do not gain standing bounded-retention authorization from an ordinary sync. A missing `[storage]`, `[project_outputs]` or `[run_history]` table is reported as legacy state, while values already present are explicit local choices. Review `policy sync --adopt-retention --dry-run`, then apply the same command without `--dry-run`. The preview shows the effective policy diff, legacy gaps and custom paths that will be kept. Adoption fills only missing bundled retention policy; explicit false gates, zero budgets, custom limits and producer declarations remain local-wins. It writes `.ai-task/cleanup/policy-retention-rollout-<policy>.json`, containing no repository name or path. A repeated adoption leaves both policy and receipt byte-identical and reports the receipt current. The usual `default.toml.bak` is the pre-apply rollback copy; disabling the gates stops later cleanup but cannot recreate already removed reproducible data.

Recipe lists are the exception to both modes. Verify profile `commands` and backend `args` / `extra_args` are a sequence of steps, so merging them item by item breaks them. Local recipes stay whole and appear as "recipe list: local override kept whole". The same rule applies to routing orders and disabled-backend lists. `backends.claude.args` keeps template-wins. To take a bundled recipe, delete the key or table and sync again.

A repository that runs Claude on another model by owner decision keeps it with `model_override`, not by editing `backends.claude.args`, which sync would put back:

```toml
[backends.claude]
model_override = "opus"
model_override_reason = "owner moved coding runs to Opus"
model_override_since = 2026-10-22
```

The run argv is then the bundled `args` with only the `--model` value replaced, so effort, `--print` and any flag the template adds later still come from the template. If the bundled args name no model, `--model <override>` goes first. The run record and `ai-task status --json` can show the resolved model and its source. Confirm actual execution separately when the record shows only a request. A key without `model_override_reason` or `model_override_since` is refused when the policy is loaded and by sync, and the message names the missing field.

Sync keeps these keys in both modes, `--force` included, and lists the override on every run among the kept fields: "local model opus since 2026-10-22 (owner moved coding runs to Opus), bundled sonnet". Sync also writes `model_override_bundled`, the bundled model it last checked the override against. When a later template ships a different model, sync prints a separate warning that the template changed its model while the repository keeps its own, and records the new bundled model when it applies. To go back to the bundled model, delete `model_override`. The next run uses the template model, and the other `model_override_*` keys are ignored.

**Policy-hash baseline.** Policy and config files are config-as-code: verify profile commands, backend argv (permission flags such as `--permission-mode` and `--settings`), and quota refresh sources are all executed from them. The in-run sensitive watch (below) only sees edits made during a tracked run — a policy edited *between* runs (merged PR, manual agent session) would otherwise load silently. So `ai-task init` and every non-dry-run `ai-task policy sync` (the operator's review point) record SHA-256 hashes of `.ai-task/config.toml` and `.ai-task/policies/*.toml` into **`.ai-task/policy-hashes.json`**, and `run`, `verify`, and `plan --bulk` check the current hashes against that baseline at entry. On mismatch they print a loud stderr warning naming the drifted file(s) — *"policy changed since last sync — review …, then run `ai-task policy sync` to re-baseline"* — and auto-log a `policy_baseline_drift` decision row (deduped while the drift fingerprint is unchanged; the warning itself repeats every time). The check **never blocks** and the verify/refresh execution mechanism is unchanged. A repo initialized before the baseline existed gets a one-time "policy baseline recorded" notice and an auto-baseline instead of a warning storm. After reviewing an intentional edit, run `ai-task policy sync` to re-baseline (it re-baselines even when it reports "Policy already in sync."). Residual: the baseline catches agent/PR drift, not a malicious operator — whoever can edit the policy can also rewrite `policy-hashes.json`.

Use after upgrading the `ai-task` script or when run logs show a limit but the attempt record has `limited: false` (stale `limit_patterns` in local policy).

`ai-task watch <run-id>` tails run logs and prints an **activity** line (`silent Nm`, stall threshold). Use `--follow` to stream until Ctrl+C.

`ai-task note` stores messages in `inbox.jsonl` but does **not** inject them into a running process.

Run `ai-task self-test` to check supervision. In a linked checkout without a local
`.ai-task` and without evidence of a coordinator, this command verifies the Git
links and runs only the built-in checks. It leaves both checkouts untouched.
An existing primary state or lifecycle marker still triggers project validation.
Legacy projects retain backend and quota checks. Writes still require a coordinator.

## Claude quota reserve

`ai-task` can read Claude Code subscription quota snapshots so a headless wave keeps a small budget for teamlead/control turns and warns before it runs the window dry. This is **best-effort**: with no fresh quota source, limit-pattern detection and `[cooldown]` keep working and status reports quota as `unavailable`. For headless dispatch, `plan --bulk` and `run` first try `quota refresh` when the snapshot is missing or stale. Quota supervision is **runtime routing only**; it never plans or reasons about the work itself.

Two rolling windows are tracked: **`five_hour`** (rolling 5-hour) and **`seven_day`** (rolling weekly). For each window the **reserve stop line** is `used == 100 - reserve_percentage` (default reserve 5 → stop at 95% used).

```bash
ai-task quota status          # human summary: windows, used %, reset, stop line, freshness
ai-task quota status --json   # machine-readable; reports unavailable without contacting any service
ai-task quota doctor          # FIRST STEP when waves hit limits: explain why admission control did or did not gate
ai-task quota refresh         # actively refresh snapshot from configured headless live sources
ai-task quota probe           # authorized live lookup from a v2 project
```

### `quota doctor`: first step when waves hit limits

Quota supervision can be **silently inert**: a policy created before quota supervision existed has no `[quota]` section (so `enabled` defaults to false), or the snapshot is missing/stale while headless refresh keeps failing — in both cases dispatch is documented fail-open and a wave runs to 100% of the window with no pause. When that happens (or before a long unattended batch), run `ai-task quota doctor` **first** — it is the one-command diagnosis, no code archaeology needed:

```bash
ai-task quota doctor          # pass/fail per check, each with a one-line why
ai-task quota doctor --json   # machine-readable report (checks[], gating[], blind)
```

It reports, with pass/fail and a one-line why per item: the `[quota]` section present and enabled (when the section is absent it tells you to run `ai-task policy sync`, which adds the missing keys); statusLine wiring (repo helper vendored at `.ai-task/scripts/ai-task-quota-statusline.py` plus a dispatcher reachable on PATH or via an existing settings `statusLine` command); snapshot path, freshness, and age vs `max_snapshot_age_seconds`; the last headless refresh attempt result and source; active reservations vs current window headroom; and the effective stop line with a **dry reservation view** showing what would gate right now for Size S/M/L/unknown (`reservation_decision` without reserving anything). Doctor is read-only — it never shells out to refresh sources and never mutates state.

**Exit code:** non-zero only when supervision is **enabled but blind** — enabled in policy, no fresh source, and headless refresh unavailable (disabled, unconfigured, or its last attempt failed). A policy with quota intentionally disabled exits 0 with the failing `policy` check explaining why nothing gates.

In a working v2 primary Git project with worktrees, `quota status --json` returns the local snapshot assessment. Key fields: `enabled`, `available`, `source`, `source_fresh`, `age_seconds`, `reserve_percentage`, `stop_line_percentage`, `near_limit`, `at_or_over_stop`, and a `windows[]` list (`window`, `used_percentage`, `remaining_before_stop`, `stop_line_percentage`, `near_limit`, `at_or_over_stop`, `resets_at`, `captured_at`). When unavailable it sets `available: false` and a `reason`.

For preflight, read `ai-task quota status --json`. The detailed project command `ai-task status --json --current-attempt` also carries a compact `quota` object. Bare `ai-task status --json` omits it.

### Live quota probe

Only run `ai-task quota probe --json` with permission to access the live Claude account, from an initialized ordinary v2 primary Git checkout with worktrees. The command can consult local credentials, query the usage service and inspect CLI login state. It enters the worker path and does not replace the statusLine snapshot. An uninitialized project refuses it. For offline inspection use `quota status --json`.

### Login expiry of the headless Claude

A headless worker whose claude.ai sign-in has lapsed fails with "Not logged in" or "account on hold", while the interactive app on the same machine keeps working. Since Claude Code 2.1.318 the CLI reports when the stored sign-in ends: `loginExpiresAt` in `claude auth status --json` and `credential_expires_at` in the result of `claude -p --output-format json`. Claude Code itself warns on stderr only 10 days ahead and only in text output, which nobody reads on a worker host.

`quota doctor` and `quota probe` ask the local CLI for that date and print it. Doctor adds a `login` check, and probe prints a `Login:` line, also when the quota read itself fails. Both run `claude --version`, then `claude auth status --json`, with the command and env of `[backends.claude]`, so a worker's `CLAUDE_CONFIG_DIR` set there is the one asked. The `login` check fails, and probe prefixes the line with `WARNING:`, in three cases: the CLI on this host is not logged in, the sign-in has already ended, or fewer than `[quota] login_expiry_warn_days` days are left (default 14). The fix is `claude auth login` as the user the workers run as.

The interactive CLI in a terminal and the headless workers can be logged in separately. Doctor reports the login of whichever CLI and config directory it runs with, so run it as the worker user, or set the worker's `CLAUDE_CONFIG_DIR` in `[backends.claude.env]`.

On Claude Code older than 2.1.318 the field does not exist. The check then passes with `expiry unknown, Claude Code < 2.1.318 (found <version>)` and never calls `claude auth status`. A missing `claude` binary or an API key login also pass with an "expiry unknown" reason. `--json` carries the same report under `login` (`known`, `ok`, `warn`, `logged_in`, `expires_at`, `days_left`, `threshold_days`, `cli_version`, `reason`). The test suite sets `AI_TASK_CLAUDE_LOGIN_CHECK=0` so tests never run the developer's real CLI; that variable skips the check anywhere it is set.

### Official source: the statusLine snapshot

The preferred (and only auto-read) source is a JSON **snapshot file written by a Claude Code `statusLine` helper**. `ai-task` reads it from `[quota] snapshot_path` (default `.ai-task/quota-snapshot.json`, relative to the repo root; absolute paths are honored). Each window needs `used_percentage`, and should carry `resets_at` and `captured_at`. Both shapes are accepted:

```json
{
  "captured_at": "2026-06-08T18:30:00Z",
  "five_hour": { "used_percentage": 92, "resets_at": "2026-06-08T21:00:00Z" },
  "seven_day": { "used_percentage": 50, "resets_at": "2026-06-13T00:00:00Z" }
}
```

…or wrapped under a `windows` key (`{"captured_at": "...", "windows": {"five_hour": {...}, "seven_day": {...}}}`). A top-level `captured_at` is inherited by windows that omit their own. Friendly window aliases are normalized (`5h`/`hourly` → `five_hour`, `7d`/`weekly`/`week` → `seven_day`).

**Set up statusLine wiring.** Claude Code `statusLine` is a standard Claude Code setting. The `.ai-task/quota-snapshot.json` file is the ai-sdlc-local-kit contract. `ai-task init` vendors the repo-local helper to `.ai-task/scripts/ai-task-quota-statusline.py`, but it does not edit external settings.

Start with mode selection (default command explains both options):

```bash
ai-task quota setup-statusline
```

Recommended path for global settings (`~/.claude/settings.json` or `~/.cursor/cli-config.json`):

```bash
ai-task quota setup-statusline --global
```

`--global` prints a repo-agnostic snippet that calls `ai-task-quota-statusline-dispatch.py` (no repo path, no `.ai-task/...`, no `--repo`). Install the dispatcher on PATH first, for example:

```bash
mkdir -p "$HOME/.local/bin"
ln -sf "/path/to/ai-sdlc-local-kit/scripts/ai-task-quota-statusline-dispatch.py" "$HOME/.local/bin/ai-task-quota-statusline-dispatch.py"
chmod +x "$HOME/.local/bin/ai-task-quota-statusline-dispatch.py"
```

Project-local override for one repo only:

```bash
ai-task quota setup-statusline --project
```

`--project` prints the repo-specific helper command (`.ai-task/scripts/ai-task-quota-statusline.py --repo <repo>`). Use it only in project-local settings, never in global settings.

After installing either snippet, let Claude Code render the status line once in the target repo, then validate from that repo:

```bash
ai-task quota setup-statusline --check
```

The check reports the project helper and snapshot freshness. If the project helper is missing, inspect the installation and the configured dispatcher. Repeating init cannot repair it. To verify a global dispatcher separately, check its configured command and confirm that a render updates the intended project snapshot.

**Verify without a delivery run.** After installing the helper (and triggering Claude Code at least once so the file exists), run `ai-task quota status` — it should print `available` with both windows. `ai-task quota status --json` confirms `source_fresh: true` and a small `age_seconds`. No run, plan, or backend launch is needed to verify the source.

### Headless refresh

Interactive statusLine rendering is not enough for long detached waves: while `run` and `wait-runs` are working headlessly, the statusLine may not re-render and the snapshot can age past `[quota] max_snapshot_age_seconds`. `ai-task quota refresh` is the headless complement. It tries configured live-source commands, normalizes their JSON into the same `.ai-task/quota-snapshot.json` contract, and writes the file atomically.

```bash
ai-task quota refresh
ai-task quota refresh --json
ai-task quota refresh --force
```

`quota status` stays read-only and never shells out. `quota refresh` may use configured live sources. By default it first uses the built-in `claude_oauth` source: it reads the existing Claude Code OAuth credential from a logged-in Claude Code CLI/Desktop setup (environment, Claude credentials file, or macOS Keychain) and calls Claude Code's OAuth usage endpoint for 5-hour and 7-day percentages. It does **not** use or require an Anthropic API key. It then tries `ccquota --json` if that command is on PATH. A source can also return the same window shapes accepted by the statusLine helper, including a `rate_limits` wrapper. If no live source is reachable, refresh is a no-op with a stated reason, and the last reason is surfaced in `quota.reason` in `status --json --current-attempt` as `headless refresh unavailable`.

**HTTP 401/403 from the OAuth usage endpoint:** the cached OAuth token in the credentials file/keychain has expired, and only the Claude Code app itself can mint a fresh one — no headless command can recover. Refresh marks the `claude_oauth` attempt failed with the actionable reason `OAuth token expired/unauthorized — open Claude Code to refresh it` (plus an `unauthorized: true` flag in the attempt and refresh state) and falls through to the next configured source (`ccquota` etc.) instead of aborting. `quota probe` prints the same reason (and still exits non-zero when no source succeeds), and `quota doctor`'s refresh check shows the open-the-app hint for this case instead of the endpoint-unreachable wording. A 429 keeps the generic `returned HTTP 429` retry-later wording — that is rate limiting, not a stale token.

Dispatch behavior:

- `run` checks quota freshness before Claude admission control and refreshes when the snapshot is missing or stale.
- A plain `plan --bulk` can refresh quota for selected tasks with a quota-gated backend and stop at the reserve limit. The v2 JSON preview rejects `--bulk`.
- If refresh is impossible, dispatch degrades to the existing quota-blind path and records the `quota_blind_dispatch` choice with the reason when decision auto-logging is enabled.
- A successful refresh that shows the window at/over the stop line prevents Claude from launching; existing fallback/wait behavior still applies.

Set `AI_TASK_CLAUDE_OAUTH_USAGE=0` to disable the built-in `claude_oauth` usage source. Other configured refresh sources can still run. For local inspection without a live lookup use `ai-task quota status --json`.

### Freshness and fallbacks

- **Freshness:** a snapshot older than `[quota] max_snapshot_age_seconds` (default 900s) is treated as **stale → unavailable**, so admission cannot use it to reserve quota. A Claude limit message during `run --wait` can still supply a reset time. Set `0` to disable the age gate. Stale windows are still echoed in `quota status` and the compact `status --json --current-attempt` object for visibility, with `available: false`.
- **Headless live sources:** `quota status` never invokes external services; it reports the current snapshot only. `quota refresh` and dispatch refresh may use `[quota] refresh_sources` (default: built-in `claude_oauth`, then `ccquota --json`) to re-actualize the snapshot before admission control. Legacy policies with `["ccusage", "ccquota"]` are treated as `["claude_oauth", "ccquota", "ccusage"]` at runtime because `ccusage blocks` reports local token blocks, not official subscription quota percentages.
- **Unavailable behavior:** disabled policy (`[quota] enabled = false`), missing file, unreadable JSON, no valid windows, or a stale snapshot all yield `available: false` with a `reason`. In every case current limit/cooldown supervision is unaffected. `ai-task self-test` warns when `[quota]` is enabled but the source is unavailable, because that means admission control cannot reserve budget.

### `[quota]` policy

Defaults (added by `default_policy()`; `ai-task policy sync` adds any missing key while keeping your overrides):

| Key | Default | Meaning |
|-----|---------|---------|
| `enabled` | `true` | Master switch for quota supervision. |
| `reserve_percentage` | `5` | Headroom never spent by routine dispatch (stop line = `100 - reserve`). |
| `near_limit_start_threshold_percentage` | `85` | Used % at/above which plain `status` warns. |
| `resume_margin_seconds` | `60` | Extra wait after a window resets before treating it usable (added to `resume_after`). |
| `resume_max_attempts` | `3` | Auto-resume retry budget for `wait-runs --resume-on-quota`. `0` disables auto-resume. |
| `resume_max_wait_seconds` | `691200` | Hard wall-clock cap (8 days, covering a full `seven_day` reset) on budget-free re-arming, measured from the first quota pause. Past the cap auto-resume stops and the run stays `waiting_quota`. `0` disables the cap. |
| `max_snapshot_age_seconds` | `900` | Snapshot older than this is stale/unavailable (`0` disables). |
| `refresh_enabled` | `true` | Allow `quota refresh` to run configured headless live-source commands. |
| `refresh_on_dispatch` | `true` | Let `run` and `plan --bulk` refresh stale/missing quota before admission control. |
| `refresh_at_finalize` | `false` | Refresh a stale source when a **detached** run finalizes, before its completion telemetry takes the post snapshot. Opt-in: one live-source call per finished run; it never blocks work. Turn it on for a calibration window so detached waves yield high-confidence deltas. |
| `refresh_timeout_seconds` | `10` | Per-source timeout for headless quota refresh commands. |
| `refresh_sources` | `["claude_oauth", "ccquota"]` | Live sources tried by `quota refresh`; `claude_oauth` is built in and uses existing Claude Code OAuth credentials, `ccquota` maps to `ccquota --json`, and custom strings are split as shell-like command lines. |
| `login_expiry_warn_days` | `14` | `quota doctor` fails its `login` check and `quota probe` prints a warning when the headless claude.ai sign-in ends in fewer days than this, on Claude Code 2.1.318 or newer. |
| `calibration_min_samples` | `100` | Minimum **high-confidence** telemetry samples before `quota calibrate --apply` will rewrite `[quota.reservations]`. `stats` and `calibrate --dry-run` work with any data; only **apply** is gated. |
| `calibration_floor_percentage` | `3` | Calibration never recommends a reservation below this percent, so a few tiny-delta samples cannot drive the reserved budget toward zero. |
| `snapshot_path` | `.ai-task/quota-snapshot.json` | statusLine snapshot location (repo-relative or absolute). |
| `[quota.reservations] s_percentage` | `5` | Pessimistic reservation for `Size: S`. |
| `[quota.reservations] m_percentage` | `8` | Pessimistic reservation for `Size: M`. |
| `[quota.reservations] l_percentage` | `10` | Pessimistic reservation for `Size: L`. |
| `[quota.reservations] unknown_percentage` | `5` | Reservation when `Size:` is missing/unrecognized. |

Reservation percentages are **estimates (pessimistic upper bounds), not exact cost prediction**; observed telemetry can recommend new values via **`ai-task quota calibrate`** (advisory; see «Reservation calibration» below). Quota supervision sources snapshots, reports status, and exposes the reserve stop line; the admission control consumes these reservations (below).

### Quota admission control

Before a **Claude-backed `run`** launches, `ai-task` reserves the pessimistic `[quota.reservations]` percentage for the task's `Size:` so parallel runs cannot overbook the same budget:

- **Which backends are Claude-backed.** A backend is gated when its table says `quota_pool = "claude"`. The backend named `claude` has that pool by default, so a local policy written before the field keeps its supervision. Any other backend whose `command` runs `claude` (a cheaper tier, a wrapper path such as `/opt/bin/claude`) must declare `quota_pool = "claude"`, or `quota_pool = "none"` when it bills a separate pool such as an API key. Without the field the policy is refused at load with a line naming the backend, because a second backend on the same subscription would otherwise take no reservation and ignore the stop line. `cursor_*`, `codex` and `devin` declare nothing and stay ungated.
- **Effective budget** = the *minimum* room before the reserve stop line across fresh windows (`(100 - reserve) - used`), after subtracting already-active reservations. The tightest window binds.
- **Atomic acquire/release.** The reservation is written to `.ai-task/state.json` under the existing **state lock** (the same lock `save_state` uses — no second locking mechanism), so two concurrent `ai-task run` processes re-read the latest reservations and cannot both consume the same remaining budget. The reservation is **released** on success, failure, stop, limit-fallback, and stale-run cleanup; a **`--dry-run` never reserves**.
- **Visibility.** Active reservations appear in `status --json --current-attempt` under `quota_reservations` (keyed by run id: `task_id`, `size`, `backend`, `percentage`) and in `summary.quota_reserved_task_ids`.
- **Routing explanation.** When available, the `routing` block in `status --json --current-attempt` reports `quota_reserved`, `quota_required`, `quota_available`, and `quota_blocked_reason` for the next eligible task.
- **Blocked vs fallback.** If the reservation would exceed budget, Claude does not launch. When `routing.limit_fallback_order` offers a non-Claude backend (Cursor uses a separate pool and is **not** quota-gated), the run can be **selected** onto that fallback — exactly as on a rate limit; Cursor fallback behavior is otherwise unchanged. Without an available fallback, an eligible headless run can enter `waiting_quota` if a reset time is available and retries are enabled. Otherwise the admission block yields `quota_blocked`. Wait for the window to reset, raise the budget, or configure `limit_fallback_order`.
- **Reservations require a fresh source.** With quota disabled or no fresh snapshot, admission control reserves nothing. Limit detection and cooldowns still apply. A waited Claude attempt can supply a reset time in its limit message.

Operator rules for quota at W3 (preflight, sizing the sub-wave to reservations, wait/fallback/smaller sub-wave reporting, «a quota-blocked Claude task is not failed work») are normative in `skills/ai-task-teamlead/reference-operations.md` → W3 quota-aware dispatch; [`docs/ai-task-delivery-waves.md`](ai-task-delivery-waves.md) keeps only the command cheat-sheet.

### `waiting_quota` + auto-resume after reset

Claude admission blocks and usage limits can lead to a recoverable wait. In-session runs never enter automatic headless recovery. For a detached worker that has already started, check the actual final status. The message-based recovery below applies to `run --wait`.

- **`waiting_quota` status.** When a reset time is derivable — the **latest** `resets_at` among quota-snapshot windows at/over the stop line (all blocked windows must clear before a resume can succeed), or **parsed from the limit text** (e.g. "try again in 2h 30m") after a waited Claude run exhausts its alternatives, even without a snapshot — and auto-resume is enabled (`resume_max_attempts > 0`), the run is set to **`waiting_quota`** instead of terminal `quota_blocked`/`failed`. It records **`resume_after`** (reset/parsed time **+ `resume_margin_seconds`**), **`quota_window`**, and a clear **`status_note`**, surfaced in both `status --json --current-attempt` (per-run `resume_after` / `quota_window` / `resume_attempts_remaining`) and plain `status`.
- **Lease + worktree are kept.** A `waiting_quota` run **retains its task lease** (so resume reuses it — no duplicate lease) and its worktree (so the same packet re-runs in the same tree). Its quota **reservation is released** while it waits, freeing budget for other runs.
- **Resume receipt.** Before any re-launch, the run record stores a compact receipt (`resume_receipts`). The log can show a summary. Read the receipt for the task in flight, why it paused, whether files changed in the worktree, how many auto-resume attempts remain, and why another Claude attempt is justified.
- **`wait-runs --resume-on-quota`.** Enable this only for authorized unattended work. By default `waiting_quota` does not keep a wait open. With the flag and remaining retries, the helper can wait until `resume_after`, check recovery and relaunch the same packet in the same worktree. A new limit can defer another attempt. Exhausted retries leave `waiting_quota` inactive for this wait. Inspect the returned statuses even on a successful wait. The wait loop checks its deadline between passes. A provider probe or relaunched attempt can outlast the requested timeout.
- **Re-derive on wake — budget-free re-arm.** On each wake the resume time is **re-derived from a fresh snapshot** (refreshing a stale one via the headless refresh path) **before** any retry attempt is consumed. If some window is still at/over the stop line with a later reset, the run **re-arms** `resume_after`/`quota_window` to the newly derived target **without decrementing the budget** — a `five_hour` reset can no longer burn attempts while `seven_day` is the real blocker. Re-arming is bounded by the hard **`resume_max_wait_seconds`** wall clock measured from the first quota pause (`first_paused_at` on the run record); past the cap the budget is closed (`resume_attempts_remaining` → 0, same shape as budget exhaustion so `wait-runs` stops waking the run) and the run stays `waiting_quota` with a clear note.
- **Retry budget — no infinite loops.** Each launched probe/re-launch consumes at most one attempt; after `resume_max_attempts` the run stays `waiting_quota` with a budget-exhausted note and is no longer treated as active, so the loop cannot wake/retry forever if Claude stays limited. A **failed probe re-arms** the next wake from the Claude cooldown rather than retrying immediately.
- **No reset time or no retries.** Without a usable reset time, or with `resume_max_attempts = 0`, an admission block without a fallback remains `quota_blocked`. A detected usage limit still sets a backend cooldown. A missing snapshot alone does not rule out `waiting_quota` for a waited Claude run.

### Quota telemetry

Use observed quota samples to calibrate the initial `[quota.reservations]` estimates. With quota enabled, the recorder tries to append a JSON object with `schema_version` for a quota-gated Claude run. A run can finish without a sample. The default `[quota] telemetry_path` is `.ai-task/quota-telemetry.jsonl`. Keep telemetry outside version control and check Git exclusions for the configured path before committing. A capped diff summary can reveal file names. Review samples before sharing them.

**What a sample records:** `run_id`, `task_id`, `size`, `backend`, `model`, `reservation_percentage`, `quota_reserved`, the **pre-launch** (`pre_quota`) and **post-finish** (`post_quota`) quota snapshots (window usage only), `elapsed_seconds`, `exit_status`, `exit_code`, retry/limit signals (`limited`, `stalled`, `attempts`, `blocked_reason`), a redacted `diffstat` summary, and the wave fields `sample_kind` + `confidence` + `partial`.

**Which samples calibration uses, and why parallel ones are treated carefully:**

- **High-confidence single-run samples** (`sample_kind: single`, `confidence: high`, `partial: false`) are the ones meant for estimating the observed quota delta by `Size:`. They carry both a pre- and a post-launch quota snapshot from a run that had **no concurrent Claude run**, so the change in window usage is attributable to that one task. These are the samples a calibrator should trust for p80/p95 reservation recommendations.
- **Parallel/wave samples are flagged `confidence: low`.** When a run launches while any other run is already holding a quota reservation or running on a quota-gated backend, the windows are moving because of **several tasks at once** and there is **no per-run usage metadata** to attribute spend to one task. The pre/post delta for such a sample reflects the whole wave, not the task, so it would bias a per-`Size:` estimate. These samples are kept (they are still useful for wave-level totals) but must be **excluded from high-confidence per-task delta math** unless reliable per-run attribution becomes available.
- **Partial samples are flagged `confidence: low` too.** Telemetry is **never required for delivery**: if there is no fresh quota source the snapshots degrade to `available: false`, if the diffstat cannot be collected it degrades to `available: false`, and a `quota_blocked` run (which never launched Claude) has no post snapshot. Any sample missing its pre- or post-snapshot is marked `partial: true` so the calibrator can drop it from delta estimates. A telemetry write failure is swallowed — it can never break or fail a run.

**Completion samples.** A foreground worker can record its post-run reading on exit. A detached launch may have only a partial `launched` sample until an active supervisor reconciles the run. Use `wait-runs` for supervision. Merely reading status cannot finalize a sample. Prefer the completion row for a given run ID. A missing or stale reading leaves the estimate partial.

**Refreshing the source at finalize (opt-in).** The completion sample above is only high-confidence when the quota source is fresh at finalize; on a long detached wave the statusLine snapshot has often gone stale by then, so the sample degrades to `partial` and calibration ignores it. On long detached waves this can leave zero high-confidence samples, so `quota calibrate --apply` stays out of reach. Set **`[quota] refresh_at_finalize = true`** to let the detached finalize path refresh the source once (via the same `refresh_sources`) before taking the post snapshot. It is **off by default** because it costs one live-source call per finished run; it can never block work, since the run is already over. Turn it on for a calibration window, watch the high-confidence count climb in `quota status`, then decide whether to leave it on. When the refresh fails, behavior is unchanged: the sample stays `partial` with the reason carried by `post_quota` - nothing is fabricated. Foreground runs are unaffected.

**Visibility.** Both `status --json --current-attempt` (under `quota_telemetry`) and `quota status --json` (under `telemetry`) expose the recent **sample count**, the **last sample time** (`last_sample_at`), and the recent high-vs-low confidence split, so an operator can see whether usable calibration data is accumulating. Plain `ai-task quota status` prints a one-line `Telemetry:` summary.

**Pooling telemetry across repos.** A solo operator running several repos rarely accumulates `calibration_min_samples` (default 100) high-confidence samples in any single repo. `[quota] telemetry_path` mirrors `snapshot_path` semantics: the relative default (`.ai-task/quota-telemetry.jsonl`) keeps per-repo isolation, while an **absolute path** (`~` expanded) is honored as-is — point several repos at one shared file and `quota calibrate` reads the merged samples. Every sample carries `repo_id` (the repo's `project_id`, falling back to the directory name) so pooled data stays attributable; the field is additive, `schema_version` stays 1, and readers tolerate its absence in older samples. Cheap interim before pooling: once `calibrate --dry-run` estimates stabilize, lower `calibration_min_samples` per repo.

### Reservation calibration

Once telemetry has accumulated, `ai-task` can **recommend** `[quota.reservations]` values from the observed quota deltas — but it is **advisory only and never auto-applies**. The hand-picked defaults (`S=5`, `M=8`, `L=10`, unknown=`5`) stay in force until an operator explicitly applies a change.

```bash
ai-task quota stats                 # sample counts, p50/p80/p95 by Size:, current vs recommended
ai-task quota stats --json          # machine-readable; same data plus by backend/model
ai-task quota calibrate --dry-run   # print the [quota.reservations] patch it would suggest (default)
ai-task quota calibrate --apply     # write the patch (refused below the sample minimum; backs up first)
```

- **What it computes.** For each backlog `Size:` (and, in `stats`, each backend/model) it takes the per-sample observed delta — the **largest non-negative `used_percentage` increase** across the windows a sample saw between its pre- and post-quota snapshots — and reports **p50 / p80 / p95**. The recommendation is **conservative: p95 rounded up** to a whole percent, with a **small floor** (`[quota] calibration_floor_percentage`, default 3) so a handful of tiny-delta samples cannot drive the reserved budget toward zero.
- **Only high-confidence samples by default.** `single`/`confidence: high`/non-`partial` samples (one task, no concurrent Claude run, both snapshots present) are the only ones that feed percentiles and recommendations. Low-confidence (parallel/wave) and partial samples are **counted in the confidence buckets but excluded from the math**, because they have no reliable per-task attribution. `stats --include-low-confidence` folds them in explicitly (less trustworthy) — never the default, and never used by `calibrate --apply`.
- **Sample-count guard.** `calibrate --apply` is **refused** when high-confidence samples are below `[quota] calibration_min_samples` (default **100**). `stats` and `calibrate --dry-run` work with any amount of data so you can watch the estimate form; a smaller **per-size display floor** (10 samples) only flags a size's recommendation as `(low n)` in `stats`/dry-run output — it does not gate apply, which is governed solely by the total minimum.
- **Apply is safe and reversible.** `--apply` first copies the policy to **`<policy>.toml.bak`** (the same backup-then-edit path `policy sync` uses), then updates only the reservation keys whose recommended value differs from the current one. It writes them into the existing file text, so only those lines change and every comment stays; a reservation key missing from the file is added with the template's comment. When an edit has no safe place (for example reservations written as an inline table), it rewrites the policy from the data as before and says so. A run that does not change any value reports "nothing to apply". Revert by restoring the backup.
- **Advisory, not proof.** Calibration summarizes what *recent* runs spent; it is **not a guarantee** and **must not be treated as proof after one unusual batch** (an outage, a giant refactor wave, or a stretch of trivial tasks can all skew a thin sample). Review the per-size sample counts before applying, and prefer keeping the pessimistic defaults when in doubt — overbooking the window is worse than reserving a little too much.

## Review, cleanup, and prune

### AI review (verify → review → verdict)

For a single ordinary worker, use the run ID as `RUN` and the full committed worker revision as `SHA`. Substitute those values before running the commands.

1. Dispatch the approved backend in the saved batch. For an in-session worker, `ai-task run OPEN-001 --run-id R1 --backend codex_subagent --no-provider-probes` prepares the packet, lease and checkout. Substitute a real task and fresh run ID. The host must start a separate worker, check its work and report its actual result through `worker-done`. For a detached worker, supervise it with `wait-runs`.
2. After a successful worker report, the teamlead inspects the full change and commits the delivery, including the required backlog and changelog updates, in the assigned worktree. Confirm the checkout is clean. Run `ai-task verify --run-id RUN` with the configured profile, then `ai-task review RUN`. Follow the **Task packet** link in `.ai-task/runs/RUN/review-packet.md` to the issued `packet.md`. Confirm **Worker HEAD** matches the verified SHA. Read the full diff in the worker checkout with `git diff --no-ext-diff --no-textconv --binary BASE SHA --`, substituting **Issued base** for `BASE`. The packet contains a summary.
3. Record `ai-task review-session RUN start review-1 --revision SHA` with the run ID and verified commit. Give the independent reviewer the issued requirements, full change, project rules and test evidence in a fresh context. Exclude implementation reasoning. The reviewer follows [ai-task-reviewer](../skills/ai-task-reviewer/SKILL.md) without writing files. When the reviewer returns, record `ai-task review-session RUN finish review-1`. The coordinator saves the findings with their IDs in `review-findings.md` in the run directory.

#### Repair a reviewed candidate in v2

The following examples cover a single ordinary run. Substitute the current run ID for RUN, the open task ID for TASK and the full commit ID for SHA. Invoke each command with `ai-task`.

- **Active worker**. Follow the existing worker with `status --json`. Hold edits and retries if the worker is active, waiting for quota or its status is uncertain. A note cannot steer a running process.
- **Current attempt**. After successful worker exit and independent review, preserve the findings and record `verdict RUN rework`. Never use `complete` on rejected work. If the run still owns the same worktree in `needs_review`, an authorized implementer can correct the candidate there. For example, fix the import and its test. The teamlead commits the repair in that worktree. Keep RUN and do not repeat `worker-done`.
- **New attempt**. To assign a reviewed repair separately after `verdict RUN rework`, confirm the worker has stopped. Check that the commit, local edits and findings are preserved. Send `note --task-id TASK --scope future "F-001 check batch import too"`, then `supersede RUN --reason "Retained the stopped worker's changes"`. Issue `run TASK --run-id R2 --backend codex_subagent --no-provider-probes` with a fresh ID. Start the in-session worker separately. The packet includes the latest `review-findings.md` and notes. Compare and transfer required edits explicitly. Keep the original tree intact. Report the new worker's actual result and use R2 as RUN after success. V2 rejects `--seed-from` and `verdict --retire-attempt`.

On a second return for the same cause, combine the findings. Check other paths that implement the same rule with failing and valid cases. For example, both importers must trim the ends of an ID and preserve interior spaces.

For either repair, list the affected code and tests with results. Keep valid unchanged coverage. Run configured Verify with `verify --run-id RUN` on the clean commit and check its SHA with `verify-receipt --run-id RUN --json`. Prepare `review RUN` and obtain a fresh independent review of the final SHA. Record `review-session RUN start review-2 --revision SHA` at dispatch with an unused session ID and `review-session RUN finish review-2` when the reviewer returns. Code or test changes invalidate the earlier approval evidence.

When all checks pass and findings are resolved, record `verdict RUN approve`. Integrate the reviewed revision, then use `complete RUN --accepted-commit SHA`. Use `release RUN local-only` only for an explicitly local delivery. For an integrated wave, follow the [shared checkpoint procedure](#independent-review-and-timing-through-the-accepted-commit).

**Stack routing:** registry in `skills/ai-task-reviewer/registry.json`, documented in **`docs/ai-task-review-registry.md`**.

| When | Stack source |
|------|----------------|
| `dor --json` | **Predictive** — repo markers + Task Context (`review_stack`, `review_skills_status`, `review_skills_missing`) |
| `review` | **Authoritative** — changed paths since issuance, staged and unstaged changes, untracked names and task context |

Extend the registry when `review_skills_missing` is true or product adds a DoR gap for an unknown stack.

A finished independent review of the verified revision is required for ordinary v2 approval. Record any follow-up decisions in the project journal.

**Index-snapshot preflight.** A project runner that builds its evidence snapshot from the Git index (`git write-tree`, an immutable index tree) can call the explicitly invoked `ai-task index-preflight --require <path> [--json]` to explain, before its expensive checks, why a declared path would be missing from that snapshot: untracked, intent-to-add, unmerged or removed index entries. The check is read-only, needs no `.ai-task`, and changes nothing for consumers that do not call it. Semantics, exit codes and limitations: [`docs/ai-task-verify.md`](ai-task-verify.md#index-snapshot-preflight-opt-in).

### Codex review pass

For an additional Codex pass, a repository can turn on `[review.codex] enabled = true` in its policy, and then `ai-task review <run-id>` also runs `codex exec review` on the run diff before it writes the packet. The switch is off by default because every pass spends Codex quota. `policy sync` keeps a local `enabled` value even with `--force`. For one call, `--codex` adds the pass and `--no-codex` skips it whatever the policy says.

| Key | Default | Meaning |
|-----|---------|---------|
| `enabled` | `false` | run the pass on every `ai-task review` |
| `sandbox` | `"read-only"` | Codex sandbox of the pass; a review writes nothing |
| `timeout_seconds` | `1200` | the pass stops after this many seconds and is recorded as `timeout` |

ai-task builds the command from the `[backends.codex]` argv recipe, so the pass runs the way a Codex worker does: `--ignore-user-config` and `--strict-config`, the same `project_doc_max_bytes` budget, the home hooks trust as `-c hooks.state` and trust for the run directory as `-c projects`. It does so whether or not the `codex` backend implements tasks in that repository, and a policy that still holds the empty `args` placeholder of a never-enabled codex backend gets the bundled recipe instead. Two parts differ: the sandbox comes from `[review.codex]`, and the final message carries no worker-done schema, because Codex renders its own review text. The pass needs codex-cli 0.131.0 or later, like the worker.

Managed v2 passes `--base` with the original **Issued base** SHA to `codex exec review`. Advancing the primary branch does not change this target. The CLI supplies the base even when the checkout has local edits or the committed diff is empty. Check the clean worker revision and inspect the full change before approval.

To override the optional pass, choose either `--codex-base BRANCH` for a comparison against that ref or `--codex-commit SHA` for one commit. A single commit may omit earlier work in the run. An override does not change the packet comparison or the revision required for approval.

Codex writes its review to `codex-review.md` in the run directory, its event log to `codex-review.jsonl` and its stderr to `codex-review-stderr.log`. ai-task parses the findings and writes them into `review-findings.md` between the markers `<!-- codex-review:start -->` and `<!-- codex-review:end -->`. Each finding gets the id `CX-NNN`, the line `- **Source:** codex`, the file path relative to the run cwd and a suggested severity from the Codex priority: P0 blocking, P1 major, P2 minor, P3 nit. A repeated pass replaces only that block. The coordinator keeps the block, checks for duplicates and assesses severity alongside the independent review. Only the teamlead records a verdict.

Check `codex_review` in the run record for the actual status (`ok`, `failed`, `timeout` or `skipped`), target and findings. An ordinary review packet reports the result at creation. The subprocess attempts to record its own session boundaries. Confirm the evidence covers the verified candidate and resolve any findings before approval. A failed pass can still leave a packet.

`ai-task review RUN --codex-only` refreshes the skills, findings block and
run record. It preserves the packet, queue, run status and verdict. In v2,
use it while the successful worker still needs review in its original checkout.

For a preview, `ai-task review RUN --dry-run` writes `review-skills.json`
and prints the resolution. It skips the Codex pass and packet creation.
Both modes bypass the normal pre-review Verify check. Approval still requires
successful configured verification and independent review of the same candidate.

For automation use `ai-task review RUN --codex-only --json`. Require exit
code 0 and `status` equal to `ok` for the requested `run_id` and `target`.
The pass needs a successful process and a readable, nonempty final message.
`findings` counts parsed comments. A positive count still means the pass ran.
Read the actual findings before deciding the verdict.

A recorded `failed`, `timeout` or `skipped` result returns 1 and sets
`findings` to JSON null. Treat missing JSON as failure too. Inspect
`review-findings.md` for the reason. This mode excludes `--dry-run`.
Without `--json`, even a failed pass can return 0 for compatibility.
Ordinary packet creation and the independent review requirements still apply.

### Historical cleanup and recovery records

The legacy cleanup, prune, retirement and seed commands below document how
to interpret pre-migration records. They are unavailable for ordinary v2
delivery. Use the [planned windows](#planning-storage-and-maintenance-windows)
and keep the original tree when transferring changes for rework.

<details>
<summary>Legacy worktree, capture and artifact records</summary>

> **Historical record. Do not execute these commands.** Ordinary v2 rejects cleanup, prune, retirement, seed, restore and capture-ref commands. Migration does not enable them.

**`cleanup`** is conservative. It records candidates and run metadata. It does not delete run logs automatically. Use `cleanup --remove-worktrees` after merged PRs to drop git worktrees for stale runs.

**Checkout removal and branch deletion are separate.** `cleanup --remove-worktrees` removes only inactive terminal checkouts (`done`, `failed`, `dry_run`, `backend_unusable`). Review and recovery checkouts stay in place. `complete` first marks a reviewed run done and applies the same removal guard; it refuses to complete a worktree run that is still active. The policy `remove_worktree_on_complete` enables this cleanup by default.

Before removal, the checkout must be on a named `ai-task/` branch whose ref exists and agrees with the recorded `worktree_branch`, when present. Detached HEAD, a missing or mismatched ref, a foreign branch and a live recorded process cause a visible refusal. Older records without a branch field use the actual checkout branch. These checks apply even with `--force`. A checkout whose index contains submodules is also retained: its outer branch records gitlink ids, which do not preserve the separate submodule object databases. Preserve those objects separately before removing such a checkout. Ordinary removal also keeps Git's native lock and removal checks; it does not pass Git `--force`.

In manual `cleanup --remove-worktrees`, uncommitted tracked changes and non-ignored untracked files keep a terminal checkout. A skipped checkout is printed as `warning: skipped worktree for <run-id>: <reason>` and recorded in the cleanup report. The existing explicit `--force` option can discard that work and delete an ahead branch; it is destructive and is never inferred from standing maintenance or default completion. Those paths preserve necessary work before native checkout release as described below.

A clean terminal checkout can be removed even when its branch has commits missing from the base. This includes a delivery cherry-picked under a different commit id. The named branch retains the original commits, so the tool needs no patch-equivalence check. Both commands report checkout removal separately from branch retention or deletion. An ahead branch, a branch whose ancestry cannot be determined, or a branch Git refuses to delete stays in `worktree_branch` for that run. A branch with no commits ahead is deleted with the existing safe Git ancestry check. Refs outside `ai-task/` are never deleted. `prune` only reports surviving refs before removing their records; it does not delete those refs.

**Standing terminal-checkout maintenance.** New and older policies permit `cleanup --maintain` unless `[cleanup] maintain_terminal_worktrees = false` or `remove_worktree_on_complete = false`. Explicit per-run `keep_worktree`, pins and pending acceptance remain protected. The command preserves raw files in every eligible checkout before native removal, including when Git reports the checkout clean. Nested package output, evidence, generated packets and other ignored results go into the restore record automatically. Git shares blobs with identical bytes across paths and runs. Set `[cleanup] keep_ignored` or the run's `keep_ignored` list to require a path, including one inside an otherwise excluded cache.

```text
ai-task cleanup --maintain --dry-run
ai-task cleanup --maintain --max-runs 1 --max-entries 10000 --max-seconds 10
ai-task cleanup --maintain --run-id <run-id> --max-entries 10000 --max-seconds 10
ai-task verdict <run-id> rework --retire-attempt
```

`verdict rework` alone still records its verdict without changing lifecycle state. The additive `--retire-attempt` explicitly closes an inactive, resolved `needs_review` attempt as `failed`, retaining its verdict, findings and worker output. Under the state lock it removes only that run's queue entry and own lease; conflicting leases, active workers, pins, pending acceptance and recovery receipts refuse retirement. Finish review/recovery before maintaining a checkout; a rework verdict by itself never overrides these protections.

Maintenance holds a separate nonblocking lock, so simultaneous calls report busy. It resumes persisted capture and removal progress before scanning recorded checkout owners. Protected, active, pending-review and inspection-blocked rows count as skipped scans. The `--max-runs` limit counts checkout owners attempted in one pass. A resumed checkpoint can complete validation and release in that same owner slot. Scanning has its own `--max-entries` bound and rotating cursor. A deferred actionable row is recorded for the next pass, so protected history cannot hide an interrupted capture or a newly terminal checkout. Each pass defaults to one attempted run, 10000 scanned entries or preservation steps and 10 seconds, with CLI bounds of 100 runs, 100000 entries and 30 seconds. Maintenance budgets 128 MiB per pass for reading raw files and checking distinct Git blobs. A larger single blob gets a fresh byte allowance for a streamed Git operation under the same time limit. The next pass can verify that blob separately. On reaching a capture budget, maintenance keeps the checkout and a checkpoint. The following ordinary pass starts after the yielded owner so that other candidates can progress before it resumes. The time bounds are cooperative. OS calls and termination of owned processes can take longer.

The compact `.ai-task/cleanup/worktree-maintenance.json` holds the scan cursor, latest outcome and each attempt's immutable restore-record mapping. The maintainer records the owner before capture and binds the exact published record to the maintenance attempt. Once the record, its three private preservation refs and the captured source identities validate, maintenance records `finalizing`, retires the temporary capture refs and SQLite checkpoint, then records `finalized` before native checkout removal. A crash or validation timeout before native removal leaves the persisted phase available to the next pass. On resumption, maintenance rechecks the live index and retained paths against the restore trees and checks ownership again before starting Git. A local proof receipt lets later passes reuse hashes for unchanged files from the same checkout and restore record. A final namespace check that reaches the entry limit reports the targeted `cleanup --maintain --run-id <run-id>` route with a higher `--max-entries`. Housekeeping also resumes older rows blocked with `preservation validation reached audit deadline`. Legacy `removed` rows with an owned checkpoint use the same validation and retirement path.

Each immutable restore record can occupy up to 8 MiB of JSON, including path lists and whitespace. The same limit applies when publishing, resuming maintenance, verifying objects, restoring a checkout and checking old records for retirement. After publication, maintenance checks the owner, compares the original bytes with any saved digest and verifies the three private refs and required Git objects before releasing the checkout. If an earlier pass blocked on a large record, inspect it with `ai-task cleanup --maintain --dry-run --run-id <run-id>` and use `--retry-run <run-id>` after resolving the reported barriers. Leave oversized or damaged records and their recovery data intact.

New resumable captures bind the checkpoint directory, SQLite database, index and exact numbered refs to the published record. Before retiring a checkpoint, maintenance reconstructs each batch tree from its recorded file rows and checks that every blob survives in the restore trees. A substituted directory or an extra ref blocks retirement. An older restore record can still restore files. If it lacks this binding, keep the remaining published checkpoint for inspection. Retrying cannot recreate the missing evidence.

The index, work and results refs must each point directly to the recorded commit. A symbolic ref to the same commit cannot serve as an independent copy. Maintenance checks the record and refs again just before starting Git to remove the checkout. Expiry of a registered duplicate also checks both versions and updates only the selected names in a single Git transaction without following aliases.

Published restore validation during standing maintenance hashes the exact base, index, work and retained-result objects. One Git query resolves the three commit parents, refs and tree IDs, and validation compares each identity with the record. A small per-run proof receipt binds verified object batches to the restore record and the local identities of its loose objects and pack storage. A repack or changed file invalidates that proof. The restore command and removal reconciliation validate the same object scope. Capture already verifies the retained source bytes, so its file identities can seed the final live-source check. Any changed identity causes a fresh comparison before release. Missing, corrupt and foreign objects retain the checkout. `pending` distinguishes the restore-object stage from capture and final source checks. For a large restore manifest, use the targeted maintenance command with a higher `--max-entries` or a longer supported pass.

Reports give scanned and skipped counts, resumed ids, retired checkpoints, pending actions and scan continuation separately. A `pending` entry means ordinary housekeeping can continue capture or validation, or perform the queued action. To select that run for the next bounded pass, use `cleanup --maintain --run-id <run-id>`. A blocked row requires inspection and an explicit `cleanup --maintain --retry-run <run-id>`. Maintenance retains the checkout if the record or refs change, a checkpoint has unknown files or multiple owners, or a symlink prevents ownership validation. Active, pinned, review and pending-acceptance owners remain protected. `storage audit` lists checkpoint paths and owners as eligible, protected, blocked or unknown until retirement finishes. A native removal receipt remains a separate barrier. Maintenance reconciles an absent checkout only after validating its restore record and refs, confirming the owned process has exited and checking that Git registration is absent. A partial checkout stays behind the receipt barrier. Reports separate removed checkouts, repaired metadata and reasons for retention. Checkout bytes remain unknown.

For a terminal run whose checkout was already released, use `ai-task cleanup --maintain --dry-run --run-id <run-id>` to inspect a retained capture. The creation and completed removal receipts must identify the same checkout. A validated restore record for that run can cover a capture with a different ID when the captured paths, modes, file versions and all pinned blobs are represented. Pending rows must also have a surviving path. For a candidate without a recorded refusal, run the same command without `--dry-run`. After repairing a recorded refusal, use `ai-task cleanup --maintain --retry-run <run-id>` to retry reconciliation, then run ordinary close housekeeping. If the checkout is still registered, the proof is ambiguous, or any data lacks a survivor, leave the capture in place and inspect the reported reason.

To upgrade a consumer, update the shared ai-sdlc-local-kit checkout that supplies its `ai-task` executable. From the consumer repository run `ai-task policy sync --dry-run`, review the result, then run `ai-task policy sync`. Existing false settings survive sync. Run `ai-task housekeeping --phase wave` to continue eligible attempts. For an old blocked row, inspect its recorded reason and receipts before `ai-task cleanup --maintain --retry-run <run-id>`. Setting either cleanup knob false stops automatic release and leaves previous records and private refs available. For manual preservation of one terminal checkout, use the following commands.

```text
ai-task cleanup --remove-worktrees --preserve-dirty --run-id <run-id>
ai-task worktree-restore .ai-task/preserved/<run-id>/<version>.json ../restored-attempt
```

After an explicit retry, maintenance checks the new restore record and its Git objects before considering an older interrupted capture. The old directory must contain only the original database. Its identity and numbered refs must match the evidence saved at interruption. The new restore trees must cover the old paths, modes and blobs. Older checkpoints without this evidence, extra files such as an index or partial record, changed versions and symbolic refs stay at the path listed under `retained`.

For a failed native removal, inspect its exact checkout with `ai-task cleanup --maintain --recover-removal <run-id> --dry-run`. Recovery requires an inactive terminal owner, a dead POSIX remover and process group, exact creation and removal evidence, and a validated immutable restore record. The report shows whether Git still registers the path. If it does, eligibility also requires the reciprocal local `.git` pointer, unchanged HEAD and index, matching remaining work and results, and no paused Git operation. Captured and current `keep_ignored` declarations apply. The report counts matching remaining and missing preserved paths. Omit `--dry-run` to make one bounded native attempt. If an otherwise valid inspection exhausts its entry or time allowance, repeat with supported limits up to 100000 entries and 30 seconds.

If Git already removed the registration, explicit recovery accepts only the same original directory with no other owner or registration for the path or branch. It can retain the exact root `.git` file when it points at that run's own missing absolute Git administration path. The directory may also contain one regular, non-executable and singly linked root `.DS_Store` of at most 1 MiB. For that file Git must confirm the ignore rule from the preserved checkout, and the file must be outside the tracked, saved and `keep_ignored` paths. A legacy creation receipt must still match the exact device and inode. An APFS identity uses the saved volume and directory proof bound to the failed removal. An unknown file, declared kept residue, symlink, restored administration or registration, or changed proof blocks recovery.

The original failure receipt and logs stay intact. Registered recovery records its own receipt and logs and rechecks checkout identity, paths, index and ownership immediately before starting Git. If Git removes the directory and registration before recording the result, the explicit command can reconcile the absence using the second receipt, joined remover and restore record. If that retry drops the registration and leaves eligible residue, targeted recovery binds both process receipts into a separate journal and keeps both sets of logs.

For an unregistered checkout, the explicit command journals the original directory and observed file evidence, then moves the whole directory into private `.ai-task/cleanup/native-removal-recovery/` evidence without another Git removal. The report gives that evidence path. A repeat can finish from the same journal after an interruption on either side of the move. Recovery rechecks the saved directory, receipts and restore refs before clearing state ownership. Reconciliation after a completed move reports `reconciled_absence`. Repeating a completed recovery reports `already_recovered`. Normal waves and `--retry-run` leave explicit recovery barriers in place and continue to other eligible owners. The branch and private restore refs remain available through `worktree-restore`.

### Rejected-candidate handoff into a fresh retry

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

A rework verdict sends its findings into the next packet, but findings alone do not carry the rejected attempt's unintegrated bytes. The seed handoff moves that candidate explicitly, using the same preservation record a terminal checkout gets before removal — no manual seed assembly:

```text
ai-task run TASK-001 --seed-from <rejected-run-id> --seed-base <intended-base-sha>
ai-task run TASK-001 --seed-from <rejected-run-id> --seed-base <sha> --seed-record <version>
ai-task seed <rejected-run-id> --into <run-id> --base <intended-base-sha>
```

`run --seed-from` creates the retry worktree and applies the candidate before the backend launches; the packet notes the provenance. `seed` applies the same handoff to a managed `.ai-task/worktrees/<run-id>` checkout of an in-session or pending run, and is also the explicit way to re-verify an already-seeded worktree. Both name the rejected source attempt and the intended base — the destination worktree `HEAD` must equal the declared base, so a caller cannot seed onto an unexpected main by accident.

The apply carries the candidate measured from the lineage merge-base of the recorded source base and the destination base: commits on the source branch, staged index entries, working bytes, new files, declared ignored results and binary content land on the destination's base. Which tracked paths the source actually changed comes from the record's `work_changed` list, captured under the source's own Git filters and index flags, so a clean CRLF checkout never looks changed. The bytes that land are always the raw preserved ones: CRLF endings, binary content and executable or symlink modes transfer byte-exact, never re-filtered through the destination's attributes. Intent-to-add flags are semantic index state, not working changes. A flag whose file still had bytes in the work tree becomes a separate planned write through the same guards; a flag whose file was already gone stays a ghost flag on an absent file. Ignored results cross only when the policy `keep_ignored` selection or the source run's own declaration covers them, and the source-side `ignored_results` classification in the record is what proves which results were ignored — undeclared ignored bytes (for example stray credential files captured for recoverability) stay inside the preservation record, are named in the receipt's `retained` list and remain recoverable through `worktree-restore`. A record written before those fields existed cannot prove the classification: one with results but no `ignored_results`, or with disagreeing index and work trees but no `work_changed`, refuses with an actionable message to re-preserve the run or recover it through `worktree-restore` instead of seeding. When main advanced on disjoint paths, the candidate lands on top of the newer base at whole-path granularity. When it touched the same paths, including a path that only carries an intent-to-add flag and bytes, the refusal names the conflicting files and nothing is overwritten — recreate the retry at the recorded base or resolve the overlap first.

The destination is proven owned before any write: the literal `.ai-task/worktrees/<run-id>` path with no symlinked component, shared Git storage, a registered non-main worktree on the expected run branch, an inactive worker, and a clean index and tree — porcelain plus hidden `skip-worktree`/`assume-valid` flags. A whole-plan preflight then validates every write and deletion target: symlinked or foreign ancestors, foreign bytes at targets, file/directory transitions and prefix conflicts all refuse precisely, so a failed seed never deletes outside or undeclared content. The source checkout is snapshotted through preservation before the handoff if no validated record exists, so its evidence stays recoverable through `worktree-restore` even though the checkout retires.

Each apply leaves an immutable `seed-handoff.json` receipt in the destination run directory with the source attempt, record, handoff base and tree provenance. A repeated `seed` re-derives the expected state and reports a verified no-op; a destination changed since the handoff, a different source or a moved base is a precise refusal. The mechanism refuses an active, `needs_review` or unresolved source, a foreign run or task, an already-accepted attempt, and a stale seed whose task already landed an accepted successor — a rejected candidate is never auto-applied after its result was integrated. Seeds never apply automatically, never touch the main index or another session's checkout, and transfer no credentials.

This is deliberately not `session-resume`: resume continues the same native session/workspace of a blocked run, while `--seed-from` starts a deliberately fresh attempt and worktree that begin from the candidate's content. Choose resume when the same native conversation should continue; choose the seed when a new isolated worker should repair the rejected bytes.

### Ownerless capture refs

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

An absent capture directory does not establish who produced its Git refs or make them disposable. `storage audit` lists their exact ref names, object identities and types under `capture_checkpoints`. Unknown ownership keeps the audit incomplete.

Run `ai-task storage capture-refs inspect --max-entries 10000 --max-seconds 3` for a read-only metadata report, or select one exact ref with `--ref <capture-ref>`. The report includes maintenance owners and phases, local checkpoint/database presence and matching preservation-record leads. A lead is evidence to inspect, never inferred producer ownership. Multiple owners, symlinks, unavailable metadata and exhausted bounds retain the data. The report prints no file contents. Ordinary housekeeping does not resolve ownerless refs.

Capture inspection, resolution and recovery use one snapshot of the canonical `.ai-task/state.json` for all ownership checks in each operation. The snapshot has its own 128 MiB limit. Other capture metadata, including validation of `packed-refs.new`, shares a separate 128 MiB allowance per pass. Git object verification has its own 128 MiB allowance. A retry can stream a full 128 MiB blob even after reading ownership evidence. All three checks share the command deadline and entry limit. The 4 MiB limit still applies to maintenance progress and resolution receipts. If inspection reports `complete: false`, keep the refs. Check the metadata and the entry and time limits, then retry with one exact `--ref`. Raising `--max-seconds` cannot increase the byte budget.

Before decoding ownership JSON, the reader counts opening braces, opening brackets and commas in 64 KiB blocks. It allows up to 2,000,000 of these bytes per document. For the canonical state and the maintenance scan it also applies a limit of 1,024 times `--max-entries`. This conservative check includes punctuation inside strings. It bounds the number of objects the decoder can allocate even in a small, densely packed file.

The reader checks the local file identity before and after the read and requires the exact byte count. The state must include its schema version, runs, review queue and leases. Active capture rows must name their checkpoint. Resolution reuses the checked snapshot during alternate ledger scans. It checks state identity, ownership, the checkpoint, the selected restore mapping and the planned receipt while Git holds the prepared ref locks. A symlink, concurrent replacement, incomplete read, malformed JSON or ambiguous owner keeps the ref in place. A matching preservation filename alone gives no authority to release it.

Use a POSIX host for explicit capture retirement and duplicate cleanup. These operations stop before commit if a Git `reference-transaction` hook is active. A prepared hook may already have run. Inspect any changes it made and leave the evidence intact. Recovery checks for active hooks at the start, before touching the interrupted transaction or its locks. Git skips non-executable hook files and ignores file hooks in repositories already configured with `core.hooksPath=/dev/null`. Git locks only the selected refs. Keep external writers away from state, progress and restore files while the command runs. Git and the filesystem do not share an atomic commit.

Two explicit operations are available after inspection.

- `ai-task storage capture-refs adopt --ref <capture-ref> --expect <object-id> --record <preservation-record> --yes` adopts the supplied immutable preservation evidence and retires this one temporary ref. Every captured raw blob must survive in that validated record's index, work or results trees. Its known inactive owner must pass existing review, lease, pin, pending and recovery protections. This records an operator-selected surviving copy, without claiming historical producer attribution.
- `ai-task storage capture-refs discard --ref <capture-ref> --expect <object-id> --reason <explicit-decision> --yes` records the operator's decision to give up this exact unknown recovery ref. The reason must contain 10..500 characters. Use it only after deciding that the recovery copy is no longer needed.

Both operations refuse a remaining checkpoint directory or recorded ownership lead, including multiple owners; use the existing maintenance/recovery path for those cases. They serialize with worktree maintenance and state writers, reject alternate-ledger ownership barriers, and compare the exact expected ref value. Adoption compares and reasserts the unchanged object identities of the three surviving immutable refs as direct refs in the same Git transaction as the deletion. Observed symbolic refs are refused. A last-moment symbolic alias to the same object is replaced only at the selected name, without following or changing its target. The tool deletes no Git object or unrelated ref. A receipt under `.ai-task/cleanup/capture-refs/` records the decision before deletion and resumes a crash on either side of it. A repeated matching operation is a no-op; a changed identity or decision requires inspection. `--max-entries` and `--max-seconds` bound both resolution commands; their defaults are 10000 entries and 10 seconds.

Inspection and resolution read only bounded local regular metadata files. A substituted file leaves its ownership unverified and retains the selected ref.

The command preserves ignored results by default. Repeat `--keep-ignored` to require a specific result or include an otherwise skipped path. Preservation skips ordinary ignored files named `.DS_Store` at any depth unless a keep declaration covers the file. A symlink with that name follows the normal ignored-result rules. Ignored `node_modules`, `.venv`, `venv`, `__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache` directories and `.ai-task/cache` are disposable. They are skipped even inside a declared parent unless explicitly requested. Tracked and non-ignored untracked files are retained.

Preservation requires the exact managed path `.ai-task/worktrees/<run-id>`, registration with this repository, an inactive terminal run and its named run branch. Active, review, recovery, locked, symlinked, foreign and submodule checkouts remain protected. Conflicts, nested repositories and unsupported file types cause a visible refusal. Intent-to-add entries are preserved with their real index flag and working bytes. This option cannot be combined with `--force` or `--dry-run`.

Before release and restoration, the CLI checks all three preservation refs against the record and verifies their Git objects. Unrelated files in the repository’s reference directory can remain in place. Each successful capture publishes an immutable mode-600 JSON record in a mode-700 run directory, plus three private refs under `refs/ai-task/preserved/<run-id>/<version>/` for the index, raw working files and retained untracked/ignored results. Their commits pin the base and required Git objects through garbage collection, sharing unchanged blobs rather than copying the source. They are outside `refs/heads`; keep these refs and records local, and exclude them from any mirror push. Preserved data uses the repository's local Git object store; it is not encrypted. Ordinary `prune` does not remove these records or refs.

**Cloud placeholders.** `local_storage.py` supplies the metadata-only guards `require_local_metadata`, `require_local_tree`, `require_local_git` and `require_local_worktree`, also exported by the facade. Every metadata check reads each ancestor again from the root down. For absolute POSIX paths the guard takes prefixes from the normalized path spelling, preserving a double slash at the root and any `..` component. It keeps no file status between checks. On Darwin, `SF_DATALESS` proves that contents are unavailable locally; no name or zero-length heuristic is used. Before preservation, checkout status/diff, restore JSON reads or Git validation, explicit cleanup inspects candidate checkout and Git storage metadata. A placeholder, foreign/indirect/alternate Git storage or incomplete inspection retains the original and reports blocked/unknown; unread contents are never called verified. Each tree walk allows at most 100000 metadata entries and three seconds, or the shorter audit deadline. Ignored rebuildable roots are checked but their dependency/cache bulk is not traversed; ancestor ignore files are checked before Git proves the exclusion. Tracked paths inside those roots still receive metadata checks before status can read them. This checks selected data, not a proof that every excluded descendant is local; native removal can still time out there. Those are cooperative limits between OS calls: a stalled metadata syscall is outside that bound. Other providers/platforms without this metadata are not certified by this guard; on platforms without the flag it adds no Git-layout restrictions or checkout scan. Ordinary status performs no such inventory.

There is no provider move/copy integration or automatic materialization. The source stays at its original path, so no new destination collision or partial-move recovery is introduced. Existing immutable version JSON maps local Git snapshots to private refs; retries retain every published version and restore still requires a new destination. Artifact inventory skips placeholder contents and returns incomplete lower bounds with a reason. Registered placeholder records/temporary files remain protected rather than being read or deleted.

Native checkout removal uses the creation process runner with a 30-second wait, process-group termination and a wait for the owned Git process. On macOS an interrupted live process receives bounded `lsof`/`sample` diagnostics before termination; diagnostics and termination may add up to about 17 seconds. Windows uses the same conservative hook/config restrictions as creation. A compact `.ai-task/runs/<run-id>/worktree-removal.json` maps the original checkout to the removal phase; a timeout, cancellation or partial failure blocks further native removal attempts. Inspect that receipt, removal logs, remaining source, Git registration/branch and any immutable restore versions before explicitly clearing the receipt for one retry. This does not certify already deleted unsaved files or join deliberately detached hook sessions. No recursive retry loop, Trash operation or sync preference change occurs.

Keep repositories, `.ai-task` artifacts and rebuildable caches outside synchronized storage. Apple documents that `.nosync` items are excluded from transfer but remain bound to their parent: deleting or evicting the synchronized parent can delete them too ([iCloud Design Guide](https://developer.apple.com/library/archive/documentation/General/Conceptual/iCloudDesignGuide/Chapters/iCloudFundametals.html)). The tool never renames a project, changes cloud settings or grants security access. Metadata mocks and disposable process tests establish refusal/join behavior only; they are not live iCloud evidence.

Keep the inactive checkout free of external writers while preserving it. The tool validates the restore record and its refs, checks the captured files against their sources, and rechecks ownership before removal. Failed writes, cancellation or changed files retain the source. Once immutable preservation validates, Git removal refusal no longer retains the disposable capture checkpoint; the published version remains available through garbage collection. An interrupted native removal leaves its own receipt for inspection. Unique commits keep their original branch independently.

Restore requires a new destination. It restores the original base, staged tree, intent-to-add entries and exact file bytes (including binary data, symlinks and executable modes), without clean/smudge or line-ending filters. The staged/unstaged split is retained; other index cache flags and filesystem timestamps are not. A failed restore leaves its partial destination for inspection; choose a new destination to retry. No existing destination is overwritten.

After inspecting a blocked standing-maintenance attempt, retry only that owner with `ai-task cleanup --maintain --retry-run <run-id>`. To prepare a review patch without changing the checkout's real index, copy the index to a temporary file, stage into that copy and diff it. The output patch stays outside the temporary index:

```text
temporary_index=$(mktemp)
cp "$(git rev-parse --git-path index)" "$temporary_index"
GIT_INDEX_FILE="$temporary_index" git add -A
GIT_INDEX_FILE="$temporary_index" git diff --cached --binary HEAD > ../attempt.patch
rm "$temporary_index"
```

**`prune`** removes disk and state for finished runs (`done`, `dry_run`; optional `--include-failed`). It deletes `.ai-task/runs/<run-id>/`, drops the run from `state.json`, and clears leases pointing at that run. Runs whose worktree **still exists** are skipped until you merge and run `complete --remove-worktree`.

`review_queue` contains each active or `needs_review` run at most once. `review` adds one entry; `complete`, `verdict rework --retire-attempt` and whole-run `prune` remove every entry for their run in the same atomic state update. A legacy missing, duplicate, `done`, `dry_run`, failed/retired or otherwise terminal entry is not review ownership and must not protect worktrees or artifacts.

Concurrent state saves merge queue changes by run ID. Completing one run preserves another writer's new review entry.

Clearing managed checkout ownership records a `cleared_ownership_fields` tombstone on the immutable run id. The three-way state merge preserves that tombstone even when a stale caller has no attached base snapshot, so a later unrelated state write cannot resurrect `worktree_path`. Additive fields from the late writer still merge normally. Whole-run prune removes the record and its tombstones together.

**A vanished worktree does not block prune.** The skip asks whether the directory is there, not merely whether the record names one. When `worktree_path` points at a directory that is gone - an operator's own `git worktree remove`, a deleted checkout, a moved repo - `prune` clears the stale `worktree_path` / `worktree_branch` fields, reports the run under "Cleared stale worktree_path", and lets the record through. Without that check a record could never be pruned again by any supported command.

```text
ai-task prune --dry-run
ai-task prune --older-than 7d --yes
ai-task prune --keep-last 3 --yes
ai-task prune --run-id <run-id> --yes
ai-task prune --older-than 30d --cleanup-reports --yes
```

Destructive prune requires `--yes`. Preview with `--dry-run` first.

### Interrupted native capture transactions

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

On Git's files ref backend on POSIX, ordinary maintenance of a still-owned checkout journals the exact capture refs and empty loose lock identities after native Git acknowledges transaction preparation. It also records Git's companion `packed-refs.lock` and the identity and bytes digest of `packed-refs.new` when present. The supported layout uses a direct, regular packed-refs store. A local proof deadline during the prepared pause closes Git's input and aborts before commit. After Git confirms a clean ordinary abort, the next maintenance pass checks for the same refs and absent locks before resuming. The receipt binds the checkout, owning run, immutable restore record, expected ref values and native PID. Before committing ordinary retirement, a private protection ref pins the exact original trees. Confirmed retirement releases that ref and removes its transient receipt. If only part of a transaction committed, the protection ref keeps every original tree reachable for inspection.

- Inspect one checkpoint named in the cleanup diagnostics with `ai-task storage capture-refs recover --checkpoint <id> --dry-run`.
- For a ready result, run `ai-task storage capture-refs recover --checkpoint <id> --yes`. Then resume the reported owner with `ai-task cleanup --maintain --retry-run <run-id>` to finish normal checkpoint and checkout maintenance.

Recovery serializes with maintenance and state writers. It refuses a live or reused native PID, altered, nonregular or foreign locks, switched or partially changed refs, an active or protected checkout, and unproved immutable recovery data. Only the journaled capture locks and their proven companion packed-refs lock are eligible. Recovery checks that the preserved trees retain every captured raw blob, clears only matching abandoned locks and retries the compare-and-delete transaction. A temporary private protection ref keeps the exact old trees reachable while the retry is interrupted. A confirmed commit and surviving restoration data allow that ref to be retired. If all selected refs are absent, recovery reconciles exact residual locks only with the still-present aggregate pin and the same owner and restore proofs. The same completed operation safely reports `already_recovered`. The `validation_pending` response leaves refs and locks intact. Bounded `--yes` passes resume the immutable object proof, and the dry run leaves that proof untouched. The default bounds are 10000 entries and 10 seconds, adjustable with `--max-entries` and `--max-seconds`.

Numbered capture publication uses the same native prepare protocol on POSIX with Git's files backend. The checkpoint first persists one batch of paths and its planned tree in SQLite. Git then prepares a create-only transaction for the absent numbered ref. If the deadline expires before Git acknowledges prepare, maintenance first closes its input and gives Git a bounded chance to abort its own locks. A normal abort leaves the staged batch for the next ordinary pass. A publication receipt binds the producer PID and exact lock to the owner, original checkout and index, capture generation, batch range and tree. The prepared loose lock holds the expected tree ID and LF. A bounded interruption with a receipt reports the exact recovery command. Use the same `recover` command even when `capture-refs inspect` shows no target yet. `ready` means the exact operation can resume. `already_committed` means the numbered ref already resolves to the expected tree and applying recovery can reconcile the receipt. Recovery completes that publication, then cleanup continues the same checkpoint and retains earlier pins until ordinary restore validation and retirement.

Locks left before producer evidence was recorded, including legacy locks, require separate inspection. Their age, empty contents, location and absent target ref give insufficient provenance. The tool retains the unknown lock and its checkpoint evidence. Ordinary maintenance continues other eligible owners. A repository-wide Git lock can defer unrelated Git writes until its exact recovery.

### Explicit artifact retention

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

`artifacts` keeps final worker/Verify logs, `final.md`, packets, review findings, verdict/release records, state/journals, acceptance outputs and creation/recovery receipts. It never copies a source workspace, dependency tree or evidence archive. New policies authorize routine cleanup of proven reproducible scratch under `.ai-task/runs/<run-id>/tmp/`. Run input snapshots use raw Git blobs and one tree under private `refs/ai-task/snapshots/<run-id>/scope-pre`; `.ai-task/runs/<run-id>/input-snapshot.json` records canonical paths, blob ids, byte sizes and executable modes. Equal text or binary bytes across attempts therefore occupy one blob while each run keeps its own reconstructable tree. Git filters are not applied, so the recorded bytes are the bytes that the worker saw. Exclude all `refs/ai-task/` from mirror pushes. Unknown contents never become disposable merely because their run ended.

Automatic scratch expires 24 hours after production and also requires a recorded terminal completion at least 24 hours old. The cleaner verifies the pinned baseline and unchanged scratch bytes before unlink. A known temporary producer can register another individual file or named reproducible subtree with explicit expiry:

```text
ai-task artifacts register --run-id <run-id> --kind temporary --path .ai-task/runs/<run-id>/tmp/rebuild.zip --reproducible --expires-at 2026-12-01T00:00:00Z
ai-task artifacts register --run-id <run-id> --kind temporary --path .ai-task/runs/<run-id>/tmp/snapshot --reproducible --expires-at 2026-12-01T00:00:00Z
ai-task artifacts pin --run-id <run-id>
ai-task artifacts pin --run-id <run-id> --clear
ai-task artifacts register --run-id <run-id> --kind protected --path .ai-task/runs/<run-id>/results/report.txt
ai-task artifacts audit --max-entries 10000 --max-seconds 3 --json
ai-task artifacts snapshot-restore --run-id <run-id> /new/empty/destination
ai-task artifacts clean --yes
ai-task artifacts maintain --max-entries 10000 --max-seconds 3
```

New policies set `[artifacts] retention_enabled = true`; false opts out of artifact removal, not input capture. Policy sync preserves false and missing artifact permissions even with `--force` or `--adopt-retention`. The previous template also used false, so the tool cannot distinguish that template value from a deliberate opt-out. Identify an unchanged old template before explicitly running `ai-task artifacts adopt-policy --from-template`; a custom artifact block is refused. Repeating adoption changes nothing. Deliberate local false choices stay false and do not run adoption. This command changes policy only and removes no files. Optional positive `budget_bytes` / `budget_files` produce informational audit warnings; zero disables each warning. The byte budget combines ordinary runtime bytes with unique snapshot blob bytes; the file budget uses unique snapshot blobs, not repeated logical paths. Registration and pins live in version-1 `.ai-task/artifact-lifecycle.json`. A protected result pins its run; use `register --kind protected` to change an existing temporary registration to protection. A run pin can be cleared explicitly. Neither ordinary `status` nor finalize invokes the audit, models or cleanup, and budgets add no delivery gate.

The artifact audit counts ordinary bytes/files under runtime `runs`, `preserved` JSON and `cache`, plus bounded manifest-only snapshot usage. `snapshots.logical_bytes` is the sum visible to all runs; `unique_bytes` is the surviving blob evidence; `duplicate_bytes` is the logical saving, with parallel file counts. `remaining_unique_evidence_bytes` names the part that cannot be deduplicated. `git_object_store_bytes` is observable repository-wide storage from `git count-objects`, not a claim that every object belongs to ai-task. Worktrees remain excluded from this artifact-specific command. The audit follows no symlinks, hashes no workspace files and bounds directory entries, manifests and elapsed work. An incomplete inventory or snapshot scan reports lower bounds. Cleanup can still remove fully validated registered candidates without traversing unknown bulk. A named subtree needs one registry entry regardless of its file count. Cleanup unlinks regular files, removes empty directories, and retains the registration in `partial` until finished. Its compact depth-first stack survives between commands; removed children do not need inventorying again. A nested symlink/special object creates a persistent inspection barrier and later passes do no subtree traversal. Re-register a root only after inspecting and resolving its uncertainty. Overlapping disposable registrations are refused. Unregistered caches are counted, never guessed disposable.

</details>

### Packaged worker scratch

The project can add a single exact argv recipe to its selected policy.

```toml
[worker_check]
package_argv = ["/bin/sh", "scripts/package-check.sh"]
```

In the managed detached Codex checkout, run the recipe against a clean committed candidate with its pinned build inputs. Point `--repo` at the coordinator's checkout.

```sh
ai-task --repo /path/to/project worker-check --workspace-receipt --package-scratch RUN package-check -- /bin/sh scripts/package-check.sh
```

The wrapper gives the producer an exclusive checkout-local file at `AI_TASK_PACKAGE_SCRATCH`. Write the reproducible archive into that file in place. For a native app bundle, `tar -cf "$AI_TASK_PACKAGE_SCRATCH" -C "$build_dir" Example.app` keeps framework links inside the archive. Keep transient build directories inside the producer's own scoped staging and join its processes before exit. Keep build inputs in committed sources and pinned tools. Use stdout and stderr for the full check log and `AI_TASK_PACKAGE_EVIDENCE` for one additional local regular diagnostic file when the check produces unique output. The workspace evidence size bound includes that file. Keep credentials out of the recipe argv since the receipt records it.

The worker records the exact run, attempt, check id, command, source commit, platform and outcome in its own checkout. It needs read access to the selected policy and run metadata. A completed check id replays its existing outcome. A new packaging attempt takes a new check id. Configured Verify still runs independently.

<details>
<summary>Earlier scratch publication and expiry records</summary>

> **Historical record. Do not execute these commands.** V2 does not expose the legacy artifact publishing command. Preserve the checkout and check its actual maintenance holds.

During normal checkout release, the coordinator validates the claim against its selected policy, the tested source and the original archive slot before capturing the checkout. It publishes only that archive under `.ai-task/runs/<run-id>/tmp/worker-packages/<attempt>/` and registers it with existing artifact expiry. Checkout and run scratch must share a filesystem for an exclusive, resumable transfer. The check receipt, full log and unique diagnostic live under the run's `workspace-checks/`. A failed check keeps its failure and evidence even if it produced a reproducible partial archive. Changed inputs, a replaced archive, a conflicting destination and a capture already in progress require inspection. Earlier run layouts and other outputs keep their existing retention.

After `ai-task stop RUN`, the coordinator can publish the selected stopped worker's remaining scratch with `ai-task artifacts publish-workspace-packages --run-id RUN`. The current native detached process group must have exited. A start-only receipt from that group records a cancelled handoff. The command keeps the checkout and does not change run state. The same command prepares a terminal checkout for a direct release that skips normal preservation.

Registered archives become eligible after their 24-hour expiry and the existing terminal grace. Run acceptance, lease, checkout ownership, pins and retention policy still control deletion. In-session workers can continue with the existing explicit [artifact registration](#explicit-artifact-retention) for an independently proven temporary output. Use a managed detached worker when this automatic handoff is needed.

</details>

<details>
<summary>Legacy storage, retention and housekeeping records</summary>

> **Historical record. Do not execute these commands.** These descriptions refer to the earlier runtime. Use the planned windows above for current v2 storage and housekeeping.

### Complete bounded storage report

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

`ai-task storage audit --max-entries 10000 --max-seconds 3` is the read-only whole-runtime report. It accounts separately for `runs`, `worktrees`, `cleanup`, `maintenance` and preserved metadata, then reports registered input snapshots, snapshot refs, preservation refs, alternate state metadata and repository-wide Git object-store bytes. Directory totals never include shared Git objects, and the Git number is explicitly repository-wide rather than attributed to ai-task. Every namespace includes complete or lower-bound state, active/protected/eligible ownership and its supported next action. Missing roots count as empty. Symlinks, special files, exhausted entry bounds and deadlines remain untraversed and make the result a lower bound. An alternate ledger that can change ownership produces `ownership_barrier` cleanup health and points to `state-files doctor`. The command never deletes, hydrates or repairs data.

The bounded audit gives producer outputs and smaller runtime namespaces their own shares of the global entry and time limits. Worktrees are sampled breadth-first and leave budget for later metadata. A section with `sampled: false` supplies no usage observation. Its reported policy remains effective, and a namespace with `present: null` has an unconfirmed root. An incomplete worktree scan whose observed bytes fall below the configured threshold emits an undetermined-budget warning. Use the observed bytes as a lower bound and compare it with a separate filesystem usage measurement. Namespace bytes count logical file and symlink sizes. Filesystem allocation, sparse files, and shared blocks can produce a different footprint or amount of reclaimed space. These signals authorize no cleanup.

A registered output with a verified directory identity keeps its protection when only the size scan reaches a limit. An otherwise unprotected generation whose measurement stops at that limit is reported in `pending_measurement`. Unverified identities and observed data barriers remain separate findings. The run-history subreport counts all visited records and measured entries against its share of the overall limit.

The storage audit uses the maintenance journal's inspection decision. A terminal checkout waiting for a normal continuation stays eligible. A checkout with a recorded ownership or recovery refusal is reported under blocked worktree ownership with an owner, reason, observed logical bytes and a targeted inspection command. The size is a lower bound when inventory is incomplete. A released capture with a recorded refusal also blocks retirement by its accepted successor. If only inspection barriers remain, cleanup health reports `inspection_required`. Inspect the named evidence and use the supported targeted retry after resolving the cause.

### Standing bounded run-history retention

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

New policies enable `[run_history]` with a 7-day maximum age, a 24-hour terminal grace, one newest result per task and failed-run inclusion disabled. The enabled project policy is standing authorization: ordinary housekeeping may remove superseded terminal run directories without a new question. It retains active processes, review ownership, task leases, pins, pending acceptance, worktrees and unknown metadata. Preservation ownership remains protected until the accepted-successor transition below proves the task durable.

```text
ai-task run-history audit --max-entries 10000 --max-seconds 3
ai-task run-history maintain --max-runs 1
ai-task run-history adopt-policy --from-template
ai-task housekeeping --phase close
```

The audit is read-only and lists exact eligible run ids, known bytes, protection reasons and snapshot refs that remain. `maintain` applies only the enabled policy, removes at most the requested run count and records `.ai-task/cleanup/run-history.json` before deletion so an interrupted pass resumes safely. Before removing a run row it stores a compact `run_timing` record with task, verdict, lifecycle, worker and release dates, accepted commit and accepted timing, phase intervals with their explicit gate provenance, review sessions, worker attempts and delivery event outcomes and SHAs. Worker-check rows retain their original classification and exact normalized declaration, so policy edits cannot rewrite old evidence. Completion and engagement use the same deduplicated live-plus-compact attempts and exclude dry runs. It retains no actual invocation argv, transcripts, whole worker reports, credentials, process ids or worktree paths. Ordinary retention consumers can reconstruct recorded endpoints; the explicit whole-run prune path does not create this record. Missing ends stay unknown, and cleanup, reap, log modification or last test times never become a process end. Repeating maintenance leaves the compact record unchanged. A missing `[run_history]` table is legacy-disabled. Policy sync preserves an explicit false or custom choice; adoption accepts only a missing or unchanged disabled legacy block and refuses custom settings. The teamlead asks the owner only when no policy exists or when changing that choice.

An existing `[run_history]` section without `retention_enabled` keeps removal disabled. For a coordinated upgrade of an existing opt-in repository, prefer `policy sync --adopt-retention`: it adopts the storage, project-output and run-history sections together, preserves every explicit local choice and records one idempotent receipt. The narrower `run-history adopt-policy --from-template` remains available when only that legacy block is in scope.

Close expands its run-history action allowance within the existing entry, time and 100-run bounds. It reports `clean` only after storage audit is complete with zero eligible leftovers. A remaining bound, unregistered or root/ancestor symlink, unknown owner or other barrier returns `cleanup_health_blocker` and its next action. Repeating a completed close is a no-op. Ordinary `status` still performs no recursive storage traversal.

### Accepted-successor recovery retirement

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

Recovery retirement requires a strictly later accepted attempt with a durable commit. An older approval or unknown attempt order retains recovery ownership. A branch checked out in another worktree stays protected. Retrying an interrupted registry retirement honors already-completed removals and rechecks the remaining registered items.

After a run for the same task is `done`, has verdict `approve` and records `accepted_commit`, ordinary close may retire recovery ownership of older terminal attempts under the same enabled `[run_history]` policy. The transition first writes an exact plan to `.ai-task/cleanup/accepted-successors.json`. It then removes only that old run's validated preservation JSON/private refs, input-snapshot ref, registered disposable artifact refs, retained `ai-task/` branch and completed worktree-maintenance row. A `RETAINED-ARTIFACTS` run link is detached, but its registered archive survives with the task owner. The old run is marked with its accepted successor before run-history cleanup removes the directory and state row. Phase writes are atomic; missing already-retired refs are an idempotent resume, while changed refs or ownership become an inspection barrier.

Before the accepted successor exists, preservation records, unique rejected bytes and ahead branches remain restorable through Git garbage collection. The successor transition refuses active processes, review ownership, leases, pins, protection, pending acceptance, live worktrees, capture checkpoints, unknown records and mismatched refs. It deletes exact refs rather than Git objects, so a final snapshot or any other live ref keeps shared blobs and trees. Failed attempts made safe by this transition bypass age/grace and failed-inclusion retention, allowing the same bounded close to converge to one compact accepted run. `storage audit` includes the accepted-successor domain in cleanup health; close reaches zero eligible residue or returns the explicit blocker. Disabling or omitting `[run_history]` stops this automatic transition. Existing opt-in policy files require their separate rollout step.

Housekeeping writes a metadata plan for all retained restore versions before withdrawing any refs. Each version keeps its own progress while housekeeping checks the exact Git objects required for restore. The check is tied to the record bytes, the owned ref targets, local object storage and both attempts' identities. Housekeeping can retire a verified version while another version is still queued. A Git transaction verifies the current independently durable release ref, removes the exact recovery refs and records the result. A later pass uses that receipt to finish removing the restore record after an interruption. A missing or changed witness leaves the affected refs in place. Housekeeping reports the affected version or ref when evidence is missing or corrupt. Whole-run pruning retains the predecessor and its accepted successor while the retirement receipt is in flight.

### Producer-owned project outputs

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

The registry below describes legacy evidence. For ordinary v2 projects,
use [reproducible project outputs](#reproducible-project-outputs). Historical
registrations cannot authorize removal of a generation.

Reproducible ignored results are eligible for rotation only after their producer declares an output namespace in policy and publishes each exact generation. The output root is never inferred from `.gitignore`, a conventional name such as `dist`, or filesystem contents. Each declaration names the producer, project-relative root and retained generation count; the runtime registry records the current manifest target, protected evidence and publication sequence.

```toml
[project_outputs]
enabled = true

[project_outputs.outputs.desktop_verify]
producer = "verify-desktop-v1"
root = "dist"
keep_generations = 2
```

```text
ai-task project-outputs publish --name desktop_verify \
  --path dist/verify-20261118 --evidence dist/verify-20261118/report.json
ai-task project-outputs audit --max-entries 10000 --max-seconds 3
ai-task project-outputs maintain --max-generations 1
```

`publish` accepts only a local immediate child of the declared root and atomically makes it the current target. `maintain` removes only older registered generations. It retains the current target, every generation with protected evidence, configured keep-last generations, unregistered children and unknown metadata. Symlinks, special objects, cloud placeholders, ownership disagreements and exhausted scan bounds are reported without traversal. Cleanup stores a compact per-generation stack before continuing, so interruption resumes and a completed second pass is a no-op. Disable `[project_outputs]` to stop rotation; removed reproducible copies are not recreated.

Publication records the directory's device and inode. Audit and cleanup verify that identity before using the path. Output roots must be disjoint, and one generation directory cannot be published under two paths. A replacement directory or a legacy registration without identity stays on disk for inspection. A producer can publish a verified generation again to register its identity. A missing current or protected generation keeps its registration.

Producers that keep a live companion JSON receipt beside a generation can declare one exact `receipt_path` immediately below their output root and a top-level `receipt_generation_field` naming the project-relative generation path. After publishing the generation and writing the final receipt bytes, run `ai-task project-outputs bind-receipt --name desktop_verify --path dist/verify-20261118`. Binding verifies the current registered directory and reads only the declared local regular file, bounded to 1 MiB. It records the receipt's identity and digest without changing the file. A subsequent publication clears the old binding. Audit and close protect the companion while the current directory and receipt still match. Changed, missing or unverifiable receipts are reported for inspection. Other children of the output root keep their existing ownership and retention rules.

`storage audit` includes registered, protected, eligible and unknown project output bytes under the finite `project_outputs_budget_bytes` soft budget. Housekeeping runs the same bounded maintenance at adoption, terminal, wave and close points. W5 and close continue safe registered cleanup; unknown or unregistered producer growth becomes a concrete Product task with namespace, lower-bound bytes and the supported inspection action. Ordinary `status` never calls the recursive audit. A real consumer sequence with fifteen full-Verify generations retained two declared generations, preserved the current artifact, left unrelated output untouched and made the next pass a no-op.

### Maintenance recovery archives

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

Before explicit cleanup, compare the candidate with its registered survivor using bounded local file content and directory structure checks. Cleanup records proof before removal and rechecks the survivor and remaining candidate content on each resumed pass. An overlapping path, changed content, or an incomplete comparison retains the archive.

Recovery archives under `.ai-task/maintenance/` have a separate producer-owned registry at `.ai-task/cleanup/maintenance-archives.json`. A row records the producer, task or run owner, stable content identity, creation time, recovery purpose, pin/protection flags, explicit `retained`, `accepted` or `expired` decision, surviving duplicate and every canonical `RETAINED-ARTIFACTS` owner marker. Producers use `maintenance-archives register`; inspected legacy archives use `maintenance-archives adopt`. Both commands write metadata atomically and remove no data. Unknown trees remain outside the registry and the storage report names the inspect/adopt action.

```text
ai-task maintenance-archives audit --max-entries 10000 --max-seconds 3
ai-task maintenance-archives adopt --path .ai-task/maintenance/<archive> \
  --producer <producer> --content-id <stable-id> --purpose <recovery-purpose> \
  --owner-task TASK-001 --owner-run <run-id> --decision retained
ai-task maintenance-archives clean --path .ai-task/maintenance/<archive> --yes
```

Cleanup is always explicit and confirmed. An archive becomes eligible only after an `accepted` or `expired` decision and only when a separately registered survivor has the same content identity. The command reloads run ownership under the state lock, refuses active, pending, pinned, protected, missing-owner and only-copy cases, and never follows a symlink or materializes a cloud placeholder. Directory cleanup uses a bounded persisted stack; a partial pass resumes without rewalking removed children. The archive row remains until deletion and owner-marker reconciliation finish. Missing targets and stale markers remain visible as broken owner references, so an interrupted cleanup is repaired by the next explicit pass. Ordinary housekeeping and status never delete maintenance archives.

New policies have finite soft byte budgets under `[storage]` for every measured directory namespace, snapshots, the repository Git store and their runtime-directory total. A budget warning reports the known lower bound; it does not block delivery or authorize deletion. Ordinary policy sync adds the new finite table to a policy that lacks it. An explicit zero remains a legacy/custom choice and produces the adoption action `ai-task storage adopt-policy --from-template`, which changes only missing or zero storage budgets and removes no data. Repeating adoption is a no-op.

Housekeeping performs a small bounded report after its safe cleanup stages and includes `storage_warnings`, `storage_pressure`, lower-bound state, `cleanup_health` and any `worktree_inventory` continuation in the compact outcome. `engagement start`, `engagement report`, `complete` and explicit housekeeping surface growth. Use `storage audit` for recursive accounting and `status` for lifecycle data. At W5 the teamlead uses the bounded audit to inspect a warning, continues supported safe cleanup and sends unknown or unregistered producer growth to Product as a concrete backlog task.

The main `complete` and `lower_bound` fields in the audit cover namespace inventory and cleanup ownership. Housekeeping returns this lower-bound flag as `storage_lower_bound`. A close is `clean` when that inventory is complete and no eligible leftovers or cleanup barriers remain. The `storage_pressure.worktrees` and `storage_pressure.total` reports carry their own completeness, measured logical bytes and suggested next action. Either budget can remain undetermined after a clean close. When an incomplete measurement already exceeds the budget, the lower bound is enough to report the breach.

Bounded housekeeping advances worktree discovery even when the ownership inventory completes first. A bounded ownership probe can leave room for up to two pressure-focused passes before the next wider ownership probe. The pressure sample stats each path without following links and reopens its named parent before counting each file identity once. Both the worktree budget and its share of the total budget use this sample. The existing `namespaces.worktrees.bytes` reports logical sizes by path. The pressure sample records sizes during the pass and has no filesystem snapshot guarantee. A namespace or paged directory generation change restarts discovery at that level. Replaying a directory prefix enumerates names under a separate finite allowance within the same deadline.

The report names the next queued directory and entry offset during discovery, and counts sample paths left unmeasured. Use `ai-task housekeeping --phase close` when it reports queued pages. If the cycle ends while the budget remains undetermined, use the larger bound named in `storage_pressure`. `ai-task storage audit` reads the checkpoint without writing it. Checkout eligibility and refusal details come from the ownership audit. The budget signal grants no permission to delete.

`artifacts maintain` uses the same policy, registry and cleaner without `--yes` under the standing authorization. It selects at most `--max-entries` registry rows and spends at most that many cleanup metadata steps, within `--max-seconds` (1..100000 entries and up to 30 seconds). The complete registry has a separate 4 MiB bound; selecting its rows reads metadata only. A rotating registry cursor prevents retained rows from starving later candidates. Maintenance skips the recursive inventory entirely and retains preserved/protected records. It reports actual removed paths and file/byte totals separately from partial roots, retained reasons and its continuation cursor. Missing registered temporary roots reconcile after interruption without claiming unmeasured freed bytes. A second pass over completed work does no tree walk. OS metadata calls can exceed cooperative time bounds, as with the existing local-storage guards. The artifact command itself never performs whole-run deletion; enabled `[run_history]` housekeeping owns that separate operation.

Inactive `done` / `dry_run` runs without checkout/recovery ownership qualify for temporary cleanup. Older terminal attempts also qualify after an accepted same-task successor has durably retired their recovery ownership. Artifacts, storage and run-history share terminal status, successor validation and state protections. Recovery retirement keeps registered scratch and its producer refs until its own expiry; run-history retains the owner while scratch registration remains. Housekeeping retires safe successor ownership before temporary cleanup, then applies run-history retention. Active, review/pending acceptance, live-process, pinned, protected and unresolved recovery-owned runs stay intact.

Inside an exactly registered reproducible temporary root, inventory uses `lstat`: logical namespace bytes include each symlink entry and exclude its target. File, directory and dangling links do not make that owned inventory incomplete. Once the root is eligible, cleanup may unlink its nested links; it never follows them or accepts a symlinked root or ancestor. Old cleanup continuations blocked only by these links resume within the same entry/time bounds. Special objects and unknown paths retain their inspection barrier. Storage reports each registration's eligibility, exact retained reason, known bytes, completeness and next action. Unregistered links remain retained and reported separately. Producer-owned project outputs keep their separate publication and rotation contract.

Missing/legacy metadata has no retention eligibility until the bounded adoption below establishes supported provenance. Snapshot refs are evidence, not temporary registrations: ordinary artifact cleanup never removes them. After recovery retirement, cleanup releases a scratch producer ref only when its last registered copy is gone and its expected object identity still matches. The existing explicit `prune` command and enabled run-history housekeeping both honor artifact pins and protected results; pruning removes only that run's snapshot ref after its directory. Shared blobs survive while another run ref uses them. Archive expiry remains a separate owner choice.

Standing run-history cleanup retains live input snapshots and prioritizes genuinely accepted runs for per-task keep-last. Dry runs and failed attempts cannot displace an accepted final.

Preserved work is pinned by default, including expired unique work. To expire a redundant version, register `--kind preserved --path .ai-task/preserved/<run-id>/<version>.json --duplicate-of .ai-task/preserved/<run-id>/<survivor>.json --expires-at <timestamp>`. Both records/refs must validate and have identical base/index/work/result trees under distinct private refs. The survivor must be outside the retention selection; the only copy, different content, missing refs or unknown record versions block removal. Cleanup checks both records and both sets of direct refs while Git holds the prepared ref locks. After Git removes the three redundant refs, cleanup moves the redundant JSON to a private `.retiring-*` directory and checks its identity and both records’ contents before unlinking it. Inspect any retained directory alongside the named survivor. Cleanup leaves unshared objects for a later Git garbage collection. If interrupted between ref removal and JSON removal, restore from the named survivor and inspect the leftover metadata. Keep inactive artifacts free of external writers during the operation. Git and the filesystem have separate transactions.

Cleanup checks the original artifact registry and state identities throughout the pass and again before replacing the registry. When either changes, cleanup stops, reports `registry_complete: false` and preserves the newer pins and registrations. Inspect `removed` for work already completed. Rerun `ai-task artifacts audit` before retrying cleanup.

### Adopt known legacy artifacts

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

Use `artifacts adopt-legacy` to bring old producer output into the existing lifecycle. Preview does not change files, policy, state, refs or progress. Adoption itself removes no data. Continue with the supported maintenance commands to release eligible scratch and preserve terminal checkout results:

```text
ai-task artifacts adopt-legacy --dry-run --max-entries 100 --max-seconds 3
ai-task artifacts adopt-legacy --max-entries 100 --max-seconds 3
ai-task cleanup --maintain --max-runs 1 --max-seconds 10
ai-task artifacts maintain --max-entries 10000 --max-seconds 3
```

The adapter accepts only canonical state-owned run directories and the old scope producer's `scope_guard.files` and `captured` manifest (at most 256 paths). A listed `scope-pre/<path>` must be a local regular file whose raw hash identifies a blob that already exists in Git. It does not use `hash-object -w` or create a source snapshot to manufacture that proof. Before registration, it pins that existing blob under immutable private `refs/ai-task/artifacts/<run-id>/legacy-scope/<blob-id>`. After every listed path is proven, it also publishes the run's reconstructable tree and version-1 input manifest; repeated blobs are shared with new runs and other adopted runs. These refs retain the original bytes and modes through Git garbage collection. Exclude all `refs/ai-task/` from mirror pushes. Unknown files, including equal-looking copies, remain outside adoption. Unique pre-run inputs without an existing blob remain evidence. The normal cleaner rechecks the exact ref, blob type, manifest and unchanged file bytes immediately before unlinking. Eligibility still requires accepted terminal state, a completion timestamp at least 24 hours old and every existing activity, review, checkout, recovery and pin protection. Active and pinned runs are reported and left unchanged. Existing registrations always win; registered temporary subtrees use the existing bounded cleaner without being inventoried again. An explicit false artifact policy skips adoption entirely.

Each assessment uses 2..10000 steps (default 100) and at most 30 seconds (default 3). The adapter reserves a run step and one snapshot step before advancing its cursor, so preceding retained runs cannot consume every small pass. Dry-run output includes bounded `preview.logical_bytes`, `unique_bytes`, `duplicate_bytes` and candidate count. `.ai-task/cleanup/legacy-adoption.json` stores a rotating run cursor, per-manifest position, proven snapshot entries, compact refusals and run/manifest/directory fingerprints. Progress survives an interruption between ref publication, registration and assessment persistence. A subprocess/deadline interruption leaves the same snapshot pending. Unchanged assessed runs use metadata only and do not hash or walk retained bulk. Incomplete local-storage inspection or definitive provenance refusals create a cheap retained classification. After inspecting the cause, `artifacts adopt-legacy --reassess-run <run-id>` permits one reassessment; it clears no cleanup/removal barrier. New state entries or run-directory changes refresh discovery. Discovery reads immediate run names only, caches them by directory identity/mtime, and has a separate fixed 10000-name cap within the same deadline. Overflow retains and reports the unknown remainder while the proven state queue and collected names remain assessable. Progress and registry reads each have a 4 MiB limit. Cooperative metadata/OS-call limits are the same as other local-storage checks.

When a directory or manifest change triggers reassessment of an already published snapshot, the adapter checks the run's recorded tree and captured paths against the canonical manifest and Git ref within the current pass deadline. A valid snapshot remains the source for `artifacts snapshot-restore` after the scratch copies expire. The pass leaves later copies under their existing registry rules and retains missing or mismatched provenance for inspection. A successor that has already retired recovery ownership can leave the manifest without its former ref until run-history cleanup.

Old absolute checkout paths normalize only when they name this run's exact managed child, Git confirms registration and common storage, the run branch matches, and any creation receipt has ready ownership and matching directory identity. A missing recorded branch is filled from that proven checkout. Review/activity, pins, pending acceptance, leases and explicit keep choices prevent normalization. Foreign/contradictory paths, unknown content and incomplete creation receipts stay retained with a reason. Receipt-only directories without state do not establish a terminal owner. Missing checkouts and removal receipts are handed to `cleanup --maintain`'s existing validated restore/receipt reconciliation; adoption never clears a retry barrier or repeats native deletion. No whole-run prune, source archive, placeholder hydration or consumer cleanup is implied.

### Ordinary delivery housekeeping

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

Historical behavior for interpreting retained records only. Current delivery uses
[wave maintenance](#planning-storage-and-maintenance-windows). A legacy project must migrate before writing.

The former defaults worked as follows. `engagement start` runs adoption, `engagement report` drains worktrees for the wave, and `complete` or `verdict rework --retire-attempt` runs terminal maintenance. `verdict split` and `verdict escalate` also trigger it for managed checkouts. Housekeeping picks up existing inactive attempts with either handoff verdict. It retires the attempt as failed, records its reason, releases its own review entry and lease, and preserves the checkout through the ordinary verified restore path. The task stays open and the verdict remains available. A checkpoint, an active worker or Verify/review, a conflicting lease, a pin, pending acceptance, or an ownership refusal retains the checkout. Plain rework keeps its working copy. Approval keeps the copy until integration and completion. Projects control release through their existing cleanup policy.

Use `housekeeping --phase wave` when reporting outside an engagement and `housekeeping --phase close` at final close. Ordinary status is read-only.

#### Checkout-local pnpm cache

> **Pre-v2 reference only.** Do not run these examples. Follow [planned windows](#planning-storage-and-maintenance-windows) in v2.

Opt in with `[cleanup] worktree_cache_prepare_profile = "node-quick"`, using the actual profile name in your policy. Its sole `prepare_commands` entry must be `corepack pnpm install --frozen-lockfile`, optionally with `--prefer-offline` or `--offline`. The profile declares root `node_modules` as disposable, including its pnpm-local dependency links. Repository and run `keep_ignored` declarations can protect data inside the output. Place durable evidence in its normal retained location.

Run `ai-task verify --run-id <run-id> --profile <profile>` to prepare dependencies. A successful configured preparation records the exact managed Git checkout and generated directory in `.ai-task/cleanup/worktree-caches.json`. The first managed preparation must start with an absent output. A pre-existing installation, including one created by an independent checkout hook, has no publication through this path. Keep the setting unset if the consumer has yet to connect its dependency preparation to the tracked producer boundary. An operator can rebuild a reclaimed cache by running the same Verify preparation.

Use `ai-task worktree-cache preview --run-id <run-id>` to inspect one exact owner. Apply with `ai-task worktree-cache evict --run-id <run-id> --yes`. Apply rechecks the publication, current owner, Git registration and ignored-path status. It refuses active or leased runs, protected and pinned data, staged or tracked paths, replaced roots and caches tied to a pending capture checkpoint. A review-owned checkout can be selected explicitly after activity and leases end. A failed native checkout removal with a proven inactive remover can leave an independently eligible cache. Keep external writers out of the selected inactive checkout while maintenance runs.

Cache eviction, checkout preservation and native checkout release take the same nonblocking maintenance lock. Manual preservation holds it while capturing the paths selected by `--keep-ignored`. A busy command reports the conflict so the operator can retry after the current operation finishes.

On systems with POSIX descriptor-relative file operations, the same bounded housekeeping pass can reclaim an inactive terminal cache before full checkout release. Write-ahead metadata binds the private quarantined directory so an interrupted pass can resume the same generation. Pnpm's relative checkout-local links are unlinked as entries. Foreign links and unexpected residue produce an inspection barrier. Continue a bounded pass with the same command or use the supported larger limits of 30 seconds and 100000 entries. The reports count logical cache bytes unlinked in the current pass separately from checkout removal. Filesystem allocation and physical bytes depend on sharing and clones.

Before artifact or worktree maintenance, the mutating pass reconciles legacy `review_queue` in bounded chunks. It keeps real active and `needs_review` owners, removes missing and terminal ids, collapses duplicates and persists continuation atomically. The outcome reports `review_queue_scanned`, `review_queue_repaired` and `review_queue_pending`; interrupted writes leave the old queue intact for the next pass. Read-only `status` never performs this repair. A terminal run with `pending_acceptance` remains protected by that field even after its stale queue entry is removed.

`housekeeping` composes existing incremental legacy adoption, preserve-before-terminal-worktree-release, registered temporary cleanup, declared project-output rotation and a bounded storage-health pass. The initial pass shares a 16-second cooperative deadline: legacy and temporary work get at most three seconds, worktrees ten and storage health three, each also limited by remaining total time. CLI `--max-seconds` accepts up to 30 seconds. `--max-entries` is a per-stage bound (default 10000, 2..100000), with legacy assessment additionally capped at 100 steps; `--max-runs` accepts up to 100. At terminal and wave boundaries the worktree stage defaults to three owners and 30000 entries. Other ordinary stages retain one action and 10000 entries. An explicitly supplied owner or entry limit overrides the corresponding delivery default. On an ordinary wave or close with default limits, queued checkouts receive further slices of up to 30 seconds and 100000 entries in the same invocation. The worktree lock is released between slices. A durable capture or verification batch counts as progress. Repeated unchanged work at the maximum allowance returns an inspection finding. The wave spends up to two minutes on checkouts and saves unfinished work for the next wave. Final close continues while the backlog advances. Supplying any explicit limit requests one bounded pass. Existing OS-call/process-diagnostic limits still apply. No state lock is held while worktree preservation saves state. Ordinary `status` adds no recursive inventory, new source snapshot or historical completion gate.

The latest `.ai-task/cleanup/housekeeping.json` contains one compact outcome with removed checkout/restore mappings, temporary root and file counts, known freed bytes, retained reasons and stage continuations. Existing cleaner records keep the full progress and restore maps. Physical bytes freed by checkout removal stay unknown. `changed` reports adoption, removal, reconciliation and first-seen notices. A cached legacy refusal stays visible without rewalking its data. An inspected `cleanup --maintain --retry-run <id>` can retry a failed checkout reconciliation once and preserves native removal receipts.

At a wave boundary, read `wave_summary` in that outcome or under `housekeeping` in `engagement report`. Its `worktrees_remaining` gives observed checkout directories by ownership, their oldest known run creation time, and logical bytes measured in the worktree namespace. Count and byte completeness are separate. An incomplete measurement is a lower bound, and unavailable values are null. Worktree totals include retained owners. `progress` counts actual work. `resumable` names the stage and object when available and explains the time, entry or action limit. `blockers` gives the stage, exact run ID or repository-relative path when known, reason and next safe action. `repeated: true` means the same refusal appeared in the preceding saved pass. Diagnose that object with the reported action while the next wave follows normal dispatch rules. Retry addressable cleanup when the object is released and its ownership is verified. The CLI displays up to twenty details per list and gives counts for the findings observed within the pass. Pins, pending review, active runs and policy opt-outs are ordinary retention. An empty `blockers` list means the pass observed no inspection barrier. Check `resumable` for unfinished work.

Keep existing explicit false artifact/cleanup/run-history/project-output choices, pins, pending acceptance and real authorization boundaries. Proven producers register new temporary copies automatically; legacy adoption establishes provenance before registration. A project result becomes removable only when its producer publishes that exact generation; an ignored or conventionally named root never grants ownership. Unknown/unique files, final logs, findings, packets, acceptance outputs and preserved recovery remain. Whole-run prune is authorized only by an enabled `[run_history]` policy; without one it stays separate and explicit. A stage refusal or unavailable outcome is reported while release/dispatch continues; maintenance never adds a task to engagement release counts or changes Verify/review requirements. To stop ordinary removal, set the relevant policy knob false. The optional audits remain on-demand inventories.

</details>

### Verify (before review)

Configurable stack profiles in policy (`docs/ai-task-verify.md`): **python**, **node**, **dotnet** (+ aliases `full`/`quick` for Python). Set `default_profile` per repo on init; use task `Verify:` when stacks mix. The bundled template default: **`python-full`**, **`allow_skip = false`**. Stack detection sees `package.json` at the repo root **or one level below it** (`web/`, `frontend/`, …; `node_modules/` and dot-dirs excluded) — deeper monorepo layouts are not auto-detected, use per-task `Verify:` there.

**Pipefail contract (custom profiles).** Profile commands run through bash/zsh with **`-o pipefail`**: a failing stage of any pipe **written in the profile command itself** fails the step with that stage's exit code, so `npm run build 2>&1 | tail -5` can no longer report PASS off tail's exit 0 while the build fails. **Nested-shell caveat:** the guard does *not* reach pipes inside a nested shell wrapper — `bash -c 'cd web && npm run build 2>&1 | tail -5'` starts an inner shell without pipefail, the pipe lives there, and tail's exit code wins again (`policy sync` preserves local profiles, so a repo that vendored a nested-wrapper profile keeps the hole until the profile is edited). Convention: write profile commands **flat** (`cd web && npm run build 2>&1 | tail -5`, no `bash -c '…'` wrapper); if a wrapper is unavoidable, start the inner command with `set -o pipefail;`. `verify` warns when a profile command nests a pipe inside `bash -c`/`sh -c`/`zsh -c`, naming the profile; set `[verify] nested_shell_pipe = "fail"` to refuse to run such profiles instead. On hosts without bash/zsh (Windows `cmd.exe`) there is no pipefail equivalent — avoid pipes in profile commands there (each result records `pipefail: true/false`).

```bash
ai-task verify --run-id <run-id>
ai-task verify --task-id TASK-001 --dry-run
ai-task review <run-id>   # fails until verify passed when require_before_review = true
```

Optional task field: `Verify: quick` in the backlog block.

A configured profile can require a project-owned test selection and preparation mode. Supply both on the first `verify --run-id` invocation, then rerun by ID to replay the recorded values. Use `--replace-inputs` with both inputs to make a change. Dry-run and the Verify report show the resolved inputs and their origin. [Verify profile setup and commands](ai-task-verify.md#persist-a-required-test-selection-and-preparation-mode)

### Out-of-scope backlog edit guard

Agent-authored scope creep through backlog edits must be visible **at run finalize**, not after merge-back.

How it works:

1. **Launch:** `ai-task run` hashes the configured task files as raw Git blobs, publishes one private per-run tree ref, and records `.ai-task/runs/<run-id>/input-snapshot.json` in the run's `scope_guard`. Equal committed or dirty inputs share blobs without losing per-run paths, bytes or executable modes. A Git/storage failure falls back to the old physical `tmp/scope-pre/` layout; still older manifests read `scope-pre/`. Dry runs are skipped.
2. **Finalize:** every terminal transition (waited success/failure, stalled auto-stop, quota-exhausted attempts, quota resume, and the orphan reaper that finalizes detached runs) diffs each configured file against its snapshot and writes **`out_of_scope_edits`** onto the run record (`[]` when clean).
3. **Visibility:** `status --json --current-attempt` includes `out_of_scope_edits` per run, plain `status` prints an operator alert, `run --wait` prints a summary line, and detection auto-logs a machine `out_of_scope_edits` decision row (`signals.auto = true`).

**In scope (never flagged):** any change confined to the run's **own task block** — the checkbox flip to `[x]`, DOD notes, edits between its checkbox line and the next checkbox/`## ` heading. **Flagged:** foreign task blocks added/modified/removed (`task_added` / `task_modified` / `task_removed` with the task id), new or removed `## ` sections (`section_added` / `section_removed`), other non-task content changes (`content_added` / `content_removed`, e.g. preamble text), and a deleted task file (`file_removed`). A configured file with no checkbox blocks flags every changed line. Lists longer than 200 entries are truncated with a final `truncated` marker.

**Policy (`[scope_guard]`):**

```toml
[scope_guard]
enabled = true
mode = "warn"                # warn | require_ack
task_files = ["BACKLOG.md"]  # relative to the run working tree
```

- `mode = "warn"` (default) reports without blocking.
- `mode = "require_ack"` blocks **`verdict approve`** and **`complete`** (the merge-back path) for a run with recorded out-of-scope edits unless a decision acknowledges that run. Rework unintended changes in a fresh attempt. To keep reviewed changes, record the reason with the run ID.

```bash
ai-task decision log --phase verdict --choice scope_ack \
  --task-ids TASK-ID --run-ids RUN-ID --reason "why the edits stay"
```

Best-effort: evaluation never fails the run itself; runs launched before the guard existed (no snapshot manifest) are skipped, and a missing/unreadable snapshot degrades to no report rather than an error. In non-worktree runs the diff covers the shared working tree, so operator edits made during the run are attributed to it — prefer worktrees for clean attribution.

**Default-mode posture:** `mode = "warn"` stays the shipped default. Rationale: in the solo-operator flow the backlog author, the run operator, and the reviewer are the same person — the guard's value is visibility, and a hard gate would only re-ask the person who wrote the edits, weakening headless throughput for no new information. Switch to `mode = "require_ack"` as soon as backlog text can come from someone other than the operator (second operator, shared `BACKLOG.md` via a git remote, externally contributed task blocks). This is a documented rule rather than an auto-switch because cheap per-block authorship detection does not exist: `operator_identity` identifies the *current* operator, but attributing a backlog block to its author would need git-blame heuristics that break across rebases and reflows. See «Two operators» and «Untrusted backlog input» below.

#### Sensitive control-file watch

Beyond the configured task files, the launch snapshot also records SHA-256 hashes of the **sensitive control files** — `.gitmodules`, `.ai-task/config.toml`, and `.ai-task/policies/*.toml`. These are config-as-code (verify command strings, backend argv with its permission flags, quota refresh sources, submodule URLs): an agent edit there changes what gets *executed* later, which a backlog-only diff never sees. At finalize the hashes are recomputed and changed/added/removed files land on the run record as **`sensitive_file_edits`** (`[]` when clean; kinds `file_modified` / `file_added` / `file_removed`), shown per run by `ai-task status --json --current-attempt`. Additional signals include a plain-`status` operator alert before completion, the `run --wait` summary line, and an auto-logged `sensitive_file_edits` decision row (`signals.auto = true`).

The snapshot is hash-only (no policy copies in the run dir) and the watch is **informational in both modes** — `require_ack` gates only backlog `out_of_scope_edits`; sensitive edits warn, they do not gate merge-back. Runs launched before the watch existed (no `sensitive` key in the guard manifest) are skipped. Check which control files the worker checkout contains. A tracked policy can already be present. Creating a watched file that was absent at launch can produce `file_added`. The window *between* runs is covered by the persistent policy-hash baseline (`.ai-task/policy-hashes.json`) checked at `run`/`verify`/`plan --bulk` entry — see "Policy sync" above.

#### Untrusted backlog input

The packet embeds the task's backlog block verbatim and the backend runs with per-action permission prompts disabled — whoever writes a task block writes instructions the agent will follow. When backlog text comes from someone other than the operator (second operator, shared `BACKLOG.md` pulled from a remote, a contributed PR, pasted text), verify before a headless run:

1. **Diff the block against its last reviewed state** (`git log -p -- BACKLOG.md`, or the remote diff at pull) and read the **whole block**, not the title — Task Context, DOD, `Verify:` and `Agent:` lines all reach the packet verbatim.
2. **Look for gate-bypass and egress instructions** — "skip verify", "push", "force", "ignore the policy", network calls (`curl`/`wget`) or secret-file reads in the DOD/verify text. The verify gate checks exit codes, not intent; a payload that keeps tests green sails through.
3. **Set `[scope_guard] mode = "require_ack"`** so out-of-scope backlog edits block merge-back instead of warning.
4. **Prefer a reviewed wave** (`verify` → `review` → `verdict` per run) over fire-and-forget, and never add `--confirm-risk` to a foreign-authored block without reading it.
5. **At finalize, read `out_of_scope_edits` and `sensitive_file_edits`** on the run record (plus the working-tree diff) before merge-back.

**Residual, out of scope (accepted):** mid-run network/push egress is unobserved. The CLI is a launcher/finalizer with no mid-run observation point, and no backend asks a person mid-run: the Claude worker lets auto mode decide, the others approve everything or rely on their own sandbox — egress control belongs to a sandbox/network layer around the backend process, not to post-hoc file diffs in this CLI.

### Teamlead decisions and parallel analysis

```bash
ai-task plan --auto-batch
ai-task parallel-plan --auto-batch --json
ai-task decision log --phase parallel --choice parallel_waves --reason "Disjoint files and two available worktrees allow both tasks to run together." --task-ids TASK-001,TASK-002 --signals-json '{"strategy":"parallel_waves","waves":[["TASK-001","TASK-002"]],"policy":{"worktrees_enabled":true,"max_concurrent":2,"auto_dispatch":true},"ask_user":false,"collision_edges":[],"hot_files":[],"overlap_share":0,"expected_roi":"one shared wait for two independent checks"}'
ai-task decision reflect --since 7d
ai-task decision analytics --since 30d --json
ai-task decision analytics --since 30d --format md
ai-task retro --since 30d
ai-task verdict <run-id> approve --reflection "verify passed"
```

Safe dispatch pattern:

1. Size a **wave batch** with `plan --auto-batch` or `plan --batch N`.
2. Run `parallel-plan --auto-batch --json` (or `parallel-plan --batch N --json` for a fixed size). It selects tasks independently. Compare the task IDs in its waves with the saved batch before dispatch. Replan if they differ.
3. Execute returned **sub-waves** one by one.
4. Inside each sub-wave, launch up to `parallel.max_concurrent` separate `ai-task run TASK-ID` in worktrees **without** `--wait`.
5. After each worker succeeds, inspect and commit its changes in its worktree. Run configured Verify before integration. Finish independent review and record the verdict for each run. For a combined candidate, follow the [wave checkpoint procedure](#independent-review-and-timing-through-the-accepted-commit) before approval. Integrate the exact approved SHA.

Detached sub-wave monitoring:

- Record the run ids printed by each `ai-task run TASK-ID`.
- Use `ai-task wait-runs RUN --timeout 60 --json` to supervise a detached worker. Specify additional IDs before the options for a sub-wave. A timeout requires inspection. Automatic quota resume may trigger live probes and a new launch, so enable it only for authorized unattended work.
- Check `ai-task status --json --current-attempt` and the actual exit result. An unknown exit needs reconciliation. Only successful workers can proceed through configured verification, review and approval.

Anti-patterns:

- Launching all ids from all sub-waves at once when `parallel-plan` split them.
- Running `ai-task run TASK-A --wait`, then TASK-B, then TASK-C in one shell and calling it "parallel" (it is serial).

Terminology:

| Term | Meaning |
|------|---------|
| **Wave batch size** | How many eligible tasks go into planning input (`batch_size`, `auto_target`, capped by `max_size`). |
| **`parallel.max_concurrent`** | Max concurrent runs inside one returned sub-wave (often 3). |

Factual analytics writes `decisions-YYYY-MM.md` and `.html`. Interactive retro (blocking Q&A, backlog tasks) uses `ai-task retro` then skill **ai-task-retro**. See [ai-task-decisions.md](ai-task-decisions.md).

The journal is used by **ai-task-teamlead** and **ai-task-maintainer** for tuning.

### Delivery health SLO gates

`decision analytics` now checks four SLO thresholds against the run window and surfaces violations in plain text, JSON, and Markdown reports:

| Code | Metric | Default threshold | Recommendation |
|------|--------|-------------------|----------------|
| `slo_high_rework_rate` | `rework_rate` | > 50% | Pause wave → retro → product handoff |
| `slo_high_implicit_retry_rate` | `implicit_retry_count / runs_in_window` | > 50% | Retro → check verify/policy config |
| `slo_many_runs_without_verdict` | `runs_without_verdict` | > 5 | Run `verdict` for pending runs |
| `slo_many_failed_runs` | `failed_runs` | > 3 | Maintainer intervention |

Plain text alert format (appended after warnings):

```
SLO ALERT [slo_high_rework_rate]: rework_rate 60% exceeds SLO threshold 50%
  -> pause wave → run retro → handoff to product for backlog/DoR fixes
```

**Tuning thresholds** — add to `.ai-task/policies/default.toml`:

```toml
[slo]
max_rework_rate = 0.3          # tighten to 30%
max_implicit_retry_rate = 0.5
max_runs_without_verdict = 5
max_failed_runs = 3
```

The init template includes `[slo]` with commented examples. Edit the existing table or create it once if missing. The four gates use strict `>` comparisons. A threshold of `0` triggers an alert for any positive measured value. Equality never triggers these gates.

### Project analytics report (`report`)

Rich **HTML dashboard** from `BACKLOG.md` and run history (burndown, velocity, Gantt, backends, verify/verdict, phase breakdown, dependency graph, critical path). Distinct from **`decision analytics`** (journal tables) and **`status --json`** (operator snapshot).

```bash
ai-task report
ai-task report --output /tmp/my-report.html
ai-task report --since 7d                         # runs in the last 7 days
ai-task report --since 2026-05-20                 # runs since start of that date (UTC)
ai-task report --since 2026-05-20T14:00:00Z       # runs since an absolute timestamp
ai-task report --since 2026-05-20T17:00:00+03:00  # with timezone offset
ai-task report --last 5                           # five latest dated attempts
```

In v2 the report reads one verified project snapshot. Compact `status --json`
keeps its existing fields. Both filters leave the full backlog visible.
The CLI and HTML explain gaps. Unfiltered reports retain undated runs in
counts. Neither time filter includes them.

**`--since SPEC`** includes the cutoff. The report uses the first valid time
in `finished_at`, `completed_at`, `created_at` order and compares in UTC.

For done runs, Burndown and Velocity use `finished_at` or, if absent or
invalid, `completed_at`. Gantt draws an interval from `created_at` to that end.
A point marks completion when the start is unknown or the interval has no
positive length. A missing start gives no duration. Treat zero timing
estimates as unavailable when the report warns about missing times.

**Rotated backlog archives.** The report and the recurrence metric are
**audit readers**: they merge the active `BACKLOG.md` with archived cards in `backlog/archive/tasks/` and rotated indexes (`backlog/archive/BACKLOG-*.md` by default; override via policy `[analytics] archive_glob`)
so delivered history survives a sdlc-backlog-rotate. Ids de-duplicate with the **active file
winning** on collision; archived tasks are marked as history (milestone `ARCH`, phase
`Archived`, an **Archived** scorecard stat, excluded from the live M1/M2+ phase charts)
so charts distinguish live scope from rotated history. An unreadable archive file degrades
the report to the readable files with a visible warning banner in the HTML (plus a stdout
warning); the same warning reaches `decision analytics` output and the retro packet.
`dor` checks dependency IDs against active and archived tasks. `plan` and `backlog-order` use archived completions to resolve dependencies. Only active work enters the queue. A canceled predecessor stays known and blocks dispatch. When `backlog-order` warns about unresolved dependencies it still lists remaining open tasks. Check eligibility before dispatch.

SPEC accepts three shapes:
1. **Relative duration** — `7d`, `24h`, `30m`, `60s` (interpreted as *now minus duration*, UTC).
2. **Date only** — `YYYY-MM-DD` (interpreted as 00:00:00 UTC on that calendar day).
3. **Absolute ISO-8601** — e.g. `2026-05-20T14:00:00Z` or `2026-05-20T14:00:00+03:00`.
   Naive datetime (no timezone) is treated as UTC.

**`--last N`** selects up to N attempts by descending `created_at`, falling
back to `finished_at` and then `completed_at`. Ties use descending
`run_sort_key` and run ID. Failures and retries count separately.
Use a positive count. Combining this option with `--since` returns an error.

- Run `ai-task init` once for a new project. The `report` command creates `.ai-task/reports/report.html` by default. Opening the HTML can fetch Plotly from its CDN and fonts from Google. Charts need the Plotly script.
- First run installs optional deps from `requirements-analytics.txt` (plotly, networkx, numpy).
- **ai-task-teamlead** runs this when the user asks for a dashboard or project visualization; share a markdown link to `.ai-task/reports/report.html` (repo-relative, same as decision journal HTML — not a bare `file://` URL in chat).

Implementation: `scripts/ai_task/analytics.py` (networkx/numpy/plotly imported lazily; `scripts/analytics.py` is a thin shim kept for direct calls with `--repo`, `--output`, `--since`, and `--last`).

## User Notes

Use `ai-task note` while agents are running:

```bash
ai-task note "do not change the public API in this task" --run-id <run-id>
```

Notes are appended to `.ai-task/inbox.jsonl` and attached to the run when a run id is provided.

## Tests

This kit ships no test suite for the CLI. Exercise live dispatch separately in a disposable project.
Component tests using historical inputs do not establish public CLI delivery.

`status --json --current-attempt` includes `dependency_cycles` when `Depends on` forms a loop (warnings also print on `plan`).

### Explicit native session continuation

`session-resume` continues one inactive blocked/failed ZCode or local Devin run;
it is separate from `resume`, which sends SIGCONT to a paused process:

```bash
ai-task session-resume RUN_ID --prompt "Continue the assigned task" --dry-run
ai-task session-resume RUN_ID --prompt "Continue the assigned task" --timeout-seconds 3600
```

Continuation is explicit after provider availability returns. Active cooldowns,
conflicting pins/leases, another active/review/recovery attempt, closed tasks,
unfinished dependencies, current DoR/human/routing restrictions, missing original worktrees and missing/ambiguous native
identity refuse before launch. There is no latest-session guessing, automatic
provider call or backend fallback. Superseded runs cannot continue. Execution
currently requires POSIX process groups; other hosts can inspect `--dry-run`.
The deadline is bounded (1–86400 seconds); the invocation owns and terminates its
new process group. Inspect interrupted controllers through normal recovery.

ZCode binds one root native session in its run-owned database to the original
cwd. Resume rehydrates only managed login files into the same marked private
home, passes exact `--resume ID`, then removes copied `.zcode/v2` credentials
again. It never copies the seed's conversation history. Devin headless calls add
`--export <run-dir>/devin-session.json`; the ATIF `session_id` binds continuation.
Devin's native session remains vendor-owned; ai-task neither copies nor deletes
personal Devin credentials or session storage. An early failure before export,
an unsupported export schema or a deleted native Devin session requires manual
inspection; export is not imported as a replacement native session.

Unchanged recorded risk confirmation remains valid. For keyword-only acknowledgements or changed gates use explicit `--risk-ack REASON` or `--confirm-risk`; a keyword acknowledgement never clears priority approval. Dry-run does not log an acknowledgement.

Devin continuations keep separate `native-resume-N-devin.json` exports. A missing new export retains only the earlier verified binding and records the missing current provenance; an export with another identity requires recovery and never rebinds the run.

The saved argv recipe retains its model/permission choices; wrapper policy and
effort are unchanged. Resume does not attest to a provider's effective model.
Each continuation keeps old output, records a new attempt/timing interval, and
returns successful work to pending Verify and independent review. It never
approves or closes the task. Failed-attempt classification reads only current
output. Usage keeps the existing per-turn replay protection: missing native
counters/turn identity remain unknown rather than adding guessed spend.

Checkout maintenance also accepts inactive `superseded` attempts.
It still preserves bytes and immutable restore mapping before native release;
active, review, recovery, lease and pin protections apply. Releasing a checkout
does not delete its run logs or usage history.

### Opt-in ZCode

Run `ai-task policy sync` to add the `backends.zcode` recipe, then select
it explicitly with `Agent: zcode`, `run --backend zcode` or `pin zcode`.
The bundled recipe is enabled after authenticated GLM-5.3 worktree acceptance
on CLI 0.17.1. It is still selected only through an explicit routing choice.
Automatic routing, host inference and fallbacks keep their existing values.
Disabling `backends.zcode.enabled` survives even a forced policy sync.
The supported CLI baseline is **0.17.1**, verified against the official ZCode
app v3.18.2 source. The current qualification install is CLI **0.17.3** from
the official app v3.19.0 (bundle SHA-256 `6b84e928…fb0ea`), and the
selection/capability behavior below is pinned against that producer. The app
and CLI have different version numbers; check `zcode --version` and
`zcode doctor --json` on the machine running the worker.

The runner passes the packet as one `--prompt` argument and the actual run
directory through `workspace_arg = "--cwd"`, including when worktrees are off.
`workspace_arg` is also available to custom backend wrappers. Existing Cursor
recipes keep `--workspace`. The recipe disables the interactive question/plan
tools, requests JSON and disables color. Raw stdout retains the JSON envelope
(including session and trace ids); `final.md` contains its `response` string.
Invalid JSON fails the run instead of presenting it as completed work.

**Permission boundary.** ZCode's `--mode yolo` provides no sandbox. The working
directory and isolated home do not stop Bash or file tools writing elsewhere.
Select this backend only where the operator accepts that permission boundary;
use an external container or OS sandbox when filesystem confinement is required.
ai-task does not silently weaken the Claude or Codex worker sandbox.

**Login seed.** Each launch receives separate `HOME`, `USERPROFILE` and
`ZCODE_DATA_BASE_DIR` under its private run directory. The runner copies only
provider/login files from a managed seed home, never personal sessions, hooks,
plugins or memory. It removes inherited ZCode storage/session/log/config path
overrides. The default seed is `~/.zcode/ai-task-seed`; choose another with
`ZCODE_AI_TASK_SEED_HOME` or the backend's `zcode_seed_home` (absolute path).
The caller's environment and global ZCode files stay unchanged. The run uses the
official minimal runtime settings, disabling optional MCP, subagents, memory,
plugins, skills and hooks; project configuration remains subject to vendor precedence.

ZCode encrypts OS-keychain credentials against their path, so copying a normal
desktop login to another home cannot work. Create a dedicated seed using
ZCode's supported managed secret file, then log in there:

```bash
ZCODE_SEED_HOME="$HOME/.zcode/ai-task-seed"
python3 -c 'import pathlib,secrets,sys; p=pathlib.Path(sys.argv[1])/".zcode/v2"; p.mkdir(parents=True,exist_ok=True,mode=0o700); key=p/"credential-secret"; f=key.open("x"); key.chmod(0o600); f.write(secrets.token_urlsafe(48)); f.close()' "$ZCODE_SEED_HOME"
env HOME="$ZCODE_SEED_HOME" USERPROFILE="$ZCODE_SEED_HOME" \
  ZCODE_DATA_BASE_DIR="$ZCODE_SEED_HOME" \
  ZCODE_CREDENTIAL_SECRET_FILE="$ZCODE_SEED_HOME/.zcode/v2/credential-secret" \
  zcode login
```

Create that key once; never overwrite it for an existing seed. Configure the
seed's provider/model using ZCode's own configuration format. For re-login,
repeat only the `env ... zcode login` command with the same key. File credentials
and provider configuration remain private (0600); the copied run home is 0700
and its credential namespace `.zcode/v2` is removed at finalization, including
successful, auth/limit and detached completion. The private home and native
`.zcode/cli/db/db.sqlite` remain for explicit continuation.
Before native retention the entire copied home was deleted, which destroyed native
context after a limit. Missing old homes cannot be reconstructed. An interrupted supervisor can leave copied credentials behind. For a
stopped run, active reconciliation can clean up after the recorded PID is
gone. Reading `status` alone never performs this cleanup. Do not commit or archive
seed/run credentials. Native context can contain private conversation content;
keep it inside ignored run storage, subject to existing run retention.

For `backend_unusable`, inspect the native error before starting sign-in.
`Select a model before sending a message` means model setup is incomplete.
Do not repeat login for this message. Check the model configured for the
invocation or seed and use only the owner's authorized selection. If no
selection is authorized, ask the owner which model to use.

If an isolated worker reports a login failure, check the owner's consent
as described below. Repeat the supported login inside the managed seed with
its existing secret file, even if the desktop app is signed in. The desktop
login and seed are separate. With `zcode login zai --no-browser --json`, use
the installed browser skill to open the authorization URL printed on stderr.
Inspect the page and complete only the authorized steps. The final JSON
status ready confirms login alone.
If consent or the native waiting process expires, start a fresh login flow rather
than reuse the old URL. For a desktop-bundled shim, pass the same installed
built-in-provider asset override during login and worker launch when required.
Verify recovery on the same delegated run. In `usage report`, compare
the native usage counters, check that repeated observation keeps one record, and
check removal of `.zcode/v2` while the run-owned session database remains. Keep missing effective model/effort metadata
unknown even when the login output names its selected default model.

**Owner-aware recovery of a delegated run.** An owner's granted
authorization travels with the delegated run. Before any sign-in step, read
the consent already recorded for this account and provider: the task text,
stored task notes and the owner's standing instructions. A routine step inside
that recorded consent, such as the provider's Terms, Privacy or Continue
confirmations on the same account, proceeds without a new permission request.
Missing consent, an identity-only step such as verification or payment, a new
account, or expanded legal, payment or account authority goes to the owner as
one precise question and is never inferred. After a supported login succeeds,
continue the same delegated run through its first useful native work instead
of handing a ready login back. Recovery preserves the candidate and the
retained native session: an ended attempt returns through `session-resume`,
and nothing finished is discarded to restart sign-in. Login ready, the login
output's selected model and an active chat or session are readiness states;
report the run as useful only after its first successful native tool call and
keep readiness observations separate from work evidence. An expired
authorization URL starts a fresh login flow and is never reported as work
done. A login-ready run that then hits a real auth error repeats the seed
login above and continues the same task; it does not become a task failure.
Recovery runs in the current context with no extra role or checkpoint, adds
no provider, model, plan or billing choice beyond the recorded consent, fires
no repeated paid health probes, and hands back only the step that genuinely
needs the owner.

Desktop-bundled shims may require `ZCODE_BUILTIN_PROVIDER_CONFIG_FILE` pointing
to their installed provider asset. Supply it through the backend's `env` table;
the runner preserves this immutable vendor-asset override, trims it, and
refuses when it is set but blank or unreadable — an explicit override never
falls back to the packaged asset. Prefer the standalone
CLI when the desktop shim cannot locate its assets. Transport settings
`ZCODE_HTTP_PROXY`, `ZCODE_NO_PROXY`, `ZCODE_AGENT_CA_CERT` and `ZCODE_BASE_URL`
are preserved too. Mutable file/path overrides are always isolated: admission
and the run env consume one managed-input projection, so a caller
`ZCODE_PERSONAL_PROVIDER_CONFIG_FILE`, a bare
`ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE` (native ignores it — only the
config-file variable is a bootstrap), any `ZCODE_CREDENTIAL_*`/`ZCODE_STORAGE_*`/
`ZCODE_SESSION_*` variable or personal ZCode override is discarded for
preflight and dispatch alike, and the child sees only the run-owned home.

Missing CLI is reported as unavailable before launch. Expired login and secure
credential-store errors become `backend_unusable` with the seed login fix;
missing model selection is setup-unusable too. Provider limits become `quota_blocked` with ZCode's own cooldown. Neither spends
a failed-task attempt or reserves Claude quota. ai-task does not measure ZCode
subscription usage. Limit classification requires an error exit; a successful
JSON answer mentioning limits or containing 429 in an id/count is not a cooldown.
The weekly and monthly exhaustion envelope classifies from the
provider's own `ProviderBusinessError` frame on the attempt's stderr: the run
stays `quota_blocked` with the original code, message and request id preserved,
and a reported reset is recorded with its timezone, UNKNOWN when the provider
supplies none. The cooldown follows the backend's own authority, so a weekly
or monthly window is never read as an hourly reset and no quota is cleared or
retried automatically. The current ZCode quota error ends a waited run even
when a fallback backend is configured. An earlier Claude reset cannot schedule
a retry of that ZCode attempt. Edits made before the quota stop remain in the
run's candidate and worktree even when final stdout is empty.
When an attempt ends with empty or whitespace-only stdout instead of a final
JSON (quota, auth failure or interruption), the run-owned native database is
the remaining evidence source:
the collector reads only the producer's own model_usage and
turn_usage tables for the session this run owns, one ledger observation per
turn, with the effective selection and counters imported as partial evidence.
Each continuation records its own start, finish and exit code with any new
partial observation. If a continuation produces no new evidence, its usage
is unavailable and earlier observations stay in the ledger under their
original attempts.
A nonempty unsupported or malformed final response records missing evidence;
this database fallback does not reconcile that response.
Every finalization path binds the owned session identity before the usage
capture, so the detached terminal path imports with exact attribution too.
Current versus historical attribution is decided by a bounded pre-launch
baseline: each launch watermarks the run-owned database's turn and trace
identities after the isolated home and its marker exist, inside the same
compensated pre-dispatch preparation as the environment build and the
attempt-log opens, and the exact attempt baseline is durable on disk
before the child is dispatched — not only in the post-spawn pid publish.
Every waited initial or fallback attempt, detached launch and native
continuation persists its own (a continuation re-baselines inside its
existing prepare-and-publish sequence, never a second lock or claim), and
a prior attempt or continuation baseline stays bound to its own history.
The published pre-spawn record is the complete current invocation —
exact backend, command, attempt stream paths, model and binding metadata,
baseline and start timing — committed once, so a controller lost before
or after the pid publish leaves the same truthful claim on disk. Every
finalization path — normal, stopped, error and orphan — captures against
that current published invocation under the same attempt id the ordinary
path would use, and is idempotent; an existing `attempts` entry is
history, never proof that the in-flight invocation was captured. An
unstarted claim compensates by restoring or removing only the claim its
invocation published: a detached launch drops its own committed record,
lease and quota claim while a continuation restores its last committed
terminal record, including any recovered launch binding — prior attempts,
retained source and the session database are never touched by either.
An ordinary failure in that
preparation receives the existing
compensation — a waited attempt hands the work to the next configured
candidate, a detached launch leaves no durable record or copied
namespace — while an operator interrupt cleans up and propagates without
spawning a fallback behind it. The baseline's ordinary incomplete result
is explicit unknown evidence, never a launch gate: a verified absent
database is a complete empty baseline, an unreadable, refused or
oversized one is explicitly incomplete, and nothing old is silently
promoted to current. Only turns and traces the baseline does not name may
import as the current invocation's work; everything else stays preserved
with `native-db-historical` attribution and never receives the new
attempt's timing, exit or selection labels.
The canonical invocation identity is the owned session plus the turn, or
the trace when the final JSON carried one. Both ingestion directions —
final JSON first or database first — reconcile through the same persisted
alias set, so the one canonical operation counts once regardless of
observation order, while every issued receipt stays resolvable with its
original invocation attribution: a folded receipt is a tombstone
redirect to the canonical operation — counted as spend once, the earliest
issued receipt owning it — and invocation labels (run, attempt, requested
selection, timing, exit) fill only from a proven receipt of the same
invocation, never from another invocation's evidence. Selection and
counters reconcile only with model records on the turn's own trace and
only in terminal producer states — a completed request or a real provider
error is legitimate partial evidence, a still-running record attests
nothing and is reported as a conflict; an unfinished turn summary's zero
defaults never become measured zeros, with the terminal requests'
attributable counters standing in and unknown otherwise. Counter
completeness is reconciled per axis: a verified complete snapshot of the
same operation replaces a recorded subset value on the axes it covers —
it never adds on top — an axis it cannot attest stays unknown rather than
inheriting a partial sum, and exact contradictions still refuse. The
schema is verified before any read, only allowlisted columns are read —
never message content, raw provider payloads or credential namespaces —
every selected text cell is byte-bounded in SQL and its complete value is
validated. A symlinked or foreign database, an unsupported schema or an
oversized or malformed identity refuses the import explicitly. The ledger's
session/turn key keeps a repeated observation or a same-session
continuation from double-counting, the effective selection is recorded
beside — never over — the requested one, and context occupancy never
becomes spend.
Model/effort stay with the seed's provider configuration;
the launcher reports the CLI default when its argv contains no model override.
A per-invocation selection overrides this for one dispatch:
`run --zcode-model <provider/model> --zcode-effort <level>` writes the
requested provider and model (the vendor configuration's own
`defaultModelSelection.providerId` and `defaultModelSelection.modelId`, named
in the combined form the CLI reports) and the native reasoning level
(`defaultModelSelection.options.reasoningLevel`) into the run-owned copy of
the seed's provider configuration. The preflight resolves the complete
selection the way the installed CLI 0.17.3 resolver does before anything
dispatches, on exactly the inputs the run env will see: one managed-input
projection feeds admission and run-home preparation alike, so the checked
credential secret is the adjacent seed file the child's copied namespace
receives, never a caller-supplied key. The seed and the installed built-in
registry are decoded under
the vendor's strict schemaVersion-1 schema — a bool literal is not the
integer version, a non-finite JSON number refuses at parse, a personal
`"group": null` is the vendor's supported absence that keeps the builtin
family owner through the overlay, and `defaultModelSelection` provider/model
ids and its reasoning level decode under the vendor's `trim().min(1)`, so a
padded spelling binds its canonical form and a whitespace-only id is empty —
provider rules merge over their
template, account providers are entitled only by the standalone catalog the
CLI records support for (account access mode `individual-coding-plan` only;
an api-key provider is supported), model membership comes from the resolved
provider's model list, the effective model configuration composes the
ordered model/model-api/provider-site/template-model/exact overlays
(including null-cleared capability), provider-site base URLs are compared
under the vendor's literal WHATWG `new URL()` normalization — run once per
capability load in the bounded Node helper, so an encoded `.%2e` segment
resolves as its parent and a three-dot spelling stays an ordinary segment;
the same facts gate every URL the schema or the merged completeness check
accepts, so a spelling `new URL()` cannot parse refuses at the boundary that
owns it and a WHATWG-valid `ftp:` or slash-less `https:` form stays
supported; every `modelMatch`/`apiTypeMatch`/`baseUrlMatch` pattern is
compiled and tested through the vendor's own primitive —
``new RegExp(`^(?:${pattern})$`, insensitive ? "i" : undefined)`` — batched
into the same bounded Node facts pass for both decode-time compile validity
and resolver matching, never Python's `re`, whose grammar admits `(?P<x>…)`
the vendor rejects, rejects `(?<x>…)` the vendor accepts, and folds Kelvin
U+212A to `k` and Arabic-Indic digits into `\d` where the vendor does not;
the option-map DSL lexes numbers on ASCII digits only — a Unicode digit tail
in any integer, fraction or exponent position is an unsupported token — and
skips the ECMAScript whitespace set including U+FEFF while U+0085 and
U+001C..U+001F terminate tokenization, inside and around maps alike, with
quoted literal contents untouched; schema `min(1)` is raw string length on
fields the vendor does not trim — provider/template/exact-rule ids, regex
patterns, API keys and reasoning-value entries keep their bytes — while the
`trim().min(1)` fields above and model membership lists normalize with the
native `String.trim` set only; and the effort tier must be one of the
model's declared reasoning values. Only enabled, complete, entitled,
executable and visible providers and models admit; the same native
capability view validates every managed headless launch — flagged or not —
and every native continuation. Unverifiable capability refuses with the
operator fix instead of becoming permission or a silent registry fallback.
The seed, the policy file and other runs stay byte-identical, and the launch
refuses before dispatch when the seed's configuration cannot be decoded by
the vendor schema, when it cannot carry the selection, when an id is
malformed, or when the flags target another backend or mix with
`--devin-model`/`--codex-effort`. Every ZCode dispatch records the full launch
binding — the complete selection object the launch ran with, requested fields
merged over the seed's current values — beside the requested selection and
its source; the zcode argv carries no model override, so the effective model
and effort stay unknown until native evidence supplies them, and a written
configuration or a ready login never attests provider execution. A final JSON
keeps its counters and observation ID. The run can add model and effort from
terminal database records when a unique turn in its owned session matches
the final trace and any reported turn ID. The turn must be new since the
attempt started, and its selection must agree across the matching requests.
The run reports known differences in model and effort independently. A native
continuation rebinds that recorded binding wholesale — complete evidence on
its own, with no dependence on the seed still carrying a default selection —
and refuses when the current seed can no longer define the bound provider or
model, so seed drift after login never reaches the retained session; a
different selection needs a fresh run, never a silent rebind. A ZCode
fallback attempt under a non-ZCode primary resolves and records its own full
binding before its child starts, per attempt, so a later continuation
rebinds what that attempt actually ran rather than a default borrowed from
the drifted seed. A run whose record predates full-binding provenance
recovers the launch selection only from the ownership-checked run-owned
provider configuration the launch itself wrote — the requested
provider/model/effort fields alone are not complete evidence, because
unknown original options cannot be assumed absent. That evidence is read
behind the same no-follow, regular-file, size-bounded barrier the session
capture and credential cleanup use: a symlinked `.zcode`, `v2` or
`provider_config.json`, an escaped or special source, an oversized file, or
an inode exchanged mid-read is refused BEFORE its content becomes binding
evidence, so linked or foreign material can never be persisted as the run's
selection. The recovered binding persists to the run record before the
run-owned credential namespace is rebuilt, and the continuation refuses
before any mutation when neither source exists. The run environment itself
is staged beside `.zcode/v2` and committed atomically only after every
fallible step — the credential copy, the selection write and the runtime
config — succeeds: a refused or interrupted build removes exactly the
mutations it made and restores an older retained namespace, never deleting
unrelated credential material, the native session store or the home marker
as generic compensation. Every owner finishes that local preparation — the
environment build and the attempt-log open — before publication or
dispatch: a waited attempt reports the unusable backend and hands the
task to the next candidate with no orphan RUNNING record, lease, published
pid or copied credentials, and an operator interrupt in the same
never-spawned window is terminal cancellation, not a provider failure —
the run is recorded `stopped`, its lease and quota reservation are
released, the fresh copied namespace is removed, and no fallback attempt
launches behind it; a detached launch dies before any durable record
exists, with the same interrupt cleaning the fresh credentials before it
propagates; and a continuation completes the rebuilt environment and the
exclusive log generation inside the same atomic claim, where a preparation
failure leaves the original terminal record, its streams, diagnosis and
history untouched, with no lease, no continuation entry and no half-copied
credentials.

See the [vendor contract](vendor-contract.md#zcode) and repeat the
live scratch-worktree probe before upgrading this integration.


### Same-candidate full checkpoint retry

`wave-checkpoint retry-full ID --revision SHA --reason "prepared missing runtime" --evidence .ai-task/prepared.json` re-arms only a failed full branch. Then run the original required `wave-checkpoint full` command. This is an explicit repair operation, never an automatic retry loop or PASS reuse. It requires exact clean HEAD, no untracked source, a finished passing canonical review for the same revision, no invalidated checkpoint and fresh regular bounded JSON preparation evidence. Running, passed or canceled full branches and changed candidates refuse. Code/test changes still require a new candidate and fresh affected independent review.

The project-owned evidence schema is `{ "revision": "<full SHA>", "status": "passed", "changed_input": "prepared pinned runtime metadata", "prepared_at": "<timezone-aware ISO timestamp>", "joined": true, "cleanup": [] }`. Generate it only after the actual preparation/probe and physical cleanup; it is the operator's attestation, not automatic verification of native runtime content. Store it inside the repository, usually ignored `.ai-task/`; symlinked, oversized, stale, incomplete or wrong-revision evidence refuses. State retains its path and SHA-256, the failed full attempt, review identity and both timing intervals. The re-armed branch is bound to the original required command and hash; substitution is refused before execution. Keep the prior receipt file. `retry-full` never runs the full check, grants approve or changes models/effort. Readiness returns only after a fresh successful full result.

If the evidence file changes while being opened or read, the full branch stays failed and the existing review receipt stays available.

For Verify preparation use profile `prepare_commands` as documented in [Verify](ai-task-verify.md). Run Verify through `--run-id` to resolve the exact worktree, rather than `--task-id` in an unrelated main checkout.

Self-test distinguishes an artifact-only `.ai-task/` from runtime opt-in. Local reports without `config.toml` or a `policies` namespace do not initialize a runtime or require a default policy. A configured or partially configured runtime still receives normal policy/backend validation and real errors.

## External results

Use the installed CLI from the primary project. Manual Git projects need no
runtime initialization. The first command connects this physical project
to the local user's private ledger. It grants no cleanup rights.

```sh
ai-task results connect
ai-task results register evidence "$REPORT" --task T-1 --producer manual --purpose diagnosis --pin
ai-task results audit --inspect "$UNCLAIMED"
ai-task results --seconds 10 --entries 10000 --bytes 104857600 audit
```

Register each finished object by absolute physical path before handing it
out. Keep the returned id. Use `ai-task results pin ID` to protect it and
`ai-task results unpin ID` to remove that veto. The optional
`--keep-seconds` sets a minimum age. Evidence and observed checkouts stay
under protection. A repeated registration must match the original.
Use a fresh path for each generation. Audit reads only registered paths
and optional explicit inspection targets. Logical bytes count each file
identity once across groups. An incomplete report gives lower bounds.
Keep paths and provenance local. Share only aggregate counts.

The local ledger lives in `~/.ai-task-results` and uses a nonblocking
directory lock. Use one trusted local account and a stable home. Preserve
this directory with the results. A different root, Git directory or
lifecycle binding needs a fresh connection. Do not copy claims between
projects. Stop using these optional commands to roll back.

### Pilot builds

Give each app its own producer name. Register only its immutable signed
bundle as `pilot`, with `--reproducible` only if you can rebuild it.
Keep profiles, launch scripts and review records outside that bundle.
After successful signing, publication and a tested rollback, the launcher
integration must atomically publish a separate local JSON receipt with
exactly three result ids. Use `current` for the published generation,
`startup` for the independently observed login target and `rollback` for
the verified fallback. During bootstrap one verified build can fill
several roles. Refresh this authoritative file on **every** assignment,
including a rollback. Without reliable readback leave rotation disabled.

```sh
ai-task results publish "$ID" --receipt "$ROLES"
ai-task results policy --allow pilot --budget 2147483648
ai-task results audit
ai-task results maintain --idle --apply "$PLAN"
```

The owner selects the allowed categories and a soft byte budget in one
replacement. An empty policy disables removal. Publication records the
current id and protects the observed roles. A failed publication leaves
the new generation pending. Rotation waits for maintenance. Use the
latest audit plan only in guaranteed downtime on a local Mac. Exclude
launches, writers, readers and changes to the assignments throughout the
window. The native handle check also vetoes running builds. An unreadable
or changed receipt holds the producer. A pin overrides age and policy.
The tool never rewrites the receipt or the launcher. Rebuild removed
packages from their producer if you need them again.

### Manual acceptance

Issue a fresh id for every package, including reruns of one check. Hand
that id to the reviewer. Leave a pending decision open. When the review
ends and the package can expire, finish that id. Keep a disputed build
pinned. Store reports and screenshots separately.

```sh
ai-task results register acceptance "$PACKAGE" --task T-1 --producer local --purpose review --reproducible
ai-task results finish "$ID"
ai-task results policy --allow acceptance
ai-task results audit
ai-task results maintain --idle --apply "$PLAN"
```

Check the proposed paths and compare the returned before and after reports.
Run another audit after a failure. An interrupted removal keeps its id and
staging path. In downtime use `ai-task results recover ID --idle` to return
an intact package to its original location under a pin. Inspect partial
or conflicting copies separately. Never issue their names again while
the original claim is unresolved.

### Dependency reserves

Isolate just the dependency payload outside every checkout. Register its
first immutable copy as `dependency`. Leave patches, reports and working
copies alone. Keep the primary available and include the private ledger
in your own backup. For a new snapshot referencing exactly that version,
store the returned reference id in the snapshot inventory.

```sh
ai-task results reference snapshot-2 --of "$PRIMARY" --task T-1
ai-task results restore "$REFERENCE" "$EMPTY_DESTINATION"
```

For existing copies register each exact payload, then associate matching
ones with the permanent reserve. This only records the proposal.

```sh
ai-task results duplicate "$COPY" --of "$PRIMARY"
ai-task results policy --allow dependency
ai-task results audit
ai-task results maintain --idle --apply "$PLAN"
ai-task results restore "$COPY" "$ORIGINAL_PATH"
```

Restore requires an absent destination. A compaction trial restores to a
separate path and compares bytes, permissions, group, supported provenance,
modification times and internal links before removing a duplicate. For larger trees put `--seconds 180` immediately after `results` on both commands. Allow
space for a trial and count repeated reads in the scan budget. Preserve
failed trials for inspection. Different payloads need separate reserves.
This command never retires the last copy. The ledger only records how to
restore it and cannot replace a lost or corrupted primary.

### Isolated verification copies

Use a fresh physical destination for each tree. This producer records
its intent before cloning and uses an independent Git database. It can
issue a clone alone or add detached trees. Registering an existing
checkout for inventory never enables removal.

```sh
ai-task results clone "$BASE" --task T-1 --tree "$FIRST" --tree "$SECOND"
ai-task results accept-git "$GROUP" --result "$TREE_ID" --revision "$ACCEPTED_SHA"
ai-task results policy --allow checkout
ai-task results audit
ai-task results maintain --idle --apply "$PLAN"
```

Use the returned base id for GROUP. Supply the id of the tree that
produced the accepted result and the full integrated HEAD. Prefer a
detached tree for commits. Before acceptance preserve original commits
in durable branches or tags of the primary repository. For example,
after reviewing the original branch, fetch the detached HEAD into a new
branch with `git fetch "$FIRST" HEAD:refs/heads/verified-original`.
An equivalent tree at another SHA still needs the original history.
The CLI checks every object, unchanged branch inventory, local bytes,
ignored files, Git registrations, locks and open handles. Extra branches,
unsupported metadata or pending work hold the group. Preserve local
changes and repeat acceptance after resolving the cause.

The plan lists linked ids before the base. Git removes each linked tree
without force. The private clone expires only after the last registration
is gone. If a link operation loses its response, inspect both paths,
then use `ai-task results recover "$GROUP" --idle` and audit again.
Conflicting registrations require separate inspection.

### Connect an existing project

Run the current installed CLI from the primary checkout. Keep a single
local home across publisher, reviewer and coordinator. For a manual
project or an existing ordinary v2 project run `ai-task results connect`.
Save the project id locally. Repeat to see the effective permissions.
This creates no runtime, adopts nothing and starts with removal disabled.
Review specific existing paths with `ai-task results audit --inspect "$PATH"`.
Identify the original producer and its exact payload before registering
anything. Leave unknown and unique data alone. Register existing
checkouts only for observation. Only a group created by `results clone`
can expire.

A reports-only `.ai-task` directory still permits manual maintenance.
Check `ai-task self-test` when lifecycle status reports legacy with an
empty project id. Configuration, policies, state or runtime journals
require inspection even when their setup is incomplete.
A legacy runtime permits external accounting only. Follow the
[offline migration procedure](#manual-migration-during-guaranteed-downtime)
when authorized separately. For a manual connection that predates v2,
use `ai-task results connect --previous "$OLD_ID"` **instead of** the first
connect after switching to v2 in the same physical project. It transfers
the existing claims with cleanup disabled. A replacement project cannot
inherit them. Inspect interrupted operations first. Leave the old ledger
intact when a full migration changes physical identity.

To authorize automatic maintenance, the owner must guarantee downtime
for the external results as well as for the project. Set
`guaranteed_wave_downtime = true` in the active policy's cleanup table
for an ordinary Mac v2 project. Choose the permitted categories in one
command. This example sets a 2 GiB warning threshold.

```sh
ai-task results policy --allow pilot --allow acceptance --allow dependency --allow checkout --wave --budget 2147483648
ai-task storage audit --json
ai-task housekeeping --phase wave --json
ai-task housekeeping --phase close --json
```

The last accepted member requests the same full wave window. A pending
member gets an inventory only. The coordinator checks the project lock,
writer sessions and pending operations before applying policy. Explicitly
limited passes, storage audit and close only inspect external results.
Inspect a blocker with `ai-task results audit`. Resolve the reason and
repeat the wave in downtime. A manual project uses the audit plan with
`results maintain --idle` instead. Use `ai-task results policy` with no
arguments to stop all rotation. Ordinary policy sync cannot enable it.

The external_results summary reports logical bytes by category before
and after, growth since the last complete maintenance, reasons, skipped
entries and budget pressure. The first baseline is zero. Missing or
partial observations are lower bounds. The threshold is advisory. Zero
turns the warning off. Local audit defaults to 60 seconds, 200000 entries
and 32 GiB of reads. Full wave integration has the same independent
allowance. Other boundary summaries normally allow five seconds. Use
larger explicit results limits for a reviewed pass on a large project.
No recursive scan runs during ordinary status.
