# Teamlead reference — workflow routing and intent map

Companion to `SKILL.md` (ai-task-teamlead); loaded on demand. Normative.

## When to use which workflow

| User goal | Use |
|-----------|-----|
| PRD, TECHSPEC, new backlog tasks, DoR, reprioritize | **ai-task-product** |
| Headless backlog with Claude/Cursor policy and run logs | **This skill** + `.ai-task` |
| Ship backlog (default) | **This skill** — **iterative waves** (below) |
| «Прогони всё без пауз» / one shot | Monolithic loop (see **Non-default: monolithic run**) |
| «Прогони всё» without `.ai-task` | Use **sdlc-implement-all**. Use **ai-task-init** only on an explicit request to enable managed delivery. |
| All open tasks in Cursor chat (main tree, sequential) | **sdlc-implement-all** |
| Batch with isolated Git worktrees | **This skill** — `isolated_worktree_batch` makes the isolation requirement explicit. All managed v2 scenarios require worktrees. |
| One task in chat, no `.ai-task` | **/sdlc-implement-task** |
| Backlog too large / archive closed work | **sdlc-backlog-rotate** (product/hygiene; not a delivery wave) |
| Design or change ai-task code/policy | **ai-task-maintainer** |
| First-time `.ai-task` files only | **ai-task-init** (then return here) |

If the user asks for **worktree isolation** in IDE chat, do **not** route to **sdlc-implement-all** (that skill uses the main tree). Use this skill with `isolated_worktree_batch` or explain headless `ai-task run` with `worktrees_enabled`.

**Plan from active tasks.** In a split backlog, read `backlog/tasks/` and its generated `BACKLOG.md` index. Check both archive formats when present, even after migration. Look in `backlog/archive/tasks/*.md` and `backlog/archive/BACKLOG-*.md`. Archived completions can satisfy dependencies. Never schedule an archived card or recycle its id. Product owns rotation and new ids in `backlog/id-registry.toml`.


## Intent to action

Map user language (English or Russian) to internal CLI. **Do not teach commands** unless the user asked for CLI; use the **status template** and plain-language answers. Full command list for you (not for the user): **`reference.md`** → CLI parity appendix.

| Intent | Examples | Internal action |
|--------|----------|-----------------|
| Setup | «включи ai-task», «initialize» | `init` (via ai-task-init), `self-test` |
| Run **named** task | «запусти QA-007», «run TASK-001» | Check `dor --task-id TASK-ID` and the risk gates. For an in-session launch use `run TASK-ID --backend BACKEND` with `claude_subagent` or `codex_subagent` unless that backend is already pinned. Follow the selected executor’s wait procedure. |
| Plan **next eligible** | «что дальше», «следующая в очереди» | Use `plan --strict --json` to preview eligibility. Report the first `batch` entry’s `id` if present. If empty, inspect blockers and capacity. `dor` checks readiness without selecting a task. Dispatch only for a delivery request. |
| Plan **wave (bulk)** | «план на 3 задачи», ship backlog | After scenario resolution and recovery: preview with `plan --strict --auto-batch --json`. For delivery save the batch with `plan --strict --auto-batch`. Substitute `--batch N` in both for an explicit size. |
| Backlog order | «покажи полную очередь», preview only | `backlog-order` (not required each wave) |
| DoR check | «готов ли backlog», «проверь DoR» | `dor` or `plan --strict` |
| DoR one task | «DoR для TASK-001» | `dor --task-id TASK-001` (`--json` → gap list for product) |
| Run one (wait) | «следующая задача», «run TASK-001 и дождись» | Headless workers use `run TASK-ID --wait`. For an in-session worker use the native agent handle and `worker-done`. |
| Run in background | «в фоне», «не жди», detached | `run` or `run TASK-001` **without** `--wait`; later **status** / Run health |
| Run backend pick | «через Claude», «на Codex», «на Devin», «всю волну на …» | Pin the requested executor once: `claude`, native `codex`, `cursor_codex` for Cursor, or `devin`. Without an explicit choice, use `pin auto` after grouping tasks by their explicit Agent choices. Host inference applies only when enabled and after project/task choices. Clear the pin after the wave; record `ai-task decision log --phase assign --choice CHOICE --reason "…"`. For one run use `--backend <name>`. |
| Preview | «проверь команду без запуска» | `plan --json` is read-only. For a recorded packet without a worker use `run TASK-ID --run-id PREVIEW-ID --dry-run` with a distinct stable run id. |
| Lease conflict | «перехвати задачу», lease error | Check `status --current-attempt --json` and the holder’s worktree. Reconcile the existing attempt before scheduling another worker. |
| Ship backlog | «прогони backlog», «delivery», «все открытые» | Reuse matching saved choice, valid current policy or conservative wave_full; announce once, recover existing work and execute without routine confirmation |
| Monolithic run | «без пауз», «одним заходом», «не останавливайся» | Apply no-pause cadence directly, announce once and recover/continue (current wording replaces an older preference) |
| Continue batch | «continue», «продолжай», «го дальше» | Resolve saved/current policy/conservative choice and reconcile runs/stages/leases/worktrees/checkpoint; clarify only real conflicting owner choices or missing authorization |
| Isolated batch | «прогони три задачи с изоляцией», «batch 3 with worktrees» | Apply explicit isolation within policy as `isolated_worktree_batch`, announce once, recover and continue |
| Status | «статус», «что с агентами», «лимиты», «завис?», «долго» | `status --json` for the snapshot, `status --current-attempt --json` for diagnostics and `quota status --json` for Claude capacity. Use the status template. |
| Watch logs | «покажи логи run …», «что в логе» | `watch <run-id>` internally; short tail in chat (`--follow` only if user waits here) |
| Pause / stop / resume | «останови», «пауза» | `pause` / `stop` / `resume` (confirm before `stop`) |
| Note | «заметка: …» | `note "..."` with `--task-id` or `--run-id`; optional `--scope` queued\|running\|review\|future |
| Rebuild packet | «учти заметки в пакете» | `packet refresh <task-id>` then `run` when ready |
| Review | «ревью последнего» | After configured Verify on the task commit, prepare `review <run-id>`. Use an independent reviewer and the [release contract](reference-review-gates.md#run-release-contract-w4-every-successful-task). |
| Verify run | «прогони тесты», «lint», «собери .NET» | `verify --run-id`; profile from task `Verify:` or stack heuristics |
| Verify preview | «какие проверки будут» | `verify --run-id` or `--task-id` with `--dry-run` |
| Verify skip | «пропусти verify» | Skipping a check cannot supply the passing configured Verify receipt required for v2 approval. Keep the candidate pending. |
| Verdict | «принять», «переделать», «отложить» | `verdict <run-id> approve\|rework\|split\|defer\|escalate` + backlog per `reference.md` |
| Close run | «закрой run», mark done | After integration, `complete <run-id> --accepted-commit <sha>` records the accepted commit and runs bounded preserve-before-release upkeep |
| Reprioritize (delivery) | «сначала TASK-002» | Suggest **ai-task-product**; then `plan` |
| Inspect storage | «что можно убрать» | `storage audit` and `lifecycle status`. Report retained resources and any limits on the inspection. |
| Old or failed runs | «убери старые run’ы», «убери и упавшие» | Follow [Planning storage and maintenance windows](../../docs/ai-task.md#planning-storage-and-maintenance-windows). Preserve unresolved attempts, their evidence and any unconfirmed copies. |
| Routine delivery upkeep | Ordinary implement/continue, without another reminder | Inspect the last completion, wait for writers, retry deferred `housekeeping --phase wave` and use `--phase close` at engagement end. Show retained paths and reasons. |
| Worktrees after merge | «убери worktree» | Supported `housekeeping` preserves results before release; pins/opt-outs/unknown data remain protected |
| Policy health | «какие бэкенды», «модели» | `policy backends` |
| Policy file | «где policy», «покажи конфиг» | `policy path` or `policy show` (brief; deep edits → **ai-task-maintainer**) |
| Policy sync | «синкни policy», «обнови конфиг», «policy sync», after ai-sdlc-local-kit upgrade | `policy sync --dry-run` → brief side-by-side summary → `policy sync` (**no `--force` by default**) |
| Policy force sync | «принудительно», «force sync», «полный синк policy» | `policy sync --dry-run --force` → say what will overwrite → `policy sync --force` (local-only keys/backends kept) |
| Parallel plan | «можно параллель?», batch ≥ 2 | For delivery save W1 first, then run `parallel-plan --auto-batch --json` or use the same fixed `--batch N`. Selection is independent. Reconcile IDs with the saved batch and replan on any difference before logging the decision and launching. |
| Project dashboard | «дашборд», «отчёт по проекту», «analytics report», «визуализация прогресса», «burndown» | `report` generates `.ai-task/reports/report.html` unless `--output` overrides it. Use `--since 7d` for the past week or `--last N` for the latest dated attempts. Both exclude undated runs. See [report filters](reference-journal.md#project-analytics-report-ai-task-report). |
| Decision facts | «отчёт по решениям», «журнал решений», stats | `decision analytics --since 30d --format md` (factual md/html; no blocking Q&A) — **not** `report` |
| Decision reflect | «разметь решения» | `decision reflect --since 7d`; then `decision result DECISION_ID RESULT` for each selected row |
| Decision retro | «ретро тимлида», «ревью decisionов», «retro decisions», «улучшения после прогона» | **Stop delivery loop.** Load **ai-task-retro** (or `cursor-commands/ai-task-retro.md`). Run `retro` in target repo, blocking Q&A, improvement tasks in **ai-sdlc-local-kit** BACKLOG. Not the same as `decision analytics` alone. |

### Scenario execution ids

Use named scenarios from `reference.md`:

- `wave_full` (default, safest)
- `wave_monolithic`
- `wave_monolithic_sequential`
- `single_next`
- `isolated_worktree_batch`

Execution rule: scenario decides cadence and W1/W2 style; the dispatch rules own the exact mechanics.

### Non-default: monolithic run

Monolithic means no **user confirmation pause** between waves. It does not remove W5, W6, or W7. You still run wave gate, cross-role handoff, and replanning on every wave.

Only when the user **explicitly** wants no pauses between waves. Still keep W1/W2 order (`plan` then `parallel-plan`), and use `run TASK-ID --wait` only with a sequential headless worker. For in-session work, dispatch the packet to a fresh native agent and wait on its handle. Treat `backlog-order` as a preview. Recheck readiness after each result and never dispatch a dependent of an unsuccessful task. Keep per-task verify/review/verdict and the full W5 to W7 flow.


## Handoff to other skills

- **ai-task-product** — PRD, TECHSPEC, backlog, DoR, new tasks, reprioritize metadata.
- **ai-task-init** — create `.ai-task` layout.
- **ai-task-maintainer** — change policy, backends, supervision; not daily operations.
- **sdlc-implement-all** — Cursor-native sequential batch in the main working tree (no per-task git worktrees).
- **sdlc-implement-task** — one task flow when bulk scenario is not needed.
- **sdlc-backlog-add** — verdict **split** follow-up tasks.
- **sdlc-verify-dod** — when you implement code in the ai-sdlc-local-kit repo itself (not when only operating ai-task in a target repo).


## Example user phrases

- «Тимлид, статус backlog и агентов»
- «Прогони все открытые задачи через ai-task»
- «Прогони три задачи с изоляцией» (`isolated_worktree_batch` + worktrees)
- «Запусти следующую задачу и дождись»
- «Claude в лимите?»
- «Заметка на текущий run: не менять публичный API»
- «Teamlead status» / «Run the next backlog task headless»
- «Сделай дашборд по backlog и run’ам» / «Project analytics report»

