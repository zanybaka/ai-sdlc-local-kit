---
name: sdlc-verify-dod
description: Run relevant checks and verify Definition of Done before handoff. Use after implementation and before final delivery.
---

# Verification and DoD

Confirm the change is valid before handoff.

## Steps

1. Run relevant checks for changed behavior (tests/lint/build as applicable).
2. Confirm task DoD items are satisfied.
   For a performance claim, use the evidence check below. If the task covers
   a transition or rollback, check what the user gets at each stage.
3. Confirm assumptions and unresolved risks are explicitly listed.
4. **Rebuild-completeness check.** When the change touches a shared contract (a new label, an n8n node, an endpoint, an env var, a wire format), confirm the matching cross-cutting rebuild doc is updated in the same change, or explicitly note it as not-applicable. This widens the doc-in-same-PR policy from "docs" to "rebuild docs": a from-scratch rebuild must not silently drift because an onboarding label set, rebuild runbook, or operator checklist was left behind. The contract classes and their rebuild docs are listed in `docs/ai-task-backlog-contract.md` (Shared-contract rebuild invariants).
5. Record pass/fail outcomes in the handoff summary.

## Performance evidence

Use the task's scenario and success rule. Reuse representative measurements when
available. A request to verify a change does not authorize load on a shared system.
Record the following in the handoff or link an existing report.

| Evidence | What to include |
| --- | --- |
| Reproduction | Versions, environment, workload, duration, and a repeatable procedure |
| Result | Metric with units, project target, observed value and sample count or window. For improvements include the baseline under comparable conditions and the spread across runs. |
| Correctness | How you checked that results and required behavior stayed intact |
| Conclusion | Which criteria passed or failed, what remains unverified, and the next measurement that would settle it |

For sustained use, compare equivalent intervals after warm-up. Separate peaks from
what remains after returning to rest. Start a new series after a restart. If a
relevant peak was missed, scope the conclusion to the observed load. If the baseline
is missing, conditions differ materially or the change falls within normal variation,
leave the improvement unproven. Report any independently verified budget separately.

When comparing versions under load, pair runs on the same inputs and vary which
version runs first. Match concurrency, request timing and, where relevant, tabs
per user. Report bursts and staggered arrivals separately if they change the
outcome. State whether resource totals include the load generator. Attribute a
gain to one change only when the comparison isolates it.

Check the project's other limits on the same runs. If memory falls but delivery
p99 exceeds its budget for one group, report that failure alongside the savings.
Include errors and timeouts so a faster sample of successful requests cannot hide
lost work. Flag measured risks without inventing a pass threshold.

## Check what the user gets

For a view that keeps the previous result visible, distinguish the first display
from the first usable result. At a period boundary, check the data's own timestamp
and period. If editing depends on multiple streams, delay one and verify that
editing waits for all required streams to catch up. Then try saving a change.

When the task requires rollback with saved data, use an isolated, sanitized
copy of populated data. Record the expected IDs and a confirmed edit on the
candidate. Follow the project's rollback procedure on that copy. Check the
IDs and edit through each version's usual client, including the UI where
users rely on it. An HTTP success and matching files can still hide a missing
row. If you cannot run this safely, report rollback as unverified.

## Guardrails

- Use targeted tests for quick feedback. Check whether the selection includes
  the known reproducer. Keep every check the project requires for acceptance.
- Follow verification policy in workspace-root **`AGENTS.md`**.
