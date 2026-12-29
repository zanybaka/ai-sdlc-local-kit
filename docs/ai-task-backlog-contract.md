# Backlog task contract (ai-task)

Source of truth: the backlog store — `backlog/tasks/<TASK-ID>.md` in a migrated repo (one task block per file; root `BACKLOG.md` is then a generated read-only index), or inline `BACKLOG.md` in a repo that has not migrated. The orchestrator reads metadata inside each task block; it does not invent priorities or dependencies.

The read-only v2 preview reads backlog inputs before taking the project writer locks. It accepts local regular files with a single link and rejects aliases and special files. The limits are 4 MiB per file, 32 MiB in total and 10,000 files per preview. Repeated reads of a file during one preview use the same bytes. The preview does not grant a lease.

## Scheduling mode: explicit-deps

Operational maintenance explicitly requested by the owner uses the current context; a task record does not require a managed run or create a release boundary. Keep its reason and return path, and validate the changed configuration/selection. Product and actual release checks retain their normal gates. The id helper supports both a plain `Next ids: PREFIX-001` line and a parenthesized `next ids:` list; a detected unsupported format reports an error rather than leaving a stale header.

| Source | Role |
|--------|------|
| `Priority:` | P0–P3; lower index runs first among eligible tasks |
| `Depends on:` | Comma-separated task ids; all must be `- [x]` before this task is eligible |
| File order | Tie-break only when priority is equal |

In a working v2 project, use `ai-task dor` to inspect readiness and `ai-task plan --strict --batch 1 --json` to select the next eligible task from `batch`. Without a runtime or with a read-only legacy project, use `ai-task backlog-order --autonomous --json`, read warnings and check dependencies before picking a task.

## Task id format (required)

The checkbox line must match the parser:

```text
- [ ] PREFIX-123 Short title
```

| Part | Rule | Valid | Invalid |
|------|------|-------|---------|
| `PREFIX` | Uppercase letters, digits, hyphens (`BUG`, `WEB`, `API-V2`) | `BUG-003` | `bug-003` |
| Numeric suffix | Digits only after the last hyphen | `BUG-003`, `WEB-010` | `BUG-B1`, `BUG-D1`, `BUG-01a` |
| Title | Non-empty text after the id (same line) | `BUG-003 Auto confirm-risk` | `- [ ] BUG-003` alone |

Batch or theme labels (for example «batch B») belong in the **title** or Task Context, not in the id token.

A malformed task such as `- [ ] BUG-B1 Fix import` stays out of the queue. For this example, `ai-task dor --json` exits with status 1 and includes `field: Task id` and `action: fix_task_id_format` in `gaps`. On readiness failure, `ai-task plan --strict --json` exits with status 1 and prints text. Read `batch` only after a successful JSON plan.

## Canonical task block

Every open task uses this shape (metadata after Task DOD):

```md
- [ ] AREA-001 Short title
Task Context
Implementation scope, files, constraints. For P0/P1 add: Risk: P1, approved YYYY-MM-DD (or PRD ref).
Task DOD
Testable completion criteria.
Priority: P2
Size: M
Depends on: AREA-000
Agent: auto
Docs: docs/techspec.md
Verify: python-quick
```

| Field | Required | Notes |
|-------|----------|-------|
| Checkbox | yes | `- [ ]` open, `- [x]` done, `- [~]` deferred, `- [c]` canceled |
| Task Context | yes | Scope and surfaces (web UI names for e2e) |
| Task DOD | yes | Commands, files, or behavior |
| `Priority:` | yes | P0–P3 |
| `Size:` | yes | S, M, L only; XL+ is a split signal, not a valid value |
| `Depends on:` | yes (line) | Empty value allowed (`Depends on:` or `none`) |
| `Agent:` | yes (line) | Default `auto`; `human` = no `ai-task run` |
| `Verify:` | required by `add` | Name the policy profile. On an existing open card, the store and the local queue use different fallback checks. See [the generated index](#the-generated-index-root-backlogmd). |
| `Source:` | optional | Provenance: `planned` (default) \| `incident` \| `monitoring` \| `owner` \| `retro`. Omit for normal delivery |
| `Canceled:` | required only on `- [c]` | Write `<date> - <reason>`. Use `--canceled` only with `add --status c`. |
| `Incident:` | required if `Source: incident` | `<ref> <sevN> (<signal + impact>)`; ties post-release work to the signal that raised it |
| `Docs:` | optional | The docs this task must update, or `none - <reason>`. `add` writes it on every open or deferred block, with a generic reminder when `--docs` is not given, so the shared rule "update dependent docs in the same task" is visible in the block. Never required by `check`: blocks without it stay valid. A repo that guards docs mechanically keeps its own refusal marker; this line does not replace it |

### Metadata ownership (delivery vs product)

These four lines are **backlog metadata**. **ai-task-product** owns them (discovery, post-decompose pipeline, DoR fixes, W6 handoffs). During delivery, **ai-task-teamlead** may apply **mechanical, validator-named fixes** inline — Size bucket normalization (`Size: XS` → `Size: S` when only S/M/L are allowed and scope is plainly small), task id format renames (`fix_task_id_format`), removal of dead `Depends on:` ids — with one **mandatory** journal row: `ai-task decision log --phase cross --choice mechanical_metadata_fix --reason "…"` naming task id + field + old→new. **Judgment calls** — scope mismatch, split/defer, priority changes, `Verify:` profile semantics, which S/M/L bucket actually fits the scope — stay with product: teamlead logs `delivery_feedback` and waits.

| Field | Who edits in delivery |
|-------|------------------------|
| `Priority:` | product (judgment) |
| `Size:` | teamlead for validator-named bucket normalization (journal row required); product for scope-based sizing and splits |
| `Depends on:` | teamlead for dead-id removal (journal row required); product for dependency design |
| `Verify:` | product (profile semantics) |

Task Context and Task DOD prose may be tightened by either role when scope is unclear. **Silently patching metadata to force delivery remains forbidden** — the `mechanical_metadata_fix` journal row is what makes an inline fix non-silent.

### Delivery record: Progress line and task report

A closed task carries a `Progress:` line right under its title: the date, DONE, and what was delivered and how it was verified. This line, the `CHANGELOG.md` entry and the commit are the required record. A report at `tasks/<TASK-ID>.md` (path configurable in policy `[handoff]`) is written on demand, only when there is something to keep beyond them: measurements, a live probe log, the reason for a decision. `ai-task status` does not count a missing report as a gap; `ai-task complete --require-report` fails closed for a task whose DoD asks for one. See `docs/ai-task.md` (task reports and release contract).

### Size playbook

`Size` is an estimate and routing hint, not the wave batch size. It never replaces `Priority` or `Depends on` for scheduling.

| Size | Use for | Delivery rule |
|------|---------|---------------|
| S | One surface, one verify profile, expected to finish well under the repo stall timeout | Runnable |
| M | Default implementation slice: a few files or one vertical feature slice | Runnable |
| L | Upper bound for one headless run | Runnable only when the task still has one verify profile and one coherent DoD |

Do **not** write `XL`, `XXL`, `Epic`, or similar values in `Size:`. XL+ means the unit is too large for one run and must be split by product before teamlead delivery. Prefer deferring the oversized parent (`- [~]`, reason: split from XL estimate) and adding S/M children with explicit `Depends on:` links.

`ai-task dor --json` reports invalid sizes with `action: "split_required"`. Do not normalize XL+ to `L`; that hides oversizing and can turn long healthy runs into `stalled` runs under `supervision.stall_timeout_seconds`.

### Priority playbook

| Level | Use for |
|-------|---------|
| P0 | Production outage, security, breaking contract |
| P1 | Blocks critical path for the feature |
| P2 | Normal implementation (default) |
| P3 | Polish, docs, optional cleanup |

P0/P1 need a **Risk:** line in Task Context (product records approval date or PRD reference). Headless `run` may still require `--confirm-risk` per policy.

### Agent routing

| `Agent:` | Meaning |
|----------|---------|
| `auto` | Project routing; host inference when enabled, then configured fallbacks |
| `claude` | Prefer Claude Code CLI |
| `cursor` | Prefer Cursor agent |
| `codex` | Prefer native Codex CLI in new policies; legacy policies preserve Codex-backed Cursor through agent_map |
| `devin` | Prefer Devin CLI (`devin` backend) |
| `zcode` | Prefer ZCode CLI; explicit selection only |
| `human` | Coordination only; teamlead does not `run` |

Do not set `claude`/`cursor`/`codex`/`devin`/`zcode` in the backlog unless there is a strong reason. Product may set `human` for merge handoff or review-only tasks. `human` also covers post-hoc documentation blocks (retroactive `- [x]` entries) — there is no separate `manual` value.

Policy sync preserves existing Codex aliases. For adoption and rollback, follow the Upgrade an existing project section in docs/ai-task.md. The backlog format and Agent enum are unchanged.

A wave-level `ai-task pin <backend>` overrides every task's `Agent:` for the pinned wave; `Agent: human` still refuses to run.

### Provenance: `Source:` and `Incident:`

Provenance makes post-release/ops work **machine-distinguishable** from planned delivery, so a headless runner and analytics can tell reactive work from planned. Both lines are **optional** — a task with no `Source:` line is `planned`, so existing backlogs stay valid.

| `Source:` | Meaning | Extra |
|-----------|---------|-------|
| `planned` | Normal decomposed delivery (default) | — |
| `incident` | Reactive post-release fix for a live breach | **requires** `Incident:` line |
| `monitoring` | Proactive from a signal/trend before an outage (capacity, cert/secret expiry) | — |
| `owner` | Owner-requested operational work | — |
| `retro` | Improvement raised by ai-task-retro | — |

`Incident:` carries `<ref> <sevN> (<one-line signal + impact>)`, e.g. `Incident: INC-YYYY-MM-DD-01 sev1 (heartbeat flatline, front down 12m)`. Severity maps to Priority by convention (`sev1→P0, sev2→P1, sev3→P2, sev4→P3`) — a **judgment**, not enforced by DoR; P0/P1 still need the standard `Risk:` line. **ai-task-ops** owns this stage (signal → triage → intake → post-mortem); see `skills/ai-task-ops/SKILL.md`.

### Depends on inference (product)

After TECHSPEC decomposition, **ai-task-product** infers technical dependencies (contract before impl, shared lib before consumer, predecessor in the same phase). File order alone is not enough for `plan` when tasks are reordered or parallel.

## Per-task files (`backlog/tasks/`) — the canonical store

File-per-task is the canonical store. When `backlog/tasks/*.md` is populated it is the ONLY source of task blocks; the old dual-read is retired. Edits to different tasks use separate files. The generated index can still have merge conflicts.

- One task file holds exactly one standard task block, in the same grammar as inline `BACKLOG.md` (checkbox line, Task Context / Task DOD prose, `Key: value` metadata lines). No frontmatter, no new record syntax.
- The filename equals the task id: `backlog/tasks/<TASK-ID>.md`.
- **Phase membership** is the file's optional first line: the `## <phase heading>` the task belongs to, followed by a blank line, then the block. The block parser reads it exactly as it read the heading in the old inline file, so `Task.phase` (packets, analytics, index grouping) survives migration with zero parser changes. A file without a heading parses fine; its task lands in a generated `## Unphased` index section.
- Ordering semantics: priority first, then file order — files are read sorted by filename, so the tie-break is deterministic.
- The parser rejects duplicate IDs among parsed active blocks. Check that each filename matches its single block and that the ID is unused in both archive formats. When the parser finds active file blocks, it rejects inline task blocks in `BACKLOG.md`.
- Without `backlog/index-skeleton.md` an inline backlog can migrate with `split`. With a skeleton and no active card files, `backlog/tasks/.gitkeep` identifies an intentionally empty store. Use `add` for its first task.
- Only active cards enter the queue. Readiness and scheduling use archived IDs to resolve dependencies. Audit readers also include archived cards in their reports.

### Canceled (`- [c]`) — the negative terminal

The backlog knew open, deferred and done. Dropped work had no state: it was either a deleted line, which takes the reason with it, or an eternal `- [~]`, which is indistinguishable from paused-with-intent. `- [c]` is that missing terminal.

- **Scheduling.** Canceled tasks stay out of the queue. The default `dor` checks readiness metadata on open tasks.
- **Rotated like done**, not kept like deferred. See "What rotation moves" below.
- **Dropped work.** Analytics maps it to `canceled` and shows the canceled count when positive. It is excluded from open and delivered totals. The dashboard needs run timestamps for a burndown series. In the kit checkout, see “Project analytics report (`report`)” in `docs/ai-task.md`.
- **Record the cancellation.** Write `Canceled: <date> - <reason>`. The CLI requires a nonblank `--canceled` value for `add --status c` and rejects nonblank values for other states. In a split store, `check` and the generated guard look only for a line starting with `Canceled:` on each unarchived canceled card. They accept an empty value and ignore that field on other states. Review the date and reason yourself.

**One marker, not one per reason.** Duplicate and won't-fix are written in the `Canceled:` reason, not given checkboxes of their own. Every extra done-like state has to be taught to selection, rotation, the index regex, the registry and analytics, and it buys information a reason string already carries. The market convention that motivates the terminal (Linear's Canceled/Duplicate categories, Azure DevOps Removed) is about reporting honesty, and one honest terminal delivers it.

**Cancel, defer, or delete.**

| Situation | State |
|-----------|-------|
| Paused with intent, will be revisited | `- [~]` deferred, stays in the active file. Use `--status '~'` so Bash and Zsh pass the literal tilde. |
| Decided against, superseded, duplicate, obsolete | `- [c]` canceled with the reason, rotates to archive |
| Never was a task — a typo, a wrong id, a block created by mistake | delete the file; there is no history worth keeping |

If you cannot write the `Canceled:` reason, the task is probably deferred, not canceled.

**Consuming repos** need a current store tool and guard for the canceled marker. Set `KIT` to the absolute kit path, then run `python3 "$KIT/scripts/backlog-store.py" --repo . guard` from the project root and review the diff. Regenerate older guards before using `- [c]` so they recognize canceled tasks.

### The generated index (root `BACKLOG.md`)

In a migrated repo, `BACKLOG.md` is a generated, read-only index. Set `KIT` to the absolute path of the kit checkout. From the project root run `python3 "$KIT/scripts/backlog-store.py" --repo .` followed by a command below. This works without a runtime. A matching vendored copy in `.ai-task/scripts/` produces the same index.

- `add` writes `backlog/tasks/<ID>.md`. Use `--phase`, `--title`, `--context`, `--dod`, `--priority`, `--size` and `--verify`. See `add --help` for optional fields. The CLI refuses an existing active destination, an undeclared phase without `--new-phase` and a missing registry helper. It checks the new block, applying readiness checks to open tasks. It does not reserve the ID or compare it against the archive or registry floor. Before writing, use a fresh registry scan and choose an unused ID above the floor.
  - The store looks for `backlog-id-registry.py` in the target’s `scripts/`, then `.ai-task/scripts/`, then beside the running tool. Verify the selected file and its origin before use. After writing the card, `add` calls the helper and regenerates the index. A helper failure can leave a stale registry even if the command exits successfully. Check the files before retrying an interrupted operation.
- `split` migrates recognized inline blocks to `backlog/tasks/<ID>.md`, adding the phase heading when present. It normalizes line endings, trims trailing blank lines from each block and writes a final newline. The remaining lines form `backlog/index-skeleton.md`. Review the cards and skeleton against the original text.
- `regenerate` rebuilds `BACKLOG.md` from the skeleton and parsed task files. Each task gets a linked entry sorted by ID within its phase. Undeclared phases appear at the end. Regeneration alone leaves the registry unchanged.
- `check` skips an inline backlog without a skeleton. In a split store, it compares index text with a fresh rendering, checks open-card metadata and looks for the `Canceled:` field on canceled cards. When the skeleton declares phases, it also flags unknown nonempty phase names. The generated guard runs the same checks. Neither validates registry freshness. Include `Priority:`, `Size:`, `Depends on:`, `Agent:` and `Verify:` on open cards. Split work larger than L.
  - **Missing `Verify:`.** In a Git checkout, the store and its generated guard accept an omitted line only when `.ai-task/policies/` exists and `git ls-files -- .ai-task/policies` lists a tracked file there. If Git cannot perform that lookup, the check falls back to directory presence. These checks do not validate the contents of a profile.
  - **Local queue.** For this metadata check, `backlog-order` accepts the local policy directory even when Git ignores it. A card can appear in the queue and still fail the store check. Give the card an explicit `Verify:` value, regenerate the index and run `check` before committing. Ordering alone cannot validate index drift or phase headings.
  - The index marker names the regeneration command and contains no content hash.
- `guard` writes `scripts/backlog-index-guard.py`. Commit it so CI can run `python3 scripts/backlog-index-guard.py check` without any local helpers. The generated script bundles the store’s check using only the Python standard library. `split` generates it during migration. A fresh init can generate it for a migrated project. Repeating init on v2 leaves it alone. Use the same kit version for `guard --check`, which exits with status 1 if the file is absent, stale or edited. In the kit checkout, see “The tracked index guard” in `docs/ai-task.md`.
- `rotate` — see sdlc-backlog-rotate below.

During fresh initialization, `ai-task init` checks every destination and its parent directories, including bootstrap helpers and project files. A symlink, a multiply linked file or a non-regular file blocks init before it writes anything. The guard and helpers are published by replacing each file with a complete local copy. The same checks apply to `init --force`.

Editing rule for every writer (skills, run packets, humans): **a NEW task comes from `add`; an EXISTING task is edited in `backlog/tasks/<ID>.md`, followed by `regenerate`. Never edit `BACKLOG.md` directly.** New phases: `add --new-phase` writes the heading into `backlog/index-skeleton.md`, and you write its preamble there.

**Upgrading an existing index from v1.** Review local changes to the task files,
skeleton, generated index and tracked guard before replacing generated files.
An old guard expects the previous marker and can reject a newly generated index.
Use the same current kit for both files. From the project root run

```sh
python3 "$KIT/scripts/backlog-store.py" --repo . regenerate
python3 "$KIT/scripts/backlog-store.py" --repo . guard
python3 "$KIT/scripts/backlog-store.py" --repo . guard --check
python3 "$KIT/scripts/backlog-store.py" --repo . check
python3 scripts/backlog-index-guard.py check
```

Review and commit `BACKLOG.md` and `scripts/backlog-index-guard.py` together.
The marker contains a literal `$KIT` so a checkout path stays local. Use the
current kit for all writers while a vendored helper is older. Repeating
`ai-task init` on a v2 project leaves that copy unchanged.

**Starting empty.** Create the skeleton, including a phase heading, and an
empty marker file yourself. Run the same regeneration and guard steps above.
Include the inputs and generated files in the initial project commit.

A new store can start with an empty plan. Bootstrap commits the index skeleton and
`backlog/tasks/.gitkeep` so a clean checkout can regenerate and check the same index
before the first task exists. The guard reports drift if an indexed task disappears.

When `rotate` archives the last active card, it creates `backlog/tasks/.gitkeep`
if absent. Commit this file with the index, registry and archive changes so a
clean checkout also has an empty store. If an earlier rotation stopped after
moving all cards, first verify every expected card in `backlog/archive/tasks/`.
Only after confirming the moves, create the missing empty `backlog/tasks/.gitkeep`
and regenerate and check the index with the current kit. Use `add` to refill it.

### Merge behavior (the reason this store exists)

Resolve any conflicts in the task files and skeleton first. Regenerate the index from the merged files and run `check`.

- Adding a task and changing another task’s status in different phases can merge cleanly.
- Even changes to different tasks can conflict on adjacent lines in the generated index. If only `BACKLOG.md` conflicts, take either side of the index and regenerate it before committing.
- If both sides changed the same task file, review the merged task even when Git reports no conflict.

## Definition of Ready (DoR)

Checked by **ai-task-product** before handoff and by CLI:

```bash
ai-task dor
ai-task plan --strict
```

`run` refuses tasks that fail DoR. See `docs/ai-task.md`. DoR also validates provenance: an unknown `Source:` value fails, and a `Source: incident` task with no `Incident:` line fails with `action: add_incident_ref` in `dor --json`.

### Shared-contract rebuild invariants

If a change affects a shared contract, describe how to reproduce it on a fresh installation. Include the relevant onboarding list, runbook or operator checklist in the task’s DoD.

The task author adds this requirement. `ai-task dor` can flag missing documentation using `SHARED_CONTRACT_CLASSES` in the kit’s `scripts/ai_task/backlog.py`. The command leaves the task unchanged.

| Contract class | Signal in the task | Rebuild doc | DoD invariant to imprint |
|----------------|--------------------|-------------|--------------------------|
| Label | new/added/defined label, new метка (добавить метку) | the onboarding label set (canonical label-bootstrap list) | add the new label to the onboarding label set |
| n8n node | a node added to an n8n workflow (needs an `n8n` mention) | the n8n workflow rebuild runbook | add the node to the rebuild runbook |
| Endpoint | new/exposed endpoint or API/HTTP route (not a frontend router route) | the API-surface list or operator rebuild checklist | add the endpoint to the API-surface list / operator checklist |
| Env var | new env var, environment variable, or a named deploy variable (e.g. `DATABASE_URL` near an env/deploy/secret context) | the env template (`.env.example`) or deploy env doc | add the variable to the env template / deploy env doc |
| Wire format | new/changed wire format, protocol version, or message/payload schema | the protocol/schema rebuild doc | update the protocol/schema rebuild doc |

Two levers use this table:

- **DoR (advisory).** `ai-task dor` emits a soft note (not a blocking gap) for each open task whose text signals a shared-contract change but whose block never names the matching rebuild doc. `dor --json` carries the same list under `rebuild_invariant_reminders`. It is keyword-driven, so it WARNs rather than blocks, following the same lesson as the risk-keyword scan: a keyword false positive must not gate delivery. **ai-task-product** authors the invariant into the DoD before handoff (see `reference-pipeline.md`). To silence a genuine non-match, name any rebuild doc in the block or mark the invariant not-applicable (`n/a`).
- **Verify (completeness).** When a diff touches a shared contract, verify requires the matching rebuild doc to be updated in the same PR or explicitly marked not-applicable. This widens the doc policy from "docs" to "rebuild docs". See `skills/sdlc-verify-dod/SKILL.md`.

## Batch delivery (waves vs full-queue preview)

**Default (ai-task-teamlead):** iterative **waves** — each wave uses `plan --auto-batch` (and `parallel-plan --auto-batch` when N>=2), then verify → review → verdict, then re-plan from live `BACKLOG.md`. Product may change tasks between waves.

Operator summary for wave execution: `docs/ai-task-delivery-waves.md`.

Remember:

- Wave batch size (`plan` result) is not the same as parallel runtime cap (`parallel.max_concurrent`).
- Teamlead dispatches runs manually per sub-wave; there is no `run-wave` command.

```bash
ai-task plan --auto-batch
ai-task parallel-plan --auto-batch --json   # when N>=2
```

Wave sizing policy (`[batch]`) is shared by both commands:

- `--batch N`: `min(N, max_size, eligible_count)`
- `--auto-batch`: `min(auto_target, max_size, eligible_count)`
- No batch flag: `min(default_size, max_size, eligible_count)`

Bundled defaults: `default_size = 1`, `auto_target = 5`, `max_size = 5`.
Use no batch flags only for single-task debug paths. Bulk delivery waves should use `--auto-batch`.
`plan` picks the wave slice size; `parallel-plan` then decides sequential vs `parallel_waves` and groups sub-waves with `[parallel].max_concurrent`.

**Full-queue preview** (optional, not every wave):

```bash
ai-task backlog-order [--strict] [--json]
```

Use `backlog-order` for «покажи всю очередь», **sdlc-implement-all** (IDE), or explicit **monolithic** ship. Not file order.

## Archive and active backlog

The store under `backlog/tasks/` (or inline `BACKLOG.md` where not migrated) is the primary scheduling source. When closed work piles up, the **sdlc-backlog-rotate** skill performs a *hygiene rotation* that moves history out without changing what is schedulable.

### Single source, read-only history

| File | Role | Who reads it |
|------|------|--------------|
| `backlog/tasks/<TASK-ID>.md` | Canonical store: one task block per file (see above) | `plan`, `run`, `backlog-order`, all delivery skills |
| `BACKLOG.md` | Generated index in a split store or handwritten blocks in an inline backlog | Readers, the registry helper and the parser’s check for mixed layouts |
| `backlog/index-skeleton.md` | Index header, phase headings, preambles | The store, guard and registry helper |
| `backlog/archive/tasks/<TASK-ID>.md` | Read-only history: rotated-out closed task files, verbatim | Dependency checks, retro / audit / sync skills, recurrence, dashboard, artifact check |
| `backlog/archive/BACKLOG-NNN.md` | Legacy read-only history from pre-file-per-task rotations | Dependency checks and the same audit readers |
| `backlog/archive/INDEX.md` | Table of legacy archive files (date, sha, counts, reason) | Humans, audits |
| `backlog/id-registry.toml` | Per-prefix ID floors from active and archived tasks | The backlog skills, `check-delivery-artifacts.py` and `worktree-preflight.py` |

After rotation, keep the same `Depends on:` IDs. The readiness check (`dor`, strict planning and individual starts) recognizes IDs in both archive formats. The scheduler counts only archived `[x]` cards as delivered. An archived `[c]` card still blocks its dependents. A missing ID or a stray open or deferred card found only in the archive fails readiness. Archived cards themselves never become candidates.

### What rotation moves (and what it must not)

- **Rotation is a file move.** In a split store, `python3 "$KIT/scripts/backlog-store.py" --repo . rotate` (from the project root with `KIT` set to the absolute kit path) moves done and canceled files to `backlog/archive/tasks/<ID>.md` without rewriting them. It refuses an existing archive destination before moving files. The dry run reports counts and an estimated line count after rotation. It skips that collision check. Legacy `BACKLOG-NNN.md` archives stay untouched.
- **Canceled (`- [c]`) rotates with done.** Dropped work is finished work: leaving it in the active file recreates the eternal `- [~]` the marker replaces. The preview counts the two apart (`N done [x] and M canceled [c] -> archive`) so a cancellation is never reported as a delivery.
- **Deferred (`- [~]`) stays active.** It is revisitable history, not closed work — never archived.
- **Open (`- [ ]`) stays active**, verbatim.
- **No renumbering.** Existing ids (open, deferred, archived) are stable forever.
- **User confirms** the pre-flight counts (`rotate --dry-run`: N done `[x]` and C canceled `[c]` → archive, M open / K deferred staying, plus the index volume before and after) before the real run; no auto-rotation.

**When to rotate.** The generated index contains one line per unarchived task. Check the index size with `rotate --dry-run`. At about 200 lines, inspect what takes up space. Rotate if most lines describe done or canceled tasks. If open tasks dominate, review the plan with **sdlc-backlog-decompose** or **ai-task-product**. Trim long preambles in the skeleton. See **sdlc-backlog-rotate** for the full procedure.

The skeleton header documents `Active since:`, `Supersedes:`, the registry path with current floors, and the archive-read policy above.

### Id continuity (id registry)

After rotation, the active index omits archived IDs. Before allocating an ID, compare a fresh scan with the saved registry and investigate any discrepancy.

- `backlog-id-registry.py` scans active `BACKLOG.md`, every `backlog/archive/BACKLOG-*.md`, **and** the task-file names in `backlog/tasks/` and `backlog/archive/tasks/` (the filename IS the id, so even an emptied rotated file still floors its id). In text scans the **first** `PREFIX-NNN` token on each task checkbox line (`[ ]`, `[x]`, `[~]` and `[c]`) is authoritative (prose-only mentions are ignored). The same registry is where `scripts/check-delivery-artifacts.py` and `scripts/worktree-preflight.py` read the task id prefixes of the repository.
- It stores per-prefix `max_seen` and `next_free` (= max + 1, zero-padded to repo convention, min 3 digits) in `backlog/id-registry.toml`.
- Commit the registry. Keep the helper in `.ai-task/scripts/` local and check Git exclusions in projects marked `own`. The registry header names `scripts/backlog-id-registry.py` if that file exists, otherwise `.ai-task/scripts/backlog-id-registry.py` even if absent. For a checkout without either helper, set `KIT` to the absolute kit path and run `python3 "$KIT/scripts/backlog-id-registry.py" --repo . scan --json` in the project root.
- **Never allocate a new task id with a suffix ≤ `max_seen` for its prefix.** `sdlc-backlog-add` and `sdlc-backlog-decompose` read the registry (or run `backlog-id-registry.py scan`) before choosing an id.
- `add`, `split` and rotations that move tasks attempt a registry update. They do not propagate a helper’s nonzero exit status. Compare `scan --json` with `backlog/id-registry.toml` before committing. A scan only reports the floors. Use `update` to write them and regenerate the index if the skeleton changed. Completing an existing task alone requires no registry update.

With no archive, the registry scans `BACKLOG.md` and active task filenames, and `scripts/check-delivery-artifacts.py` looks up task IDs in `BACKLOG.md` and `backlog/tasks/*.md`. The checker also reads both archive formats when present, `backlog/archive/BACKLOG-*.md` and `backlog/archive/tasks/*.md`.

### When agents may read the archive

- **sdlc-backlog-retroactive**, **sdlc-spec-sync** — may consult `backlog/archive/*` and `INDEX.md` when reconciling specs/changelog with history.
- **ai-task-product**, **ai-task-teamlead** — select tasks from `backlog/tasks/` in a split store or from the handwritten `BACKLOG.md` in an inline project. Use archived tasks to resolve dependencies and leave them out of the queue.

## Related skills

- **sdlc-backlog-decompose** — phases and Task Context/DOD; product runs metadata passes after.
- **sdlc-backlog-add** — full block for every new task.
- **ai-task-product** — post-decompose pipeline (priority, verify, inferred deps).
- **ai-task-teamlead** — iterative waves; `dor` / `plan --strict` at start and after backlog edits.
- **sdlc-implement-task** — use the eligible `batch` in v2. Without a runtime or in read-only legacy mode, check the queue for the first in-scope open task whose dependencies are all done. A warning can leave blocked tasks in the list.
- **sdlc-implement-all** — full **`backlog-order`** list (with or without `.ai-task`; `--strict` only when init exists).

Contract choices: explicit deps, the full block always, strict CLI DoR, product-inferred deps.
