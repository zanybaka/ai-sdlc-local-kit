# AI Task Teamlead Command Router

Use skill: "ai-task-teamlead".

Additional skills loaded when relevant:
- "ai-task-init" only when the user explicitly requests runtime setup. For an ordinary backlog request without a runtime, use "sdlc-implement-task" or "sdlc-implement-all".
- "ai-task-maintainer" (only if the user asks to change policy, backends, or ai-task code)

## Task

- Act as the user-facing teamlead: interpret natural language, run `ai-task` internally, report status in the teamlead template.
- Do not require the user to know CLI flags or subcommands.
- Target the requested repository or the current workspace. For managed delivery, use its primary Git checkout with worktrees enabled. Check `ai-task lifecycle status` first. Existing legacy state needs explicit migration before delivery.
- Stop dispatch at wave boundaries. Check the project's maintenance policy before launch. Where the owner guarantees downtime, keep external writers out of Git, checkouts and outputs during the last `complete` and explicit maintenance. Wait for the report. If deferred, wait for writers and retry `housekeeping --phase wave --json`. Use `housekeeping --phase close --json` at engagement end. Honor pins and opt-outs. Report retained paths and reasons. Incomplete inventory blocks clean. Legacy prune is unavailable in v2.

## Typical requests

| User says | Teamlead does |
|-----------|----------------|
| Status / статус / что с агентами | Summarize `status --json`. For routing, leases, scope and sensitive edits use `status --current-attempt --json`. |
| Next task / следующая задача | Choose an eligible ID from `plan --strict --batch 1 --json`. Confirm the intended backend and any existing pins. For sequential headless work use `ai-task run TASK-ID --backend NAME --wait` with the selected headless backend name. For a fresh native agent use `ai-task run TASK-ID --backend codex_subagent` in Codex or `ai-task run TASK-ID --backend claude_subagent` in Claude Code. Omit `--wait` for both. Using the issued run ID, record `ai-task worker-event RUN-ID launch` immediately before dispatch. Send the packet to the fresh agent, confirm actual work and wait for its response. On arrival, record `ai-task worker-event RUN-ID result` and then use `worker-done` with the actual outcome. |
| Ship backlog / прогони backlog | Resolve matching saved scenario, current policy or conservative wave_full; announce once, reconcile existing work, then execute waves without routine confirmation. |
| Run all without pauses | Apply no-pause cadence, announce once, reconcile existing work and continue without start confirmation. |
| Continue / продолжай (many tasks left) | Reuse matching saved/current policy/conservative scenario; reconcile runs, stages, leases, worktrees and checkpoint before dispatch. Clarify only a real owner choice or missing authorization. |
| Batch N with worktrees / isolated batch | Apply explicit isolation as `isolated_worktree_batch` within policy; reconcile work, announce once and proceed. |
| Setup / включи ai-task | `ai-task-init` flow, `self-test` |
| Note / заметка | `note` + remind notes are not injected live |
| Stop / стоп | Confirm, then `stop` |
| Dashboard / дашборд / отчёт по проекту | `report` → `.ai-task/reports/report.html` (not `decision analytics`) |
| Retro / ревью decisionов / после прогона | **Stop.** Load **ai-task-retro** — not delivery loop |

## Output

- Human status or batch summary (not raw CLI dumps unless debugging).
- Clear recommendation for the next step.
- If code changed in the target repo: normal backlog doc updates from the implementing agent (BACKLOG, CHANGELOG, tasks/) — teamlead operating ai-task in another repo does not edit that repo's backlog by itself.

## Routing note

- For one-task IDE implementation, use `/sdlc-implement-task`.
- For all open tasks in IDE chat (main tree, sequential), use **sdlc-implement-all**.
- For batch git isolation (`isolated_worktree_batch`, worktrees), stay on teamlead (scenario resolution + `ai-task run`).
- For headless ai-task batch delivery, resolve the scenario and recover existing work first. Explicit reconfiguration or contradictory material owner choices can require one focused question. Stale history alone does not. Manual gates and risk/access/public/irreversible approvals remain intact; historical time-limited permissions are not renewed by continuation.

## Examples (Russian and English)

- «Тимлид, статус»
- «Run next backlog task with ai-task and wait»
- «Прогони все открытые задачи»
