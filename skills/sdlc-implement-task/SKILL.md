---
name: sdlc-implement-task
description: Run the next open task from BACKLOG.md (`- [ ]` only; skip `- [~]` and `- [x]`) with minimal in-scope changes, verification, and doc updates. Use when the user wants one backlog task shipped, "next task", or same intent as the Cursor slash command /sdlc-implement-task.
---

# Implement a single task

Use this skill as the core single-task delivery flow. Additionally load when relevant:

1. **`sdlc-contract-guard`** — contracts, schemas, or public APIs change.
2. **`sdlc-verify-dod`** — checks and Definition of Done before handoff.
3. **`sdlc-docs-update`** — changelog, ADRs, task reports.
4. **`sdlc-closing-check`** — the last step, after the push or rollout.

Before implementation, the executing agent uses the [stage recommendations](../ai-task-teamlead/reference.md#codex-model-and-effort-by-stage) for new Codex assignments, selects effort, prepares risky first attempts and responds to rework using the [shared delivery procedure](../ai-task-teamlead/reference.md#bounded-delivery-and-slowdown-response). Resolve that reference from the installed `ai-task-teamlead` skill. Apply it directly in chat as well as in a worker packet; small local work keeps its short path. This needs no extra owner prompt or `.ai-task` initialization.

Scheduling: [backlog contract](../../docs/ai-task-backlog-contract.md) (**explicit-deps**: `Priority` + `Depends on`; file order is tie-break only).

## Step 0 — detect `.ai-task/`

For an existing runtime, inspect `ai-task lifecycle status` from the primary checkout. Managed delivery below requires v2 in a Git project with worktrees enabled. Treat a legacy runtime as read-only until explicit migration. An ordinary IDE task can use the manual backlog workflow without initializing or migrating anything.

Before this step, use the shared canon's operational-maintenance route for an explicit supported reversible test/dev-switch operation or metadata correction. It runs directly in the current context, even in an opted-in repository. A task record does not require `plan`, a worker or a wave; wave scheduling below applies to actual delivery requests.

Use the runtime mode, not the presence of a directory, to choose the workflow. Only a working v2 project uses managed planning. With no runtime or legacy state, use the manual path below and skip `plan`, `dor` and `run`.

## ADR decision gate (required)

Create or update an ADR when **any** condition below is true:

1. Materially different architectural approaches (WebView vs native, sync vs async, monolith vs split).
2. Long-lived platform/framework dependency that affects future choices.
3. Public contract change needing migration or coordinated consumers.
4. Deployment, trust boundary, data boundary, or security model change.
5. PRD/TECHSPEC **ADR-CANDIDATE** realized in this task.

Do **not** create an ADR for local, easily reversible details.

## BACKLOG.md task line status

| Checkbox | Meaning |
|----------|---------|
| `- [ ]` | Open |
| `- [x]` | Done — skip |
| `- [~]` | Deferred — skip |
| `- [c]` | Canceled — skip |

## Pick the next task

### Working v2 project

From the target project's primary checkout run `ai-task plan --strict --batch 1 --json`. For a next-task request, use the eligible ID in `batch`. Respect scope on a named request. If the batch is empty, inspect `blocked_by_deps`, `owner_only_task_ids` and `wave_capacity`. Report the reason and resolve readiness or capacity before picking work.

### No runtime or a read-only legacy project

Use `ai-task backlog-order --autonomous --json` from the project root. This is a candidate order. It excludes `Agent: human` tasks but can still list their dependents and other unresolved tasks. Read warnings and check the actual blocks. Only pick an open task in scope whose `Depends on:` IDs are all delivered (`[x]` in the active backlog, `backlog/archive/tasks/` or `backlog/archive/BACKLOG-*.md`). Missing, canceled, deferred, failed or open prerequisites block the dependent. Never automate owner-only work, even by explicit ID.

If no eligible task remains, report blocked and owner-only work separately. Inspect the active backlog for owner tasks because the filtered list can be empty. Hand unresolved cycles or missing IDs to **ai-task-product**. Keep the legacy runtime read-only. If the diagnostic command is unavailable, inspect the backlog manually and apply the same checks.

## External results in manual delivery

Use [external results](../../docs/ai-task.md#external-results) even without a runtime.
Before making external packages or reserves run `ai-task results connect`
from the primary project. Register each exact payload, producer, purpose
and task before handoff. For an independent check use `ai-task results clone`.
Leave unknown data alone. Keep unique reports separate. Finish each
reviewed package by id and audit at task end. Preserve pending decisions.
Only apply authorized retention during guaranteed downtime.

## Steps

1. Select the task (see above).
2. Re-check PRD/TECHSPEC and **ADR-CANDIDATE** notes.
3. Implement with the **smallest change** that satisfies the task.
4. Run verification per project and **`sdlc-verify-dod`**.
5. **ADR gate** — create/update ADR or state «ADR not required» with one-line reason.
6. Flip the checkbox to `- [x]` in the task's own store file **`backlog/tasks/[TASK-ID].md`** and regenerate the index (`python3 "$KIT/scripts/backlog-store.py" --repo . regenerate` (from the project root with `KIT` set to the absolute kit path)) — never edit the generated `BACKLOG.md` by hand. Only edit an inline `BACKLOG.md` when there is no split store. Treat the split store as empty only when `backlog/index-skeleton.md` and `backlog/tasks/.gitkeep` exist and there are no `backlog/tasks/*.md` files. Right under the title add a **`Progress:`** line: the date, DONE, what was delivered and how it was verified. It is required. Write **`tasks/[TASK-ID].md`** only when there is something to keep beyond the Progress line, `CHANGELOG.md` and the commit: measurements, a live probe log, the reason for a decision.
7. Update **`CHANGELOG.md`** and related docs.
8. **Closing check** (`sdlc-closing-check`), before any report that the task is done or that nothing is needed from the owner. See the section below.

## Closing check

Step 8 is the skill **`sdlc-closing-check`**, which holds the whole check and is the only copy of it. Load it and follow it before any report that the task is done or that nothing is needed from the owner. Do not restate its steps here.

## Output

- Code and tests for the task.
- Updated backlog with the Progress line, changelog, ADRs as required, and a task report only when there is something to keep.
