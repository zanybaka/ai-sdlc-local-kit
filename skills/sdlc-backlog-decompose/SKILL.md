---
name: sdlc-backlog-decompose
description: Decompose PRD and TECHSPEC into an ordered implementation backlog with phase-based tasks and task-level DoD. Use when creating or refreshing BACKLOG.md.
---

# Backlog decomposer

Create an implementation-ready backlog from PRD and TECHSPEC.

**Store layout (check first).** The file-per-task store has `backlog/index-skeleton.md` with task files or, for an empty store, `backlog/tasks/.gitkeep`. Use [sdlc-backlog-add](../sdlc-backlog-add/SKILL.md) for every new task, including the first one. Each task lives in `backlog/tasks/<TASK-ID>.md`. Phase headings and preambles belong in the skeleton. Edit existing tasks in their own files. Set `KIT` to the absolute kit path and run `python3 "$KIT/scripts/backlog-store.py" --repo . regenerate` and then `check` from the project root. Only a handwritten backlog without a split store takes inline blocks in `BACKLOG.md`. If the layout is incomplete, stop and resolve the missing store files before writing. Never treat a generated index as an inline backlog.

Scheduling for ai-task repos: **explicit-deps** (see [backlog contract](../../docs/ai-task-backlog-contract.md)). After this skill finishes, **ai-task-product** runs the post-decompose pipeline (priority, verify, inferred `Depends on`) before delivery handoff.

## Inputs to read first

For a new Codex assignment, use the [decomposition setting](../ai-task-teamlead/reference.md#codex-model-and-effort-by-stage) for scope, dependencies and acceptance criteria.

1. `docs/prd.md` (or `PRD.md`).
2. `docs/techspec.md` (or `TECHSPEC.md`).
3. Workspace-root **`AGENTS.md`**.

## Required output format

Each task block:

```md
- [ ] AREA-001 Task Title
Task Context
Task DOD
Priority: P2
Size: M
Depends on:
Agent: auto
Verify:
```

Task ids use an uppercase prefix and a **digit-only** suffix (`AREA-001`, `BUG-003`). Do not emit letter suffixes (`BUG-B1`). See [backlog contract](../../docs/ai-task-backlog-contract.md).

When refreshing an existing backlog (not greenfield), do not restart a prefix's numbering from `001`. If `backlog/id-registry.toml` exists (repo uses **sdlc-backlog-rotate**), read its per-prefix `next_free` floor (or run `python3 "$KIT/scripts/backlog-id-registry.py" --repo . scan --json` from the project root) — and allocate new ids **above** `max_seen` so they never collide with archived (rotated-out) tasks.

Optional checkbox variants:

- `- [ ]` — open (default).
- `- [~]` — skipped or deferred.
- `- [x]` — done.

Use placeholder metadata on first write (`Priority: P2`, empty `Depends on:`) if product will run the metadata pass immediately. Otherwise set final values in the product pipeline.

Allowed sizes are only `S`, `M`, and `L`. Do **not** emit `XL`, `XXL`, `Epic`, or similar values. If a phase or requirement looks XL+, split it into S/M children before writing runnable tasks.

## Decomposition rules

1. Group work into major phases (initialization, data model, coding, testing, security).
2. Break each phase into implementation-ready tasks with enough context for a coding agent.
3. At the end of each phase, add cleanup, deduplication, security, and quality tasks.
4. Order tasks for a sensible build sequence; **product** will set explicit `Depends on` from TECHSPEC (file order is not enough for `ai-task plan`).
5. Never use one L task for a whole phase. Use `L` only for one coherent run with one primary verification profile; otherwise split into S/M child tasks and let product finalize dependencies.

## Output

- File store: one `backlog/tasks/<TASK-ID>.md` per task, skeleton updated with the phase headings, index regenerated. Non-migrated repo: all tasks written to `BACKLOG.md` in phase order.
- Hand off to **ai-task-product** for post-decompose metadata (do not skip before teamlead delivery).
