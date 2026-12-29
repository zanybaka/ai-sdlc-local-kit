# ai-task decision journal

Append-only log of **teamlead choices** for later analytics and maintainer-driven CLI improvements.

File: `.ai-task/decisions.jsonl` (one JSON object per line).

## Codex assignments

For implementation and independent review, record the chosen model ID and effort with the assignment. An argv or spawn request records intent. Report observed settings from the native run separately and leave unavailable evidence unknown. See the [Codex launch options](ai-task.md#native-codex-cli).

## Auto vs manual logging

**Manual (teamlead judgment):** `ai-task decision log` for non-routine choices: parallel strategy, overrides (`override_parallel_plan`, `override_verify_profile`, `override_backend`), delivery retries you decided on, verdict narrative, cross-phase escalation. Use the judgment template in `--reason` (problem, options, choice, expected).

**Auto (anomaly stubs only):** when `[decisions] auto_log_anomalies = true` in policy (default on), the CLI appends rows on anomalies only — not every run:

| Trigger | Phase | Choice | `reason` |
|---------|-------|--------|----------|
| `verify` failed | `verify` | `verify_failed` | one-liner or empty |
| Second+ `run` for same `task_id` | `delivery` | `retry_run` | prior run count |
| Start on limit-fallback backend | `delivery` | `limit_fallback` | backend name |
| Limit during `run --wait`, switch backend | `delivery` | `limit_fallback` | from → to |
| `verdict` rework / split / escalate | `verdict` | same as verdict | one-liner |
| `run --confirm-risk` with risk gates | `assign` | `confirm_risk` | flag note |
| Quota source unavailable at dispatch | `plan` / `delivery` | `quota_blind_dispatch` | unavailable reason |
| Out-of-scope backlog edits at finalize | `delivery` | `out_of_scope_edits` | edit count + task |

Auto rows set `signals.auto = true`. The trigger supplies task IDs and may supply run IDs, including an explicit empty list. Otherwise the CLI looks up attempts by task. Record additional operator judgment in a separate manual row. Set `auto_log_anomalies = false` to disable.

When `verify_failed` or `retry_run` appears with a DoD/profile mismatch, treat the stub as a prompt to enrich the decision row and open cross-phase handoff (`delivery_feedback`) for judgment-bearing gaps. Mechanical, validator-named metadata fixes may be applied inline with a `mechanical_metadata_fix` row instead (see `docs/ai-task-backlog-contract.md` → Metadata ownership). For routine waves the auto stubs **are** the journal — no narrative duplicate is required.

## Judgment vs telemetry

The journal holds two populations that must not be mixed in analytics:

- **Operator judgment** — rows authored by the teamlead via `decision log` (`signals.auto` absent or false). Only these rows owe grading; ungraded judgment rows are real judgment debt.
- **Machine telemetry** — rows emitted by code paths without operator-authored text: every auto-anomaly trigger above **and `decision ingest` stubs**. They always carry `signals.auto = true` and exist for the audit trail, not for grading.

Analytics consequences (`decision analytics`, factual MD/HTML reports, `retro`):

- **Pending, stale-pending, and duplicate-reflection are computed over operator judgment rows only.** The headline `pending`, the `by_phase`/`by_choice` tables, weekly trends, top regrets, and journal-credibility heuristics cover judgment rows; `judgment_total` reports their count.
- **Machine-row volumes are reported separately**: JSON gains a `machine` object (`total`, `pending`, `events`, `by_choice`) and the factual report a **Machine-logged rows (telemetry)** section. `events` expands collapsed rows (`signals.count`), so telemetry volume stays visible.
- Machine rows remain in `entries` and can still be graded with `decision result` when a telemetry row deserves judgment; grading moves nothing — classification follows `signals.auto`, not `result`.

**`quota_blind_dispatch` dedupe:** repeated identical rows within one wave — same phase, same `reason`, same planned batch (`signals.wave`, the `last_batch` task ids) — collapse into the first row instead of appending: `signals.count` increments, `task_ids`/`run_ids` union, and `signals.last_at` records the latest echo. A different reason, a new wave, or a row already graded starts a fresh row.

## Retention

- **Stored on disk** in the target repo for the life of `.ai-task/` (created on `ai-task init`).
- **Append-only** for new rows; `decision result` updates the matching line in place (file stays).
- Keep the journal with project evidence. Run retention and decision history have separate purposes.
- Keep the journal local in foreign repositories. In projects marked `own`, check Git exclusions and tracked files before staging. Review journal contents and obtain the operator’s agreement before sharing decisions across machines.

## Record a decision

```bash
ai-task decision log \
  --phase parallel \
  --choice parallel_waves \
  --reason "worktrees on; layers frontend+backend; paths disjoint" \
  --task-ids OPEN-001,OPEN-002 \
  --signals-json '{"strategy":"parallel_waves","waves":[["OPEN-001","OPEN-002"]],"policy":{"worktrees_enabled":true,"max_concurrent":2,"auto_dispatch":true},"ask_user":false,"collision_edges":[],"hot_files":[],"overlap_share":0,"expected_roi":"one shared wait for two independent checks"}'
```

Each `decision log` requires `--phase`, `--choice` and `--reason`. Pass task and run IDs as comma-separated lists. A nonempty `--run-ids id1,id2` takes precedence. Otherwise the CLI searches the named tasks in the current project state for attempts in `done`, `needs_review`, `failed` or `running`. If the task IDs match `last_batch` in any order it takes every eligible match. Otherwise it takes the latest eligible match per task. No task IDs means no automatic matches. A planning row can include earlier attempts because there is no wave-start cutoff. Inspect the new row with `--json`. When the current run IDs become known, log a separate row with those explicit IDs.

**Phases:** `plan`, `assign`, `parallel`, `verify`, `review`, `delivery`, `verdict`, `release`, `reflect`, `cross` (product↔teamlead or user escalation). Teamlead journal discipline (no per-wave minimum, when the full judgment template is required, grading cadence) — normative: `skills/ai-task-teamlead/reference-journal.md`.

`cross` remains required in monolithic mode. Monolithic removes only user confirmation between waves, not W6 handoff. Log `delivery_feedback` before product edits (judgment calls) — or `mechanical_metadata_fix` for an inline validator-named fix — then `product_response` after backlog updates, and rerun `dor` or `plan --strict` before continuing. See `skills/ai-task-teamlead/SKILL.md` and `cursor-commands/ai-task-teamlead.md`.

**Judgment template (teamlead):** normative: `skills/ai-task-teamlead/reference-journal.md` → Judgment template (problem, options, choice, reason, expected; close with `decision result` + reflection; override choices).

**Choices:** free text (`sequential`, `auto_parallel`, `profile:node-full`, `verdict:rework`, …).

## Close the loop (result + reflection)

After verify/review/merge, mark whether the choice worked:

```bash
ai-task decision result good --reflection "both runs passed verify; no file conflicts"
ai-task decision result dec-20260525T120000Z-abc123 bad --reflection "merge conflict in src/api"
```

Results: `good`, `bad`, `unknown`, `pending`.

## Self-analysis (teamlead)

**At engagement end (retro)** — once per engagement, not per wave:

```bash
ai-task decision reflect --since 7d
ai-task decision reflect --json
ai-task decision reflect --since 7d --strict
```

Suggests `good`/`bad` for **pending** rows by linking stored `run_ids` to `verify_status` and run `status`. When `run_ids` is empty, reflect suggests **`unknown`** (not `good`) and prints `warning: no run_ids — manual review required`. `--strict` exits non-zero if runs for `task_ids` would suggest `good` but the journal row has no stored `run_ids` (bulk-good without linkage).

`decision result good` on a row with empty `run_ids` prints a warning unless you pass `--force`.

Teamlead should then run `decision result` for each suggestion (or override with reason in `--reflection`). Do **not** bulk-mark all pending rows `good` in one identical shot.

When `decision reflect` flags a parallel-plan override, rename the logged choice to `override_parallel_plan` (or re-log with that choice). Scan older rows with `ai-task decision check-overrides --since 7d` (`--dry-run` to preview).

## Maintainer analytics

```bash
ai-task decision analytics --since 30d
ai-task decision analytics --json
ai-task decision analytics --since 30d --format md
```

Text and JSON output, including `--trend`, can use the readable run records in a legacy history. The CLI warns on stderr with the number of skipped records. It refuses a nonempty history with no usable records. Both `--format md` and `--format html` require valid state before writing reports. The Markdown option also prints `.ai-task/reports/decisions-YYYY-MM.md`.

Use aggregates (`by_phase`, `by_choice`, good/bad counts) to tune policy, heuristics in `parallel-plan`, and defaults.

## Record a return

Give a short reason and the relevant finding IDs when you return a candidate for repair.

```bash
ai-task verdict RUN rework --reflection "F-001 CX-002 reject empty input before parsing"
```

The run keeps its current `verdict`, `verdict_at` and optional `verdict_reflection`. Its local `verdict_history` records each decision with its time, candidate revision and completed review session when known. A checkpoint binds each member to the shared generation and review.

For a standalone v2 approval, history records `approved_revision` and the latest finished review on that exact commit. A review of another commit leaves the approved candidate in the `release` phase. If Verify later tests a different commit, its review can start a new round. For a return, a newer Verify receipt for a different revision takes precedence over the old review. A newer review can identify a different revision or leave the revision unknown.

History stores the first supplied line of the explanation (up to 240 characters) and the `F-NNN` and `CX-NNN` IDs on that line. Keep sensitive data out of the explanation. Repeating the same verdict for the same candidate and review can fill in a missing reason. It adds no return. A new review session, a changed revision or a new checkpoint generation can identify a distinct decision even when the reason stays the same.

[Delivery health](ai-task.md#recent-delivery-health) counts decisions from run history. The automatic journal entry and a manual `decision log` can describe the same decision. Neither adds a return. With older runs the CLI uses only the last recorded verdict and marks incomplete history as partial. It never reconstructs missing returns from Verify failures or review counts. The analytics table below still groups runs by their latest verdict.

## Delivery metrics

`ai-task decision analytics --json` (and `--format md`) includes a **`delivery`** object when `.ai-task/state.json` exists:

| Field | Meaning |
|-------|---------|
| `runs_in_window` | Runs in the `--since` window (or all) |
| `by_verdict` | Counts for approve, rework, split, defer, escalate |
| `rework_rate` | `rework` verdicts / runs with any verdict |
| `implicit_retry_count` | Tasks with more than one run where an earlier run had status `failed` or `needs_review` |
| `runs_without_verdict` | Runs in the window with no verdict (or not one of approve, rework, split, defer, escalate) |
| `failed_runs` | Runs in the window with `status` `failed` |
| `verify.passed` / `failed` / `skipped` | From run `verify_status` |
| `median_run_duration_seconds` | Median of `created_at` → `finished_at` when both exist |
| `by_backend` | Per-backend breakdown: `runs`, `failed_runs`, `verify_failed`, `rework` per backend name (quota-gated vs fallback runs are distinguishable by backend name; legacy runs missing `backend` count under `unknown`) |
| `by_verify_profile` | Same breakdown keyed by run `verify_profile` (`unknown` for legacy runs) |

Text output prints a one-line delivery summary after decision counts. The factual MD/HTML report renders `by_backend` and `by_verify_profile` as small tables under **Delivery (runs)**. Worked read: if `by_backend` shows the cursor fallback failing verify 2x more than claude on node tasks (cross-check `by_verify_profile`), route node tasks to claude in policy instead of the fallback.

## Value scorecard

`ai-task decision analytics --json` (and `--format md`/`html`) includes a **`scorecard`** object that puts **cost next to benefit** for one *engagement* — the answer to "is ai-task worth it here". The factual report renders it as a **Value scorecard** table under Delivery (runs).

**Engagement = the analyzed window** (the `--since` window, or all-time when none). Run records carry no clean wave/engagement boundary (no per-wave stamp survives on the run), so the window is the cheapest defensible unit and is named in the `engagement` field. Every cell is **either a number or `{"unmeasured": "<reason>"}`** — it degrades to "unmeasured (reason)" rather than printing a wrong number.

| Cell | Meaning | Grounded in |
|------|---------|-------------|
| `tasks_delivered` | Distinct tasks first released in the window | Completed `approve`, dated by `completed_at` |
| `gate_caught_reworks` | Verdicts == `rework` — the review/verdict gate's real catches, distinct from clean approves | `delivery.by_verdict.rework` |
| `operator_interventions` | Judgment journal rows (machine `signals.auto` stubs excluded) with choice `escalate` / `confirm_risk` / `override_*` — operator judgment, not auto-stubs | decisions journal |
| `overhead_ratio` | Measured CLI command time / worker-phase elapsed; external review is outside this timer | Phase stamps; `scope: cli_commands_only`, always partial for total orchestration |
| `quota_cost` | Sum of high-confidence per-run quota deltas (`delta_percentage`, % of quota); `partial: true` when any matched run's cost is incomplete | Completion samples |

**Count deliveries separately from attempts.** `tasks_delivered` in the scorecard and weekly trend counts distinct task ids at their first completed approval, dated by `completed_at`. Rework, dry runs, pending approvals and repeated approvals do not add delivered tasks. Legacy records without a completed approval cannot prove a release. `delivery.runs_in_window` retains its attempt-count meaning; weekly buckets expose `attempts` separately, and `gate_catch_rate` uses attempts as its denominator. Before this correction, the scorecard and trend called every attempt a delivered task, which concealed retry-heavy delivery.

**`overhead_ratio` measures CLI commands only.** The run's wall-clock (`created_at` to `finished_at`) is the worker phase and can include its tests and evidence handling. `verify`, `review` and `verdict` stamp their command duration in `phase_timing`. In particular, `review` times packet creation, not the independent reviewer. Its zero-second timer is compatible with a long external review. The existing ratio and timer fields remain, but `scope: cli_commands_only` and `partial: true` prevent interpreting them as complete orchestration cost. `command_timing_partial` separately reports missing command components. The earlier description treated these command stamps as complete phase measurement; it was insufficient for delivery diagnosis.

The cell's `post_worker` object also measures `finished_at` to `completed_at` (or partially to `verdict_at`). It exposes `elapsed_seconds`, `outside_cli_seconds`, measured and unmeasured run counts and `partial`. These are summed per-attempt calendar intervals, including review, documentation and waits; parallel attempts can overlap. `activity_attribution: unmeasured` explicitly prevents calling the entire interval active review. Missing or reversed dates produce unknown duration rather than a false zero. The machine fields and the human scorecard show this alongside command timing.

- **Accumulate across repeats.** Repeated command invocations add to `elapsed_seconds` and increment `runs`; the ratio includes every recorded command, while external work remains outside that timer.
- **Honest degradation.** A phase that never ran in the window is marked `unmeasured` per-component and the ratio is flagged `partial` (computed from the phases that did run). A window where **no** run carries `phase_timing` (all legacy) degrades to the original `{"unmeasured": "no phase timing ..."}` — never a wrong number. The trend computes the same ratio per ISO-week bucket on the same rule.

**`quota_cost` consumes the same authoritative-per-`run_id` samples calibration trusts.** The calibration writer emits two lines per detached/wave run sharing a `run_id` (a partial `launched` trace + the completion sample with both snapshots); the scorecard de-duplicates by `run_id`, prefers the non-partial completion line, and never double-counts the `launched` line. A matched run that is partial / low-confidence / has no usable delta marks the engagement cost `partial`.

Worked read: an **overhead ratio of 4.0× on a 5-task wave of trivial tasks** (orchestration spending four minutes of verify/review/verdict per minute of implement) means those tasks did not earn the gate — they belong in a plain `sdlc-implement-all` run, not the supervised wave. Conversely, a wave where `gate_caught_reworks` is high and `overhead_ratio` + `quota_cost` are modest is the gate paying for itself — keep supervising.

### Engagement baseline

Ordinary bulk delivery starts or resumes `engagement start --session-id <stable-chat-id>` and calls `engagement report` after each completed release. The first-three report is a nonblocking notification and preserves its original calendar window across continuation. With fewer releases, observations remain an incomplete baseline. Subsequent wave summaries compare matching Size and Verify profiles and record a concrete corrective action in the existing retry/strategy decision when work slows. CLI fields, explicit wait recording and compatibility are described in [compact engagement measurement](ai-task.md#compact-engagement-measurement); reporting rules are normative in `skills/ai-task-teamlead/reference.md`, **Engagement pace**.

Deterministic fixtures exercise healthy delivery, repeated reworks, carry-in, resumed sessions, duplicate/pending releases, missing dates and overlapping intervals. They prove counting and reporting mechanics. Actual model throughput and the next engagement's bottlenecks require observations from that engagement; the fixture rate is not a delivery target.

## Recurrence / sibling-rate

`rework_rate` and good/bad measure teamlead **judgment** and re-delivery, not whether fixes **generalize**. A wave can show `rework_rate`≈0 while most tasks just re-patch siblings of already-fixed bugs. `ai-task decision analytics --json` (and `--format md`) includes a **`recurrence`** object computed from the **backlog** (not run state), so it is present even without `state.json`:

| Field | Meaning |
|-------|---------|
| `available` | `false` when the source backlog is missing/unreadable (all counts zero) |
| `delivered_count` | Delivered (`- [x]`) tasks scanned in the backlog |
| `recurrence_count` | Delivered tasks whose block matches a sibling/regression marker |
| `sibling_rate` | `recurrence_count / delivered_count` (rounded; `null` when none delivered) |
| `sibling_task_ids` | Ids of the matched delivered tasks |
| `markers` | Marker phrases used (lowercased) |
| `threshold` | Warn threshold for `high_sibling_rate` |
| `backlog` | Source backlog path (relative to repo root) |
| `archive_glob` | Rotated-archive glob merged into the delivered population |
| `archive_files` | Archive files successfully merged (repo-relative) |
| `archived_delivered_count` | Delivered tasks that exist only in the archive |
| `archive_warnings` | Unreadable archive files skipped (recurrence degraded to readable files) |

A delivered task counts as a sibling when its block text (title + Task Context + DoD) contains any configured marker (default: `sibling of`, `regression of`, `root cause of`, `re-drift`). Open (`- [ ]`) and deferred (`- [~]`) tasks are **not** counted even if they match. The backlog has no per-task timestamps, so the rate is computed over the whole backlog file and is **independent of the `--since` window**.

**Rotated archives are merged.** Recurrence is an **audit reader**: the delivered population is the active backlog **plus** archived cards in `backlog/archive/tasks/` and rotated indexes (`backlog/archive/BACKLOG-*.md` by default), de-duplicated by task id with the **active file winning** on collision — so the sibling rate keeps measuring the full delivered history after a sdlc-backlog-rotate instead of the small active set (selection bias the ai-task-retro skill warns about). An unreadable archive degrades gracefully to the readable files: each failure lands in `archive_warnings`, a `backlog_archive_unreadable` entry appears in `report.warnings`, and the factual MD/HTML report and retro packet show the warning. `dor` checks dependency IDs in the active backlog and both archive formats. `plan` and `backlog-order` use archived completions, but only active tasks enter the queue. An archived `[x]` can satisfy a dependency. An archived `[c]` cannot. A task in the order can still be blocked.

With an available rate and a positive threshold (default 0.5), `decision analytics` adds `high_sibling_rate` to `report.warnings` at or above the threshold. The factual report includes the recurrence section whenever recurrence is available. The `ai-task report` dashboard shows **Sibling rate** when there are delivered tasks. Its color turns red at the threshold. Setting the threshold to zero disables the journal warning but the dashboard still uses 0.5 for its color.

**Tuning.** Edit the existing `[analytics]` table in `.ai-task/policies/default.toml`. Create it only if absent.
```toml
[analytics]
recurrence_warn_rate = 0.5
recurrence_markers = ["sibling of", "regression of", "root cause of", "re-drift"]
# recurrence_backlog = "BACKLOG.md"  # source backlog path, relative to repo root
# archive_glob = "backlog/archive/BACKLOG-*.md"  # rotated archives merged by audit readers
```
Set `recurrence_warn_rate = 0` to disable the warning while keeping the metric. See teamlead **Sibling-DoD** / **honest `bad`-grading** for the judgment-side counterpart.

## SLO gates

`decision analytics` evaluates four delivery health SLO thresholds and emits violations alongside delivery metrics:

| Code | Metric | Default threshold | Escalation |
|------|--------|-------------------|------------|
| `slo_high_rework_rate` | `rework_rate` | > 50% | W6 → product handoff (DoR/backlog quality) |
| `slo_high_implicit_retry_rate` | `implicit_retry_count / runs_in_window` | > 50% | Retro → check verify/policy config |
| `slo_many_runs_without_verdict` | `runs_without_verdict` | > 5 | Teamlead: run `verdict` before next wave |
| `slo_many_failed_runs` | `failed_runs` | > 3 | Maintainer: investigate backend/policy |
| `[parallel] overlap_warn_share` | W2 overlap gate: tasks on most-contended predicted file ÷ batch size | ≥ 30% | Teamlead recommends sequential / pre-split waves before dispatch (skill-side gate; no analytics violation emitted) |

The last row is read by the teamlead W2 overlap gate (`parallel_overlap_warn_share`, clamped 0–1), not evaluated by `decision analytics`; calibrate it per repo in `[parallel] overlap_warn_share` — local value wins on policy sync.

**Text output** (appended after `warnings:`):
```
SLO ALERT [slo_high_rework_rate]: rework_rate 60% exceeds SLO threshold 50%
  -> pause wave → run retro → handoff to product for backlog/DoR fixes
```

**JSON** — top-level `slo_violations` list; **Markdown/HTML** — `## SLO gate violations` section when non-empty.

**Threshold tuning.** Edit the existing `[slo]` table in `.ai-task/policies/default.toml` or create it once if missing. The template comments out the individual overrides. Each of the four SLO gates alerts only above its threshold, so `0` alerts on any positive measured value.
```toml
[slo]
max_rework_rate = 0.3
max_implicit_retry_rate = 0.5
max_runs_without_verdict = 5
max_failed_runs = 3
```

## Factual reports (MD + HTML)

`ai-task decision analytics --format md` writes **both**:

- `.ai-task/reports/decisions-YYYY-MM.md`
- `.ai-task/reports/decisions-YYYY-MM.html`

Same factual content: phase/choice tables (judgment rows), the **Machine-logged rows (telemetry)** section, delivery metrics (including implicit retries, runs without verdict, failed runs), **Judgment quality** (empty reasons, duplicate reflections, phase coverage, overrides, auto vs manual), weekly good/bad trends, **Top regrets** (`bad` + reflection), **Stale pending** (judgment rows pending older than 7 days), and **Warnings** (for example high `rework_rate`, empty-reason rate, duplicate-reflection rate, formal rework zero with implicit retries detected, or `high_sibling_rate`), plus the **Recurrence (siblings)** section. `--format html` writes only the HTML pair.

`--json` includes a `report` object with these summaries (full `entries` list remains for tooling).

### Judgment quality

`report.judgment_quality` summarizes journal hygiene (complements delivery metrics and coverage ratios):

| Field | Meaning |
|-------|---------|
| `empty_reason_count` | Decisions with blank `reason` |
| `duplicate_reflection_count` | Reflection lines that repeat an earlier non-empty reflection (each extra copy counts once); operator judgment rows only — machine rows (`signals.auto`) are excluded |
| `reflection_count` | Judgment decisions with non-empty `reflection` (denominator for duplicate rate) |
| `phases_present` / `phases_missing` | Against expected phases: plan, assign, parallel, verify, delivery, verdict, review, cross |
| `override_count` | Rows where `choice` starts with `override_` or `signals.override` is true |
| `auto_count` / `manual_count` / `auto_vs_manual_ratio` | From `signals.auto` (missing = manual) |

**Warnings** (also in factual MD/HTML): `high_empty_reason_rate` when empty reasons exceed 20% of decisions in the window; `high_duplicate_reflection_rate` when duplicate reflections exceed 50% of reflected rows.

## Interactive retro (`ai-task retro` + ai-task-retro)

```bash
ai-task retro --since 30d
```

Runs `decision reflect` (non-fatal), generates factual MD/HTML (including a **Journal credibility** subsection when sparse journal, implicit rework, or bulk `reflected_at` apply), and writes `.ai-task/packets/retro-YYYY-MM.md`. When the same flags apply, the CLI prints a short **journal credibility** note: do not treat all-good counts as proof of smooth delivery. Then load **ai-task-retro** in chat (cursor command `ai-task-retro.md` or say «ревью decisionов»): one blocking question at a time, improvement tasks in **ai-sdlc-local-kit** `BACKLOG.md`, and `decisions-YYYY-MM-retro.md` / `.html` in the target repo. Factual and retro files stay separate.

**Purpose:** teamlead **judgment** (problem, options, choice, self-grade) for improving teamlead/product skills and ai-task CLI — not a run event log. See `skills/ai-task-retro/SKILL.md`.

Optional third-party skills (profile setup): **kaizen** (process improvements), **lessons-learned** (incident-style 5-Whys when `bad` / rework spikes). **[agent-retro](https://github.com/giannimassi/agent-retro)** analyzes Claude Code session JSONL transcripts (not `decisions.jsonl`); useful in parallel, not wired into `ai-task retro`.

Load **ai-task-maintainer** when changing `scripts/ai-task.py` from this data.

## Parallel thinking helper

```bash
ai-task plan --auto-batch
ai-task parallel-plan --auto-batch --json
```

Returns `strategy`, `waves`, `reasoning`, per-task `signals` (paths, layers, broad scope). Teamlead **must** run this before auto-parallel and log the outcome with `decision log`.

## Parallel phase dispatch semantics

`parallel` decisions are about **sub-wave dispatch**, not a single "start everything now" switch.

1. Create one wave batch (`plan --auto-batch` or `plan --batch N`).
2. Run `parallel-plan --auto-batch --json` (or `parallel-plan --batch N --json` for a fixed size). It selects tasks independently. Compare the task IDs in its waves with the saved batch before dispatch. Replan if they differ.
3. Execute each returned sub-wave in order.
4. Inside one sub-wave, run up to `parallel.max_concurrent` detached `ai-task run TASK-ID` commands in separate worktrees (no `--wait`).
5. Complete `verify` → `review` → `verdict` for those runs, then move to the next sub-wave.

Two safety layers stay separate:

- **Git/worktree safety** isolates code edits and merge surfaces.
- **State safety** (`.ai-task/state.json`) uses the file lock helper and leases to serialize metadata writes only.

A state lock does not mean "no parallel runs". It only means state updates are serialized.

Terminology reminder:

- **Wave batch size** (`batch_size`, `auto_target`, up to `max_size`) selects planning input.
- **`parallel.max_concurrent`** limits concurrent runs inside one sub-wave.

Anti-pattern: three `ai-task run TASK-ID --wait` calls in one shell are always serial.

See teamlead `reference-journal.md` (decision journal discipline) and `reference.md` (parallel reasoning).

### Wave checkpoint fan-in

A delivery decision can depend on two concurrent gates without serializing their elapsed time. `wave-checkpoint` binds the required full command and the existing independent reviewer to one candidate SHA. The state derives `verdict_ready` only when both current branches pass. A failure or cancellation remains visible until the other branch is terminal, then one `repair_matrix` carries all failed branches into the ordinary rework decision. Candidate replacement archives the old generation and refuses stale results.

This state is delivery evidence, not a new judgment row. Continue to log the actual verdict or repair choice through `decision log`; use the checkpoint id and member run ids in its signals. Engagement timing reports the gate union and overlap, plus the full command timer, so parallel intervals are not added as sequential work. Old records remain partial and require no migration.

Accepted-stage reporting reconciles task timing with the shared gate. Membership links a task per immutable generation through that generation's member run ids or member task ids — a member-changing replacement scopes every generation to its own members — surviving retries, late linkage and pruned predecessor attempts. The applicable candidate is the current generation bound to the accepted commit SHA or carrying the fan-in approve verdict recorded before that commit; failed and replaced generations keep their branch evidence under `superseded_candidates` without granting acceptance. A member run's verify interval carrying the producer-recorded checkpoint id, immutable generation, candidate revision, full invocation and member run identity is the same invocation and leaves the task-scoped Verify totals; equal boundaries, containment and overlap alone never prove attribution, so concurrent or coincident checks stay task-scoped and legacy intervals keep unknown association. Engagement windows union each member task's gate spans so the shared full is counted once. Completion stores compact per-attempt verify intervals and provenance, and ordinary run-history retention stores compact timing records, including the original normalized worker-check declaration, without actual invocation argv, whole worker reports, credentials, process ids or worktree paths; stored release rows can therefore reconcile a late gate link and consumed pruned-attempt evidence without inferring missing endpoints. Explicit whole-run pruning remains a separate operation and does not create that record. A verdict-bound gate whose candidate differs from the accepted commit reports `same_candidate: false` as explicit partial evidence rather than dropping the link.

### Closure-descendant proof

An opt-in `[closure]` policy table lets a project prove that difference instead of leaving it partial: the project declares the typed closure metadata a descendant commit may change (backlog task files or one inline backlog file, the generated index, an optional changelog, optional member task reports through the `[handoff]` contract) plus the guards whose recorded receipts must pass bound to the accepted revision — `ci` needs an exact `event_id` selector, `worker-check` a `command_hash`. `accepted_candidates[].descendant` then reports `proven` only on real facts: ordered fan-in (real branch finishes at or before the approve verdict at or before the accepted commit), `merge-base` ancestry, a bounded delta of typed metadata entries only, and a passing bound receipt per guard whose observation completed at or after the accepted commit. Inside a declared task file only a member record's checkbox status character and the `Progress:` line directly below its own title may differ — a non-member `Progress:` line and every other byte stay protected. A recognized checkbox header must bound a supported record (its own Task Context and Task DOD in order) and a task or index id repeated under either typed format is ambiguous evidence, never merged — embedded task-looking lines are refused, not reclassified as body. Guard receipts bind from any of the generation's member runs, so `complete` and the engagement report evaluate the same member-run set. `unproven` names the evaluated refusal (inverted ordering, undeclared or non-member path, source/config under a declared directory, content outside allowed fields, a recorded dirty/failed/drifted receipt, a receipt completed before the accepted commit); `unavailable` names each missing prerequisite — never a blanket flag and never silent acceptance. Superseded generations stay evidence without granting acceptance; nothing here auto-approves a verdict or relaxes the gates. Report-side recomputation threads the repository root and the selected policy through the engagement snapshot, and the completion path evaluates the same proof before storing the accepted timing; absent a declaration the differing commit keeps `same_candidate: false` partial evidence unchanged.

## Delivery and retention in v2

Record the reason for a rejected attempt with the actual review findings. Use `ai-task verdict RUN rework`. Once the worker has stopped and the team has preserved the changes, resolve the attempt through `ai-task supersede RUN --reason "Retained for corrections"`. Start a fresh run and repeat verification and independent review. A verdict cannot retire the checkout.

Use `ai-task lifecycle status` to identify the project and any holds. For an older runtime, follow [offline migration](ai-task.md#manual-migration-during-guaranteed-downtime) during guaranteed downtime. In v2 follow [planned windows](ai-task.md#planning-storage-and-maintenance-windows). Preserve all uncertain copies.

<details>
<summary>Historical decision records for retention and recovery</summary>

> **Historical record. Do not execute these commands.** The following entries describe earlier policies and receipts. Legacy projects are read-only. V2 refuses the earlier maintenance, adoption, retirement and state recovery commands.

## Terminal-attempt preservation

The standing `cleanup --maintain` pass and both forms of completion (`complete` and `complete --remove-worktree`) preserve terminal results before releasing a checkout. They use immutable local restore records and private Git refs. Bounded capture resumes on a later pass. A native removal interruption requires inspection. Ignored results are captured by default even when Git reports the checkout clean. A `cleanup.keep_ignored` or per-run declaration can include output inside an excluded cache. Ahead commits keep their original branch. The earlier retirement option for inactive rejected reviews is unavailable in v2. Active/review/recovery, pins, pending acceptance, conflicting leases, foreign ownership and locks remain protected. Missing-checkout reconciliation validates the exact restore mapping and absent Git registration without repeating deletion. See [the CLI guide](ai-task.md#review-cleanup-and-prune).

## Interrupted worktree creation

An attempt can fail before `state.json` has a run record. Creation receipts under `.ai-task/runs/` now precede Git and hooks; ordinary cleanup reconciles them with state, Git and the worktree root. Unregistered owned residue remains available for inspection, and foreign directories are reported without automatic adoption. The receipt is a bounded runtime record, separate from the teamlead decision journal. Existing records need no migration. See [the worktree guide](ai-task.md) for timeout, process ownership and platform limits. ADR not required: this adds local failure records and conservative inspection to the existing creation path, without a new runtime topology or policy layer.


## Explicit artifact lifecycle

> **Historical policy only.** Use the [v2 maintenance procedure](ai-task.md#planning-storage-and-maintenance-windows) for current delivery.

New policies authorize `artifacts maintain` for automatically declared reproducible scratch. Scope snapshots matching committed input pin that Git baseline before registration; dirty input stays retained. Eligibility requires accepted terminal state, expiry and 24 hours after completion, with the existing activity, checkout, review and pin protections. The bounded pass skips recursive inventory and resumes its registry cursor and subtree stack. A blocked subtree waits for inspection rather than being traversed repeatedly. Final logs, packets, findings, release/recovery records, acceptance outputs and all preserved work remain. Whole-run prune stays separately explicit unless `[run_history] retention_enabled = true` supplies standing authorization. Ordinary status performs no artifact traversal. Existing false policies stay false on sync; only an operator who identifies an unchanged old template uses `artifacts adopt-policy --from-template`. See [the lifecycle and adoption instructions](ai-task.md#explicit-artifact-retention). The standing policy supersedes the manual-only default because the owner authorized routine disposal of proven reproducible data.

## Legacy runtime adoption

The earlier artifact adapter recorded bounded adoption passes. Ordinary v2 rejects that adapter. The old scope manifest establishes producer provenance; an already existing Git blob, pinned before registration, establishes a surviving copy without a new source archive. Age or terminal state alone never makes an unknown file disposable. The adapter resumes per-run/per-manifest progress, caches unchanged assessment and reports receipt-only or contradictory owners conservatively. Exact legacy checkout path/branch normalization precedes the existing preserve-before-release path. Recovery receipts keep their existing inspection barriers. Dry-run adoption and actual cleanup remain separate outcomes. See [the legacy adapter](ai-task.md#adopt-known-legacy-artifacts). The adapter reuses the existing registry, private Git retention and preservation/removal mechanisms.

## Maintenance recovery archive lifecycle

Treat `.ai-task/maintenance/` archives as producer-owned recovery copies with their own versioned registry and explicit adoption path. Unknown legacy trees and broken owner markers stay retained and visible. A registered archive is removable only after an accepted or expired decision and validation of a separately registered survivor with the same content identity. The explicit confirmed cleaner rechecks active, pending, pin, protection, symlink and local-storage barriers, resumes bounded directory deletion and reconciles every declared `RETAINED-ARTIFACTS` owner link before dropping the registry row. Ordinary housekeeping only reports this ownership and never deletes an archive.

## Review ownership reconciliation

Treat `review_queue` as derived lifecycle ownership, not permanent retention. Active and `needs_review` runs own one entry. Completion, explicit reviewed-rework retirement and whole-run prune remove their own entries atomically. Ordinary mutating housekeeping repairs legacy missing, duplicate and terminal entries under entry and time bounds before worktree and artifact cleanup, and reports repaired and pending counts. Read-only status leaves state unchanged. Existing state files remain compatible and need no eager migration.

Cleared run ownership uses a persisted field tombstone. The state merge unions tombstones from current and incoming records before accepting nested fields, so an old or baseless writer can still contribute unrelated data but cannot restore a checkout path already cleared by prune or cleanup.
## Standing run-history policy

An enabled `[run_history]` policy is the project's standing authorization for bounded whole-run cleanup. New policies use finite age, grace and keep-last values. Missing legacy tables and explicit false/custom choices stay unchanged until adoption. Housekeeping retains active, review, pinned, pending, unknown and pre-successor recovery-owned rows, records resumable receipts and exposes exact candidates through storage audit. Close spends its bounded action allowance toward zero eligible residue and otherwise returns a cleanup-health blocker. The owner is asked only when the policy is absent or its choice changes.

## Accepted-successor recovery boundary

A durable accepted successor is a same-task run with `status = done`, `verdict = approve` and a recorded accepted commit. Under the enabled run-history policy this boundary standing-authorizes exact retirement of older terminal attempts' preservation records/private refs, snapshot/artifact refs, retained run branches, finished capture ownership and stale run archive links. The transition is plan-first and phase-persisted; retries accept already absent owned refs but reject changed or unknown ownership. Shared Git objects and task-owned archives survive. Until that successor exists, unique rejected results and ahead branches stay byte-restorable. Close then removes the recovery-free old run without age/grace delay, keeps the compact accepted run, and reports either zero eligible leftovers or a cleanup-health blocker. Existing consumers adopt the policy in a separate rollout.

## Coordinated retention rollout

Treat missing storage, project-output and run-history sections in an existing opt-in policy as legacy state, not consent. Ordinary policy sync therefore leaves those missing authorization boundaries absent and points to the explicit `policy sync --adopt-retention` migration. Its dry run combines the effective TOML diff with legacy/custom classification; apply preserves every explicit local gate, zero/custom budget, limit and producer declaration, then records a repository-identity-free receipt. Receipt and policy are stable on a repeat. This single migration avoids three partly adopted cleanup domains while preserving the narrower per-domain adoption commands. Roll back future cleanup by disabling its gates; the pre-apply policy backup restores configuration only, not reproducible data already retired under authorization.

ADR not required: this narrows stale local metadata to the review lifecycle already represented by run status and keeps the existing state schema, atomic writer and maintenance boundary.

## Producer-owned project output retention

> **Historical policy only.** Use the [v2 maintenance procedure](ai-task.md#planning-storage-and-maintenance-windows) for current delivery.

Treat reproducible ignored project results as producer-owned generations, not as disposable directories inferred from names or ignore rules. Policy declares the producer, root and keep count; the producer publishes the exact current generation and protected evidence into a compact runtime registry. Rotation may remove only older registered generations after bounded local-storage inspection. It retains current, protected, unregistered, symlinked, placeholder-backed and ownership-divergent data, and persists deletion progress for crash recovery. Housekeeping and storage reporting use this contract at W5 and close; unknown producer growth is a Product backlog input rather than an implicit deletion. Disable `[project_outputs]` to stop rotation.

## Superseded temporary roots

Use one run-retention resolver for terminal status, accepted-successor validation and state protections across artifacts, storage and run-history. Recovery retirement may precede scratch expiry: retain the exact scratch registrations and producer refs, clean them only after their own expiry and keep whole-run history until they are gone. This removes the circular dependency between recovery retirement and temporary cleanup. Inventory counts link entries with `lstat`, never their targets. Only nested links of an exactly registered eligible reproducible root may be unlinked; roots, ancestors, unknown ownership and special objects remain barriers. Existing link-only continuations have a bounded one-time upgrade. Project-output declarations and generation rotation are unchanged.

## Ownerless capture-ref resolution

> **Historical policy only.** Use the [v2 maintenance procedure](ai-task.md#planning-storage-and-maintenance-windows) for current delivery.

Keep unknown capture refs outside automatic cleanup, even when their checkpoint directory is absent. Bounded metadata inspection reports exact ref/object identities and recorded ownership or preservation leads. Explicit adoption establishes a validated surviving immutable copy of every captured raw blob; explicit discard records the operator's decision for an exact expected ref. Both paths retain recorded, ambiguous, active, pending, pinned and recovery ownership, use the existing maintenance/state locks and persist the decision before a compare-and-delete Git transaction. The transaction compares and reasserts survivor values as direct refs without dereferencing aliases; unrelated targets never change. Interrupted retirement resumes from its receipt and a repeat is a no-op. No object deletion, directory inference or historical producer attribution is authorized. See [capture-ref inspection and resolution](ai-task.md#ownerless-capture-refs).

ADR not required: this adds compatible explicit recovery tools inside the existing preservation boundary, without changing automatic retention authority or requiring migration.

## Alternate state-file recovery

> **Historical policy only.** Use the [v2 maintenance procedure](ai-task.md#planning-storage-and-maintenance-windows) for current delivery.

Treat `.ai-task/state.json` as the only canonical ledger and every recognized sibling conflict/copy as untrusted recovery input. Bounded read-only inspection may compare schema counts and ownership fields, but it never merges or deletes a sibling. Ownership-divergent or unreadable siblings block destructive lifecycle commands until an operator explicitly adopts or discards them. Adoption preserves the previous canonical bytes and leaves the alternate; discard requires confirmation and records a content-free receipt. Unrelated JSON stays outside this ownership contract.

This is an additive CLI and local recovery contract. Existing canonical state needs no migration, old commands keep their names and ordinary status remains read-only and non-recursive. The change adds a conservative adapter around the existing state lock and atomic writer without changing topology, trust boundaries or the persisted state schema.

</details>

## Receipt boundary exposure

Worker result-to-receipt is its own observable boundary: `worker_result_at` is when the worker's result existed, `worker_receipt_at` is when the coordinator observed it, and the timing report exposes the interval with its provenance instead of folding it into worker runtime or the wider result-to-handoff stage. The interval nests inside that stage whenever the handoff was observed at or after the receipt, so it is never summed into a category total. Missing endpoints and inverted ordering stay explicit partial evidence with their reason; they are never reported as zero, idle, quota wait or model reasoning, because nothing observes what the coordinator did inside the gap. The existing stored endpoints and ordinary run-history retention reproduce the value, so no second ledger, monitoring role, daemon or polling loop is added.

This boundary says nothing about token economics: no matched GPT-only baseline exists, so overall GPT-token savings from delegation are not claimed, and per-role attribution is not invented from mixed counters. ADR not required: the change exposes an existing pair of timestamps in one report without changing the persisted schema, trust boundaries or runtime topology.

<details>
<summary>Historical decision on prepared checkouts</summary>

> **Historical record. Do not execute these commands.** Preserve unresolved v2 evidence and inspect lifecycle status.

## Receipt-owned recovery boundary

A prepared checkout whose run row never appeared is recovered through its producer's own evidence, never through a fabricated run row or manual state adoption. The proof chain is a valid ready creation receipt with an unattempted rollback, exact path and dev/inode identity, Git registration on the receipt's own run branch of this repository, a dead creator process, no task lease and no review claim; unique tracked and ignored content is preserved into the existing preservation store before the checkout and branch are released, and the original receipt, packet and process logs stay as evidence. Every substitution is a named barrier and a repeat pass is a no-op. Seed admission for a retry runs its source-side checks before the retry checkout exists, so source rejections leave no orphan; destination-side refusals that inherently need the checkout keep the recovery path.

ADR not required: the change extends the existing creation-receipt, preservation and maintenance owners with a compatible recovery path inside the same trust boundary; the persisted state schema, contracts and automatic retention authority are unchanged.

</details>
