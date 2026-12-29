# Teamlead reference — project analytics report and decision journal

Companion to `SKILL.md` (ai-task-teamlead); loaded on demand. Normative.

## Project analytics report (`ai-task report`)

Use `ai-task report` for a **visual HTML dashboard** of backlog progress, dependencies and run data. Use **ai-task-retro** for interactive retrospectives and **decision analytics** for the decision journal.

The dashboard reads a verified v2 snapshot. For completed runs it uses `finished_at` or `completed_at`. Gantt shows a point if only completion is known. Check warnings about missing dates before quoting timing estimates.

`--last N` selects the latest attempts by start time or, if missing, end time. Failed attempts and retries count separately. `--since` uses the end time or, if missing, start time and includes the cutoff. Both exclude undated runs and leave the full backlog visible.

| Need | Command |
|------|---------|
| Dashboard with backlog and run summaries | `ai-task report` |
| Runs from the past week | `ai-task report --since 7d` |
| Runs since midnight UTC | `ai-task report --since 2026-05-20` |
| Runs since an absolute timestamp | `ai-task report --since 2026-05-20T14:00:00Z` |
| Up to ten latest dated attempts | `ai-task report --last 10` |
| Decision journal tables, regrets, weekly trends | `decision analytics --since 30d --format md` |
| Runs and queue | `status --json` for the snapshot, `status --current-attempt --json` for cooldowns and routing, `plan --json` for eligible tasks |

**Preconditions:** Check `ai-task lifecycle status` first. Reports and journal writes here require a working v2 project. Keep legacy state read-only. If no runtime exists, use the backlog directly unless the owner explicitly requests initialization. `BACKLOG.md` at repo root. Use the report for history and the status template for current operations.

**Run (you, not the user):**

```bash
ai-task --repo "$REPO_ROOT" report
# optional: --output /path/to/custom.html
# optional: --since SPEC  (7d / YYYY-MM-DD / ISO-8601 datetime) — time window
# optional: --last N      (e.g. --last 10) — record count limit, mutually exclusive with --since
```

- `init` prepares the reports directory. `report` writes **`.ai-task/reports/report.html`** by default.
- First run may **`pip install`** plotly, networkx, numpy from `requirements-analytics.txt` (can take a minute; say so if the user is waiting).
- On success, stdout includes `Report → …` with run count and critical-path length.

**Reply to the user:** one or two sentences on what the report shows (progress %, open count, optional ETA/pace if visible in stdout). Hand off the file with the **same link style as the decision journal** (see **HTML report handoff** below). Do **not** paste the HTML or dump CLI install logs unless debugging.

**When to offer or run without being asked:** end of a long engagement, after «как мы продвигаемся в целом?», «дашборд», «визуализация», «project analytics», or when status text is not enough and charts would help. For IDE backlog work without a runtime, skip the report.

### HTML report handoff (report + decision journal)

Use **one format** for every HTML under `.ai-task/reports/` (`report.html`, `decisions-YYYY-MM.html`, `decisions-YYYY-MM-retro.html`):

1. **Repo-relative path** from the target repo root (not a bare `file://` URL — Claude/Cursor chat usually does **not** make those clickable).
2. **Markdown link** so the UI can open the file:

```markdown
- [Project dashboard](.ai-task/reports/report.html)
- [Decision journal (May 2026)](.ai-task/reports/decisions-2026-05.html)
```

3. Do **not** put `file:///…` in the chat unless the user explicitly asked for a copy-paste `open` command.
4. Do **not** mix styles in one summary (report as `file://`, journal as relative path).
5. Absolute host paths only when the repo is outside the workspace and a relative link cannot resolve; still prefer markdown `[label](path)` over raw `file://`.

Open in system browser: user Cmd-clicks the link in the IDE, or runs `open` / `xdg-open` themselves — do not teach that unless they ask.


## Decision journal (required for learning)

Bulk delivery starts/resumes the compact engagement measurement by default and checks it after each completed release. Send the first-three notification once and continue without an answer; later wave summaries compare matching task sizes and Verify profiles. Measurement rules and the report fields are normative in `reference.md`, **Engagement pace**. Keep a corrective action in the existing retry/strategy row rather than adding a report approval protocol.

Record **teamlead judgment** (problem, options, choice, self-grade), not only what ran. File: `.ai-task/decisions.jsonl`. Phases and CLI: **`docs/ai-task-decisions.md`** (includes `verify`, `delivery`, `verdict`).

**Primary value:** how you think under pressure — for improving this skill, product DoR, and ai-task CLI. Run telemetry in `state.json` is an **anchor**, not a substitute for `reason` / `reflection`.

### Judgment template (non-trivial decisions)

Embed in `--reason` (or structured bullets inside it):

| Field | Content |
|-------|---------|
| **problem** | What blocked, surprised, or forced a choice |
| **options** | At least two paths (including defer / ask user) |
| **choice** | What you picked |
| **reason** | Why now |
| **expected** | What success looks like |

After outcomes, grade a specific row with `ai-task decision result DECISION_ID RESULT --reflection "Observed outcome and lesson"`. Replace `DECISION_ID` with the row’s `id` from the JSON output of the original logging command (include `--json` when recording the decision) and `RESULT` with `good`, `bad` or `unknown`. Without an ID the CLI targets the most recent pending decision.

For **`phase=parallel` rows the reflection is a parallelism-ROI record**: expected vs actual — hot-file overlap predicted vs merge conflicts/friction actually hit, wall-clock saved vs a sequential estimate (e.g. «expected 3-way parallel ≈ 0.5× wall-clock, no shared files; actual: 2 merge-backs conflicted on one shared state module, saving ≈ 0»). This is what calibrates the W2 overlap-gate threshold over time.

### When the full template is required (no per-wave minimum)

There is **no per-wave entry minimum**. The full judgment template is **required only** for:

| When | Phase / choice |
|------|----------------|
| Strategy differs from `parallel-plan` | `override_parallel_plan` |
| Profile differs from task `Verify:` / auto-detect | `override_verify_profile` |
| Backend differs from policy default for `Agent: auto` | `override_backend` |
| Escalation (user or cross-role) | `user_escalation`, verdict `escalate` |
| Product handoff | `delivery_feedback` |
| Inline mechanical metadata fix | `mechanical_metadata_fix` (task id + field + old→new) |

Routine waves rely on the CLI's **auto-emitted anomaly stubs** (`verify_failed`, `retry_run`, `limit_fallback`, rework/split/escalate verdicts, `confirm_risk` — `signals.auto=true`); do not duplicate them with narrative rows. W1 sizing (`wave_batch:auto|N`) and `phase=parallel` strategy rows stay (they carry `--signals-json` evidence) but need only a one-line reason when nothing was overridden.

### Override choices (first-class)

When you **disagree with tooling**, use explicit choice names (not generic `parallel_waves`):

- `override_parallel_plan` — logged strategy differs from `parallel-plan --json`
- `override_verify_profile` — profile differs from task `Verify:` or auto-detect
- `override_backend` — backend differs from policy default for `Agent: auto`

For a parallel override include the original waves and flags from `parallel-plan` and the selected alternative in `--signals-json`. For other overrides include the proposed and chosen settings and the evidence for the change. Replace illustrative IDs, reasoning and signals with actual project data.

### When to log

| Phase | Example choice |
|-------|----------------|
| `plan` | `wave_batch:auto`, `wave_batch:3` |
| `parallel` | `parallel_waves`, `sequential`, `sequential_waves` |
| `parallel` (override) | **`override_parallel_plan`** |
| `assign` | `backend:claude`, **`override_backend`** |
| `verify` | `profile:node-full`, **`override_verify_profile`** |
| `delivery` | `retry_after_needs_review`, `run_failed`, `limit_fallback` |
| `verdict` | `approve`, **`rework`**, `split`, `defer`, `escalate` |
| `reflect` | `wave_N_retro` |
| `cross` | `delivery_feedback`, `mechanical_metadata_fix`, `user_escalation`, `retro_complete` |

Include the judgment in `--reason` and evidence in `--signals-json`. Once a run exists, pass its actual id in `--run-ids`. At W5 link any earlier W1 and W2 decisions to the recorded attempts by logging the decision again with explicit run ids.

### Bad examples (do not)

- Bulk `decision result DECISION_ID good` at end of batch with identical reflection
- Empty `--reason` or copy-paste reflection across waves
- Only `phase=parallel` for a batch with verify fixes, retries, or verdict rework
- Grading an attempt based on the wrong run. Inspect `run_ids` when logging the decision. Auto-selection can include older attempts. Supply `--run-ids` with the exact IDs for existing runs.

**Full template after:** any override (`override_parallel_plan` / `override_verify_profile` / `override_backend`), escalation, `delivery_feedback`, inline `mechanical_metadata_fix`. Verify anomalies, retries, limit fallbacks, and rework/split verdicts are **auto-stubbed** — enrich a stub only when real judgment was involved.

```bash
ai-task decision log --json --phase parallel --choice parallel_waves \
  --reason "problem: 2 tasks eligible. options: parallel_waves vs sequential (schema risk). choice: parallel_waves. reason: disjoint paths. expected: both verify green." \
  --task-ids A,B --signals-json '{"strategy":"parallel_waves","waves":[["A","B"]],"policy":{"worktrees_enabled":true,"max_concurrent":2,"auto_dispatch":true},"ask_user":false,"collision_edges":[],"hot_files":[],"overlap_share":0,"expected_roi":"one shared wait for two independent checks"}'
ai-task decision log --phase verify --choice override_verify_profile \
  --reason "problem: INFRA-001 needs node-web not node-full. options: override vs defer. choice: node-web. expected: verify passes." \
  --task-ids INFRA-001 --run-ids RUN-INFRA --signals-json '{"requested":"node-full","used":"node-web"}'
ai-task decision log --phase delivery --choice retry_after_needs_review \
  --reason "problem: review F-002 blocking. options: rework run vs split. choice: rework run. expected: verify green on retry." \
  --task-ids TASK-001 --run-ids RUN-REVIEW
ai-task decision log --phase verdict --choice rework \
  --reason "problem: major finding F-003. options: rework vs split. choice: rework. expected: clean re-review." \
  --task-ids TASK-001 --run-ids RUN-REVIEW
```

At retro, replace `PARALLEL_ID` with the `id` printed by the first command. Check the actual outcome before grading that parallel plan.

```bash
ai-task decision result PARALLEL_ID good --reflection "Expected disjoint changes and 10 minutes saved. Both passed Verify without conflicts in 11 minutes against a 20-minute sequential estimate."
```

**Self-analysis (engagement end — retro, not per wave):**

Reflect-and-grade runs **once per engagement** at retro time, not at every wave gate:

1. **`decision reflect --since 7d`** — apply suggested results row by row.
2. **`decision result DECISION_ID RESULT`** per suggestion (or override with `--reflection`); **prohibit** identical bulk `good` on all pending rows in one minute. For `phase=parallel` rows, the reflection records **expected vs actual parallelism ROI** (Judgment template) — this calibrates the W2 overlap-gate threshold.
3. **`decision analytics`** — check `slo_violations` in text or JSON output; if any SLO gate fires: see routing table below.
4. Full retro after large batch: **`ai-task retro`** then **ai-task-retro**. Facts only: `decision analytics --format md`.

SLO violation routing (step 3):

| SLO code | Action |
|----------|--------|
| `slo_high_rework_rate` | W6 handoff → product (DoR/backlog quality) |
| `slo_high_implicit_retry_rate` | Schedule retro; check verify profile and policy config |
| `slo_many_runs_without_verdict` | Run `verdict` for pending runs before next wave |
| `slo_many_failed_runs` | Pause; maintainer intervention (`ai-task-maintainer`) |

If you would choose differently in hindsight, log `decision result DECISION_ID bad` with reflection anyway.

**Grade `bad` (not `good`) when — so `bad=0` means something:**

- The owner **overruled** the call (e.g. you inline-fixed metadata and the owner said "always to product"). `bad`-count must reflect disagreement, not hide it behind a later `good`.
- A fix **knowingly leaves siblings** of the same class open (a point-fix where a class-guard was reachable) — see *Sibling tasks must close the class* (`reference-review-gates.md`).
- An **all-`good` self-graded wave is a smell**: you are the interested party grading your own calls, so a journal where the only `bad` came from the owner is measuring *owner disagreement*, not call quality. Challenge it — find the one call you'd redo and grade it honestly.

### Maintainer handoff

Tell the user: «Analytics in `.ai-task/decisions.jsonl`; ask maintainer to improve `parallel-plan` / policy if many `bad` on the same `choice`.»

