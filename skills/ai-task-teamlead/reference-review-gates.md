# Teamlead reference — W4 review gates, release contract, W6 product handoff

Companion to `SKILL.md` (ai-task-teamlead); loaded on demand. Normative.

Before launching a Codex reviewer, select the [independent review setting](reference.md#codex-model-and-effort-by-stage) for the actual risk. Preserve the fresh context, required passes and teamlead verdict.

## UI-interaction review template (W4, React/UI/browser tasks)

Named review template — formerly the improvised «UI interaction & effect-deps» checklist; **ai-task-reviewer** mirrors it in pass 2. When the task touches hooks, effects, popups, SVG/canvas interactions, network-gated UI, or persisted view state, **review must catch what verify cannot**. Green `tsc` / unit tests do not replace this pass.

| Check | Pass when |
|-------|-----------|
| **Effect-dep stability** | No fresh object/array/function literals in `useEffect` / `useLayoutEffect` deps unless intentionally stable; prefer stable refs (`useCallback` / `useMemo`) or primitive fields, not whole popup/controller objects that change every render |
| **Fire-on-action-not-on-mount** | Pulse/nonce effects fire on the user action, not from the stale mount value, and re-fire on repeat actions (a pulse hook that is 0 on mount and +1 after it; a reviewer can prove the guard with a planted violation) |
| **Shared-state brushing** | Linked hover/spotlight surfaces (chips, legend rows, zones) reuse **one shared state**, not a forked copy, so hovering one lights the others (a second spotlight task reuses the state of the first instead of forking it) |
| **Persistence keys** | Persisted view state restores as a **coherent pair** (camera + content together), uses per-mode storage keys, and writes only while the owning mode is active so leaving does not overwrite the memory; explicit deep-links still win |
| **Interaction paths** | Click/open/close flows the profile cannot run (SVG nodes, canvas, drag) are exercised in review (manual reasoning on diff, Playwright if available, or explicit gap note) |
| **Verify coverage gap** | If no automated test covers the interaction, log **`ai-task decision log --phase review --choice CHOICE --reason "…" --task-ids TASK-ID --run-ids RUN-ID`** before `verdict approve` documenting the gap and what you checked manually |

**Effect dependencies.** Check whether a hook returns a fresh object on every render. Open the control in a browser and trigger an unrelated render. Verify that the control stays open and record how you exercised the path.

**Persistence keys.** Save a non-default view, leave it and return. Confirm in a browser that the restored position matches the restored content. Also test a deep link with conflicting saved state. Record real layout evidence before approval.

Load **ai-task-reviewer** for the structured pass; teamlead still owns the checklist before approve.


## Real-browser evidence gate (W4 review — blocking)

When the change **gates on a cross-origin resource, network-status visibility, or a browser-only interaction** (pointer capture, hover, SVG click, real layout/geometry), **mocked-fetch/jsdom green is insufficient evidence** — the harness cannot observe the very thing the change gates on:

| Trigger in the diff | Why mocked green lies |
|---------------------|-----------------------|
| UI state decided by a fetch/XHR to **another origin** | CORS hides the cross-origin response status: `res.status` is unreadable, the real fetch throws and the gate never trips — while stubbed fetch in jsdom returns the 401 the code expects |
| Behavior keyed on a **response status** (401/403 gate, health probe) | The mock asserts the code you wrote, not what the browser lets you observe |
| **Pointer capture, hover, drag, SVG/canvas click** | jsdom has no real hit-testing or pointer events |
| **Real layout/geometry** (off-screen checks, scroll-into-view, bounding boxes) | jsdom layout returns zeros; an off-screen camera looks fine |

Before `verdict approve`, review must include **one of**:

1. **Real-browser probe** — preview/Playwright run of the gated path (trigger the interaction, read console/network), or a minimal standalone probe in a real browser context: an **`Image()` load/error probe** for cross-origin media (image events are observable cross-origin even when fetch status is not), or a live `fetch` against the real origin reading the actual status. Cite the observed result in the review findings or decision row.
2. **Logged coverage-gap decision plus follow-up task** — `ai-task decision log --phase review --choice approve_with_coverage_gap --reason "…" --task-ids TASK-ID --run-ids RUN-ID` naming exactly what was not exercised and why approve is still safe, **and** a follow-up task filed via product/sdlc-backlog-add to close the gap. A silent approve on mocked green is not an option.

**Example (an avatar 401 gate).** Before rendering a list of remote avatars, test one image with `Image()` in the browser. Cross-origin rules may hide the HTTP status from a `fetch` probe. Confirm that the app waits for the image result before issuing more requests. Use the network panel to distinguish an actual 401 from other load errors.


## Run release contract (W4, every successful task)

The teamlead checks the task commit before verification and integrates the approved revision before completion.

1. **Finish the attempt.** Wait for a successful worker exit and `needs_review`. Keep its worktree and inspect the complete diff. Confirm the code, docs, task’s `- [x]` and `Progress:` line, CHANGELOG entry and any required task report. In a split backlog edit the card and regenerate the index. Preserve the worker’s commit if complete. Otherwise the teamlead commits the finished changes with the task id in that worktree.
2. **Verify the committed work.** Run `verify --run-id <run-id>` on each clean worker revision. Check the configured receipt and prepare `review <run-id>`. A skipped check or a packet alone cannot establish approval.
3. **Review independently.** For a single commit, record `review-session <run-id> start <id> --revision <sha>` on dispatch and `review-session <run-id> finish <id>` on receipt of the independent result. For a required [wave checkpoint](reference.md#concurrent-final-wave-gates), assemble a clean commit containing all verified member commits. Bind the independent review and full checks to that revision and require both to pass.
4. **Approve and integrate.** Resolve every blocking finding before `verdict <run-id> approve` for each member. Integrate the exact reviewed commit into the primary checkout. Confirm clean HEAD matches its full SHA. A changed candidate needs fresh verification and independent review.
5. **Complete and release.** Run `complete <run-id> --accepted-commit <sha>` per accepted member and follow [release publication order](reference.md#release-publication-order). Inspect the last completion’s maintenance report. Wait for active writers and retry deferred `housekeeping --phase wave --json`. Preserve held data and report paths and reasons. A successful delivery can still have outstanding maintenance.


## DoD evidence rules (W4 approve, W5 gate, recover-killed-run)

An approve verdict rests on **enumerated evidence**, not on summary claims.

| Rule | Pass when |
|------|-----------|
| **Anchored entry assert** (CHANGELOG / registry / backlog DoD items) | The check matches the **dedicated entry line at line start** and you read the matched line — e.g. `grep -E '^- \*\*WEB-119' CHANGELOG.md` for `- **WEB-119**: …`-style changelogs (`^- \*\*ID:` shape; adapt the anchor to the repo's entry format, e.g. `^- WEB-119:` for unbolded entries) |
| **Recovered work** | A killed or orphaned attempt cannot be approved. Preserve it and map every DoD item to a file and line or command output. Require a successful worker attempt with fresh verification and independent review before approval. |
| **Read-first shared-file merge** | Any helper script that merges run output into a shared file (CHANGELOG.md, BACKLOG.md, id registry) **reads the file fully before opening it for write**, and you re-check that pre-merge entries survived |

Known traps behind each rule:

- **Substring counting is a false-positive trap.** A search for the ID can match a cross-reference inside another entry. A nonzero substring count anywhere in the file is not evidence the dedicated entry exists.
- **«Verifiably complete» is not approvable.** A killed run loses the premise that the agent finished and self-checked its DoD list, so a blanket completeness claim (yours or the log's) carries no evidence. No enumerated per-item list → verdict `rework` or a fresh `run`, not approve.
- **Truncate-before-read empties the file.** `open(p, "w")` truncates immediately; a lazy read generator over the same path then iterates an empty file. Materialize first (`content = p.read_text()`), then open for write.


## Sibling tasks must close the class (W4)

When a task's context says it is a **sibling / regression / "root cause" of** an earlier bug, a local point-fix is **not Done** — the same class recurs. Verdict `rework`/`split` unless the change also adds a **class-guard** that makes the whole class non-recurring:

| Class signal | Class-guard the fix should add |
|--------------|-------------------------------|
| Nonce/pulse fired-on-mount, or missing re-fire pulse | a shared primitive + lint, not a per-effect patch |
| Stale state not cleared on navigation | one reset over a transient-state registry, not one more variable |
| Hand-maintained map drift from a source-of-truth | a sync-test vs the source (one map, then sweep the rest) |
| Raw comparison bypassing normalization/resolver | a guard or lint banning the raw form |
| Inline clone of a shared component | a lint flagging a local component shadowing a shared one |

Prefer a shared fix that covers every mode of the view. **Before closing a phase, run a sibling sweep** (fan-out grep over recently-fixed classes) and file un-guarded siblings as new tasks; this also keeps the recurrence metric honest (measure over the whole backlog, not a hand-picked slice).


## W6 must hand off to product (required)

These triggers concern scope, task readiness and metadata decisions. A same-scope bug fix, a minor review finding or evidence formatting alone does not require another Product visit. Do not turn this handoff into per-attempt Product acceptance. See `reference.md`, Bounded delivery and slowdown response.

Run this order every time:

1. `ai-task decision log --phase cross --choice delivery_feedback --reason "…"`
2. Load **ai-task-product**
3. Wait for backlog edits, then log `product_response` and run `dor` or `plan --strict`

Trigger handoff when any of these happens:

1. Verify failed or was skipped and task DoD implies another profile (for example browser/UI task but backlog says only `Verify: node-web`).
2. A predecessor run is `failed` or `needs_review` without approve, but a dependent task is now eligible or already marked `[x]`.
3. `dor` or `plan --strict` shows a gap in the next wave slice.
4. Verdict is `split`, or scope is clearly outside the current task block.
5. Teamlead is about to patch backlog metadata or policy to make delivery pass instead of fixing task definition (mass `Verify:` swaps belong to product).
6. **`decision analytics` SLO gate `slo_high_rework_rate` fires** — high rework rate signals backlog or DoR quality issue that product must fix before next wave.
7. `Size:` is not S/M/L, or a DoR JSON row includes `action: split_required`.
8. A `Size: L` run stalls and the task scope looks like an XL unit (whole phase, multiple independent surfaces, or several verify profiles). Log gap type **oversized** and hand off to product for split.
9. **DoR rejects a metadata field value that needs judgment** (which S/M/L bucket actually fits the scope, `Verify:` profile semantics, a priority change, a dependency that should exist but does not). Log `delivery_feedback`, hand to product. **Exception — mechanical, validator-named fixes** (normalizing an out-of-range Size bucket such as `XS`→`S` when scope is plainly small, task id format renames, removing dead `Depends on:` ids): apply inline with one mandatory `ai-task decision log --phase cross --choice mechanical_metadata_fix --reason "…"` row naming task id + field + old→new, then rerun `dor`.

Teamlead does not make judgment-bearing metadata edits for these trigger cases. Silently patching metadata to force delivery remains forbidden — the `mechanical_metadata_fix` journal row is what makes an inline mechanical fix non-silent.

**Example of a size correction.** If `dor` flags `Size: XS` on an unambiguously small task, correct it to `Size: S` and log the change. The supported sizes are S, M and L.

```bash
ai-task decision log --phase cross --choice mechanical_metadata_fix \
  --reason "DoR flagged XS on a small documentation correction. Set Size to S." \
  --task-ids DOC-001
```

Then rerun `dor` or `plan --strict`. Wrong: patching the lines with **no journal row** (silent), or using this path for a judgment call (the right bucket is genuinely unclear, the task looks XL+, `Verify:` semantics) — those still go `delivery_feedback` → product, who logs `product_response` after the fix.


## Anti-pattern to avoid

Do not run one chat wearing teamlead + implementer + product with zero `delivery_feedback` rows. Record scope problems and verification mismatches for product review.

When auto-stubs appear (`verify_failed`, `retry_run`), treat them as prompts to enrich the row and open product handoff when DoD/profile mismatch is present.


## Destructive actions

Ask once before `stop` and before risky `cursor_auto` fallback on P0/P1 or risk-keyword tasks (per policy `ask_before_weaker_fallback_for_risky_tasks`). **Iterative ship:** no extra confirmation per wave if the user already asked to ship the backlog; still run **wave gate** (W5–W7) every time.

