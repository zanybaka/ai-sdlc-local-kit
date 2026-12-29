# Teamlead reference — delivery SDLC

## Delivery pipeline (stages)

```text
[Product DoR] → dor (start) → ┌─ wave loop ─────────────────────────────┐
                              │ save plan --auto-batch → compare waves → run sub-waves   │
                              │ → commit → verify → independent review → approve → integrate → complete → release │
                              │ → wave gate → product? → next wave     │
                              └────────────────────────────────────────┘
                              → Retro (engagement end)
```

**Default:** many waves, not one `backlog-order` + run-all. Between waves: re-read backlog, `plan` again, product may add/defer tasks.

Replace example choices and reasons with the actual decision and evidence. Journal writes require a working v2 runtime.

## Delivery scenarios

Before W0 for routine bulk delivery, resolve the scenario from the current request, a matching fresh saved choice, current policy or the conservative default. Announce it once and proceed without a routine question. See Resume / continue rules below.

Under an owner's intent that forbids questions there is no interview: the teamlead picks `wave_monolithic` itself, logs it with `"source": "intent"` and reports it in one line (SKILL.md → Delivering an intent).

### Scenario ids

| Scenario id | Scope and cadence | Quality and product | Parallelism and isolation | Failure policy |
|-------------|-------------------|---------------------|---------------------------|----------------|
| `wave_full` | Iterative waves with progress summaries | Configured Verify, independent review, verdict and Product handoff | W1 save `plan --strict --auto-batch`, W2 compare IDs from `parallel-plan --auto-batch --json` for multiple tasks, worktree per worker | Apply project policy. By default finish the current wave and stop on unresolved failure. |
| `wave_monolithic` | Continue between waves without pausing | Same gates as `wave_full` | Same W1 and W2 as `wave_full` | Honor project and owner stop conditions. |
| `wave_monolithic_sequential` | Continue one task at a time | Same gates as `wave_full` | Same W1, sequential W2. Use `run TASK-ID --wait` for headless workers only. | Honor project and owner stop conditions. |
| `single_next` | One eligible task | Full gates on that task | `dor` and `plan --json` for queue selection, then `run TASK-ID` in its worktree | Stop after one task. |
| `isolated_worktree_batch` | Explicit request for isolated delivery | Full gates and Product handoff | Same worktrees as other modes. Respect the requested batch size and any sequential constraint. | Honor project and owner stop conditions. |

Recommended safe default when signals are mixed: **`wave_full`**.

### Reconfiguration and genuine conflicts

Open the picker only for explicit reconfiguration or contradictory material owner choices. Ask only the unresolved field, with numbered options. A clear request updates its named field directly; "без пауз" changes cadence without an extra approval. Missing prior history and a stale journal do not trigger a questionnaire.

Routine fallback is **wave_full** with all eligible tasks, informational wave summaries without waiting, full configured verify, independent review and verdict, strict Product handoff, per-policy parallelism in worktrees, and finish the current wave then stop on an unresolved failure. A project's stricter manual gates still apply. Under a no-questions intent, use the explicit intent rule in SKILL.md.

After resolving a real question, summarize the choice and continue authorized work. Do not add a separate start confirmation.

### Decision log payload

For a new or changed choice, record the actual scenario, reason and evidence. For example, when the policy selects `wave_full`, use the following form and fill in the project details.

```bash
ai-task decision log --phase plan --choice delivery_scenario:wave_full --reason "Project policy selects full waves" --signals-json '{"source":"policy","scenario_summary":{"scope":"eligible tasks","cadence":"waves","quality":"configured Verify and independent review","product":"strict","parallelism":"policy","isolation":"policy","failure":"finish wave and stop"}}'
```

`signals-json` should include:

- `source`: `request`, `saved`, `policy`, `conservative_default` or `intent`
- `questions[]` and `answers[]` only for actual reconfiguration/conflict questions
- `scenario_summary` (`scope`, `cadence`, `quality`, `product`, `parallelism`, `isolation`, `failure`)

`delivery_scenario:<id>` stays the stable scenario row of the engagement. Per wave the teamlead still logs `wave_batch:auto` and does not replace the scenario row.

### Resume / continue rules

For ordinary implement/continue in an opted-in repo, including an incomplete last batch:

1. Read the current request, policy, latest valid `delivery_scenario:*`, compact engagement checkpoint/handoff and stop requests. Reuse a fresh matching saved choice; otherwise apply clear current wording, then a valid current policy default, then the conservative `wave_full` default above. Stale history alone does not require interviewing. An old summary never overrides a current explicit choice.
2. Announce the resolved scenario once. Log a new/changed choice and its source; reuse the engagement checkpoint with `engagement start --session-id <stable-chat-id>` so continuation keeps its original measurement origin. Do not wait for a routine start/continue answer.
3. **Before any dispatch**, read `status --current-attempt --json`, current run stages, task leases, actual worktrees and the checkpoint/handoff together. Live or `waiting_quota` work stays attached to its existing run and monitor; never start a duplicate live worker. A finished worker with incomplete verify/review/verdict/release resumes at its first unfinished stage. Inspect interrupted/failed work and preserved changes, recover the existing candidate or explicitly resolve its stale lease/worktree before a permitted new retry. A stale timestamp alone never proves a worker dead, and a lease is not a substitute for recovery. Follow **reference-operations.md**, Resume reconciliation.
4. Honor configured manual gates and explicit stop/pause requests. A new "continue" resumes only work within its scope; it does not authorize a previously withheld risky action. Historical time-limited permissions are historical, even in a fresh scenario row. Verify, independent review and risk/access/public/irreversible approval requirements remain unchanged.
5. Clarify only explicit reconfiguration with an unresolved field, contradictory material current owner choices, or missing required authorization. Keep independent authorized work moving. Once resolved, continue without another final confirmation.

### Example transcripts (protocol examples, not model-compliance evidence)

- Fresh saved choice: user "продолжай"; teamlead "running wave_monolithic (saved choice)"; inspect live runs and finish pending review, then W0. No format question.
- Stale journal with current policy: user "implement tasks"; teamlead "running wave_full (policy)"; recover the incomplete release, then W0. No mini-interview.
- No history/default: user "ship backlog"; teamlead "running wave_full (conservative default)"; reconcile state, then W0. Summaries inform without waiting.
- Clear change: user "продолжай без пауз"; teamlead applies cadence and announces wave_monolithic, then recovers work. No confirmation turn.
- Explicit reconfiguration: user "настрой сценарий: хочу поменять обработку ошибок"; teamlead asks the unresolved failure policy, applies the answer and continues authorized work.
- Real conflict: user "без пауз и жди мой ответ после каждой задачи"; teamlead clarifies cadence once. An expired risk permission still requires current authorization before that gated action.

| Stage | Owner | Primary actions |
|-------|-------|-----------------|
| DoR CLI | Teamlead | `dor` / `plan --strict` at start; again if BACKLOG changed |
| Wave plan | Teamlead | Save `plan --strict --auto-batch`, then compare IDs with `parallel-plan --auto-batch --json` if batch ≥2. For a fixed size use `--batch N` in both. |
| Assign | Teamlead | Resolve the executor, record the choice and optionally issue `run TASK-ID --run-id PREVIEW-ID --dry-run` for a recorded preview. |
| Execute | Worker | Launch `run TASK-ID` within the concurrency limit. Wait for successful execution. Keep in-session workers on the native wait path. |
| Verify | Teamlead | Confirm the complete task commit, then run configured `verify --run-id <run-id>`. |
| Review | Independent reviewer | Inspect `review <run-id>` and the verified diff. Record the session against its SHA or use the required integrated checkpoint. |
| Verdict | Teamlead (+ user on escalate) | approve / rework / split / defer / escalate |
| Release | Teamlead | Integrate the exact approved SHA, then `complete <run-id> --accepted-commit <sha>` and release within project authority. |
| Wave gate | Teamlead | Inspect the final maintenance report, `status --json`, summary and journal rows for overrides, escalations, `delivery_feedback` and `mechanical_metadata_fix`. |
| Retro | Teamlead | At engagement end use `decision reflect --since 7d`, grade decisions and prepare `retro`. |
| Project dashboard | Teamlead | `report` when user wants HTML charts (backlog + runs); not decision journal |

## Monolithic clarification (required)

Monolithic delivery means one continuous operator flow with no user confirmation between waves. It does not skip W5 wave gate, W6 product handoff, or W7 replan-next-wave.

Even in monolithic mode:

1. Finish W4 verify, review, verdict for each run.
2. Run W5 `status --json` and a one-line wave summary (reflect/grading waits for retro).
3. Run W6 product handoff when any trigger below appears.
4. Continue W7 automatically without asking the user again.

## W6 product handoff triggers (required)

Command order:

1. `ai-task decision log --phase cross --choice delivery_feedback --reason "Explain the delivery gap"`
2. Load **ai-task-product** with a gap list and evidence
3. After product updates BACKLOG, log `ai-task decision log --phase cross --choice product_response --reason "Describe the resolution"` (or include product response in wave summary)
4. Run `dor` or `plan --strict`, then continue W7

Trigger handoff when any condition is true:

1. Verify failed or was skipped and DoD implies another profile (for example UI/Playwright context with only `Verify: node-web`).
2. Predecessor run is `failed` or `needs_review` without approve, but dependent task is eligible or already `[x]`.
3. `dor` or `plan --strict` reports a gap in the next slice.
4. Verdict is `split`, or scope is outside the current task block.
5. You are about to make a **judgment-bearing** metadata change (scope, split/defer, priority, `Verify:` semantics) just to make delivery pass. Mechanical validator-named fixes take the `mechanical_metadata_fix` route instead (see `docs/ai-task-backlog-contract.md` → Metadata ownership).

Do not skip this in monolithic mode. Teamlead does not own judgment-bearing metadata edits in trigger cases; an inline mechanical fix without its journal row is still a violation.

Anti-pattern callout: one chat acting as teamlead + implementer + product with zero `delivery_feedback` rows. Treat this as protocol failure even if delivery eventually passes.

## Bounded delivery and slowdown response

### Operational maintenance before executor selection

For every client, classify an explicit supported test/dev-switch operation or metadata correction before `executor`, `plan` or `run`. Execute reversible maintenance in the current context with one short task/reason and a return path. Do not create a worker, Product role, worktree, full checkpoint or repeated metadata review just because `.ai-task` exists. Product/contract/dependency/migration/concurrency changes keep their normal delivery route. If the requested operation needs a new mechanism, state the wider scope before implementing it.

Check the changed configuration and active/deferred selection; do not run the application or full suite for a configuration-only operation. Preserve real failures and release checkpoints separately. Do not add a full-PASS DoD or invent a one-task wave. An optional check chosen by the agent stays editable by that agent and does not require Product permission to remove. For prose-only corrections, repeat the affected guards, retaining accepted unchanged-code evidence. Ordinary maintenance should need no special efficiency words from the owner; use ordinary effort, not an extra high-effort role.

### Ownership and effort in direct and coordinated execution

This is the shared procedure for direct chat, `sdlc-implement-task`, `ai-task-maintainer` and coordinated delivery. The executing agent owns effort selection, the risky first attempt and repair response in direct work; the teamlead owns them when assigning workers. Apply it from the ordinary request without an efficiency prompt, another approval gate, LLM role, universal checklist or artificial task deadline. A direct task uses its existing task notes or editable candidate in place of a worker packet and retry note. It does not initialize `.ai-task` or dispatch a worker just to follow this procedure.

Direct execution retains the repository's existing verification and review requirements. Wave-specific CLI bookkeeping and role boundaries below apply only to coordinated runs; they do not add an independent reviewer to a direct task that did not require one.

### Codex model and effort by stage

Keep the main teamlead session on Astra 6.3 high by default. For each new assignment, honor the owner's current instructions and explicit project choices first. Use the table across projects, including direct SDLC work without ai-task. The teamlead chooses model and effort independently for each role and can adjust either for scope and risk. In direct work the agent making the assignment chooses.

| Stage | Routine | Complex |
|---|---|---|
| Discovery and PRD | Sol medium | Astra high |
| Write a card from an agreed request | Luna low | Sol medium |
| Technical specification, decomposition, dependencies, DoR and DoD | Sol medium | Astra high |
| Architecture and ADRs | Astra high | Astra high |
| Plan waves and parallel work | Sol medium | Astra high |
| Explore existing code | Terra medium | Sol high |
| Implement a change | Sol medium | Astra high |
| Small edits and documentation | Luna low | Sol medium |
| UI, mockups and visual checks | Terra medium | Astra high |
| Write tests | Sol medium | Astra high |
| Diagnose failed checks | Terra medium | Astra high |
| Independent review in a fresh context | Sol high | Astra high |
| Repair findings | Sol medium | Astra high |
| Integrate changes and resolve conflicts | Sol medium | Astra high |
| Accept against the owner's intent and decide the verdict | Astra high | Astra high |
| Update status, handoff and changelog | Luna low | Sol medium |
| Retrospective and systemic analysis | Sol medium | Astra high |

A routine task has a clear outcome, a bounded change and a direct check. Choose the complex column for interacting components or tradeoffs. If the task spans stages, use the most consequential decision in the assignment. For migrations, data preservation, concurrency, trust boundaries, other high risks or uncertainty, start with Astra high. On a repeated substantive return, revisit the cause, assignment, model and effort before retrying.

Use the latest available version of the chosen family in the executor's catalog. Select `low`, `medium` or `high` according to the work. The bundled Codex fallback is `gpt-6.3-astra` with `high` effort. Preserve the selected provider, active attempts and their settings. Report unsupported choices and any difference between requested and observed settings. Leave missing evidence unknown.

Keep short steps in the current session. A stage change alone warrants no extra agent, session, worktree or model call. Run builds, tests and other deterministic checks with the existing tools. Apply the diagnosis row only when interpretation is needed. Keep all required checks, independent review and acceptance criteria.

For a new Codex worker, pass `--codex-model <id> --codex-effort <level>` to `ai-task run` in both executor modes. In session, also set the same values when creating the agent. Select the independent reviewer separately before launching it with native controls. For other assignments outside the CLI, use native controls where available. An existing chat can lack a selector. Keep its actual settings and do not claim a switch. See [executor operations](reference-operations.md#in-session-executor).

### Scope and existing gates

The standard gates are implement, configured verify, independent review, verdict and release. Project requirements still apply. Before adding another gate, identify the explicit requirement or the concrete unresolved risk it addresses. Routine repairs within the agreed task do not need Product permission, a second acceptance role or report preapproval. Invoke Product for the W6 scope and metadata triggers above; a new defect alone is not such a trigger.

Keep evidence proportional to the claim. Existing test output, relevant file locations and a compact DoD checklist usually suffice. Preserve failed output and review findings, but do not inventory or hash the whole workspace, dependency tree, generated output tree or old evidence archive. Bind evidence to the tested source revision or changed files when needed. Recovery-only proof rules below apply to recovered runs, not every ordinary task. A saved candidate preserves the old observation; it does not require a custom freeze protocol, repeated artifact rebinding or forensic equivalence of every generated byte.

### First-attempt execution matrix

Build a finite execution matrix before the first implementation or worker dispatch only when at least one objective trigger is present:

- broad scope or two or more named consumers or entry points that can fail independently;
- concurrency, cancellation, recovery or trust-boundary behaviour;
- a DoD that already crosses several independently failing boundaries.

Use only evidence already required for delivery: the backlog block, DoD, named consumers, project rules and configured gates. Add the matrix to the existing task packet. It names the affected entry points, representative success and failure cases, previously working behaviour to retain, executable checks and explicit non-goals. For ordering or concurrency work, use only the event permutations and boundary cases that can change the outcome. Do not inventory the workspace or ask Product to approve the matrix.

A small or local task with none of the triggers bypasses the matrix completely and keeps the ordinary packet. The matrix may spend a bounded number of upfront tokens only when it replaces likely worker or reviewer rediscovery. It never adds another LLM role, repeats evidence already present in the packet or becomes an acceptance gate. This first-attempt matrix is distinct from the repair matrix below, which exists only after a failed gate or repeated rework.

**Numeric test oracles in the matrix and in affected review.** For a change that introduces a numeric test bound, name the counted operation, its unit, the owner or generation that counts it, and the aggregation interval the number covers. Derive the bound from the governing contract, and say which kind of fact it is: a maximum batch size is an upper bound on one operation, not a minimum fill and not an aggregate quota across operations. Include the applicable cancellation, supersession and overlapping-operation schedules in the finite execution matrix, because a counter spanning a canceled partial operation plus its completing successor is not one operation and need not fit a single-operation bound. Fixing a false positive by raising the constant to the last observed value is not deriving an invariant. A new bound without a contract behind it may be demoted to a diagnostic while the original content, deadline and ownership guarantees stay enforced and a demonstrated causal regression oracle stays in force; an unsupported aggregate cap is removed, not tuned. The affected review checks the derivation and the counted operation, not only the observed number, and concrete project limits stay local to the project.


### Native contract evidence before adapter implementation

For a native executable, CLI bridge or SDK adapter, inspect the actual producer parser, renderer or SDK contract before implementing its consumer. Put a small sanitized native fixture and its provenance (producer version or source revision) in the existing task checks. An echo-only mock is not native contract evidence. If the native producer cannot run safely, use its actual parser/renderer with synthetic inputs and state the missing live coverage; do not call a hand-written echo a native result.

The bounded execution matrix covers admission, actual readback and compensation/Undo when supported. Share the same boundary cases across adapter, consumer and native helper, including unsupported originals, precision and semantic equivalence where relevant. Preserve previously working cases. On repair, demonstrate the reported defect before editing, then check its shared defect class. Keep the fresh independent review; this adds neither another LLM role nor an extra full regression gate. Runtime-specific values and fixture formats remain with the project and task.

### Concurrent final wave gates

After every member task has passed its task-scoped configured Verify, decide whether the current wave or release boundary requires a full checkpoint. The project owns that frequency, the exact checkpoint commands and the membership that accumulates toward them; a small implementation group is not by itself a reason to turn one boundary into a universal full regression. If a boundary does require a checkpoint, identify one immutable candidate revision and record the exact checkpoint command, member task/run ids and existing final reviewer. Matching wave, live-acceptance and release boundaries share one checkpoint when they cover the same candidate. A healthy task does not create its own full checkpoint.

Accepted task-scoped changes accumulating toward one required checkpoint may share it under exact conditions: the record names the member task/run ids and one immutable integrated revision, every member has completed its task-scoped configured Verify and integration readiness, and no member is approved, completed or released early. Extending membership or replacing the integrated candidate invalidates candidate-dependent final evidence, so the operator records a new checkpoint generation instead of attaching old results. A required actual RED remains blocking: relabeling, splitting or regrouping members never discards it, and the CLI keeps unresolved members bound to their checkpoint.

This is the explicit exception to the ordinary per-sub-wave final review and verdict rule. The wave plan must name the required boundary before dispatch. Each sub-wave still finishes task-scoped configured Verify and integration readiness before the next one starts, but the teamlead does not approve, complete or release a member. After all members are integrated, the existing final reviewer covers the whole immutable candidate and the fan-in verdict applies to every member task/run id. An ordinary wave without that named boundary still completes verify, review and verdict per run before the next sub-wave.

Order the two gates by candidate readiness. A candidate carrying known unresolved findings never reaches the expensive final full: repair first, run the addressed checks and configured Verify, then dispatch fresh affected review before the full is even considered. A candidate returning after repair is likewise unproven: retain every finding, change the common repair approach using the existing health and repair-matrix evidence instead of repeating the same point fix, run the addressed checks and configured Verify, and send review first. On review RED while the full is still unstarted, record `wave-checkpoint ... cancel` on the pending full branch with the reason, keep the review finding and the cancel evidence, then follow the ordinary rework and replace-candidate path; a canceled full is terminal, never a pass. Only a candidate whose fresh affected review has passed reaches the mandatory full, on the same immutable revision the review covered. A stable ready candidate — no unresolved findings and no return history — keeps the original order: start the required full checkpoint and the existing final independent review concurrently against that exact revision. The teamlead does not edit or integrate another candidate while either branch is running. Wait until both branches are terminal before one fan-in verdict. A checkpoint failure does not hide review findings, and a review failure does not hide checkpoint output; when a concurrent sibling is already running, wait for it when it is safe so one repair assignment contains all findings.

Both branches must be green for the same candidate. A failure blocks the pair. A cancellation or candidate replacement interrupts or cancels the sibling and discards both results for verdict readiness. After any repair, old green results cannot attach to the new revision: run focused repair checks and configured Verify, bind the repaired immutable candidate, re-prove it with fresh affected review first, then dispatch the required full only when that candidate is ready. Evidence ages at two levels. The final branch receipts bound to the replaced revision invalidate outright — the new candidate re-proves with fresh affected review and still runs the mandatory full on its own revision, and no stale final receipt attaches under retained scope. Earlier scoped review coverage carries forward for what the change left unchanged; a changed invariant, shared consumer, invalid evidence chain or regression affecting that scope explicitly reopens it. Consolidate checkpoint and review failures into one bounded repair matrix with the governing invariant, affected consumers, representative failures, retained behaviour and executable checks.

Prepare the exact run worktree before dispatching a required expensive checkpoint: use project-owned profile `prepare_commands` to validate the pinned native runtime, its metadata and executable, without implicit downloads. Runtime-specific recipes and deadlines stay with the project. A preparation PASS never replaces actual native assertions. An infrastructure, setup or probe failure keeps an honest outcome — the failed or canceled full branch retains its real reason and the changed setup — and is not automatically a code defect, nor permission to waive the required gate.

For a failed full branch caused by changed external preparation inputs on the exact unchanged clean candidate, use the explicit `wave-checkpoint retry-full` path with fresh preparation/physical-cleanup evidence. Retain the completed canonical review for that same revision and all failed full receipts/timing. Do not create a fake new reviewer session to carry coverage. This exception does not apply to cancellation, code/test repair, stale evidence or uncertain ownership. A new source candidate still needs fresh affected review and the required full gate. Prose-only metadata uses affected source guards under the project rules; do not repeat an expensive check whose relevant inputs did not change. Keep required project gates and missing coverage explicit.

This changes scheduling, not the set of gates. The checkpoint command consumes no LLM tokens, the final independent reviewer is the existing role and a healthy pair creates no repair matrix or extra report approval. Candidate-ready ordering adds no review role, no per-retry approval, no universal task count or deadline, no vendor switch and no additional regression gate; concrete case values stay in case paragraphs and tests, and small local and metadata-maintenance work keeps its short path. Projects without a required full checkpoint keep the ordinary configured Verify, review and verdict path.


Use targeted tests while repairing, then the configured final verify. Repeat a passed check only after relevant input changes, a failure, or a named unresolved concern. Do not repeat it to obtain a nicer log or prove that an unchanged result is still unchanged. Follow the [rework procedure](#rework-same-task-id) and configured quality gates even for minor and nit fixes.

On the first repair, address the common defect class while the candidate is editable. For a new worker, put the repair assignment in the task's future-scope note. For a current candidate, update the existing findings and hand the repair directly to the authorized implementer. If a finding covers a class of inputs or consumers, name the invariant, the suspected common cause and the entry points that share it. If the cause is uncertain, trace those paths first. Give representative failing inputs with their expected results and a previously passing case to retain, checked against the task's base revision. Run those cases on the repaired candidate before handoff, fix any failures and summarize the observed results in the existing worker response or task notes.

Lifecycle and durable-state changes prepare the existing matrix from the actual producer, publication and consumer chain — the applicable pre-start, PID/log/exit publication, child-exit, finalization, status/admission and dead-owner recovery boundaries — and exercise meaningful negative and positive controls on real state, lease and log consumers; a fixture must reach the invariant it claims, not merely carry its name. When a task changes durable retry or authorization behavior, map the existing state transitions and attempt ownership before repairing: distinguish a consumed retry from a positive durable owner-wait and a terminal failure, keep the task's preserved baseline invariants executable, and treat a competing caller's edit of another attempt's journal lineage as a defect. A green modified test establishes preservation only when the original protective assertion still holds; a repair that passes by weakening it is rejected, while an explicit authoritative contract change records its new expectation. The kit omits the test harness and fixtures. In a disposable project exercise a consumed retry, an owner wait and a terminal failure separately. Compare the attempt ID, lease and journal before and after each transition. Resolve any ambiguity before repeating the assignment. Small implementations and metadata maintenance keep their short path: no universal matrix size, extra role, Product approval, full checkpoint or cross-provider calibration is added.

For example, a reviewer reports that importing one record with ID `" 007 "` leaves spaces in the stored ID. The teamlead writes this retry note:

> F-001. Single-record and batch import must trim spaces and tabs at both ends of an ID and preserve its contents. Both importers may store the raw field. Trace each path to the stored ID. Check that the single-record import stores `" 007 "` as `"007"` and that batch import stores `"\t007\t"` as `"007"`. At the base revision both importers stored `"A 07"` verbatim. Run that case through both paths as well and report the stored IDs before handoff.

Removing every space in the single-record importer passes the reported example. The batch check still sees two tabs, and the single-record check on the previously valid ID now reads `"A07"`. The worker keeps the candidate open until both paths trim the boundaries and retain the interior space. For an isolated factual error, such as help text saying the default batch size is 50 when the parser defaults to 25, the retry note can simply ask the worker to correct the text and compare the rendered help with the parser default. Use the existing verify and review path for either repair.

After the second consecutive rework on one task, do not dispatch another worker with a point-fix note. Before the review and verdict pass that found the repeat ends, use that same reviewer context to finish a bounded class sweep. Do not start another review role or ask Product to approve the repair. Record one repair matrix in the existing findings and retry decision:

- the governing invariant and every finding from the task's attempts;
- the entry points or consumers that share the invariant;
- representative failing cases and previously passing behaviour that must stay green;
- only the boundary dimensions that can change the outcome for this class.

For ordering or concurrency work, consider event permutations, equal-time boundaries, restart or delayed publication, and cancellation when each applies. Other defect classes use their own finite dimensions; do not turn the matrix into a whole-workspace inventory or a universal checklist.

The next worker starts by expressing the matrix as executable failing probes or tests against the inherited candidate. It then repairs the common cause and runs the matrix on the editable result before handoff. Configured Verify and the final fresh-context independent review remain mandatory. If that review finds another adjacent case, extend the same matrix before retrying instead of starting another point-fix loop. Record the changed approach in the existing retry decision, not a separate acceptance report. An isolated factual fix and a healthy first attempt keep the ordinary path.

In direct execution, a repeated return has the same effect: stop point fixes, trace the shared failure boundary and extend the same executable matrix before another independent review. Use the current findings and task notes; no new review role is created. Retain valid checks and accepted review coverage for unchanged areas, reopening only for a named invalidation such as a changed invariant, shared consumer, invalid evidence or regression. Keep every required quality gate. Once a candidate is accepted, publish it under the repository's rules before optional additions; file optional work separately.

### Repair probe reach

A claimed case's RED or GREEN counts only after the probe is shown to reach the producer branch the case claims. This holds for the representative cases of a first repair, the matrix probes after repeated rework and the reviewer's own checks. Establish two things before reading either color:

- **Setup validity.** The probe's own preconditions satisfy every earlier guard between entry and the claimed invariant. A fixture an admission guard still rejects stops there, so the run never reaches the target.
- **Producer discriminator.** The fixture's representation selects the branch the case names. Material routed to a sibling branch exercises nothing about the claimed one.

A result that fails either check is inconclusive for the claimed defect, whatever its color. Repair the probe, retain the original evidence and rerun it. Do not read the color as a regression or as the fix, and do not charge the product a rework for a broken harness alone. Cases presented as independent do not share contradictory preconditions: reconcile a shared setup or record the dependence. Ordinary small tasks need no exhaustive instrumentation; the named representative positive path or branch-specific evidence is enough, and the existing final independent review is unchanged.


**Historical binding of a regression claim.** A claim that a repair fixes a historical regression carries, in the existing repair assignment and review handoff (no second ledger or model role): the original failing candidate revision or an explicit unknown, the execution mode of the historical run, a stable reference to the retained raw evidence, and the failure point that was reached. Distinguish three kinds of new evidence, in the same note:

- an exact historical replay: the same candidate and the same execution mode;
- a justified representative variant: a different candidate or mode, with the stated causal equivalence to the original failure;
- a different, older algorithm: evidence about another code path entirely.

A RED on a different older algorithm cannot by itself close the requirement about the original defect, and a timing PASS on any variant does not refute the original failure record. A probe that stopped at preparation or at another early guard exercised nothing about the claimed invariant. Missing historical evidence stays an explicit limitation in the handoff instead of being replaced by the nearest available run. The independent affected review receives the original requirement and the counterexample evidence itself, not the author's assurances about them; concrete observed counts, candidates and timings stay in the case paragraph, never in shared policy.


Identify whether time is going into implementation, tests, repeated review or evidence handling. Remove invented gates; split or resize through Product only when scope actually warrants it. An unchanged plan plus another Product sign-off is not a slowdown response.

Consume the existing delivery-health signals at normal dispatch, rework and handoff boundaries; the repeated-rework and unresolved-age warnings already exist and own this evidence. At a materially worsening repeated-return boundary — the same unresolved invariant returning across attempts — report the task, the attempt count, the observed calendar age, the current stage, the unresolved invariant and what changes before the next attempt, and then act on it: the current editable repair matrix, already authorized coordinator reasoning, or a bounded design consultation within existing authority. Do not silently loop the same point-fix assignment, and do not read every difficult task as a vendor switch: owner-selected backend and effort stay, and a genuinely new executor, access or scope still needs the owner. Healthy implementation and explicit quota, access or owner waits stay quiet or honestly classified; UNKNOWN time is never reported as model reasoning or idle.

Record observable end-to-end calendar time from the ordinary request or first dispatch through accepted commit and required publication/checks, naming the observed endpoints. Use existing run timing when available; direct work can use tool or session timestamps in its existing report. Missing endpoints remain unknown. Report the concrete response to slowdown and the checks actually exercised. Unexplained calendar intervals are not LLM inference time, and a deterministic replay proves its executed cases, not that a live model followed the instructions.

Inspect `status --current-attempt --json` at release and retry, and at least every 15 minutes during a long wait, using the host's bounded wait tools between observations. Delivery-health warnings are advisory; act on them without asking the owner to manage the task. Explicit quota, access or owner waits are reported as waits. Do not infer an idle in-session worker from absent stdout. Compare comparable work when a baseline exists; otherwise state that no reliable baseline exists. Activity, messages and run count are not delivered tasks.

### One executable handoff

Keep one canonical handoff across worker, Verify, review, retry and a resumed chat. Update it in place at each role boundary; do not append a new receipt or re-summarize the same candidate. It contains only:

- task and run ids;
- candidate revision, or the dirty worktree when no revision exists;
- current stage;
- unresolved finding ids;
- the next owner and executable next action;
- stable paths to the evidence already produced.

Raw command output, copied diffs and narrative history stay at those paths. Mandatory Verify, review and verdict evidence still exists in its normal files; the handoff is an index and continuation instruction, not another artifact gate. On resume, reconcile the handoff once with `status --json`, leases and the actual worktree. If its candidate and next action are still valid, execute that action instead of reconstructing the task. Replace invalid fields with the live state and retain only unresolved findings. A healthy wave proceeds normally; it does not owe another form, subagent, timer acknowledgment or Product visit.

When the owner requests an ongoing observation journal, keep one declared project-owned journal (location and format the project already owns) current at safe handoff, rework, Verify, review and checkpoint boundaries, built from existing attributable records — run and worker-check events, review-session intervals, wave-checkpoint receipts — linking original evidence instead of duplicating transcripts or starting a second ledger. Each update names the observation cutoff, the current task, stage and candidate, newly confirmed findings and their uncertainty; worker first and repeat time, nested checks, configured Verify, independent review and the shared checkpoint stay distinguishable and never sum overlapping intervals; gaps are never labelled as waiting and missing history is never inferred. Scope or backend switches and unfinished attempts are explicit. With no new incident, a compact current-state and cutoff line is the update; if updating fails, the journal states its staleness and the technical evidence stays in the run records. No background daemon, paid narration, workspace-wide scan or additional acceptance gate; without a journal request this whole path does not exist.

Give every independent reviewer interval a stable id, for example `review-1` within its run. At dispatch call `review-session <run-id> start <id> --revision <sha>`. Use the exact verified commit. Review of a dirty diff cannot satisfy approval. At the result call `review-session <run-id> finish <id>`, before verdict or integration. On handoff reuse the id of a still-running reviewer. If the host supplies the original event time, pass it with `--at`. Leave an unknown end open. Mark an observed interruption with `interrupt` and assign a new id on a resumed invocation. On a new implementation attempt use its own run id. The optional built-in Codex pass records its own interval.

For each Codex release, capture the exact accepted change's commit SHA at integration. After approval, pass that SHA to `complete <run-id> --accepted-commit <sha>`, including for a single task or a resumed task. Report the resulting calendar time and attempt count in the release summary. The run stores the first recorded dispatch across attempts and the Git committer timestamp. Missing starts or inconsistent dates give unknown elapsed time. Keep a pending release open until its accepted commit exists. The engagement metric below ends at `complete` and can differ.

### Release publication order

Treat publication and optional reporting as separate stages. Once the accepted commit contains the required delivery artifacts and the repository's pre-push checks pass, publish that exact SHA immediately when the repository authorizes direct publication and requires remote checks. Start or follow CI for that SHA before running `engagement report`, optional benchmarks, dashboards or retrospective prose. Those jobs can proceed while CI runs. Keep following the published SHA through success, a failure and repair, or a required user action. A report never turns an unpushed or unchecked commit into a release.

After `complete <run-id> --accepted-commit <sha>`, wrap the repository's already-authorized commands so their actual boundaries are captured: `release <run-id> push -- git push ...`, then `release <run-id> ci --event-id <provider-attempt> -- <bounded project CI observer>`. The CI observer receives `AI_TASK_ACCEPTED_SHA` and `AI_TASK_RUN_ID`. A failed command keeps its exit code and terminal outcome; use another stable event id for the retry so both remain in history. The wrapper does not broaden push, merge, CI or deployment authority. Use `delivery-event` only when importing an exact external observation rather than running the command.

Apply the repository's delivery mode without widening its authority:

- A local-only repository ends at the accepted local commit and its required local checks. Record `release <run-id> local-only`; publication and required CI then report not applicable. Without that confirmation they remain unknown.
- A PR repository publishes the reviewed branch when authorized, then follows the PR checks. It still needs the configured review, merge and branch-protection gates. A passing branch check does not authorize merge or deployment.
- A direct-push repository runs required release-artifact and pre-push checks, pushes the accepted SHA, and then does optional reporting while CI runs.
- A denied or failed push leaves the release pending. Authentication, approval and protected-branch refusals remain real gates. If the remote branch advanced, fetch and integrate according to project policy, confirm which commit is now accepted, repeat every local or pre-push check invalidated by that change, and publish the replacement SHA. Follow CI for the replacement, never the rejected or superseded SHA.

Do not amend or replace an accepted commit merely to add an optional report. If project policy requires that report in the published commit, it is a required delivery artifact and belongs before pre-push. Required CI is observed against the accepted SHA. Deployment remains a separate optional gate under the project's existing rules and is never inferred from passing CI.

### Engagement pace

Start or resume the compact measurement at the ordinary bulk-delivery entry, including continuation. In an initialized repo, `engagement start --session-id <stable-chat-id>` stores timestamp and timezone, initial HEAD, baseline released task ids, carry-in run ids and this session's start in `.ai-task/engagement.json`. Keep that path in the existing checkpoint. A resumed chat uses its own stable session id; repeated starts within a chat preserve its session start too. `--new` explicitly starts a new engagement. Do not initialize `.ai-task` merely to measure ordinary IDE delivery. Without runtime, keep the same origin, released-id set, carry-in and explicit waits in the existing session checkpoint; unavailable attempt, Verify and cycle dates stay unknown.

After every completed release, run `engagement report --session-id <stable-chat-id>` before releasing the next task. Only a distinct new task's first completed approval counts. Pending approvals, dry runs, repeated approvals and tasks released before engagement start add nothing. When `first_three_report_due` is true, immediately send one short report from `baseline`, whose calendar window ends at the third release even if observation was late. The command records the notification event once; it is never a delivery gate. Continue the next task or wave without waiting for a reply. A continuation does not send the event again. Before three releases or at engagement end, report the available observations and unresolved tasks, explicitly saying the baseline is incomplete.

The short report names released ids, elapsed calendar time and tasks per calendar hour, attempts/reworks, pre-existing attempts, configured Verify command time and post-worker calendar time. Give this session's recorded calendar window separately from each task's full cycle across earlier attempts. Show unknown or partial values explicitly. Calendar time includes pauses and waits and must never be called active work. `review` command timing covers packet creation, so use post-worker calendar time to expose the rest without attributing it to active review. Verify command seconds sum actual invocations; calendar intervals and overlapping task/post-worker/wait intervals are unioned. Legacy accumulated Verify stamps cannot establish exact intervals.

Record explicit waits with `engagement wait --kind quota|access|owner --started-at <offset-date> --ended-at <offset-date>`. For an ongoing wait omit its end, then update the same start/kind with its actual end when it finishes. Cross-kind totals can overlap: use the union total rather than adding kind totals. Missing activity and unrecorded historical waits stay unknown. Reuse existing timestamps and release evidence; do not scan files to reconstruct activity.

Use the ordinary worker and `release` commands to capture live later-stage boundaries. Use `delivery-event` only for exact imported evidence, with stable ids and original timestamps. The accepted timing report keeps attempt rows and whole-task unions for worker checks, worker-result-to-handoff, every publication attempt, accepted-SHA-to-push, every terminal CI outcome and CI-failure-to-next-repair-dispatch. Each attempt row also carries the worker result-to-receipt interval with its provenance: it is distinct from worker runtime and from the wider result-to-handoff stage, an unknown or inverted ordering stays explicit partial evidence (never zero, idle, quota wait or model reasoning), and because it nests inside the result-to-handoff stage it is never summed into a total. Treat only observed push-to-terminal-CI intervals as waiting. A confirmed local-only release makes publication and required CI not applicable; missing evidence on a publishing path stays unknown. Deployment stays separate. Category totals overlap by design; do not add worker checks to their enclosing worker interval or sum parallel checks, CI jobs, retries or repeated events. No matched GPT-only baseline exists for this pipeline: do not claim overall GPT-token savings from delegation and do not invent per-role token attribution from mixed counters; a long result-to-receipt gap is reported as an unexplained calendar interval with its endpoints, and supervision stays one authoritative coordinator making compact updates at actual delivery boundaries, using supported waits rather than another monitoring role, daemon or polling loop.

**Use backlog outcomes to choose the next assignment.** At the wave boundary compare the accepted backlog at the previous wave revision with the current accepted revision. For the engagement total use its original open task IDs at `initial_head`; retain the last compared revision in the existing handoff when resuming. Count original cards now done, newly added cards by current status, and distinct still-open cards with accepted partial work. Count a reopened original card as open again. Use the project’s backlog and release evidence, including archived completions where applicable. A completed run can deliver part of an open card. An unverified or missing status stays unknown. Reuse the comparison when a slot opens and refresh only the cards that changed.

When approvals accumulate on open cards, read their remaining DoD and dependencies before refilling the slot. Within the owner’s priorities and eligible plan, prefer finishing a started card whose remaining work and acceptance are feasible, or completing a ready dependency that unlocks it. Keep independent work running. If only a partial delivery is feasible, name the concrete remaining dependency or evidence and continue useful work. For a recurring diagnostic failure choose a check that distinguishes the remaining causes. Record the chosen action and expected observable result in the existing plan or repair decision. At the next wave compare the result, keep an effective change and adjust an ineffective one. If its result is still pending, carry the expected outcome forward. The teamlead acts on routine choices independently. Use the ordinary summary for material changes and involve the owner when a required product choice, access or priority change exceeds delegated authority.

At subsequent ordinary wave summaries, use `comparisons` only for matching known Size and Verify profiles. They compare median full-cycle calendar times against the first-three observations and show sample counts; small or absent samples cannot prove a trend. Name a concrete bottleneck from retries, configured Verify, post-worker intervals or an explicit wait, and take a lean action in the existing retry/strategy decision. When attribution is unknown, inspect the current stage before claiming a cause. Keep early repeated-rework and long-run responses active before the third release. There is no universal tasks/hour target or slowdown-triggered Product acceptance.

## Verdict checklist (required after review)

Record one verdict for each reviewed candidate. Keep prior decisions when the candidate changes.

Before turning a finding about previous behaviour into a rework requirement, check the claim against the old code at the task's base revision. Record the source location and conclusion in `review-findings.md`. Drop a finding whose premise is wrong and record why; do not build a new requirement around an imagined regression.

After a rework that changes code or tests, require a fresh-context independent review before approve. A teamlead fix-check can supplement the independent review for prose-only changes. Record the independent review and its revision in `review-findings.md`. Carry forward accepted coverage for unchanged areas. Reopen a previously reviewed unchanged area only when the candidate or governing invariant changed there, a new finding connects it to a shared consumer or the same defect class, its evidence became invalid, or a regression fails. Record the invalidation trigger with the finding. The bounded delta review below still applies; a fresh context does not require repeating an unchanged whole-task audit.

### Approve

- Verify passed and review has no blocking findings — approve **autonomously**; the user gate is verdict `escalate` only (see the "Involve the user only when" table in `SKILL.md`).
- **Release contract:** the teamlead commits the code and required task records in the assigned worktree before Verify and independent review. Include the task ID in the commit message. Keep the backlog and `CHANGELOG.md` current. Add `tasks/<TASK-ID>.md` only for evidence worth retaining. After approval, integrate that exact SHA before `complete`.
- Check that the primary checkout is clean and its HEAD matches that full SHA.
- Map recovered work to each DoD item and require a successful attempt before approval. Check dedicated entries in the CHANGELOG, registry and backlog using anchored matches.
- `ai-task` does **not** auto-check backlog boxes or commit for you.

### Rework (same TASK-ID)

Keep the task open in the primary checkout. For a single ordinary v2 run, check `status --json`, the worker and its checkout. For a shared checkpoint, use the wave procedure above.

**Active worker**. Keep monitoring the existing run, including a quota wait. Do not edit its files, supersede it or start another worker. A future note reaches the next packet. Resolve any late reports or uncertain ownership first. Hold a failed handoff for recovery.

After successful worker exit and independent review, keep all findings in `review-findings.md`. Record `verdict RUN rework` for actionable issues, including minor and nit. Log the reason with `ai-task decision log --phase verdict --choice rework --reason "Identify the actionable findings" --task-ids TASK --run-ids RUN`. Replace sample reasons and IDs with actual evidence. Never use `complete` on rejected work.

- **Current attempt**. If the run still owns the same worktree in `needs_review`, an authorized implementer can repair it there under the existing run ID. Preserve earlier evidence before refreshing reports. Commit the repair without repeating `worker-done`.
- **New attempt**. Confirm the worker has stopped and verify that the original commit, local edits and findings are preserved. Put finding IDs and instructions in `ai-task note --task-id TASK --scope future "F-001 check batch import too"`. Use `supersede RUN --reason "Worker stopped and changes retained"`. Log `ai-task decision log --phase delivery --choice retry_after_needs_review --reason "Explain the retry" --task-ids TASK --run-ids RUN` before `run TASK` with a new run ID. The packet carries the latest findings and notes. Compare and transfer needed edits into the fresh checkout. Keep the original intact. Wait for a successful worker report before review.

On a second return for the same cause, combine findings across attempts in the repair matrix above. Check sibling consumers with failing and valid cases. Determine the cause from the findings and history, even if a warning counts consecutive returns for different reasons.

In both paths, give the reviewer the affected code and tests, outcomes and prior findings. Retain valid unchanged coverage. On the clean repaired commit run `verify --run-id RUN` and `review RUN` using the active attempt ID. Require fresh independent review of the final SHA, including code or test changes. Record `review-session RUN start NEW_ID --revision SHA` at dispatch and `review-session RUN finish NEW_ID` on return. A prose-only self-check cannot replace independent review in v2. Integrate the approved SHA before `complete RUN --accepted-commit SHA`.

Re-review a bounded minor/nit repair in a fresh context against the repair delta and affected consumers, carrying forward accepted coverage of unchanged code. Review all actionable findings together. A major change, changed scope or new risk still needs all three passes over the affected scope. Do not restart an unchanged whole-task audit merely because a new run id exists; use one of the recorded invalidation triggers above before reopening a previously reviewed unchanged area.

### Split

- Partial outcome: document in task report.
- **sdlc-backlog-add** for follow-ups; link `Depends on:`.
- Parent: `[x]` only if partial DoD explicitly satisfied, else stay open.

### Defer

- Set `- [~]` or add defer reason in Task Context.
- Preserve the attempt and its evidence. Resolve any active worker or lease before a later retry. Completion is reserved for an approved delivery.
- Do not claim backlog done.

### Escalate

- Stop automation; summarize risk (contract, security, architecture).
- Point to **sdlc-architecture-draft**, **sdlc-contract-guard**, or human owner.
- Do not use `--confirm-risk` or weaker fallback without explicit user approval.

## Review passes (human or reviewer agent)

Mirror common practice (Devin / human teams):

1. **Architecture** — right files and approach?
2. **Logic** — correctness, edge cases, errors?
3. **Conventions** — style, tests, docs?

Read `Issued base` and `Worker HEAD` from `review-packet.md`. Review the full diff between those commits in the original worker checkout. Check that the checkout is clean and its HEAD matches the verified revision. For an integrated wave also review the full combined change at the checkpoint SHA. Return all concrete findings without a minimum count, or state zero actionable issues explicitly.

### UI-interaction review template

On tasks that change hooks, effects, click-driven UI (popups, SVG, canvas), network-gated UI, or persisted view state, the teamlead and **ai-task-reviewer** use the checklist and worked examples in `reference-review-gates.md` (UI-interaction review template, Real-browser evidence gate). Review-only findings reach `verdict` only with a `ai-task decision log --phase review --choice CHOICE --reason "Evidence for this decision" --task-ids TASK-ID --run-ids RUN-ID` row when verify was green but the interaction was unchecked.

## Deterministic gates (before AI review)

Gates are **required in the SDLC**, but **you choose the profile** (see `.ai-task/docs/ai-task-verify.md`).

| Level | Control |
|-------|---------|
| Repo | `.ai-task/policies/default.toml` → `default_profile` + `profiles.*` |
| Task | `Verify: python-full` / `node-full` / `web-e2e` / … in backlog |
| Run | `ai-task verify --run-id ID` with the configured task profile. Skipping verification cannot authorize approval. |
| Auto | No `Verify:` + UI keywords in Task Context → `web-e2e` (`Resolution: task_context` in report) |

**Stacks (template):**

| Profile prefix | Languages | Typical commands |
|----------------|-----------|------------------|
| `python-*` | Python | ruff, pytest |
| `node-*` | JavaScript, TypeScript | npm `lint`, `test`, `typecheck` (your scripts) |
| `dotnet-*` | C#, F#, VB (.NET) | `dotnet build`, `dotnet test` |
| `go-*` | Go | `go vet`, `go test` |

Aliases `full`/`quick` = Python only. The empty `none` profile allows a passing report and packet creation but provides no configured receipt. For v2 approval, select nonempty checks with `ai-task verify --run-id ID --profile PROFILE` before independent review.

Do not run ruff unless profile is `python-*` / `full` / `quick`.

**Teamlead.** After a successful worker result, confirm the task commit. Run `ai-task verify --run-id ID` and inspect the configured receipt. In a mixed repository check the task’s `Verify:` and stack selection.

On a retry, use `ai-task verify --run-id RETRY --reuse-from PREVIOUS` when the configured profile declares a complete input boundary for an expensive check. Read the original run, revision and input proof in the normal report. Use ordinary `verify --run-id RETRY` for a mandatory fresh checkpoint, an external check or an unresolved concern. Configuration and an example are in `.ai-task/docs/ai-task-verify.md`.

When the profile differs from task `Verify:` or automatic detection, log `ai-task decision log --phase verify --choice override_verify_profile --reason "UI changed. Use the browser suite in addition to the required checks and expect the interaction to pass." --task-ids TASK-ID --run-ids RUN-ID --signals-json '{"requested":"node-full","used":"web-e2e"}'` with the actual reason. Keep runtime state and run metadata under CLI control.

If `require_before_review = true` and verify fails → **rework**.

## Parallelism — `parallel-plan` and teamlead judgment

| Layer | Tool | Rule |
|-------|------|------|
| Inside TASK-ID | Packet text | Vendor **Task/subagents** only |
| Across TASK-IDs | Save `plan --strict --auto-batch` then compare `parallel-plan --auto-batch --json` | CLI heuristics + **your** reasoning |
| Evidence | `ai-task decision log --phase parallel --choice parallel_waves --reason "Disjoint files and two available worktrees allow both tasks to run together." --task-ids TASK-001,TASK-002 --signals-json '{"strategy":"parallel_waves","waves":[["TASK-001","TASK-002"]],"policy":{"worktrees_enabled":true,"max_concurrent":2,"auto_dispatch":true},"ask_user":false,"collision_edges":[],"hot_files":[],"overlap_share":0,"expected_roi":"one shared wait for two independent checks"}'` | Required for batch ≥ 2 |

### CLI helper

```bash
ai-task plan --strict --auto-batch --json   # read-only preview
ai-task plan --strict --auto-batch          # save the batch for delivery
ai-task parallel-plan --auto-batch --json   # for multiple tasks
```

If the user explicitly named batch size, replace `--auto-batch` with `--batch N` in all three commands. The parallel planner selects tasks independently. Compare the preview, saved IDs and all IDs in the returned waves. Replan before dispatch if they differ. Recheck dependencies after every result. An unmet prerequisite blocks its dependents even if they appeared in an earlier order. Batch size comes from `plan`; `max_concurrent` is only the per-sub-wave dispatch cap.

Use fields:

- `signals[task_id].predicted_files` (with `file_prediction` sources and `path_tokens`), `scope_broad`, `layers`, `priority`, `size`
- `collision_edges` — pairs that must not share a wave, each with the reason they were separated
- `waves` — maximal disjoint groups packed under `max_concurrent`
- `strategy` — `parallel_waves` or `sequential`
- `reasoning` — machine-readable bullets (includes packed wave widths)
- If `ask_user` is true, use `ask_reason` to explain the choice. Check the W2 overlap gate independently. When it trips, ask the user to choose before dispatch even if `ask_user` is false.

### Think beyond the JSON (favor parallel when reasonable)

| Favor parallel | Favor sequential |
|--------------|------------------|
| Different layers (`frontend` vs `backend` vs `tests`) | Shared entries in `predicted_files` / a `collision_edges` pair |
| Disjoint predicted files (even same folder) | `scope_broad` on any task |
| Small/medium tasks, no in-batch deps | In-batch `Depends on` |
| Worktrees enabled | `sequential_on_any_p0_risk` and any P0 |
| Docs/markdown-only vs code in another tree | `ask_user: true` from CLI |
| Overlap gate clean (no file predicted by ≥2 tasks) | **W2 overlap gate trips** — ≥2 tasks on one hot file, or overlap share ≥ the `[parallel] overlap_warn_share` policy value (default 0.3) |

**Overlap gate (W2, required before recommending parallel+worktrees):** the teamlead estimates shared-file overlap across the batch from `predicted_files` / `collision_edges` before it recommends parallel+worktrees. When the gate trips, the teamlead recommends sequential or pre-split waves and presents the merge-back friction vs wall-clock trade-off to the user before dispatch, even when `ask_user` is false. The threshold, the message and the log fields are in "Overlap gate before parallel+worktrees" below. Docs-only plus code tasks are often parallel. Two P0 risks, or shared contracts and schemas without file overlap, run sequentially. After a refactor, stale history predictions lose to the tree (see `docs/ai-task-delivery-waves.md` → Collision-aware sub-wave packing).

Dispatch rule: execute `parallel-plan` sub-waves in order. In each sub-wave, start up to `max_concurrent` background `run TASK-ID` (no `--wait`). An ordinary wave completes verify/review/verdict for each run before moving to the next sub-wave. When the plan names one required final checkpoint, each sub-wave instead completes task-scoped configured Verify and integration readiness; final review, verdict, completion and release wait for the integrated immutable candidate and the concurrent boundary pair above. Use `run --wait` only when strategy is sequential (including `wave_monolithic_sequential`) or when there is one task.

Policy `[parallel]`: `allow_cross_layer`, `allow_mixed_size`, `sequential_on_broad_scope`, `sequential_on_any_p0_risk`.

After you decide: **`decision log`** with real `--reason` and `--signals-json` (paste waves + key flags). For W1 sizing, also log `ai-task decision log --phase plan --choice wave_batch:auto --reason "Two eligible tasks fit the current capacity" --task-ids TASK-001,TASK-002 --signals-json '{"batch_size":2,"eligible_count":2,"batch_reasoning":"Two eligible tasks fit the current capacity"}' --json` (or `wave_batch:N`) with plan `batch_size`, `eligible_count`, and `batch_reasoning`.

Anti-patterns (do not):
- `parallel_waves` journal entry with single-task `last_batch`.
- "avoid parallel for state.json" blanket claims: `state.json` writes are lock-safe. Use concrete wave evidence instead.
- Skipping `parallel-plan` when planned `N >= 2`.
- Firing all wave ids in parallel and ignoring sub-wave boundaries.

### Overlap gate before parallel+worktrees (W2, required)

Estimate overlap before dispatch. Multiple tasks editing the same module may spend more time resolving conflicts than they save by running in parallel.

1. **Estimate overlap** from evidence you already have: the matching `parallel-plan --auto-batch --json` (or `parallel-plan --batch N --json` for a fixed size), checking `signals[task_id].predicted_files` and `collision_edges` (reuse the predictions — recompute from task text / `git log` only when predictions are empty). For each file predicted by ≥2 tasks, record the **hot file** and how many tasks touch it.
2. **Policy threshold (calibrate per repo):** the gate **trips** when **≥2 tasks touch the same hot file**, or the **overlap share** — tasks touching the most-contended file ÷ batch size — is **≥ the `[parallel] overlap_warn_share` policy value** (default 0.3). Adjust the repo's working threshold from accumulated parallelism-ROI reflections (step 4), not per anecdote.
3. **Tripped → do not silently dispatch parallel+worktrees.** Recommend **sequential** or **pre-split waves** (overlapping tasks serialized in one lane with immediate merge-back, disjoint tasks parallel) and present the trade-off to the user **before dispatch**, once per batch, in one message: «N of M tasks touch `<file>`; parallel+worktrees saves ~X wall-clock but each merge-back re-touches `<file>` (conflict/friction risk); sequential avoids that but takes longer. I recommend <strategy>.» This is a legitimate ask-user moment even when `parallel-plan` returned `ask_user: false`. Collision-packed sub-waves reduce in-flight conflicts but do **not** remove worktree merge-back friction on a shared hot file — deferred merges still collide at integration time.
4. **Close the loop so the threshold calibrates:** log the chosen strategy (`ai-task decision log --phase parallel --choice parallel_waves --reason "Disjoint files and two available worktrees allow both tasks to run together." --task-ids TASK-001,TASK-002 --signals-json '{"strategy":"parallel_waves","waves":[["TASK-001","TASK-002"]],"policy":{"worktrees_enabled":true,"max_concurrent":2,"auto_dispatch":true},"ask_user":false,"collision_edges":[],"hot_files":[],"overlap_share":0,"expected_roi":"one shared wait for two independent checks"}'`, choice `sequential`, `parallel_waves`, or `override_parallel_plan`) with `--signals-json` containing `hot_files`, `overlap_share`, and `expected_roi` (e.g. expected wall-clock saving and expected merge friction). At engagement-end reflect (retro), the **reflection records expected vs actual parallelism ROI** (see Judgment template) — actual merge conflicts/friction vs predicted, wall-clock actually saved — so over time the repo's threshold is tuned by data, not re-learned per batch. Land an agreed adjustment durably in `[parallel] overlap_warn_share` in `.ai-task/policies/default.toml` — local value wins on policy sync.

Ask the user only when `ask_user` is true in the JSON or the overlap gate tripped.

### Override detection

Replace the sample task IDs with the actual comma-separated batch. For a parallel decision with `--task-ids` and a recognized strategy such as `parallel_waves` or `sequential`, the CLI can compare the logged choice with the strategy it computes for those tasks. An explicit `override_parallel_plan` counts as an override by name and skips this automatic comparison. If they disagree (for example plan says `parallel_waves` but you logged `sequential`), the row gets `signals.override=true` plus `plan_strategy` and `logged_choice`. Use choice **`override_parallel_plan`** when you knowingly disagree with the tool.

- **`decision reflect`** suggests renaming the choice to `override_parallel_plan` when override signals are present.
- **`decision check-overrides --since 7d`** scans existing parallel rows, patches missing override signals, and prints a report (`--dry-run` to preview).

These overrides feed **`decision analytics`** `judgment_quality.override_count` (choice prefix `override_` or `signals.override`).

### Packet snippet (intra-task)

```markdown
## Parallelism
If subtasks are independent (separate dirs, tests vs prod code), use the host CLI Task/subagents. Parent integrates results.
```

## Decision journal

**Normative home: `reference-journal.md`** — judgment template, when the full template is required (no per-wave minimum), override choices, when to log per phase, command examples, grading and self-analysis at retro, `report` analytics, maintainer handoff. CLI command semantics: `docs/ai-task-decisions.md`. Kept here: only the W5 wave-gate checklist used by the per-run stage gates.

### W5 wave gate checklist

Before W7 / next wave:

| Step | Action |
|------|--------|
| 1 | `status --json` + short wave summary |
| 2 | Confirm journal has full-template rows for overrides, escalations, `delivery_feedback`, and `mechanical_metadata_fix` this wave (auto-stubs cover routine anomalies) |
| 3 | Confirm each approve met the **DoD evidence rules** (`reference-review-gates.md`): anchored entry asserts (no substring counts), per-DoD-item evidence for runs recovered from kills, read-first shared-file merges |
| 4 | Inspect the last completion. Wait for writers if deferred, retry `housekeeping --phase wave --json` and report retained paths and reasons. Check capacity before planning again. |

Reflect/grading (`decision reflect` + `decision result`) is **not** a wave-gate step — it runs once at engagement end (retro). **Prohibited:** bulk identical `good` on all pending rows in one shot at retro; skipping retro after a large batch.

## Assignment hints

| Signal | Suggested action |
|--------|------------------|
| `Agent: claude` in backlog | CLI prefers `claude` (cooldown + limit fallback still apply) |
| `Agent: auto` (default) | Honor project routing, then host inference when enabled; fallback requires an explicit configured order |
| `Agent: codex` | Native `codex` in new policies; older policies preserve their Cursor alias until adoption |
| `Agent: cursor` | Opt-in `cursor_codex`, then `cursor_auto` on limits; sticky Cursor cooldown |
| `Agent: devin` | Opt-in `devin` (needs `devin` CLI + `devin auth login`) |
| `Agent: human` | Do not `run`; remind user |
| `Size: S`, no risk gates | Policy may prefer shorter path when `Agent: auto` |
| `review_gates` non-empty | `--confirm-risk` after explicit approval, or W3 auto-confirm-risk when current operator approval plus `Risk: P0/P1, approved` covers a high-priority gate |

CLI `--backend NAME` overrides backlog `Agent:` for one run. A wave pin overrides task metadata, suppresses fallback and rejects a conflicting `--backend`. Map an explicit vendor choice to `claude`, native `codex`, `cursor_codex` for Cursor, or `devin`. Otherwise group tasks by explicit Agent choices and use `pin auto` once before dispatch. Clear the pin when the wave ends. Older project policies retain their routing and legacy Codex alias until they follow the adoption steps in docs/ai-task.md.

## Verdict in state

After review:

```bash
ai-task verdict <run-id> approve --reflection "verify passed; backlog updated"
```

Values: `approve`, `rework`, `split`, `defer`, `escalate`. Use `status --json` for the verdict and `status --current-attempt --json` for its timestamp when recorded. On **`rework`**, also log **`ai-task decision log --phase verdict --choice rework --reason "Identify the actionable findings" --task-ids TASK-ID --run-ids RUN-ID`** (see Rework checklist and the post-review table in `skills/ai-task-reviewer/SKILL.md`).

## Status template

Use the [status template](reference-operations.md#status-report-template-required). Start with `status --json` for the backlog and run snapshot. Read `status --current-attempt --json` for diagnostics or `status --task TASK-ID --json` for routing on a particular open task. Cross-check supervision with the worker or a bounded log tail before concluding that a run stalled.

**User-facing rule:** never dump `ai-task` CLI usage unless they asked for commands. «Завис / долго» → `reference-operations.md` → **Run health** section. Maintainer detail: `docs/ai-task.md` (Idle vs stalled vs blocked).

## DoR gap list (teamlead → product)

After `ai-task dor` or `plan --strict` fails, send **ai-task-product** this table (copy it from the CLI output or `dor --json`):

| task_id | field | observation | suggested fix |
|---------|-------|---------------|---------------|
| (from CLI) | | | |
| BUG-B1 | Task id | `action: fix_task_id_format` | rename to digit suffix (`BUG-003`), fix `Depends on:` |

JSON: `ai-task dor --json`. Contract: `.ai-task/docs/ai-task-backlog-contract.md` (task id format).

A missing task in `plan --json` can be outside the selected batch, assigned, blocked or ineligible. Check the active card, `dor --task-id TASK-ID` and the plan evidence before reporting an id or format gap to Product.

Metadata in delivery: **mechanical, validator-named fixes** (Size bucket normalization such as `Size: XS` → `Size: S`, task id format renames, dead `Depends on:` id removal) may be applied inline with one mandatory `ai-task decision log --phase cross --choice mechanical_metadata_fix --reason "Describe the validator finding and correction"` row naming task id + field + old→new. **Judgment calls** (scope mismatch, split/defer, priority changes, `Verify:` profile semantics) still go to product via `delivery_feedback`. Silently patching metadata to force delivery remains forbidden — the journal row is what makes the fix non-silent.

## Unexpected empty plan recovery

An empty `plan --json` result is terminal only when the current backlog and runtime evidence agree that no open eligible or unfinished work remains. When the owner asked to continue or open work is expected, perform one bounded reconciliation pass:

1. Read `status --json` for recorded states and `status --current-attempt --json` for leases, stages and delivery health.
2. Read `backlog-order` once and compare its open ids with the empty plan result.
3. Classify the result as exactly one of: genuinely terminal queue; live or recoverable work that must be continued; or a concrete eligibility blocker such as dependency state, DoR, invalid task shape or judgment-bearing metadata.
4. Continue the existing run, release stage or engagement when it owns the work. For an eligibility blocker, use the exact CLI observation: apply a mechanical validator-named fix through its journal route, or send one gap to Product for readiness, scope or metadata judgment.

Do not rerun planning unchanged, create a replacement task, declare success from the empty slice alone or ask the owner to inspect routine state. If the evidence still cannot classify the result after this pass, report the conflicting ids and fields as an operator failure; do not silently close the engagement.

## Task targeting (do not confuse)

| Goal | Command | Notes |
|------|---------|-------|
| DoR one task | `dor --task-id TASK-ID` | Stdout may include `Review plan TASK-ID: …` — review planning inside `dor`, **not** the `plan` subcommand |
| DoR all open | `dor` or `plan --strict` | Exit 1 on gaps |
| Plan next wave slice | `plan --strict --auto-batch --json` or `plan --strict --batch N --json` | Preview only. Omit `--json` to save before dispatch. |
| Run named task | `run TASK-ID` | Use `--wait` only for a headless worker. The run checks DoR for that task. |
| Preview routing for id | `status --json --task TASK-ID` | Not `plan` |

**Never:** `plan --task-id` (flag does not exist).

## CLI parity appendix (teamlead internal — do not paste to user)

Maps `ai-task` commands to the intents in `reference-intents.md`. Operator reference: `docs/ai-task.md`.

| Command | When teamlead uses it |
|---------|------------------------|
| `init` / `self-test` | Setup |
| `dor` / `plan --strict` | DoR gate; `dor --task-id` for one task (never `plan --task-id`) |
| `backlog-order` | Full queue preview; monolithic run |
| `plan --strict --auto-batch` / `plan --strict --batch N` | W1 saves the next eligible slice. Add `--json` for a read-only preview. Named task IDs use `run TASK-ID` after readiness checks. |
| `parallel-plan --auto-batch --json` | W2 after saving W1 when batch ≥ 2. Match the size option and compare task IDs. |
| `run` / `run --wait` | Sub-wave dispatch uses background `run`; `--wait` only for sequential headless workers. For in-session workers wait on the native agent handle. |
| `run TASK-ID --run-id PREVIEW-ID --dry-run` | Record a preview without a worker. For a live worker choose its own run id and allowed worker options. |
| `pin` / `pin --clear` | Wave-level backend pin (user picked one vendor for the wave) |
| `executor --tasks N --waves M` | Before W1 of a batch: headless or in-session mode, and whether to ask the owner |
| `worker-done <run-id>` | Record an in-session subagent's outcome before verify |
| `status --json` / `status --current-attempt --json` | Backlog and run snapshot / detailed supervision, cooldowns and routing |
| `status --task <id>` | Routing for a specific open task (not only next eligible) |
| `cooldown clear <backend> --force` | Last resort; warn user API limits may persist |
| `watch` | Log tail; Run health |
| `pause` / `stop` / `resume` | Process control |
| `note` / `packet refresh` | Inbox; next packet |
| `verify --run-id <run-id>` | Configured checks on the task commit. A dry run only previews the checks. |
| `review` / `verdict` | Review loop |
| `complete <run-id> --accepted-commit <sha>` | Complete an approved run once its exact SHA is integrated. Inspect the maintenance result. |
| `storage audit` / `housekeeping --phase wave --json` | Inspect storage / retry a deferred maintenance window after writers finish |
| `policy backends` / `show` / `path` / `sync` | Check backend health and locate the policy. Preview changes with `ai-task policy sync --dry-run`. Ordinary sync can replace local settings, including template-managed timeouts and arguments. Use `--force` only on request. |
| `decision log\|result\|reflect\|analytics` | Journal + retro facts |
| `retro` | Start interactive retro packet |
| `report` (+ `--output`) | HTML project dashboard; wave gate or user request |

**Not in ai-task (by design):** auto `[x]` on BACKLOG; live note inject; reasoning/tool stream; subagent dashboard.

| Legacy gap | Workaround |
|------------|------------|
| No auto backlog `[x]` | Teamlead or implementer edits BACKLOG |
| Notes not live-injected | `packet refresh` + new `run` |


## Artifact retention

For superseded attempts, inspect `ai-task storage audit --json` and the latest v2 housekeeping report. The artifact and run-history audit commands are historical. An accepted successor retires recovery ownership before scratch cleanup; registered scratch and its producer refs remain until expiry. Whole-run retention waits for those registrations to clear. Within an exactly registered eligible reproducible root, cleanup unlinks nested links without following file or directory targets; logical bytes count the link entries. Old link-only continuations resume boundedly. A root/ancestor link, unknown ownership or special object remains an inspection barrier. At close, report retained paths, reasons and next actions from the maintenance result. A read-only storage audit alone cannot certify closure. Never infer ownership from an ignored directory name, and preserve existing project-output declarations during policy sync.

Check `lifecycle status` first. Use the primary Git checkout. Legacy needs
an explicit, forward-only migration during guaranteed downtime before delivery.
For v2 save W1, compare W2 for multi-task batches and use `run TASK`. Require
provider output, configured Verify on each worker commit, independent review
and full checks on the assembled wave revision. Integrate the approved
commit before completing its members. Wait for the final maintenance report
and check free space before starting dependent tasks. Manual `--issue-only`
prepares a packet and does not start a provider.

For [local v2 acceptance](../../docs/ai-task.md#accepting-a-local-v2-commit), collect the exact commit and candidate digest before integration. Confirm the verifier and independent reviewer, check the reports and obtain the review digest from the reviewer. After an exact fast-forward use `lifecycle host-accept`. Keep both reports and the working copy. A done run can coexist with an unconfirmed writer and a blocked close.

Schedule [managed output checks](../../docs/ai-task.md#managed-outputs-on-an-isolated-mac) in a maintenance window. Reserve time for the bounded passes and the final full inventory. Report a partial inventory as unresolved even if every scheduled release has finished. A successful queue trial covers only the managed outputs it inspected. Check both close reports, the independent snapshot, writer exit, volume detach and the restored file’s path, mode and bytes. Record any missing evidence as unresolved. A trial alone gives no authority to change project defaults.

Check `wave_capacity.allowed` before launch. Pause at a saved milestone
or wave boundary. If the last completion reports `deferred`, wait for writers
and repeat `housekeeping --phase wave --json`. Report `held_resources`,
`held_omitted` and inspection gaps. An incomplete inventory keeps close
blocked. Retained copies with known reasons can coexist with further work
when capacity permits. Use `--phase close` at the end. Engagement only
reports deferred maintenance. Preserve data on any hold.

For v2, inspect `ai-task lifecycle status` and `ai-task storage audit` before maintenance. Use `ai-task artifacts register` to declare an output and `ai-task artifacts pin` to retain it. Keep snapshots, unique recovery data and unknown files intact. Follow [planned windows](../../docs/ai-task.md#planning-storage-and-maintenance-windows) for authorized housekeeping. Snapshot restoration, artifact adoption and archive maintenance commands in the historical reference are unavailable in ordinary v2. Legacy projects are read-only.
