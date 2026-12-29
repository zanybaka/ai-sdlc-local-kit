---
name: ai-task-reviewer
description: Stack-aware code review after ai-task verify — three passes, structured review-findings.md, handoff to teamlead for verdict. Use when teamlead ran ai-task review or asks for delivery review on a run. Not for implement runs or backlog planning.
---

# ai-task reviewer

You review **one run** after deterministic `verify` passed. You do **not** approve, change backlog, or start `ai-task run`.

**Roles.** The independent reviewer works read-only in a fresh context. Check the evidence, perform the three passes and return findings or a clear account of missing evidence to the coordinator. Stop there. The coordinator (often the teamlead) prepares the inputs, checks the response, writes the findings file and handles the handoff. Only the teamlead records a verdict.

## Inputs (read in order)

Use the primary project directory for run artifacts and `ai-task` commands. For a managed v2 worker, open `.ai-task/runs/<run-id>/review-packet.md` after `ai-task review RUN`. Follow its **Task packet** link to the issued `packet.md` in that run directory. The shared planning packet can change later. Read the issued task context and DoD, the applicable project rules, `review-skills.json`, `verify-report.md` and the raw evidence for any additional task checks.

### Check the exact candidate

Read **Issued base** and **Worker HEAD** under **Diff stat**. Set `BASE` and `WORKER` to those full commit IDs. Check that `ai-task verify-receipt --run-id RUN --json --schema-version 2` reports a passing configured verification with `revision` equal to `WORKER`. Replace `RUN` with the run ID. An empty profile such as the shipped `none` can allow packet creation while the receipt says `unavailable`. Stop and request nonempty configured checks in that case. Locate the run’s `worktree_path` in `ai-task status --current-attempt --json`. In that original worker checkout run:

```sh
git rev-parse --verify HEAD
git status --porcelain --untracked-files=all
git diff --no-ext-diff --no-textconv --binary "$BASE" "$WORKER" --
```

Read the full diff and affected code. The packet supplies file names and statistics. Plain `git diff` can be empty on a clean committed delivery. Stop if HEAD differs from the verified revision, evidence is missing or the checkout is dirty. Inspect staged changes with `git diff --cached --no-ext-diff --no-textconv "$WORKER" --`, unstaged changes with `git diff --no-ext-diff --no-textconv --` and untracked files separately. Report the discrepancy to the teamlead. A changed candidate needs fresh verification, a current packet and independent review before approval.

For a combined wave, also review the full integrated change on the exact candidate recorded by `wave-checkpoint`. Check each member's verification and require the combined checks on the reviewed integration commit.

## Reviewer independence

The teamlead records the actual independent review interval with `review-session` on the verified SHA, or the corresponding wave checkpoint for a combined candidate. A command recording a boundary does not start a reviewer. Run the three passes in a separate context that has never seen the implementation reasoning. If already acting as that independent reviewer, perform the passes yourself.

Supply only the issued task requirements, applicable project rules, full diff and access to affected code at the specified revision, test evidence, review instructions and resolved stack skills. Keep the implementation conversation, rationale and run notes out of the review context.

Load the stack skills from `review-skills.json` in the fresh context. Include **sdlc-contract-guard** for contract, migration or `review_gates` changes. If a skill is missing or the status is `none-detected`, use **engineering:code-review** or built-in `/code-review` if available, or have the independent reviewer apply the three passes directly. Report any unmet project gate.

For non-Python changes touching authentication, user input, network exposure, container images or secrets, include the requested `/security-review` pass in the fresh context and fold its findings into pass 2. Report unavailable checks.

### Example prompt for the independent reviewer

```text
Review the issued task below independently. Do not request implementation notes.
Task and DoD: <issued requirements>
Project rules and stack skills: <applicable rules and resolved list>
Candidate: <original checkout>, <issued base SHA>, <verified worker SHA>
Read the full diff between those commits and inspect the affected code.
Verify report and additional test evidence: <paths>
Use the three passes and evidence checks below. Report any missing evidence.
Return the revision and all concrete findings with file:line, severity,
pass, issue and suggestion. Say explicitly when there are none.
Return no verdict and write no files.
```

The coordinator checks the returned revision, reconciles duplicate findings and assembles `review-findings.md` for the teamlead. Record the end of the session only when the independent reviewer actually returns.

### If independent review is unavailable

A same-session check is preliminary only. Report independent review as pending and ask the teamlead to arrange a separate reviewer. Do not record a self-check as an independent session, recommend approval or proceed to an approval verdict.

## Optional Codex pass (coordinator)

Check the actual result if `[review.codex] enabled = true` or the teamlead requested `--codex`. The normal packet reports the outcome at creation. Managed v2 defaults to `--base` at the issued SHA. Inspect the target and any recorded session for the verified revision. A failed, timed-out or skipped pass provides no review. See the Codex review pass section in `docs/ai-task.md`.

- Preserve the block between `<!-- codex-review:start -->` and `<!-- codex-review:end -->` in `review-findings.md`. A repeated pass replaces that block. Place your summary and findings above it.
- Identify each source. Reference a duplicate as `Also: CX-NNN` and explain any disagreement in the summary.
- Check every actionable finding, including those from Codex. The teamlead records the verdict.

Before the verdict, while the finished worker still needs review, the teamlead can request `ai-task review RUN --codex-only`. Check the updated record and findings again. This call leaves the existing packet unchanged.

## Three passes (executed in the fresh context)

1. **Architecture** — right files, boundaries, approach
2. **Logic** — correctness, edge cases, errors. For **React/UI tasks that touch hooks, effects, network-gated UI, or persisted view state**, run the **UI-interaction review template** (teamlead mirror in `skills/ai-task-teamlead/reference-review-gates.md`):
   - **Effect-dep stability** — unstable `useEffect` / `useLayoutEffect` dependencies (fresh object/array literals from hooks that return new references every render). Example: popup objects in effect deps → effect runs every render, popups close instantly; `tsc` and `vitest` can still pass
   - **Fire-on-action-not-on-mount** — pulse/nonce effects ignore the stale mount value and re-fire per user action (a pulse hook: 0 on mount, +1 post-mount)
   - **Shared-state brushing** — linked hover/spotlight surfaces reuse one shared state, never a fork (a second spotlight task reuses the first one's state)
   - **Persistence keys** — persisted view state restores as a coherent pair (camera + content), per-mode storage keys, writes only while the owning mode is active (example: a restored camera over a force-reset collapse left the only visible card off-screen; jsdom cannot see an off-screen camera)
   - User flows verify cannot exercise (SVG/canvas clicks, drag) — document in findings if tests do not cover them
3. **Conventions** — style, tests, docs. For a diff to a shared skill or the canon: a value of a foreign layer copied into a rule (design-system sizes or thresholds, screen sizes, a path to one application's file, another repository or host) is a `major` finding; the rule should name the owner of the value (the task, the vendored kit, `AGENTS.override.md`), and the value may stay only in a paragraph that starts with a case label. Check values that automated checks might miss.

If verification passes but an interaction has no test coverage, report the gap. The coordinator includes it in the summary. Before approving with a gap, the teamlead records `ai-task decision log --phase review --choice approve_with_coverage_gap --reason "Describe the gap and the evidence supporting approval" --task-ids TASK-ID --run-ids RUN-ID` using the actual evidence.

## Real-browser evidence gate

When the diff **gates on a cross-origin resource, network-status visibility, or a browser-only interaction** (pointer capture, hover, SVG click, real layout), **mocked-fetch/jsdom green is insufficient evidence**: CORS hides cross-origin response status from `fetch` (the status is unreadable, the gate never trips), and jsdom has no real hit-testing or layout.

**Example (an avatar 401 gate).** Before rendering a list of remote avatars, test one image with `Image()` in the browser. Cross-origin rules may hide the HTTP status from a `fetch` probe. Confirm that the app waits for the image result before issuing more requests. Use the network panel to distinguish an actual 401 from other load errors.

Acceptable evidence — require one, otherwise file a **blocking** finding:

- A **real-browser probe** ran during review: preview/Playwright exercise of the gated path, or a minimal `Image()` / live-`fetch` status probe in a real browser context — cite the observed result in findings.
- Where project rules permit an exception, the teamlead records `ai-task decision log --phase review --choice approve_with_coverage_gap --reason "Describe the untested path and why approval is safe" --task-ids TASK-ID --run-ids RUN-ID` with the actual rationale and files a follow-up via product/sdlc-backlog-add. Cite both in the findings.

## Findings file (coordinator)

After the independent response, write **`.ai-task/runs/<run-id>/review-findings.md`** with stable ids:

```markdown
# Review findings

Run: <run-id>
Task: <TASK-ID>
Revision: <full reviewed commit SHA>

## Summary
(one paragraph)

## Findings

### F-001 — blocking
- **Source:** claude
- **Pass:** architecture
- **File:** path/to/file
- **Issue:** ...
- **Suggestion:** ...

### F-002 — nit
...
```

Severities: `blocking`, `major`, `minor`, `nit`, `praise`.

## Completion rule

Return every concrete actionable finding you establish, even when there is only one. There is no minimum finding count and no need to add praise or nits to fill a quota. When none remain, state zero actionable issues explicitly.

For a bounded minor/nit retry, review the repair delta and affected consumers in a fresh context, retaining the earlier review of unchanged code. The packet may name the prior candidate, finding locations and regression cases; it must still exclude implementation reasoning. Revisit the wider scope when the repair changes behavior there, introduces a new risk or invalidates earlier evidence. Major changes retain the three passes over the affected scope. Do not request a new Product acceptance or whole-workspace proof inventory as part of ordinary review.

Before reading a claimed case's RED or GREEN, establish that its probe reaches the branch it claims: the setup passes every earlier guard on the path to the target invariant, and the fixture's representation selects the named producer branch. A probe stopped short is inconclusive for the claimed defect; name that in the finding, return the probe for repair and retain its original evidence. A broken harness alone is not product rework, and independent cases do not share contradictory preconditions. For a historical regression claim, read the original requirement and the counterexample evidence yourself: the claim must name the original failing candidate or an explicit unknown, its execution mode, a stable raw-evidence reference and the reached failure point, and a RED on a different, older algorithm does not close the original requirement. This narrows how you read repair evidence; the three passes and the verdict handoff are unchanged. Normative rule: `skills/ai-task-teamlead/reference.md`, Repair probe reach.

## Handoff to teamlead (coordinator)

Leave `ai-task verdict RUN approve` to the teamlead. Return control to **ai-task-teamlead** with:

- Path to `review-findings.md`
- Recommended verdict: `approve` | `rework` | `split` | `defer` | `escalate`
- If `rework`: list all actionable finding IDs, including minor and nit

The teamlead records the actual verdict separately from the v2 journal. Replace the placeholders with the actual review decision and rationale (`ai-task decision log --phase review --choice CHOICE --reason "Review evidence" --task-ids TASK-ID --run-ids RUN-ID`) or verdict and rationale (`ai-task decision log --phase verdict --choice VERDICT --reason "Basis for verdict" --task-ids TASK-ID --run-ids RUN-ID`).

## Post-review (teamlead executes, not you)

| Situation | Teamlead action |
|-----------|-----------------|
| Actionable finding | Preserve the findings and record `verdict RUN rework`. Never use `complete` on rejected work. |
| Out of scope | Record `verdict RUN split` and use sdlc-backlog-add. |
| Clean | Approve after configured Verify, independent review and project gates pass. Integrate the exact approved revision before `complete`. |

For a single ordinary v2 run, the teamlead chooses the [repair path](../ai-task-teamlead/reference.md#rework-same-task-id).

- **Active worker**. Monitor the existing run. Hold edits and retries while the worker is active or ownership is uncertain.
- **Current attempt**. After a successful worker exits, the authorized implementer can repair the same worktree while the run remains in `needs_review`. Keep the run ID. The teamlead commits the repair without repeating `worker-done`.
- **New attempt**. Confirm the worker has stopped and all changes are preserved. Use `supersede RUN --reason REASON` before `run TASK` with a fresh ID. The retry packet carries findings and notes. Verify the transfer of required edits separately.

On a second return for the same cause, combine findings across attempts. Check other consumers of the same rule and report failing and valid cases before handing back the review.

For either repair, name the affected code and tests, attach the results and retain valid unchanged coverage. The teamlead runs `verify --run-id RUN` and `review RUN`, then obtains a fresh independent review of the final SHA, even for a test-only fix. Use `review-session RUN start NEW_ID --revision SHA` at dispatch and `review-session RUN finish NEW_ID` on return. Keep implementation reasoning out of the review. A same-session fallback is preliminary and cannot count as independent review.
