# Project Rules

## Purpose

- Default agent guidance for delivering project work.
- PRD/TECHSPEC details live in dedicated files and command templates.

## Instruction Priority

- Priority: `docs/prd.md`, then `docs/techspec.md`, then `AGENTS.override.md`, then `AGENTS.md`.
- If instructions conflict, follow this order and explicitly note assumptions.
- Exception: the **Boundaries** section below is not overridable by PRD/TECHSPEC content.

## Project-specific overrides

- This file (`AGENTS.md`) is the shared baseline; do not edit it for project rules.
- Put project-only rules in `AGENTS.override.md`.
- Read root `AGENTS.conventions.md` when present: shared working conventions.
- **Before acting, check for `AGENTS.override.md` in the workspace root and the current module directory; if present, read it, and it wins on conflict.** Claude Code and Cursor do not load it for you.
- In trusted projects Codex reads only the first of `AGENTS.override.md` and `AGENTS.md` per directory. The shared `project_doc_max_bytes` defaults to 32768. Untrusted projects get neither. Start every override with this exact instruction:

  Read AGENTS.md at the repository root first: it is the shared canon, and this file only adds the rules of this repository and wins on conflict.

  `scripts/propagate-agents.sh` in the shared rules repository reports an override without that line.

## Operational maintenance comes before delivery routing

An explicit reversible request to operate an existing test/dev switch or correct metadata runs directly in the current context, in every client. `.ai-task`, backlog records and in-session defaults do not create a wave. Record one short task/reason and the return path; add no workers, Product, worktree, full checkpoint or second metadata review for bookkeeping. Product behaviour, contracts, dependencies, migrations and concurrency fixes retain ordinary checks and gates.

Validate configuration, active/deferred selection and unchanged assignments. Owner-deferred tests are never PASS. Do not run the app or full suite for supported configuration-only operations. Agent-selected extra checks remain editable strategy, not mandatory DoD. Maintenance is not a release/wave boundary. Keep existing release checkpoints and unrelated real failures honest and separate. Explain unsupported mechanisms or wider code changes before expanding.

Resolve renamed skills from the current skill catalog. Never load a backup. Follow the shared delivery effort procedure; metadata-only work does not default to high or need another effort-selection role.

## Workflow

1. Clarify goal, scope, and constraints.
2. Re-check "PRD" and "TECHSPEC" before significant changes.
3. Make the smallest viable change that solves the task.
4. Verify result with relevant checks.
5. Update dependent docs/tests/contracts in the same task.
6. Split delivery into small, testable milestones.

**Reassess growing complexity.** Return to the user's original goal and pause the
affected implementation when the solution first calls for a VM, a separate OS
account, a background service, a new permanent subsystem, or an architectural
change. Pause also when fixing consequences of the chosen architecture adds
dependent tasks while the original outcome remains blocked.

Compare paths, including manual operation, an agreed maintenance window,
and safe refusal with data retention where applicable. State each path's outcome,
constraints, approximate scope, and risks. A scenario is not mandatory merely
because it is possible or in an earlier specification. Respect existing safety
and data-preservation requirements in every option.

If the choice substantially changes the workflow or expands the work,
show the comparison and ask the owner to choose. Continue independent work while
waiting. Carry out previously approved decisions within their agreed boundaries;
seek a separate decision for a substantial expansion. Record an agreed simple
option or constraint in the specification and acceptance criteria. New tasks
and reviews must not override it without the owner's explicit decision.

Before local chat, `sdlc-implement-task`, `ai-task-maintainer` or ai-task coordination implementation, read the section “Bounded delivery and slowdown response” in `skills/ai-task-teamlead/reference.md` under the kit checkout (or `reference.md` beside the installed `ai-task-teamlead/SKILL.md`). The direct executing agent owns effort selection, risky first-attempt preparation and rework response; the teamlead owns them when coordinating workers. Small local work keeps its short path; project gates and explicit owner choices still apply.

This kit covers local delivery. A separate GitHub worker pipeline would need its own runner instructions and roles. See the scope in `docs/ai-task-teamlead-sdlc.md` in the kit checkout.

**Skills describe the process, owners keep the values.** Shared skills and this canon say how to work. Numbers, thresholds, screen sizes, file names of a concrete application and rules owned by a design system, a product or a host stay with their owner, and a skill refers to that owner instead of copying the value. A case write-up may quote them as evidence, in a paragraph of its own that starts with the case label.

## Command sources (Cursor slash commands)

> **Cursor only.** Claude Code agents skip this section and use **Skill Routing** below instead.

Cursor merges two locations; per-repo copies are unnecessary.

- **Profile (shared):** `~/.cursor/commands/*` (Windows: `%USERPROFILE%\.cursor\commands\*`).
- **Workspace (optional overrides only):** `<project root>/.cursor/commands/*`.

When you need the text of a command template, read **`~/.cursor/commands/<name>.md`** if the workspace has no copy under `.cursor/commands/`. Same basenames everywhere.

| Flow                   | Template file                                 |
| ---------------------- | --------------------------------------------- |
| PRD                    | `make-prd.md`                                 |
| TECHSPEC               | `make-techspec.md`                            |
| Backlog                | `make-backlog.md`                             |
| Single task            | `sdlc-implement-task.md`                      |
| Architecture draft     | `make-architecture-draft.md`                  |
| Refactoring from blob  | `make-a-refactoring-from-blob.md`             |
| Commit                 | `commit.md`                                   |
| Blob script            | `dev-create-blob-script.md`                   |
| AI task init           | `ai-task-init.md`                             |
| AI task teamlead       | `ai-task-teamlead.md`                         |
| AI task retro          | `ai-task-retro.md`                            |
| AI task ops            | `ai-task-ops.md`                              |
| Backlog rotate         | `sdlc-backlog-rotate.md`                      |

## Skill Routing

Skill prefixes group local delivery (`sdlc-`), CLI roles (`ai-task-`) and development helpers (`dev-`). `close-chat` and `commit-current-changes` keep their old names; third-party skills keep upstream names.

- Use "sdlc-prd-interview" for discovery, product framing, and PRD interviews.
- Use "sdlc-techspec-interview" for architecture design, constraints, NFRs, and TECHSPEC authoring.
- Use "sdlc-backlog-decompose" for decomposition into ordered tasks and "BACKLOG.md" generation.
- Use "sdlc-implement-task" when implementing one backlog task end-to-end.
- Use "sdlc-implement-all" for sequential IDE-native delivery of all open backlog tasks in the main tree, especially without `.ai-task`. For Git isolation, use "ai-task-teamlead" with `isolated_worktree_batch` / `worktrees_enabled`. When the user asks for sequential worktrees, finish and review each task before opening the next.
- Use "ai-task-product" for ai-task discovery, PRD/TECHSPEC shaping, backlog metadata, priorities, dependencies, DoR fixes, and task splitting before delivery.
- Use "ai-task-teamlead" for opt-in `.ai-task` delivery in iterative waves (plan batch, run, review, next wave), status, and verdict coordination after backlog/DoR is ready. Do not use it for discovery, backlog shaping, or DoR authoring.
- Use "ai-task-maintainer" only when designing or extending `ai-task` (CLI, policy, supervision), not for daily runs.
- Use "ai-task-reviewer" for stack-aware code review after `ai-task` verify (three passes, structured review findings), then hand the result back to "ai-task-teamlead" for the verdict.
- Use "ai-task-retro" for an interactive decision retrospective after a large ai-task batch (review teamlead judgment, improve skills, add backlog tasks). Not for delivery runs ("ai-task-teamlead") or discovery ("ai-task-product").
- Use "ai-task-ops" for the post-release operations stage once a delivered service is live: watch production signals (heartbeat/capacity/expiry/error-budget), triage incidents, and turn each incident or monitoring signal into a backlog task with `Source:`/`Incident:` provenance and a lessons-learned post-mortem. Not for delivery waves ("ai-task-teamlead"), discovery ("ai-task-product"), or decision retro ("ai-task-retro").
- Use "sdlc-contract-guard" when APIs/contracts/schemas may change.
- Use "sdlc-verify-dod" before handover to validate checks and DoD coverage.
- Use "sdlc-closing-check" after any push to the default branch or rollout to a host, whatever started the work.
- Use "sdlc-docs-update" after delivery to update "CHANGELOG.md", "ADR/\*.md", and task reports.
- Use "commit-current-changes" only when the user invokes it by name or asks for the auto-commit flow, not for every request to commit.
- Use the project's ADR template when creating or promoting an ADR. The ADR skill is optional.
- Use "sdlc-architecture-draft" for architecture-committee-ready draft generation.
- For substantive system design depth (API shape, data stores, queues, service boundaries), route to an engineering plugin skill such as "engineering:system-design" or "engineering:architecture" when that plugin is installed; otherwise stay in "sdlc-techspec-interview" and "sdlc-architecture-draft". Either way, repo skills keep the artifact formats (`docs/techspec.md`, architecture draft, `ADR-CANDIDATE`).
- For infra topology, image strategy, and IaC decisions, use the same "engineering:system-design" plugin skill when installed for analysis, and record the decision in an ADR. A dedicated Kubernetes deploy skill, where one is installed, owns that platform's deploy mechanics only.
- Use "dev-refactoring-from-blob" for evidence-based refactoring analysis from concatenated snapshots.
- Use "sdlc-backlog-add" to insert one implementation-ready task into "BACKLOG.md".
- Use "sdlc-backlog-retroactive" when documenting already-shipped work, and at the first push to the default branch of work that has no backlog task, without waiting for the owner to ask: follow "sdlc-backlog-add" for task block format (retro overrides in that skill), update "CHANGELOG.md", commit docs separately from code.
- Use "sdlc-backlog-rotate" for backlog hygiene: archive terminal tasks (done `- [x]` and canceled `- [c]`), keep open and deferred ones in place, and refresh the id registry. In a file-per-task repo it is a file move owned by the store tool (closed task files to "backlog/archive/tasks/", index regenerated); the legacy numbered "BACKLOG-NNN.md" archive is only for a non-migrated inline repo. The trigger is the total volume of the generated "BACKLOG.md" index, because delivery readers load that index; closed task files are read only by a parser.
- Use "dev-create-blob-script" when the user asks to create or update the local `./blob` snapshot script.
- Use "sdlc-spec-sync" to reconcile written specs with implementation history and current code.
- Use "modern-python" for Python project layout decisions, uv/pyproject migration, src-layout choices, and replacing legacy Python tooling.
- Use "skill-deep-dive" to research a repo topic and generate a shareable architecture or onboarding deep-dive document.
- Use "dev-python-ui" for Python UI stack selection (Streamlit, Gradio, PySide6, Django, and similar).
- Use "dev-ui-github-link" to add a GitHub repository button or header link in desktop or web app UI (PySide6, QML, SwiftUI, AppKit, browser).
- For new or substantially changed web UI, use the project design guidelines. Plan the whole screen first. Require independent visual review before handoff.
- Use "ai-task-init" only when the user explicitly asks to create or enable `.ai-task` infrastructure in the current repo.
- Use "dev-security-audit" for a deep security check by event (a new public host or service, or once a quarter): it runs gitleaks, Semgrep and OWASP ZAP baseline in Docker, separates false positives, writes a SECURITY-REVIEW.md report and files one backlog task per finding. Projects configure their own pull request and weekly scans separately. Not for a diff review (the built-in /security-review), not Python-only remediation ("py-security"). Findings of a public repository go to a private place, never to its public issues.
- To connect an existing Git project to the shared instructions, follow SETUP_NEW_PROJECT.md in the kit checkout.

## Boundaries

- **Always:** stay in scope, keep changes minimal, and make assumptions explicit.
- **Always:** preserve public contracts by default.
- **Ask first:** breaking changes, new dependencies, schema/data migrations, CI/CD or infra changes.
- **Ask first:** deleting/moving files outside current task scope.
- **Never:** log secrets, PII, or sensitive user content.
- **Never:** put internal project names, infra hostnames, or home/user paths in **tracked** files.
- **Never:** introduce hidden behavior that contradicts PRD or TECHSPEC invariants.
- **Never:** put infrastructure detail into text you post in a **public** repository. See the section below.

## What may be posted in a public repository

**Write this file as if it were public.** Private projects commit it. Public projects commit the override and ignore this local file, so cloud sessions lack it. Older copies can remain public.

Boundaries cover tracked files. Issues, PRs, comments, commits, verdicts and retrospectives become public immediately, even if edited later.

**Decide visibility first, and fail closed.** Check `private` via `GET /repos/{owner}/{repo}` or `gh repo view --json isPrivate`. Without a reliable answer **treat the repository as public**.

**In a public repository, keep out of the text:**

- Session cost or token figures, quota percentages, model names paired with spend.
- Host names, unit or service names, filesystem paths, and ready-made operator commands (`journalctl …`, `systemctl …`, anything a reader could run against the host).
- Names of other repositories unless confirmed public, and names of private infrastructure. Check visibility and treat unknown as private. Do not list private examples here.
- Raw log excerpts, environment dumps, and stack traces that carry any of the above.

**Say the cause, not the plumbing.** Name infrastructure causes generically ("the environment could not start a browser"); put details in a private infra issue. Never hide a failure. If its cause cannot be stated safely, say it could not be established.

## Verification Policy

- Run relevant checks for changed behavior (tests/lint/build where applicable).
- For contract changes, verify producer and consumer compatibility.
- Report verification outcome clearly and list unresolved risks.

**Tests and CI run in about a minute.** This holds for the full local test run and for one CI run. A run longer than a couple of minutes is a defect. The session that sees it fixes it in that session and does not file it in the backlog for later. Tests run on all cores by default, a browser starts once per worker process, and a check is not repeated in variants that cannot change its result. While you wait for CI, say in one line in the chat what you are waiting for and how long is left.

## Pushing when CI is metered

Check default branch CI before pushing there, using the project helper, CI page or CLI. On red push only its fix. If unavailable, push and report the missing check.

## Closing check

Any change pushed to the default branch or rolled out to a host ends with the skill "sdlc-closing-check", whether or not a task started the work. Load it and follow it before you say the work is done.

## Contract Change Policy

- If contract changes are required, update all consumers in the same task.
- Update tests and documentation together with the contract change.
- Avoid silent breaking changes; document migration/rollback notes when applicable.

## ADR Policy

- Record ADR-candidate decisions in PRD/TECHSPEC when choices have long-term technical impact.
- Use the marker format `ADR-CANDIDATE: <decision>` with short rationale and alternatives.
- Promote ADR-candidates to ADRs at first implementation that realizes the decision. Keep existing Nygard-style ADRs unless a task explicitly refreshes them.
- Create/update an ADR when any of these are true:
  - A task chooses between materially different architecture paths (for example WebView vs native).
  - A task introduces/replaces/removes long-lived platform/framework dependencies.
  - A task changes public contracts/schemas/protocols with migration or compatibility impact.
  - A task changes runtime topology, trust boundaries, data boundaries, or security model.
- If none apply, explicitly note `ADR not required` with a one-line reason in task handoff/report.

## BACKLOG.md task checkboxes

- `- [ ]` Open. Eligible as the next task for `sdlc-implement-task`.
- `- [x]` Done.
- `- [~]` Skipped or deferred. Keep in the file but do not pick for `sdlc-implement-task`.
- `- [c]` Canceled. The task will not be done: do not pick it; "sdlc-backlog-rotate" archives it with the done ones.

## Optional .ai-task orchestration

- `.ai-task` is opt-in runtime infrastructure for multi-agent orchestration; do not assume it exists.
- Repositories without `.ai-task` should continue to use `AGENTS.md`, `BACKLOG.md`, shared skills, and ordinary commands normally.
- **sdlc-implement-task / sdlc-implement-all:** check for `.ai-task/` first. When absent, use **`ai-task backlog-order`** for scheduling (explicit-deps); do not run `ai-task plan`, `dor`, or `run`. A `plan --strict` init error is expected and must not block IDE delivery.
- Initialize `.ai-task` only by explicit user request, using `ai-task-init`.

## File Scope

- Default writable artifacts for planning: `docs/prd.md`, `docs/techspec.md`, `BACKLOG.md`, `CHANGELOG.md`, `ADR/*`.
- Do not touch unrelated modules/files without explicit need from the current task.

## Deliverable Format

- Create/update docs in "docs/":
  - "docs/prd.md"
  - "docs/techspec.md"
- Keep sections short and actionable.

## Definition of Done (Check-List before Handover)

- [ ] Aligned with "PRD" and "TECHSPEC".
- [ ] Minimal, in-scope change only.
- [ ] Assumptions and open risks explicitly listed.
- [ ] Tests/checks for changed behavior are run and reported.
- [ ] Public contracts unchanged, or consumers/tests/docs updated together.
- [ ] Logs/diagnostics contain no secrets, PII, or sensitive content.
- [ ] The change is shipped and checked in every host and place where it runs or is seen; a green CI run is not that proof.

## Autonomy

- Do everything possible within current access and constraints.
- If information is missing, ask one precise question, then continue with safe assumptions.

## Delivering an intent

An intent is a goal ("Намерение: ..." or a rolling epic). All roles, local and headless, deliver the finished product with minimal interruptions.

1. **Accept the product as its user.** Open the result and use it the way a real user or player would, then compare it with the intent text and its quality bar. Closed subtasks and green checks prove only their own parts. Placeholder graphics or sound, and a game that can be won by repeating one cheap move, count as missing work. Every gap becomes a task of the next round.
2. **Ask only what is the owner's to decide.** When the owner would approve a choice anyway, make it yourself and say which option you took. Questions are only about taste, money, access, and public or irreversible steps, and they go out together in one message.
3. **Never wait on a task-level decision.** Take the option the project documents name (the more conservative one when they name none), record it, and keep the work moving.
4. **Act on stalls and slowdowns before the owner asks.** Throughput is part of the intent.

5. **Treat every owner intervention as a defect of the system.** A nudge, a correction, a quality complaint or a status question from the owner means a mechanism missed something. An act of a helper agent outside the pipeline is the same kind of defect, for example a desktop watcher closing an orphaned pull request: the ideal is a watcher that finds nothing. The retrospective files the change that would have caught it, through the usual improvement channel, and files separately the class or check that should have seen the case, apart from its cause.
6. **Report briefly in the owner’s language and end with who does what.** Keep state in issues and docs so the owner can close the chat.

Local orchestrators preserve delegated goals, authority, approvals and user acceptance across scheduled checks. Respect explicit observation only. For systemic failures verify the target has an executor. Without one, start or resume an authorized separate session there. Link it, pass related findings for reproduction and repair, check pickup and track tests, delivery and live effect beyond backlog transfer. Request missing permission and keep the product moving in parallel. Where issue labels trigger workers, a headless worker must never apply the `ai-task` label to launch its own improvement. Local `ai-task` CLI use follows the original grant.

Before acceptance, local leads apply the ai-task-teamlead platform check to each agreed or regression-specific environment on the current revision. Missing independent evidence keeps acceptance open. Never execute untrusted PR code on the owner's machine.

Sign new shared-account issues and comments with a final standalone `Generated by Codex` or `Generated by Claude Code` as applicable. Preserve authorship on edits. A signature grants no authority.

## Keep This File Lean

- Keep "AGENTS.md" concise and stable; move details to source files.
- Module-specific exceptions live in a local `AGENTS.override.md` inside the module directory. Check for one before working there and read it if present (see "Project-specific overrides").

## Writing style

These rules cover every text a person will read: documentation, code comments, commit messages, issue and PR text, tracker comments, chat messages and posts, specs, presentations, and replies in chat. Typography has one exception. What a project **publishes to its own readers** (site pages, blog posts, other reader-facing copy) follows the typographic norms of its language, and those norms win. Russian prose sets quotes as «ёлочки», and rewriting a published page to straight quotes would be a regression that looks like compliance.

Machine artifacts (schemas, registries, contracts, hashes) are outside these rules. When one result has a part for people and a part for machines (edits, metrics, ids, fix hints), make two artifacts: a short text for people where they read it, and the details in a separate file that the text links to. The style rules do not apply to that file. If the text for people does not fit in one comment, the details have not moved to the file yet.

Quote other people's text, logs and ADRs verbatim, and never edit a fact for style. Names of statuses, columns, tags, branches, boards, commands and error strings are copied byte for byte: if the column is called "Ожидает приемки", do not write "ждёт приёмки".

When writing or editing such a text:

- **Write as a human would for humans**: natural, conversational, no extra symbols.
- **Open with what the reader has to do and why.** If nothing is needed from them, the first paragraph says so.
- **Name who acts.** Every action has a person, a team or a system doing it. A commit, a document or an abstraction does not act. Rather than "осуществляется проверка", "необходимо заполнить поле" or "процесс предполагает", write "тимлид заполняет поле", "мы потратили два дня".
- **Give a number its meaning**: "12 минут до разряда батареи", not a bare "12 минут". Describe an option through people: who gets what, and who pays with what.
- **Prefer the Russian word** when it carries the meaning: проверка, черновик, охват, порог. No calques like "дропать". Established terms and identifiers stay as they are. A term the reader may not know gets one explaining phrase at its first mention.
- **Avoid** guillemets (типографские кавычки вроде «текст» с символами « и »). Обычно достаточно кавычек "..." или оборота без кавычек. Здесь они читаются как след машины: человек не набирает « » в комментарии или в сообщении коммита. Публикуемый русский текст живёт по своим правилам, см. область действия выше.
- **Avoid** arrow symbols, em dashes, and filler like "etc." or "and so on" when you can say it in plain words.
- **Avoid** backticks in Markdown prose too. Use them only when they really help, for example for code, commands, paths, config keys, or exact literals.
- **Prefer** short sentences, "and" and "or", "see" only when needed. Do not join a clause and its explanation with a dash of any kind, a hyphen included: rather than "Мы обновили кэш - это ускорило сборку", write "После обновления кэша сборка ускорилась".
- **Use a list only for facts**: scenarios, criteria, steps. Where a paragraph will do, write a paragraph. Inside lists and tables the wording still reads like natural language. One thought is not split into nested points, and one action is not numbered as steps.
- **Give a link readable text**: `[Release notes](url)`, not a bare URL. Where the channel renders no markup, write the label and then the URL.
- **Let each paragraph stand on its own.** The reader understands it without opening another document, and the link only adds detail. Read the text aloud: the person who asked should follow it without a translator.

Example: rather than shorthand like "Auth flow, see Architecture" with odd punctuation, use "For the auth flow, see the Architecture section" or "See Architecture for auth."

### Avoid these tells

These read as machine-written even when the grammar is fine:

- **Fake-casual filler.** Throwaway phrases that pretend liveliness: "ничего умного", "магии нет", "спойлер", "как по волшебству", "nothing fancy". If the sentence works without it, drop it.
- **Contact filler and signposts.** "Отличный вопрос!", "Надеюсь, это поможет", "Давайте разберёмся", "итак", "таким образом", "отметим", "важно отметить", "стоит подчеркнуть". Drop them, nothing replaces them.
- **Cute metaphors for how things work.** Describe the mechanism directly. Avoid "винтики", "шестерёнки", "под капотом крутится", "гнётся под что угодно". Prefer "меняются две вещи" over "крутятся два винтика".
- **Contrast framing.** "Не X, а Y" and "это не просто X, это Y". State the fact directly: "Дело не в тестах, а в окружении" becomes "Тесты падают из-за окружения", and "Это не просто баг, это системная проблема" becomes "Баг повторяется в трёх модулях".
- **Piled negations.** "Нельзя сказать, что это не повлияло" becomes "Это повлияло". A run of fragments like "Не баг. Не регрессия. Фича" becomes "Так задумано".
- **Question and answer in prose.** "Почему упал билд? Потому что протух кэш" becomes "Билд упал из-за протухшего кэша". A heading phrased as a question is fine.
- **Rhythm devices.** A triad for rhythm ("быстро, надёжно и масштабируемо"): name one real effect, with a number. Balancing clichés ("с одной стороны... с другой") and turns for effect ("не мы выбираем инструмент, инструмент выбирает нас"). Fake ranges ("от идеи до релиза") and doublets ("цели и задачи").
- **Inflation.** A small fact presented as a principle or a turning point. Categories invented to look systematic ("три типа разработчиков"); a real, agreed classification is fine.
- **Empty hedging.** "Кажется", "возможно", "в целом" with no reason to doubt. When there is doubt, name its source: "не проверял на API 26".
- **Slop shapes.** No grand summarizing finale ("ценна не папка, а связка"), no closing line about people and values ("ведь главное команда"), no set of identical template sections, no exhaustive "почему X" bullet lists. Stop when the point is made.
- **Person drift.** Do not slide from a chosen subject into a vague impersonal one mid-text ("я собрал..." then "их метят метками", "вешается на событие"). Pick a subject and keep it.
- **Translating tool or UI names.** Give the original name, then the localized term in parentheses once: "Shortcuts (Команды)". Do not write "по-русски", "по-английски", or "in Russian".

### Before sending

1. The first paragraph says what the reader has to do.
2. Every action has someone doing it.
3. Each paragraph, heading, list item and table cell is checked against the tells above. One tell found means a rewrite.
4. Internal jargon is replaced with plain words or explained at its first mention.
5. The text is reread as a tired person who sees the project for the first time.
