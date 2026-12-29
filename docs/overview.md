# Deliver a change with the local kit

Suppose a user wants a CSV export of completed tasks. Start in the project
checkout after [installing the kit](../SETUP.md) and
[connecting the project](../SETUP_NEW_PROJECT.md). Keep the same acceptance
example as you move between sessions.

## Agree on the result

1. Ask [sdlc-prd-interview](../skills/sdlc-prd-interview/SKILL.md) to record
   who needs the export, which tasks count and what stays out of scope in
   `docs/prd.md`. Agree on a concrete check. Given one open task and one
   completed task titled "Tea, milk", the reader should see just the completed
   task and its entire title in one cell.
2. Ask [sdlc-techspec-interview](../skills/sdlc-techspec-interview/SKILL.md)
   to write `docs/techspec.md`. Decide where filtering belongs, which columns
   to emit, how to handle an empty result and how to test the command.
3. Use [sdlc-backlog-decompose](../skills/sdlc-backlog-decompose/SKILL.md)
   for the initial backlog and [sdlc-backlog-add](../skills/sdlc-backlog-add/SKILL.md)
   for later requests. Have [ai-task-product](../skills/ai-task-product/SKILL.md)
   check priorities, dependencies and verification profiles before managed work.

## Write a task someone else can finish

For a Python project with the `python-quick` lint profile, the first
[task block](ai-task-backlog-contract.md) could look like this.

```md
- [ ] CSV-001 Serialize completed tasks
Task Context
Use the standard CSV library. Keep input order and write id and title.
Task DOD
Read the output back with a CSV reader. Check a comma in the title,
an open task omitted from the output and headers alone for empty input.
Run python3 -m unittest discover and the project lint check.
Priority: P2
Size: S
Depends on:
Agent: auto
Docs: docs/techspec.md
Verify: python-quick
```

Add CSV-002 for the command and its end-to-end check with
`Depends on: CSV-001`. The scheduler waits for CSV-001 to close. The lint
profile checks lint only. Run the unit tests separately. Pick a
[verification profile](ai-task-verify.md) that fits your project.

For a generated v1 backlog, [refresh the index and CI guard together](ai-task-backlog-contract.md#the-generated-index-root-backlogmd) before writing new tasks. Review any local changes first. Keep using the current kit while a project has older vendored tools.

For a new inline backlog, start with task blocks under a phase heading in `BACKLOG.md`.

If the project has a file per task, set `KIT` to the absolute kit path and
work from the project root. For each new task, choose an unused ID from the
[registry](ai-task-backlog-contract.md) and run
`python3 "$KIT/scripts/backlog-store.py" --repo . add --help` for the required
arguments. Use `add` to create the file, update the registry and rebuild the
index. Use the actual first ID in the second task’s `--depends-on` argument.

To change an **existing** task, edit its file in `backlog/tasks/` and run
these commands. They also work without a runtime.

```sh
python3 "$KIT/scripts/backlog-store.py" --repo . regenerate
python3 "$KIT/scripts/backlog-store.py" --repo . check
```

## Work without a runtime

Run `ai-task backlog-order --json` to see the order including dependent
tasks. Check readiness separately. Start CSV-002 only after CSV-001 passes.
Choose [sdlc-implement-task](../skills/sdlc-implement-task/SKILL.md) for one
task or [sdlc-implement-all](../skills/sdlc-implement-all/SKILL.md) for all
open tasks in sequence. The second skill uses a fresh agent context per
task in the same checkout. Keep one writer active at a time.

Give each session the card, project rules and relevant specs. Ask for the
changed files, test results and remaining risks. Before accepting the export,
run the command and read its CSV with the agreed example. For independent
review give a fresh session the requirements and diff. Return a failed case
to the implementer and check the fix. Record the outcome under `Progress:`
and update the changelog. This path needs no `.ai-task/` directory.

## Check the platform

Use Python 3.11 or newer for the CLI. For managed worktrees use Git with
reflogs and `git show-ref --exists`. Use a local filesystem with POSIX
ownership and permissions. On macOS the project journal needs APFS.
The PowerShell setup scripts do not provide the ownership checks needed
for the v2 runtime on native Windows. Use the manual workflow there.

Legacy migration and maintenance that checks open files on a Mac require
macOS. Linux users should keep existing legacy data intact. Check the
[platform and storage conditions](ai-task.md#resource-journal-rollout)
for each operation. Provider logins, permissions and costs depend on
your [worker choice](vendor-contract.md).

## Coordinate workers in separate checkouts

Run `ai-task lifecycle status` in the primary Git checkout. Only initialize
a new project with `ai-task init` if you want managed delivery. An untouched
project can report `legacy` with an empty project ID. Check for existing
state with `ai-task self-test` and inspect any runtime files first. For an
existing legacy runtime read the [migration procedure](ai-task.md#manual-migration-during-guaranteed-downtime).
There is no reverse conversion command. Keep every copy during a hold.

Ask [ai-task-teamlead](../skills/ai-task-teamlead/SKILL.md) to check readiness
and [plan a wave](ai-task-delivery-waves.md). A wave groups tasks for delivery.
Start with just CSV-001. For larger batches check dependencies, file overlap
and available capacity before starting any parallel work.

```sh
ai-task dor --task-id CSV-001
ai-task plan --strict --json --batch 1
```

Choose the executor explicitly. A headless backend starts a provider
process. An [in-session backend](ai-task.md#in-session-executor) prepares
the checkout and task packet. The teamlead launches a fresh agent for
each task. For Codex set `MODEL` to an available model and choose a fresh run ID for each attempt.

```sh
RUN=csv-001-a
ai-task run CSV-001 --run-id "$RUN" --backend codex_subagent \
  --codex-model "$MODEL" --codex-effort medium --no-provider-probes
```

Confirm the run ID and packet. Record `ai-task worker-event "$RUN" launch`
just before dispatch. Give the worker its packet and checkout, using the same
model and effort. Confirm actual work. While checks continue use
`ai-task worker-event "$RUN" progress`. Record `ai-task worker-event "$RUN" result`
when the final answer arrives. On success, save the worker's final answer
in a UTF-8 file outside the checkout. Set `REPORT` to the absolute path of
that file and run
`ai-task worker-done "$RUN" --outcome success --final-file "$REPORT"`.
Add `--agent-id` for a known Claude agent.
For a task failure use `--outcome failure` with a short, safe cause in `--note`.

If the worker stopped with incomplete work, preserve the draft and use
`ai-task worker-done "$RUN" --outcome partial --worker-stopped`.
Only for an explicit provider limit that stopped the worker, use
`ai-task worker-done "$RUN" --outcome limited --worker-stopped --limit-signal rate_limit`
or choose `quota_exhausted` for exhausted quota. Omit metadata and report text.
Check [recovery and late activity](ai-task.md#in-session-executor) before retrying.
Only success proceeds to Verify.

The separate [manual handoff](ai-task.md#accepting-a-local-v2-commit)
with `--issue-only` starts no agent and requires verification in the issued
checkout. It cannot use the managed run verification below.

## Check and accept the same commit

For the managed run, the worker leaves the changes for the teamlead to
commit. Set `WORKTREE` to the assigned checkout from the run record. The
teamlead inspects the diff and untracked files there, checks the CSV-001
status, progress and changelog, regenerates the index if present and stages
only the reviewed task files. Then prepare the candidate and test it.

```sh
git -C "$WORKTREE" diff --cached
git -C "$WORKTREE" commit -m "CSV-001 Serialize completed tasks"
SHA=$(git -C "$WORKTREE" rev-parse HEAD)
(cd "$WORKTREE" && python3 -m unittest discover)
git -C "$WORKTREE" status --short
```

Stop on any failure, zero discovered tests, missing CSV cases or a dirty
checkout. Attach the unit test command, count and result for `$SHA` to the
review separately from the `python-quick` lint report. Return to the primary
checkout for the managed commands.

1. Run `ai-task verify --run-id "$RUN"`. If the profile has no verification
   commands, including `none`, stop. Choose a relevant configured profile and
   rerun `ai-task verify --run-id "$RUN" --profile PROFILE` with its name.
   Check `ai-task verify-receipt --run-id "$RUN" --json --schema-version 2`.
   Require `status` equal to `passed` and `revision` equal to `$SHA`.
   Exit code 0 alone can mean the receipt is unavailable.
   Prepare a fresh packet with `ai-task review "$RUN"`. Have a fresh [reviewer](../skills/ai-task-reviewer/SKILL.md)
   compare the actual change and test evidence to the task. Record the
   [review session](ai-task.md#independent-review-and-timing-through-the-accepted-commit)
   against that candidate commit. For an integrated wave, bind all members and
   required final checks to one candidate with `wave-checkpoint`.
2. The teamlead checks the result against the user example and records
   the verdict. For rework, send the failing CSV example back and choose
   [a repair in the current worktree or a new attempt](ai-task.md#repair-a-reviewed-candidate-in-v2).
   Keep the rejected revision and findings. If you issue a new attempt,
   update `RUN` and `WORKTREE` and explicitly transfer any needed edits.
   For either path, update `SHA` after the repair and repeat the affected
   tests, configured Verify and independent review with a new session ID.
3. After approval, integrate the reviewed revision. Check the task status,
   progress, generated index if present and changelog. If integration
   changes the commit, refresh `SHA` and repeat the required checks and
   review. Record the accepted commit with
   `ai-task complete "$RUN" --accepted-commit "$SHA"`. For explicitly
   local delivery use `ai-task release "$RUN" local-only`.
   Inspect remaining holds and plan again before dispatching CSV-002.

## Keep external results accounted for

In a manual or managed Git project, use `ai-task results connect` in
the primary checkout before creating external packages. Register each
finished object by exact path, producer, purpose and task. Keep the ID
with the review request. Use `results clone` for an independent copy and
`results audit` to check usage. Keep evidence separate from disposable
packages and leave pending decisions open.

[External results](ai-task.md#external-results) covers pilot builds,
manual acceptance, dependency reserves and verification copies. Connection
grants no cleanup rights. Finish only the reviewed ID. Removal requires
separate authorization, the applicable policy and guaranteed downtime.
Keep unknown files intact.

See the [threat model](threat-model.md) before trusting task input or
third-party code. The [operator guide](ai-task-teamlead-sdlc.md) explains
the roles, and the [CLI reference](ai-task.md) covers recovery and
continuation.
