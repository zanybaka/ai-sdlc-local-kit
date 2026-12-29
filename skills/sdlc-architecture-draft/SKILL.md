---
name: sdlc-architecture-draft
description: Produce a concise architecture-committee-ready solution draft from PRD and TECHSPEC, including trade-offs, risks, and explicit decision requests. Use when preparing architecture review materials.
---

# Solution architecture draft

For a new Codex assignment, use the [architecture setting](../ai-task-teamlead/reference.md#codex-model-and-effort-by-stage) when evaluating tradeoffs and drafting the solution.

Create a concise architecture draft for committee review.

## Inputs to read first

1. `docs/prd.md` (or `PRD.md`).
2. `docs/techspec.md` (or `TECHSPEC.md`).
3. Workspace-root **`AGENTS.md`**.

## Steps

1. Summarize the proposed solution scope and constraints.
2. Present viable alternatives and explicit trade-offs. Include a simple
   operational option, such as a manual step, a maintenance window, or a safe
   refusal that preserves data, when applicable. For each option state the
   user outcome, operating constraints, approximate scope, and remaining risks.
   Explain when an option does not meet an agreed requirement. Apply the canon's
   complexity reassessment before treating a new scenario as mandatory.
3. List assumptions, risks, and mitigations.
4. Add open architecture questions and open information security questions.
5. End with a `Decision request` section and required approvals.

## Depth handoff

Substantive system design (API shape, data stores, queues, service boundaries) → the `engineering:system-design` / `engineering:architecture` plugin skills when installed, otherwise stay in this skill; this skill owns the committee artifact format (`docs/architecture-draft.md`, decision request).
Infra topology, image strategy, and IaC decisions → `engineering:system-design` (when installed) for analysis and record the decision in an ADR.

## Output

- Create or update `docs/architecture-draft.md`.
- Keep content concise and review-oriented.
