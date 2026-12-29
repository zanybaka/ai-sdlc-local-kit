# Single Task Command Router

Use skill: "sdlc-implement-task".

Additional skills loaded by that workflow when relevant:
- "sdlc-contract-guard" (if contracts/schemas/APIs change)
- "sdlc-verify-dod"
- "sdlc-docs-update"

## Step 0 — detect `.ai-task/`

For an existing runtime, inspect `ai-task lifecycle status` from the primary checkout. Managed delivery below requires v2 in a Git project with worktrees enabled. Treat a legacy runtime as read-only until explicit migration. An ordinary IDE task can use the manual backlog workflow without initializing or migrating anything.

## Task selection

### Working v2 project

From the target project's primary checkout run `ai-task plan --strict --batch 1 --json`. For a next-task request, use the eligible ID in `batch`. Respect scope on a named request. If the batch is empty, inspect `blocked_by_deps`, `owner_only_task_ids` and `wave_capacity`. Report the reason and resolve readiness or capacity before picking work.

### No runtime or a read-only legacy project

Use `ai-task backlog-order --autonomous --json` from the project root. This is a candidate order. It excludes `Agent: human` tasks but can still list their dependents and other unresolved tasks. Read warnings and check the actual blocks. Only pick an open task in scope whose `Depends on:` IDs are all delivered (`[x]` in the active backlog, `backlog/archive/tasks/` or `backlog/archive/BACKLOG-*.md`). Missing, canceled, deferred, failed or open prerequisites block the dependent. Never automate owner-only work, even by explicit ID.

If no eligible task remains, report blocked and owner-only work separately. Inspect the active backlog for owner tasks because the filtered list can be empty. Hand unresolved cycles or missing IDs to **ai-task-product**. Keep the legacy runtime read-only. If the diagnostic command is unavailable, inspect the backlog manually and apply the same checks.

## Execution

- Execute the listed skills in order, minimal in-scope implementation.
- Re-check PRD/TECHSPEC before coding.
- Apply contract/verification/documentation gates per `AGENTS.md` and skill rules.

## Output

- Updated code and tests.
- Status flip in `backlog/tasks/[TASK-ID].md` plus the regenerated `BACKLOG.md` index (`python3 "$KIT/scripts/backlog-store.py" --repo . regenerate` (from the project root with `KIT` set to the absolute kit path)); in a non-migrated repo, `BACKLOG.md` inline. A `Progress:` line under the task title (required), updated `CHANGELOG.md`, ADRs when required, and `tasks/[TASK-ID].md` only when there is something to keep beyond them.
