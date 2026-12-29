# ai-task verify — configurable gates

Deterministic checks (lint, tests, build) run **before** AI code review.

**Each stack has its own commands.** Ruff/pytest only under `python-*`. JS/TS use `node-*` (npm/pnpm/yarn scripts you define). .NET uses `dotnet` CLI. Go uses `go vet` / `go test`. Nothing assumes one linter for all repos.

After the managed v2 worker finishes, confirm the task commit, run `ai-task verify --run-id RUN` and inspect the configured receipt before independent review.

## Three levels of choice

| Level | Where | Example |
|-------|-------|---------|
| **Repo** | `.ai-task/policies/default.toml` → `default_profile` | `default_profile = "node-full"` |
| **Task** | Task card or legacy `BACKLOG.md` block | `Verify: dotnet-full` |
| **Run** | CLI | `ai-task verify --run-id … --profile node-quick` |

Resolution: **CLI `--profile`** → saved run profile → task **`Verify:`** → automatic `web-e2e` when applicable → policy **`default_profile`**.

## Stack profiles (shipped in `default.toml`)

| Profile | Stack | Commands (edit per repo) |
|---------|-------|---------------------------|
| `python-full` | Python | `ruff check .`, `pytest -q` |
| `python-quick` | Python | `bash scripts/lint.sh` when present; otherwise installed `ruff check .` |
| `node-full` | JS/TS | `npm run lint`, `npm test` |
| `node-quick` | JS/TS | `npm run lint` |
| `dotnet-full` | .NET (C#, F#, VB) | `dotnet build --no-restore`, `dotnet test --no-build` |
| `dotnet-quick` | .NET | `dotnet build --no-restore` |
| `go-full` | Go | `go vet ./...`, `go test ./...` |
| `go-quick` | Go | `go vet ./...` |
| `web-e2e` | Web/UI (Playwright) | `npx playwright test` (edit per repo) |
| `web-e2e-quick` | Web/UI smoke | `npm run test:e2e` (when defined) |
| `docker-build` | Containers | `docker build -q .` (hadolint as commented opt-in) |
| `compose-config` | Containers | `docker compose config -q` |
| `terraform-validate` | IaC | `terraform fmt -check`, `terraform validate` (module dir) |
| `helm-lint` | Helm | `helm lint .` (chart dir; kube-score as commented opt-in) |
| `full` / `quick` | Python aliases | Same as `python-full` / `python-quick` |
| `none` | Opt-out | `[]` runs no checks and provides no receipt for managed v2 approval. |

On macOS and Linux, `python-quick` and its `quick` alias delegate to the project's `scripts/lint.sh` when it exists. In this repository that script reads `requirements-lint.txt`, accepts a matching installed ruff and otherwise uses the pinned version through uvx, offline first. A script failure fails verification; the profile does not retry with another ruff version. Repositories without that script use their installed ruff and receive an explicit missing-tool error when it is unavailable. They can add a lint script to enforce their own pin. Policies generated on Windows keep the native `ruff check .` recipe; configure an equivalent pinned runner there when needed. When moving a policy between platforms, update its commands for the destination shell.

To adopt the updated template in an existing policy, remove `commands` from both `[verify.profiles.python-quick]` and `[verify.profiles.quick]`, then run `ai-task policy sync`. Sync preserves existing command lists, including the former `ruff check .` recipe, until the operator chooses to replace them.

### Auto `web-e2e` from Task Context

When a backlog block has **no** `Verify:` line, `ai-task verify` may select **`web-e2e`** if Task Context text matches UI keywords (web, frontend, playwright, streamlit, gradio, dashboard, etc.). Resolution is recorded in `verify-report.md` as `Resolution: task_context`. Override with an explicit `Verify:` line or `--profile`.

Packets for UI tasks instruct implementers to load **`playwright-skill`** (profile-level; see `SETUP.md`).

### Smoke-first convention (`web-e2e`)

For web apps that accept user-supplied data, a **smoke test** (open app → wait 2 s → assert zero console errors, no crash UI) must be the **first** test executed. Name it `smoke.test.ts` or `00_smoke.test.ts` so it runs before feature tests alphabetically. If no smoke test exists and the task touches state initialisation or data loading, teamlead should flag this as a review gap during W4. For the idle-state principle and anti-patterns, start with “1. Idle state” in `docs/stability-testing.md` in the kit checkout.

**TypeScript and JavaScript** share **`node-*`** profiles: one `package.json`, scripts like `lint`, `test`, `typecheck` (you wire `eslint`, `tsc`, `vitest`, `jest` there).

Add more names freely (`node-ci`, `rust-full`, `java-maven`, …). Commands run in the run cwd (repo root or worktree).

### Pipefail contract (pipes in profile commands)

Commands execute through bash/zsh with **`-o pipefail`**: if any stage of a pipe **written in the profile command itself** fails, the step fails with that stage's exit code. `npm run build 2>&1 | tail -5` fails when the build fails — tail's exit 0 cannot mask it (previously `sh -c` returned only the last stage's code and reported a false PASS).

**Nested-shell caveat.** Pipefail does **not** propagate into a nested shell: `bash -c 'cd web && npm run build 2>&1 | tail -5'` starts an inner shell *without* pipefail, the pipe lives there, and tail's exit code wins again — empirically `bash -o pipefail -c "bash -c 'false 2>&1 | tail -5'"` exits 0 while the flat form exits 1. `policy sync` preserves local profiles, so a repo that vendored a nested-wrapper profile keeps the hole until the profile is edited. Convention: keep profile commands **flat** — `cd web && npm run build 2>&1 | tail -5`, not `bash -c '…'`. If a wrapper is unavoidable, start the inner command with `set -o pipefail;`. `ai-task verify` warns when a profile command nests a pipe inside `bash -c` / `sh -c` / `zsh -c` (names the profile and the inner command, suggests de-nesting); set `nested_shell_pipe = "fail"` under `[verify]` to refuse to run such profiles instead of warning.

Shipped profile templates are flat and pipe-free. On hosts without bash/zsh (Windows `cmd.exe`) there is no pipefail equivalent — keep profile commands pipe-free there.

**The same hazard inside `worker-check`.** Worker checks are arbitrary argv, not profile commands, so the pipefail runner does not reach them: `worker-check <run> unit -- sh -c '<check> | tail'` reports tail's status, not the check's. For a bounded preview, use the packet command with `--tail <N>` after a fresh check ID and before `--`. Retain the primary checkout path after `--repo` and any `--workspace-receipt` flag from the packet. This preserves the producer status and full log. A project opting into diagnostics sets `worker_check_pipe = "warn"` or `"fail"` under `[verify]` — a separate knob from `nested_shell_pipe`: it flags only the known `-c`-wrapped test-to-tail shape and does not certify arbitrary shell syntax. It inspects argv[0] only — a bare or path-qualified `sh`/`bash`/`zsh`; launcher argv is never scanned past argv[0]. The proven form is exactly `shell -c SCRIPT` — the literal `-c`, no other option or operand — whose script is two flat literal stages `PRODUCER |` terminal `tail`/`head` joined by a single `|`. Anything else touching a shell or launcher is reported as visibly unclassified and still runs: shell options, launcher prefixes, `|&`, extra stages, redirections, backgrounding, glob/expansion characters, option-like script operands, `set` directives at any level, compound commands, subshells, `exit`/`$PIPESTATUS` forms, quoting, escapes, comments, assignments, reserved control words, state-changing stage words and whitespace other than space/TAB and quoted nested wrappers — never certified safe, and `"fail"` refuses the proven unsafe shape only. On a plain `sh` without pipefail the saved-status form `cmd > log 2>&1; s=$?; tail -n <N> log; exit $s` works and is never flagged. Every finished check states `output_retained` explicitly and a captured
receipt binds the worktree revision it tested (`candidate_sha`,
`candidate_dirty`) together with the checkout the command ran in
(`execution_cwd`); drift during the check is recorded, and ordinary retention
of the run keeps the compact attribution while marking the raw log's expiry
(`output_expired`) instead of claiming retained output. A RED-before/GREEN-after repair claim is reproducible
only when both sides ran with `--tail` under their own check ids, so the raw
RED output and the tested baseline/repaired revisions stay bound to the
receipts; a receipt without retained output is not a reproducible RED claim,
and absent output alone never implies a check did not run.
For `worker-check` examples, open the kit checkout and see “Independent review and timing through the accepted commit” in `docs/ai-task.md`.

The `--tail` preview is limited to the final 64 KiB and the requested line count. The full binary log remains available at the receipt path. A finished check ID replays its receipt. If that ID has started and has no terminal receipt, inspect the existing check and use a fresh ID for an intentional retry.

### Reuse an opted-in worker check

Add `worker_check = true` in an existing `[verify.profiles.<name>.reuse]` table for one deterministic external command. Keep the complete sources, tests, dependencies, executable tools and runner digest declaration. The opted-in command uses direct argv in both worker-check and Verify. A shell expression, pipeline or ambiguous executable is outside this option.

Use the same non-interactive command with the ordinary packet wrapper `ai-task --repo /path/to/project worker-check <run-id> <check-id> -- <command> [args...]`. Use the primary checkout path. Detached Codex workers keep their packet’s `--workspace-receipt` mode, whose advisory records cannot substitute for Verify. A terminal session with `--tail` captures the command output. An admitted worker check and the matching Verify command both receive empty stdin. Profiles with `required_inputs` also need the recorded run selection and the same effective selection environment. The wrapper records the input fingerprint only when the command succeeds and the inputs match before and after. Configured Verify checks the latest matching receipt from that run, including its checkout, command, exact declared inputs, tool content, platform and effective environment digest. The report identifies the reused check and its original tested revision. All other Verify steps still execute. An old, changed, incomplete or failed receipt makes Verify run the real command. Raw environment values stay out of the receipt. Profiles without this option keep their previous execution behavior.

Only opt in when the declared inputs cover the command and its prepared runner. Live network, mutable inputs beyond the declaration and commands whose outputs other steps need require fresh execution. Native or mutable tool artifacts need their own reliable input proof.

### Per-repo setup

On **`ai-task init`**, the CLI sets `default_profile` from repo markers:

| Detected | `default_profile` |
|----------|-------------------|
| `package.json` only | `node-full` (JS/TS and frontend tooling) |
| `go.mod` only | `go-full` |
| `pyproject.toml` / `requirements.txt` / `ruff.toml` only | `python-full` |
| `.sln` / `.csproj` only | `dotnet-full` |
| Several stacks | `none` (set `Verify:` per task or edit policy) |
| Nothing obvious | `none` (you configure commands) |

You can override anytime in `default.toml`.

```toml
# Frontend monorepo
default_profile = "node-full"

# .NET service
default_profile = "dotnet-full"

# Python library
default_profile = "python-full"
```

Tune command strings to match **your** `package.json` scripts and solution layout.

### Explicit runtime preparation in the run worktree

On macOS, ordinary v2 workers can register reproducible checkout outputs. In the kit checkout, see “Registering pnpm and Verify outputs on macOS” in `docs/ai-task.md`.
The Git hook owns the frozen installation before Verify. A fresh successful
Verify can register builds only if the declared directories were absent at
the start. Reusing checks or finding an existing build gives no such receipt.

A profile may declare `prepare_commands = ["python tools/prepare_native.py --offline"]` alongside `commands`. The recipe is project-owned: the example names a script the consuming project must supply, not a bundled installer. Preparation runs fresh, in order, in the exact resolved `--run-id` cwd before the expensive commands. Its first failure stops remaining preparation and all profile checks, writes a failed Verify report with `Phase: preparation` and prevents review eligibility. Dry-run prints preparation without executing it. Existing profiles without this key retain their behavior; `policy sync` preserves the local list.

Use bounded, noninteractive recipes that validate or prepare the project's pinned installed runtime and metadata. Do not resolve a native package entry point that silently downloads missing binaries, borrow an unvalidated runtime from another checkout or infer readiness from a binary name on PATH. Check the actual executable in the run worktree and report missing prerequisites early. The CLI supplies no installer, credentials, dependency versions or runtime paths. Preparation commands use the existing Verify shell/pipefail runner, so their recipe must own its process deadline and cleanup just like other Verify commands.

Preparation is always fresh even with `--reuse-from`. Its command list participates in the reusable input proof; source, dependency, tool, environment and runner inputs still require complete declarations. External/native state remains ineligible under the existing reuse rules. A successful preparation is not a substitute for the real native gate.

### Persist a required test selection and preparation mode

Add a `required_inputs` table to an existing Verify profile when its recipes need an explicit test selection and preparation mode.

```toml
[verify.profiles.desktop.required_inputs]
test_paths = ["tests/ui/test_startup.py", "tests/ui/test_settings.py"]
preparation_modes = ["offline", "installed"]
```

The project owns the eligible paths, modes and commands. Use normalized repository-relative paths that resolve to files or directories inside the run checkout and mode names made of letters, digits, underscores or hyphens. On a run's first Verify, select one or more paths with repeatable `--select-test` flags and give the preparation mode.

```bash
ai-task verify --run-id <run-id> --profile desktop --select-test tests/ui/test_startup.py --preparation-mode offline
ai-task verify --run-id <run-id>
```

Verify validates the inputs and records them against the run, profile and declaration before preparation begins. A later process can replay the saved selection with just the run ID. Preparation and check recipes receive the paths as a JSON array in `AI_TASK_VERIFY_TEST_PATHS` and the mode in `AI_TASK_VERIFY_PREPARATION_MODE`. Verify sets these two variables for the recipe processes and records only the validated inputs and their binding. Dry-run shows the resolved inputs and origin without saving the selection or running the recipes. The Verify report records whether the inputs came from the command line or the saved run.

Verify refuses missing inputs, paths outside the allowed selection or checkout, and mismatched run/profile declarations before running preparation or checks. To change a saved selection or use a changed declaration, supply the full selection and mode with `--replace-inputs`. Verify invalidates earlier reusable proofs for that task and profile and executes fresh. Reuse compares the resolved inputs and the selected files as well as the profile's usual proof inputs. Profiles without `required_inputs` continue to use their configured recipes directly. Worker-check requirements and full-wave checkpoints keep their own inputs and evidence.

### Your profile commands and `policy sync`

A repository may keep a shipped profile name and give it its own commands, for example `node-quick` with pnpm instead of npm and with tests added. `ai-task policy sync` treats `commands` of a profile as one value, not a set of items: order and composition are what the profile means. When your list differs from the bundled one, sync leaves it as is, appends nothing and lists it under "Local differs from bundled (kept as-is, not synced)" with the note "recipe list: local override kept whole". `--force` does not replace it either and lists it under "Kept on force sync". The same rule covers backend argv lists (`backends.<name>.args` and `extra_args`), except `backends.claude.args`, which the template still sets on purpose.

To take the bundled commands for a profile, delete its `commands` key or the whole `[verify.profiles.<name>]` table and run `ai-task policy sync`: a missing key is added from the template. A profile name the template does not ship is never touched.

### Mixed-stack backlog

One repo, several stacks: set **`Verify:` per task** (required when default is wrong for that task):

```md
- [ ] WEB-001 Add API client
Verify: node-full
Task DOD
…

- [ ] SVC-002 Fix billing endpoint
Verify: dotnet-full
Task DOD
…
```

### Composite profile (mixed python+node)

For a repo where most tasks touch both stacks, define one profile that chains both checks. The shipped template carries a commented `fullstack-example` block — uncomment and edit:

```toml
[verify.profiles.fullstack-example]
description = "Composite: python backend lint + node frontend lint"
commands = ["ruff check .", "cd web && npm run lint"]
```

Then `default_profile = "fullstack-example"`. Per-task `Verify:` remains the precise override — a python-only task can still declare `Verify: python-quick` and skip the frontend commands.

## Recommended settings for a Python repository

| Setting | Value |
|---------|--------|
| `require_before_review` | **`true`** |
| `allow_skip` | **`false`** |
| Python tasks | `Verify: python-full` or policy `default_profile = "python-full"` |

**Ruff is not universal.** Init on a Node repo sets `node-full`; on .NET sets `dotnet-full`; mixed repos get `none` until you configure.

## Teamlead

1. Once the worker finishes and its changes are committed, run **`ai-task verify --run-id <id>`** with the resolved profile.
2. If the repo has multiple stacks, infer or ask once:
   - `package.json` at root → suggest `node-*`
   - `*.sln` / `*.csproj` → suggest `dotnet-*`
   - `pyproject.toml` / `ruff` → suggest `python-*`
3. Map user phrases: «полный прогон фронта» → `node-full`, «собери .NET» → `dotnet-quick`, etc.
4. Verify failed + `require_before_review` → verdict **rework**, not approve. **No `--skip`** when `allow_skip = false`.

## Product / DoR

Validate `Verify:` against the repository’s policy before handoff. For managed v2 delivery, select a profile with relevant checks even if init chose `none` as the default.

## Commands

```bash
ai-task verify --run-id <run-id>
ai-task verify --task-id TASK-001 --dry-run
ai-task verify --run-id <run-id> --profile dotnet-full
```

### Check the receipt before v2 approval

For each managed run, including wave members, choose a profile with relevant
verification commands. With `Verify: none`, an empty custom profile or only
`prepare_commands`, the CLI warns that the profile provides no receipt for
v2 approval. A successful invocation can still return 0 and save
`verify_status: passed` for compatibility with the review packet check.
The report includes the warning. A dry run only previews the profile.

If you see this warning, stop before approval. Replace `PROFILE` with a
configured profile that checks the task. Override the saved run profile
explicitly and verify the same clean commit.

```sh
ai-task verify --run-id RUN --profile PROFILE
ai-task verify-receipt --run-id RUN --json --schema-version 2
```

Check for `status` equal to `passed` and match `revision` to the candidate SHA.
An unavailable receipt can also return exit code 0. Refresh the packet and
obtain independent review of the verified commit before approval.

For the review and approval steps, open the kit checkout and see “Typical flow” in `docs/ai-task-teamlead-sdlc.md`.

## Read a configured Verify receipt

```bash
ai-task verify-receipt --run-id RUN_ID --json
```

A passing receipt has `schema_version: 1`, `status: "passed"`, `run_id`, `task_id`, `profile`, `revision` and `tree`. The last two fields are the full Git commit and tree IDs. Compare them and the profile with the checkout and gate expected by the consumer. The command prints a single JSON object and exits successfully when the receipt is unavailable as well. That response has `schema_version: 1`, `status: "unavailable"` and the run ID if it has a supported identifier shape.

Configured Verify records this receipt after its nonempty checks pass in one registered checkout that Git reports clean before and after the checks. The receipt is bound to the existing Verify report and is available while that report and the current clean checkout still match the recorded run and candidate. The observation includes staged, unstaged and unignored untracked changes. Index flags that hide edits, active external Git filters and populated submodules make the observation unavailable. Gitlink entries for absent or empty submodule checkouts are covered by the parent tree. Ignored files and other runtime inputs are outside this Git identity. Configured preparation and opted-in check reuse keep their usual rules.

Older runs with only a status label, missing or changed checkouts or reports, and superseded or retired runs return `unavailable`. Starting a new configured Verify for the same run withdraws its earlier receipt, including when a rerun is interrupted, skipped or disabled. A non-dry skip or disabled call takes the same per-run lock as Verify and returns busy if the lock is held. The lock file can remain in the run directory even when there is no receipt. Empty profiles can still pass the legacy Verify gate. A dry run leaves an existing receipt available. Reading the receipt runs only local Git inspection and does not execute Verify recipes, probe providers, change run state, or reveal checkout paths or report contents.

### Match the policy and individual steps

```bash
ai-task verify-receipt --run-id RUN_ID --json --schema-version 2
```

A passing version 2 receipt includes the same run, task, profile, revision and tree fields, plus `policy`, `policy_sha256`, `recipe_sha256`, `inputs_sha256` and `steps`. `policy` identifies the selected policy, including an explicit Verify `--policy` override. `policy_sha256` hashes the exact TOML bytes Verify parsed. The passive reader checks those bytes against the current local file of that name and checks that the original Verify report covers the captured recipe evidence. A legacy receipt without captured recipe evidence or a changed, missing or unreadable policy returns `schema_version: 2` and `status: "unavailable"`, with the same run ID rule as version 1. Calling without `--schema-version` keeps the exact version 1 contract.

`steps` contains the preparation commands in order, followed by the verification commands in order. Each object has `phase` (`preparation` or `verification`), `command_sha256` and `outcome` (`fresh` or `validated_reuse`). `fresh` means the step completed successfully during this invocation. `validated_reuse` means Verify admitted an existing passing worker check or prior Verify step through its input-proof rules. A preparation step always completes fresh. Compare the selected policy, recipe, candidate and declared inputs before relying on an individual step. If a check must execute in this invocation, require `fresh` for its step.

When Verify reuses an earlier configured check, version 2 depends on that check's original passing report. A permitted skip, disabling Verify, or another event that withdraws the origin's proof makes the dependent version 2 receipt unavailable. The same applies if the original report is missing or its bytes differ. The reader checks only the direct origin recorded in the target report.

`required_inputs` contributes the effective ordered test selection and preparation mode. Where recipes also read inherited environment values, list the supported non-secret values in the profile. A listed variable may be unset. Use `[]` for a variable that must be unset.

```toml
[verify.profiles.desktop.receipt_inputs.environment]
DESKTOP_CHECK_MODE = ["packaged", "source"]
DESKTOP_TEST_OVERRIDE = []
```

Verify observes declared values with its own selection overrides applied. A present value outside the allowlist or an unsupported declaration makes version 2 unavailable. Configured Verify and version 1 keep their prior behavior. For a step reused from a previous Verify run, that reuse proof must cover every environment name declared for the receipt. Each policy may be up to 4 MiB for version 2. A recipe may have up to 64 combined steps and its test selection up to 64 paths. A profile may list up to 16 environment names, each with up to 16 distinct values of at most 1024 characters. Names follow `[A-Z_][A-Z0-9_]{0,63}`. Declare only non-secret inputs. The receipt covers the declared modes and the tracked Git candidate. Other external state remains outside this proof. Reading the receipt does not compare the reader's environment or run a command to reconstruct inputs.

All SHA-256 digests are 64 lowercase hexadecimal characters. For the JSON forms below, hash UTF-8 bytes with compact JSON encoding, no trailing newline, and non-ASCII characters written as UTF-8. `command_sha256` hashes the UTF-8 command after Verify trims outer whitespace. `recipe_sha256` hashes `["ai-task.verify-recipe.v2", [[phase, command_sha256], ...]]`. `inputs_sha256` is `null` when the profile declares no effective inputs. Otherwise it hashes `["ai-task.verify-inputs.v2", selection, environment]`. `selection` is `[ordered_test_paths, preparation_mode]` for `required_inputs` and `null` otherwise. `environment` is an array of `[name, value]` pairs sorted by name, empty when there is no environment declaration. An unset value is JSON `null`. The receipt publishes only the digests and bounded identifiers. It contains no command strings, raw values or logs.

For example, `true` as preparation followed by `printf ok` and `printf done` as verification gives recipe digest `d607f7f5d8278b1845632ce6abbd71960fd285664d91201e6fabc0e2e69efef5`. A selection of `tests/first.py` in `offline` mode with no environment declaration gives input digest `bfb28b2902f15abd7b1fa66fc1f6a043abbe4299a4dab5bc3c4e6b2b1451ba19`.

## Require a candidate before running Verify

Use the opt-in `verify --run-id RUN_ID --profile PROFILE --expect-candidate JSON` when the caller already knows the approved candidate. Pass `task_id`, `revision`, `tree`, `policy_sha256` and `inputs_sha256` in the JSON object. Pass `recipe_sha256` to also pin the ordered preparation and verification recipe. Use the same digest encodings as the version 2 receipt. Supply normal Verify selection flags when the selected profile declares required inputs. A candidate with no declared inputs uses JSON `null`. The run must have reached worker handoff and still own its registered linked worktree.

Verify checks the expected candidate, policy and effective inputs under the per-run lock before preparation. An initial refusal preserves any existing receipt. A valid invocation withdraws the previous pass and runs fresh commands. It checks the observed checkout, run, policy and inputs before each command and when publishing success. A changed run or candidate prevents publication of a passing receipt. A concurrent call is rejected by the same run lock. A new accepted call runs fresh after the prior invocation has finished.

The trusted caller can provide `--command-runner JSON` with an argv prefix of at most 32 nonempty strings. The first entry must be an absolute executable. Verify appends the configured command as one argument and launches the prefix without a host shell. This applies to every preparation and verification command. The prefix is available only with `--expect-candidate`. The runner must execute in the corresponding working directory with the approved inputs and preserve command exit codes, including a failed stage of a shell pipeline. Verify continues to manage the host run state and receipt. The receipt describes the configured commands and their outcomes. Isolation, snapshot correspondence and the runner's lifecycle belong to the trusted caller.

For an independently approved check, add `--auxiliary --auxiliary-token UUID` to guarded Verify, using a distinct UUID for the approved attempt. Each run keeps its latest auxiliary result and selection in a separate record with its own `verify-auxiliary-report.md`. Admission withdraws the previous auxiliary pass. Neither admission nor completion consumes the ordinary Verify status, report or review eligibility. Wave gates use ordinary Verify. Read the separate proof with `verify-receipt --run-id RUN_ID --auxiliary --auxiliary-token UUID --schema-version 2`. A token that differs from the recorded attempt returns unavailable. Both result types share the per-run execution lock and the exact checkout checks.

## Reusing an expensive check after a repair

A repository can declare one expensive, deterministic command in a profile. The command must only check its inputs. If another step needs artifacts it creates, or its result depends on a live service, mutable tool installation, clock, checkout location or revision metadata, run it fresh. The teamlead still runs the configured profile for every attempt.

```toml
[verify.profiles.fullstack]
commands = ["offline-test backend", "frontend-check"]

[verify.profiles.fullstack.reuse]
command = "offline-test backend"
complete = true
external_state = false
mandatory_fresh = false
sources = ["backend/src", "backend/test-config.toml"]
tests = ["backend/tests", "backend/fixtures"]
dependencies = ["backend/deps.lock", "backend/vendor"]
tools = ["offline-test"]
environment = ["TEST_LOCALE"]
runner_digest_env = "VERIFY_IMAGE_DIGEST"
```

List repository-relative files or whole directories for all three path groups, including scripts, configuration, fixtures and resolved dependencies. A lockfile suffices only when the actual dependencies come from the pinned runner or other declared inputs. List each relevant executable on PATH and all environment variables that affect the command. Use an explicit empty environment list when there are none. With `runner_digest_env`, the execution environment supplies the actual immutable runtime identity, such as an image manifest digest in `sha256:<64 lowercase hex digits>` form. Set `complete = true` only when these declarations and the runner identity cover every input to the command.

For inputs that must be measured live, use `runner_digest_argv` in place of `runner_digest_env`. For example, `runner_digest_argv = ["node", "tools/verify-inputs.mjs"]` can invoke a project-owned read-only helper that measures the Git index and the actual prepared dependencies. Use a plain executable name on an absolute PATH and supply its arguments as separate strings. Declare the helper and its dependencies with the other proof inputs.

On supported POSIX hosts, Verify and worker-check invoke the trusted helper directly in the run checkout with the effective check environment and empty stdin. It must exit successfully and produce one exact `sha256:<64 lowercase hex digits>` value, with an optional final newline, within five seconds. The proof binds the digest to the configured argv and executable content. Verify reobserves the inputs and checks that the original receipt is still current before reusing a result. A missing executable, invalid or changed result, timeout, unsupported host, or unconfirmed probe cleanup causes fresh execution. The CLI discards probe diagnostics and keeps only the accepted digest and producer hashes.

1. Run `ai-task verify --run-id FIRST` in the pinned environment on a stable checkout. A passing profile records the check's actual Git HEAD and input proof in its usual `verify-report.md`. Directory hashes cover names, modes and file contents recursively, including ignored and untracked files. The proof includes the command list, platform, shell, tools and a digest of environment values.
2. On a repair of the same task, use `ai-task verify --run-id RETRY --reuse-from FIRST`. An exact proof match reuses that one result. Every other command runs in its configured order. The new report identifies the original execution, its revision, the retry's revision and their common proof. A later retry may name the preceding retry while the original evidence remains intact.
3. Omit `--reuse-from` to decline cross-run reuse. Set `mandatory_fresh = true` for a profile which must also decline automatic worker reuse. Set `external_state = true` for external checks. An incomplete declaration, missing or changed input, symlink, unsupported shell, shell startup hook, missing runner identity, failed verification or missing original report takes the normal execution path. A failure on a run invalidates earlier receipts for that task and profile. Fresh checks whose inputs change during execution cannot supply a reusable receipt.

Existing policies and reports need no migration. Remove the `reuse` table to disable proof collection. Verify, independent review, verdict and release continue through their usual entry points.

## Worker-local checks and the optional `[worker_check]` declaration

Verify profiles are the real gate; `worker-check` only records what a worker ran locally. A project may declare its local check selection in `.ai-task/policies/default.toml` so every worker packet names the same boundaries:

```toml
[worker_check]
selection = "task-scoped checks named in the task plan"
preparation = "run inside the run worktree"
addressed = [[".venv/bin/python", "-m", "pytest", "tests/test_a.py"]]
allowed_broad = [[".venv/bin/python", "-m", "pytest", "tests", "-q"]]
known_broad = [[".venv/bin/python", "-m", "pytest"], ["pytest"]]
on_unauthorized_broad = "warn"
```

Each list is an argv prefix matched against the command after `worker-check <run-id> <check-id> --`. The record gets `addressed`, `allowed_broad`, `unauthorized_broad` or `unclassified`, and the same class lands in the delivery report together with a normalized snapshot of the declaration the check ran under. The wrapper applies the policy selected at dispatch unless the invocation names another policy with `--policy`. The packet block keeps the required selection, the preparation and the permitted shapes visibly distinct: the shape lists are an allowlist the wrapper matches against, not a checklist the worker must exhaust, and with no declared selection the packet says the required selection is unspecified instead of deriving one from the allowlist. A declared broad shape outside `allowed_broad` prints an actionable warning and still runs under `warn`, or exits 1 without executing under `refuse`. An unknown command stays `unclassified`; nothing here passes, skips or replaces a Verify profile, the task checks or the separately required full checkpoint. Selection text, paths and limits stay project-owned, and a policy without the table changes no behavior.

### Detached Codex worker checks

From the prepared worktree of an active detached Codex run, use the packet command. The `--repo` path below stands for the primary checkout. Use a fresh check ID for each execution.

```sh
ai-task --repo /path/to/project worker-check --workspace-receipt <run-id> <check-id> -- <command> [args...]
```

The worker reads the current run binding from coordinator state and writes the claim, result and full output under its own `.ai-task/workspace-checks/` directory. The wrapper defaults to a 20-line output preview. One process can claim an ID per attempt. Repeating a finished ID with the same command returns the original producer exit code and tested revision. An interrupted claim needs a fresh ID, and a new backend attempt gets a separate receipt directory.

Before removing the checkout, the coordinator retains validated receipts and their raw logs under `.ai-task/runs/<run-id>/workspace-checks/`. Invalid bindings or evidence the coordinator cannot safely preserve leave the checkout available for inspection. These records have `workspace_advisory` provenance. They stay outside trusted Verify reuse and its timing events, and carry no approval or release authority.

For a reproducible native package, packaged worker scratch adds a policy-approved archive slot and a separate durable diagnostic file to this worker command. In the kit checkout, see “Packaged worker scratch” in `docs/ai-task.md`.

## Index-snapshot preflight (opt-in)

A project verification runner that builds its evidence snapshot from the Git index — `git write-tree`, an immutable index-tree ref, a content-addressed manifest of index entries — silently loses paths that carry no staged bytes: untracked files and intent-to-add (`git add -N`) entries are absent from the index tree, and unresolved merge stages make `write-tree` fail outright. `ai-task index-preflight` explains that class of mismatch **before** the expensive check runs, for consumers that opt in by declaring the repo-relative paths their snapshot contract needs:

```bash
ai-task index-preflight --require <path> [--require <path> ...]
ai-task index-preflight --require <path> --json
```

For each declared path the report distinguishes HEAD content, the staged index blob, an intent-to-add index entry, unresolved merge stages and current working bytes. The verdict is `ok` when an index-tree snapshot will carry real bytes for the path, and the note names which bytes: fully staged, partially staged (staged blob vs working blob), or staged-but-deleted-in-worktree. A declared path that is untracked, intent-to-add, removed from the index, unmerged or absent everywhere is `FAIL` with an explicit remedy — usually `git add -- <path>` run by the owner, because the preflight never stages anything itself.

Exit codes: `0` when every declared path is satisfied, `1` when at least one lacks snapshot content, `2` for usage errors (no `--require`, an unsafe or missing path, not a Git worktree). `--json` prints the same report as one object for scripted consumers. The command needs no `.ai-task` init: the invocation itself is the opt-in, and no policy key or automatic gate exists.

Guarantees: the check is read-only. Every Git call runs under `GIT_OPTIONAL_LOCKS=0`, so even a stat-refresh index write is refused; working bytes are hashed without `-w`, so no object is written; declared paths are matched literally (`GIT_LITERAL_PATHSPECS=1`; the ignore check reads `status --porcelain --ignored`, which still sees exact names), so a file really named `*.txt` or `:(literal)a.txt` is inspected exactly and remedies emit one shell-quoted literal argument — `git --literal-pathspecs add -- '<path>'` when the name collides with pathspec magic or glob characters; and nothing substitutes working content for the declared index candidate — partial staging is reported as index state, not repaired. The real index file and the object store are byte-identical after a run.

Limitations: declared paths are exact repo-relative file paths, not directories or globs. Only regular (`100644`), executable (`100755`) and symlink (`120000`) index entries count as file content: a gitlink (`160000`) is a submodule commit pointer and a `040000` entry is a sparse-checkout directory marker, and both are reported as explicit non-file/unsupported results rather than satisfied. A stage-0 entry whose blob is missing from the local object store — the same state that aborts `git write-tree` — is reported unsatisfied without fetching or writing anything. The diagnostic describes index-tree snapshots only; a consumer that snapshots the working tree does not need it, and a repository that never calls the command sees no change.

## Closure-descendant proof (opt-in)

In ordinary v2, include task status, progress, the regenerated index when used, changelog and required reports before Verify. A required wave checkpoint binds full checks and independent review to one integrated revision. At `complete`, HEAD and any supplied SHA must equal the approved revision. Even a metadata-only follow-up commit requires fresh checks, review and approval. The optional `[closure]` table below classifies historical timing evidence only. It cannot authorize a different commit.

```toml
[closure]
backlog_tasks = "backlog/tasks/"   # directory of <TASK-ID>.md files, or one inline backlog file
backlog_index = "BACKLOG.md"       # the generated index
changelog = "CHANGELOG.md"         # optional
task_reports = true                # optional: member reports via the [handoff] report contract

[[closure.guards]]
kind = "ci"                        # recorded ci event: action success, sha == accepted;
event_id = "provider-pipeline"     #   observed at/after the accepted commit (exit code 0
                                   #   when the event carries one); required exact selector

[[closure.guards]]
kind = "worker-check"              # finished worker-check receipt: outcome success, exit
command_hash = "sha256:…"          #   code 0, candidate_sha == accepted, explicitly clean
                                   #   before/after with no drift; ordered started/finished
                                   #   completing at/after the commit; required selector
# event_id = "…"                   # optional additional selector
```

For a historical record where the gated and accepted commits differ, `accepted_stage_timing` evaluates the descendant relationship and stores it under `accepted_candidates[].descendant`: `status` is `proven` only when all of these hold — every real branch finished at or before the fan-in approve verdict and the verdict at or before the accepted commit (equal timestamps are valid), `git merge-base --is-ancestor` confirms the accepted commit descends from the gated candidate, every entry of the bounded `git diff --raw` delta is a typed metadata change, and every declared guard shows a recorded passing receipt bound to the accepted SHA on any of the generation's checkpoint member runs whose observation completed at or after the accepted commit (equal timestamps are valid here too). `unproven` means an evaluated fact refused the proof — inverted ordering, unrelated ancestry, an undeclared path, a source/test/config file under a declared directory, a non-regular or mode-changing entry, content outside the allowed fields, or a bound receipt that failed, ran dirty or drifted, or completed before the accepted commit. `unavailable` names a missing prerequisite — no `[closure]` table, no guards, an incomplete receipt (including one without recorded boundary times), an unreadable Git probe — and `missing` lists each precise component rather than clearing the flag.

Typed roles are exact, never prefix trust, and masking changes only the status character itself — separator whitespace, trailing bytes, titles, Context, DoD, dependencies and foreign `Progress:` lines all stay protected (no new tasks, moves or rotation). `backlog_tasks` admits member checkbox changes and the `Progress:` line directly under a **member** task title, and every recognized checkbox header must bound a supported record — its own `Task Context` and `Task DOD` sections in order: a task-looking line without them (an example quoted inside another record's body, a truncated block) makes the layout ambiguous and unproven, never body text and never a status record, and a task id on more than one record is ambiguous evidence, never silently merged. `backlog_index` admits checkbox changes on existing index task lines only, with the same discipline — a task id on more than one entry, member or foreign, refuses the proof. `changelog` admits additions inside the existing `## Unreleased` section naming member ids, and `task_reports` admits member report paths resolved through the established `[handoff]` contract patterns — other layouts are refused as unsupported rather than trusted. A code, test or config file under a declared path is never metadata. Every delta entry must be an added or modified regular file (`100644`/`100755`, no mode change on modify); deletions, renames, symlinks and submodule pointers refuse the proof.

Guarantees: the evaluation is read-only and bounded (10-second Git calls, 4096-entry delta cap, 4 MiB blob cap); it recomputes at read time and persists no second store. `policy sync` round-trips a local `[closure]` table verbatim. The table is optional, so an ordinary policy read does not reject a malformed declaration; the timing proof reports `unavailable` with the precise declaration problem instead, and the exported strict reader reports the same problem as a config error for callers that must act on the contract. Proof requires the caller to pass the repository root and the policy dict; callers without them keep today's flag plus the precise missing component.

Limitations: the proof binds receipts to the accepted SHA and to recorded times only — a bound receipt whose completion predates the accepted commit is unproven, and one missing its recorded boundary times is unavailable; no new guard run is manufactured to fill either gap. Content checks recognize the listed field shapes only; a task file that also renames a section or reorders fields is unproven, not half-accepted. Superseded and invalidated generations are never proof-evaluated (`descendant` stays `null` on those rows). A repository that declares no `[closure]` sees no behavior change: the differing accepted commit stays partial evidence exactly as before.
