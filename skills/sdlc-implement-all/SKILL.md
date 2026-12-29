---
name: sdlc-implement-all
description: Implements eligible autonomous tasks from BACKLOG.md sequentially, each in a fresh agent context in the main working tree. Use when the user says "run all tasks", "ship everything", "implement all backlog items", "запусти все задачи", or wants hands-free sequential delivery of every open item. Always invoke this skill instead of running sdlc-implement-task in a loop.
---

# Implement All Tasks

Before creating each Codex agent, choose its model and effort using the [stage recommendations](../ai-task-teamlead/reference.md#codex-model-and-effort-by-stage). Apply them in backlog-only mode too.

Deliver each eligible task sequentially, one agent per task, directly in the main working tree.

Scheduling: **explicit-deps** when the backlog uses metadata (`Depends on`, `Priority`). See the [backlog contract](../../docs/ai-task-backlog-contract.md).

## Step 0 — detect `.ai-task/`

For an existing runtime, inspect `ai-task lifecycle status` from the primary checkout. Managed delivery below requires v2 in a Git project with worktrees enabled. Treat a legacy runtime as read-only until explicit migration. An ordinary IDE task can use the manual backlog workflow without initializing or migrating anything.

Before `ai-task plan`, `dor`, `run`, or `backlog-order --strict`, check whether **`.ai-task/`** exists.

| Result | Action |
|--------|--------|
| **Absent** | **Backlog-only mode.** Use `ai-task backlog-order --autonomous --json` for a candidate order (no init required). Do **not** call `plan`/`dor`/`run`. Init errors from `plan --strict` are expected, not batch failures. |
| **Present** | In a working v2 project use Step 1. With legacy state, keep the runtime read-only and use manual backlog checks. |

## Steps

### 1. Build execution order (not raw file order)

Do **not** use «every `- [ ]` top to bottom» when tasks have `Depends on` or different priorities.

**In a working v2 project:**

```bash
ai-task dor
ai-task backlog-order --autonomous --json   # candidates excluding owner-only tasks
```

Use the order as a preview. Before selecting work check `ai-task dor` and preview eligibility with `ai-task plan --strict --auto-batch --json`.

**When `.ai-task/` is absent or legacy state is read-only:**

```bash
ai-task backlog-order --autonomous --json   # candidates excluding owner-only tasks
```

Treat the result as an ordered list of candidates. A task may appear before its dependencies have been delivered. A warning can accompany unresolved entries such as a dependent of a canceled task. Check the actual cards before dispatch.

For each id, extract **task body** (title line through the block until the next list item).

The autonomous list omits `Agent: human` tasks. Check the active backlog and report those separately. If no eligible work remains, report blockers and stop.

### 2. Confirm with the user

Show candidate IDs with blockers and ask for approval to implement eligible work. Wait for confirmation unless the user already said run all / ship everything / прогони всё.

### 3. Implement each task — sequentially

Before each dispatch, including after a failure, refresh `ai-task backlog-order --autonomous --json` and reread the current task blocks. Exclude `Agent: human` even if the owner-only task appeared in a previous list. A dependent of an unfinished owner task stays blocked. Select the first eligible open task in scope whose `Depends on:` IDs are all delivered (`[x]` in the active backlog, `backlog/archive/tasks/` or `backlog/archive/BACKLOG-*.md`). Missing, failed, canceled, deferred or unfinished prerequisites block their dependents. An unaccepted attempt stays failed even if its agent flipped the checkbox. In v2 refresh the eligibility preview too.

Skip blocked tasks and failed attempts awaiting repair. If no eligible task remains, stop and report blockers rather than retrying the same list. For each eligible task:

1. Tell the user: «Starting task **{task_id}**…»

2. Spawn an `Agent` (no isolation) with this prompt:

---
```
You are implementing a single backlog task in the main working tree.

## Task to implement
ID: {task_id}

{task_body}

## Instructions
Follow the sdlc-implement-task workflow for THIS task only:

1. Read AGENTS.md, PRD.md, TECHSPEC.md as needed.
2. Implement the smallest in-scope change.
3. Run sdlc-verify-dod.
4. ADR gate per sdlc-implement-task (or one-line «ADR not required»).
5. Mark `- [ ] {task_id}` → `- [x]` in `backlog/tasks/{task_id}.md` and regenerate the index (`python3 "$KIT/scripts/backlog-store.py" --repo . regenerate` (from the project root with `KIT` set to the absolute kit path)); edit inline only for a handwritten backlog without a split store. Treat the split store as empty only when `backlog/index-skeleton.md` and `backlog/tasks/.gitkeep` exist and there are no `backlog/tasks/*.md` files.
6. Update CHANGELOG.md.
7. Commit with the task id in the message.
8. Run the skill sdlc-closing-check before you report the task done, and put what it found, fixed and filed into your report.

Implement only {task_id}. Do not pick another open task.
```
---

3. **Wait** for the agent to finish before the next task.

4. Report ✓/✗ and a one-line summary per task.

### 4. Final summary

| Task | Result | Summary |
|------|--------|---------|
| … | ✓/✗ | … |

List failed and blocked tasks separately, with the missing prerequisite or other reason for each.

Before this summary the lead runs the skill sdlc-closing-check once more for the whole batch: the task agents are its own background work, and a tail one agent left (a finding in its report that has no task yet, an unpushed commit) is the lead's to fix.

## Important notes

- **Sequential only** — later tasks may depend on earlier ones (respect `backlog-order`).
- Each agent runs in a fresh context but in the same working tree — it sees all commits from previous tasks.
- After failure, honor stop requests and inspect the shared working tree. Resume only with independent eligible tasks after resolving any unsafe leftover changes. Never dispatch from the stale order.
- **Git isolation:** this skill does not use git worktrees. For batch delivery with per-run isolation (`.ai-task/worktrees/`, parallel headless runs), use **ai-task-teamlead** and scenario **`isolated_worktree_batch`** with `worktrees_enabled` in `.ai-task/config.toml`.
- For headless Claude/Cursor CLI batches in the same repo, prefer **ai-task-teamlead** (`ai-task run TASK-ID --wait` or waves) instead of this IDE skill.
- For subagent delivery that keeps leases, worktrees, verify, review and verdict, use **ai-task-teamlead** with the in-session executor (`claude_subagent` or `codex_subagent`). It needs no headless CLI token.

## vs ai-task-teamlead «run all»

| | sdlc-implement-all | ai-task-teamlead |
|--|---------------------|------------------|
| Runtime | IDE subagent, main working tree | Ordinary v2 delivery uses `ai-task run` with Git worktrees |
| Order | `backlog-order` / explicit-deps | **Iterative waves**: `plan --auto-batch` by default (or `--batch N` when user fixed N), not full `backlog-order` every wave |
