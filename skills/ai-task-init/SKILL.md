---
name: ai-task-init
description: Initialize optional `.ai-task` infrastructure in a repository for the reusable ai-task orchestrator. Use when the user asks to set up, initialize, bootstrap, or enable `.ai-task` or the ai-task runner in the current project.
---

# Initialize AI Task

Use this skill only when the user explicitly wants `.ai-task` in the current repository. Do not add `.ai-task` just because a project has `AGENTS.md`, `BACKLOG.md`, Cursor commands, or Claude Code skills.

## Preconditions

Before creating files:

1. Confirm the current directory is the intended repository root.
2. Read root `AGENTS.md` and `BACKLOG.md` when present.
3. Run `ai-task lifecycle status` first. Preserve existing state. For v2, `init` checks the journal and returns without changing files, including with `--force`. An existing legacy project requires separate migration during downtime.
4. Ask before overwriting any non-generated file.

## Minimal Infrastructure

On a fresh project, let `ai-task init` create the runtime, including its v2 journal. The following tree shows a subset of the generated files.

```text
.ai-task/
  config.toml
  state.json
  inbox.jsonl
  policies/
    default.toml
  runs/
    .gitkeep
  packets/
    .gitkeep
  cleanup/
    .gitkeep
  decisions.jsonl
```

`decisions.jsonl` starts empty and **accumulates** teamlead choices (see `docs/ai-task-decisions.md`). Ordinary v2 delivery does not expose legacy prune or cleanup commands.

Use `ai-task init` from the target project root after checking ownership below. Managed delivery requires the primary Git checkout with worktrees enabled.

## Own or foreign repository

`ai-task init` decides whose repository it is before it writes anything, and prints the answer as `Repository ownership: own` or `foreign`, with the reason.

- **Own.** By default, a matching `origin` in `own_remotes` selects this mode. Configure Git exclusions yourself. Run `git status --short --untracked-files=all -- .ai-task/` and `git ls-files -- .ai-task/` before staging. Keep bootstrap copies, state and telemetry local. Decide separately whether to track `.ai-task/config.toml` and `.ai-task/policies/`.
- **Foreign.** Init uses this mode by default when it cannot match the origin. In a Git repository it adds `/.ai-task/` to the local `.git/info/exclude` if needed. This leaves tracked files tracked. Keep the runtime out of commits, leave the project’s `.gitignore` alone and show the operator any migration advice from init before changing tracked files.

`own_remotes` is operator data, so it lives in the profile checkout, not in the target repository: `ai-task-profile.local.toml` next to the tracked template `ai-task-profile.example.toml` (or the file named by `AI_TASK_PROFILE_CONFIG`). A pattern without a wildcard covers everything below it, so `github.com/your-name` means every repository of that owner. Resolve uncertain ownership with the operator before initialization. Use `--ownership own` only for an owner-controlled project. Use `--ownership foreign` to keep a Git project’s runtime local. Repeating init cannot change ownership.

## Bootstrap delivery docs

On first setup, `ai-task init` copies the documents in `BOOTSTRAP_DOCS` from the kit to `.ai-task/docs/`. The manifest in `scripts/ai_task/init.py` uses source paths relative to the kit root and preserves those paths under `.ai-task/`.

- source `docs/ai-task-backlog-contract.md` → dest `.ai-task/docs/ai-task-backlog-contract.md` — backlog/DoR contract.
- source `docs/ai-task-verify.md` → dest `.ai-task/docs/ai-task-verify.md` — verify stack profiles.

Behavior: each file is copied from the ai-sdlc-local-kit profile checkout **only when the destination is missing**. Operator edits are never overwritten, init lists every copied path, and a second init is a no-op for files that already exist. `ai-task self-test` warns when an initialized repo is missing any bootstrap doc.

## Bootstrap helper scripts

On first setup, `ai-task init` copies the helper scripts in `BOOTSTRAP_SCRIPTS` from the kit to `.ai-task/scripts/`. The manifest in `scripts/ai_task/init.py` follows the same path convention as the documents.

- source `scripts/backlog-id-registry.py` → dest `.ai-task/scripts/backlog-id-registry.py` — per-prefix id floors read by **sdlc-backlog-rotate**, **sdlc-backlog-add**, and **sdlc-backlog-decompose**.
- source `scripts/ai-task-quota-statusline.py` → dest `.ai-task/scripts/ai-task-quota-statusline.py` — repo-local Claude Code `statusLine` helper that writes `.ai-task/quota-snapshot.json` for quota supervision.
- source `scripts/backlog-store.py` → dest `.ai-task/scripts/backlog-store.py` — the file-per-task backlog store CLI (`split` / `regenerate` / `check` / `rotate` / `guard`). It is a thin shim over the `ai_task` store modules, so init vendors the subset with it: `scripts/ai_task/_shared.py`, `scripts/ai_task/backlog.py`, `scripts/ai_task/backlog_store.py`, and `scripts/ai_task/index_guard.py` land under `.ai-task/scripts/ai_task/` (no facade `__init__.py`; the shim resolves the vendored copies itself). Consumer migration runbook: docs/ai-task.md, "Consumer adoption runbook".

**Generated CI guard.** For a consumer with a file store, a fresh init can write `scripts/backlog-index-guard.py`. Review and commit the guard and configure CI to run `python3 scripts/backlog-index-guard.py check`. The guard contains its own lint exemptions. Use `guard --check` with the same store version that generated it.

Check for missing bootstrap files with `ai-task self-test` in a managed Git project. Existing v2 projects keep their current copies. To inspect the registry without vendored scripts, set `KIT` to the absolute kit path and run `python3 "$KIT/scripts/backlog-id-registry.py" --repo . scan --json` from the project root.

Quota setup remains explicit and non-invasive. Claude Code `statusLine` is a standard Claude Code setting; `.ai-task/quota-snapshot.json` is the ai-sdlc-local-kit contract. `ai-task init` vendors the repo-local helper and prints the next step, but it does not edit Claude Code settings. Use `ai-task quota setup-statusline --global` (recommended) to print the repo-agnostic dispatcher snippet for global settings, or `--project` for this repo only, then run `ai-task quota setup-statusline --check` from this repo after Claude Code renders once. For unattended headless delivery, `run` and `plan --bulk` also call `ai-task quota refresh` automatically when the snapshot is missing or stale; the operator does not need interactive statusLine rendering during the wave. By default refresh uses the existing Claude Code OAuth credential via built-in `claude_oauth`, then falls back to `ccquota --json` if installed.

For existing v2 projects, report missing files and compare with the matching kit version before any repair. If a policy change is authorized, review `ai-task policy sync --dry-run` before applying `ai-task policy sync`. Policy sync does not install helpers, change ownership or migrate a project.

**Keep the bootstrap files local.** Check that the copied docs and scripts remain outside version control. To use the current backlog tool without changing a project’s runtime, set `KIT` to the absolute path of the kit checkout and run `python3 "$KIT/scripts/backlog-store.py" --repo . check` from the project root.

**Track backlog data.** The registry helper scans `BACKLOG.md`, task filenames in `backlog/tasks/` and both archive layouts. It writes `backlog/id-registry.toml` and updates the ID header in `backlog/index-skeleton.md` or `BACKLOG.md` when present. Regenerate the index after a skeleton change. Keep the generated CI guard in Git. Runtime journals, run data, worktrees, packets and reports stay local.

**Existing helpers.** Check the origin and callers of each file before changing it. For example, `backlog-store.py add` searches the target’s `scripts/` before `.ai-task/scripts/` and then checks beside the running tool. A matching path alone establishes neither Git tracking nor the origin of a file.

**Profile-only (not copied into target repos):** the full `docs/ai-task.md`, teamlead/SDLC playbooks, the skills under `~/.claude/skills`, and the review registry `skills/ai-task-reviewer/registry.json` (the CLI falls back to the profile copy when a repo has none). Profile-only helper scripts such as `check-delivery-artifacts.py`, `worktree-preflight.py`, and `ai-task-quota-statusline-dispatch.py` run from the profile against any repo and are not vendored. Do not vendor the whole ai-sdlc-local-kit `docs/` tree, `scripts/` tree, or skills into a target repo — only the explicit `BOOTSTRAP_DOCS` / `BOOTSTRAP_SCRIPTS` manifests.

Suggested defaults:

- `config.toml`: project id, backlog path, agents file path, default policy name, and `worktrees_enabled` (default **true** on git repos; `--no-worktrees` to disable; `--worktrees` to force on).
- `state.json`: schema version, active runs, paused runs, known backend cooldowns, and last selected tasks.
- `inbox.jsonl`: append-only user notes for active and future runs.
- `policies/default.toml`: batch size, priority rules, review gates, backend order, verify profiles per stack (Python/Node/.NET), and fallback behavior. `ai-task init` sets `default_profile` from repo files (`package.json`, `pyproject.toml`, `.csproj`, …); ruff is only in Python profiles.
- `runs/`: per-run logs, selected backend, task packet, verification summary, review notes, and cleanup report.
- `packets/`: generated task packets passed to agents.
- `cleanup/`: records of generated files, temp dirs, worktrees, and orphaned processes safe to clean later.

## Runtime directories and lint discovery

Git exclusion and lint discovery are separate. `.gitignore` or `.git/info/exclude`
keeps `.ai-task/` out of Git; ESLint flat config does not read those exclusions.
When scaffolding JavaScript or TypeScript lint configuration, include the owned
snippet at `templates/eslint-runtime-ignore.mjs` in the exported flat-config array:

```javascript
{ ignores: ["**/.ai-task/**"] },
```

Keep this a separate global object with no `files`, `rules` or other keys. It
excludes runtime scripts and nested worktree sources at every depth while ordinary
project sources keep their checks. Retain the project's existing TS parser/rules.

`ai-task init` prints one advisory per detected ESLint project at the root or one
level below it. Existing flat, legacy and dynamic configurations are reported as
`unknown`: reading a pattern cannot prove its effective scope. Init never executes
or rewrites them, installs dependencies, probes the network or adds a delivery gate.
Apply the global object to the actual flat config (including a custom `--config`
target); legacy ESLint uses `ignorePatterns: ["**/.ai-task/**"]` instead. Verify
with the installed linter: invalid files inside root and nested `.ai-task/` must be
ignored, and the same invalid source outside runtime must fail.

Other tools need their own settings: Ruff normally respects Git ignores unless
disabled, whereas TypeScript `exclude` only limits root-file discovery and does
not block imported files. Inspect the project's configured command and its own
exclusion semantics; do not assume every stack reads `.gitignore`.

## Required Defaults

The default policy should express:

- Backend order starts with Claude Code latest Sonnet with high effort for coding runs; review and verdict stay with the teamlead session.
- Cursor auto is allowed for simple work and as a fallback when higher-capability backends are limited.
- Native `codex` is enabled in the default policy but stays out of the default routing order; a task or a wave pin picks it (`Agent: codex`, `pin codex`).
- Risky tasks require review and may require user approval before fallback to a weaker backend.
- Agents receive task packets, not the entire backlog, unless broad planning is requested.

## Lifecycle mode

A fresh init creates v2. Use `plan --json` and ordinary `run TASK` in a Git
project with worktrees. Use `--issue-only` only for manual handoff. Inspect
`lifecycle status` first on existing projects. Legacy is read-only until
explicit forward-only migration from the primary checkout during downtime.
Neither `init --force` nor sync can authorize that migration.

## Handoff

After initialization, report:

- Created or reused files, including any bootstrap delivery docs copied into `.ai-task/docs/`.
- Report the ownership and reason printed on first setup. For an existing Git project, check actual tracking and exclusions. Flag any tracked runtime data and pass on any untracking advice from init.
- The default backend policy.
- Tell the user to use **`ai-task-teamlead`** or `/ai-task-teamlead` for status and runs (no CLI memorization). Use `ai-task self-test` for a fresh v2 Git project with worktrees.
