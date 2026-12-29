# Vendor contract: agent CLI integration points

The ai-task system depends on surfaces of five agent CLIs that their vendors
document partly or not at all: Claude Code, Codex, Devin, ZCode and cursor-agent.
Use the tables to compare an installed CLI with its parser and launch
settings. The detection column names both manual checks and regression
tests. The kit omits the test suite. Test names describe the evidence
behind a contract.

- **Pinned-shape tests** run in the default suite. Each one holds a canonical
  fixture of a touchpoint and asserts that our parsers accept the shape the
  vendor emits today. Deeper permutation coverage stays in
  `tests/test_unit.py`, `tests/test_cli.py` and `tests/test_codex_backend.py`.
- **Live canaries** carry the marker `vendor_canary` and are skipped by
  default. They probe the installed Claude Code: the credentials chain, the
  `claude` binary and its flags, the OAuth usage endpoint with the real token,
  and the worker settings JSON. `CanaryWorkerSettingsApplied` is the one canary
  that calls the model, once, with the bundled worker argv.
  A failure message says either `VENDOR FORMAT CHANGED`, when Claude Code
  drifted and the parsers and this file need an update, or `FEATURE BROKEN`,
  when our code or the local environment is at fault. Codex, Devin, ZCode and
  cursor-agent have no live canary yet. Their contract is pinned by tests that
  run a stub CLI, and the operator checks a new CLI version by hand with the
  probe named in its row.

When `ai-task quota doctor` reports that it cannot see quota, its hint
points here. Run `ai-task quota refresh` and use
`ai-task quota setup-statusline --check` to check the repository helper
and quota availability. Repeat `ai-task quota doctor` to check for a
dispatcher on PATH or a statusLine command in settings. Inspect the
configured command before relying on it. Neither check executes it.
If the problem persists, compare the quota windows and credential lookup
in the [Claude Code table](#claude-code). Keep credentials out of reports.

## How code is referenced

Find each symbol in the named module with `grep -n '<symbol>' <module>`.

The bundled policy template is the text returned by `default_policy` in
`scripts/ai_task/policy.py`. Its `[backends.<name>]` tables carry the launch
argv of each backend. `backend_command` and `backend_input` in
`scripts/ai_task/runs.py` turn a table into the argv and the stdin of the
process, and `backend_env` in `scripts/ai_task/lifecycle.py` builds its
environment. The `limit_patterns` and `auth_patterns` of every table come from
`LIMIT_WORDS` in `scripts/ai_task/policy.py` and the auth substrings next to
it.

## Claude Code

| Touchpoint (vendor surface) | Consumed in code | Drift symptom | Detection |
| --- | --- | --- | --- |
| **statusLine stdin JSON, quota windows** (`five_hour`/`seven_day` aliases, `used_percentage`/`used_pct`/`used`, `resets_at`, `captured_at`; nested `windows:{}` or flat) | `parse_statusline_snapshot` in `scripts/ai_task/quota.py`; `WINDOW_ALIASES`, `USED_KEYS`, `RESET_KEYS`, `CAPTURED_KEYS` in `scripts/ai-task-quota-statusline.py` | the snapshot file stops updating or parses to zero windows: **silent quota blindness**, waves run to 100% of the window | pinned: `TestPinnedStatuslinePayloadShape`; operational: `ai-task quota doctor` exits non-zero when blind |
| **statusLine stdin JSON, workspace location keys** (`workspace.current_dir`, `cwd`) | `_candidate_workspace_dirs` in `scripts/ai-task-quota-statusline-dispatch.py` | the global dispatcher resolves no repo and does nothing, so snapshots go stale everywhere | pinned: `TestPinnedStatuslinePayloadShape.test_dispatcher_resolves_workspace_and_cwd_keys`; dispatcher routing tests in `TestCliRunAndStatus` of `tests/test_cli.py` |
| **`~/.claude/.credentials.json` shape** (`{"claudeAiOauth": {"accessToken": "sk-ant-oat…", …}}`) and the `~/.config/claude/` fallback | `CLAUDE_CREDENTIAL_PATHS`, `_extract_oauth_token`, `load_claude_oauth_token` in `scripts/ai_task/quota.py` | token extraction returns None, and the headless quota refresh dies with "OAuth token not found" | pinned: `TestPinnedCredentialContract`; live: `CanaryCredentialsChain.test_credentials_file_shape` (key names only, never values) |
| **macOS keychain service names** (`Claude Code-credentials`, `Claude Code`) | `CLAUDE_KEYCHAIN_SERVICES` in `scripts/ai_task/quota.py`, read through `security find-generic-password` in `load_claude_oauth_token` | same as above on macOS installs without the plaintext file | pinned: `TestPinnedCredentialContract.test_pinned_credential_locations`; live: `CanaryCredentialsChain.test_load_claude_oauth_token` |
| **OAuth usage endpoint and beta header** (`GET https://api.anthropic.com/api/oauth/usage`, `anthropic-beta: oauth-2025-04-20`) | `CLAUDE_OAUTH_USAGE_URL`, `CLAUDE_OAUTH_BETA_HEADER`, `fetch_claude_oauth_usage_json` in `scripts/ai_task/quota.py` | HTTP 404 or 410 (endpoint moved) or a new auth requirement: `ai-task quota refresh` with source `claude_oauth` fails every time | pinned: `TestPinnedOAuthUsageContract.test_pinned_endpoint_and_beta_header`; live: `CanaryOAuthUsageEndpoint` (200, 401, 403 and 429 mean the contract is alive; 404, a connection error or a schema miss mean `VENDOR FORMAT CHANGED`) |
| **Usage endpoint response schema** (`fiveHour`/`sevenDay` objects with `utilization`/`resetsAt`-style fields) | `parse_known_quota_usage_windows`, `_find_quota_windows_in_json` in `scripts/ai_task/quota.py` | the refresh succeeds over HTTP but yields zero windows: quota blindness behind a healthy-looking endpoint | pinned: `TestPinnedOAuthUsageContract.test_usage_response_schema_parses`; live: `CanaryOAuthUsageEndpoint` parses the real body |
| **Limit-message text formats** ("You've hit your usage limit", "resets 4:50am (Europe/Berlin)", "try again in 2h 30m") | `LIMIT_WORDS` in `scripts/ai_task/policy.py`, copied into `limit_patterns` of each backend table; `_LIMIT_RESET_RE`, `_LIMIT_RESET_SINGLE_RE`, `_LIMIT_RESET_CLOCK_RE`, `parse_limit_reset_after` in `scripts/ai_task/quota.py` | a limit hit that is not classified marks the run failed instead of `waiting_quota`; a reset hint that is not parsed degrades to a blind cooldown | pinned: `TestPinnedLimitMessageFormats`; permutations in `tests/test_unit.py`. A live probe would burn the limit, so a mis-handled real message becomes a new pinned fixture |
| **PostToolUse input** (`tool_name` is `Bash`, `tool_input.command` contains shell text) | `what_happened` in `hooks/closing-check-reminder.py` | Renamed fields suppress the reminder after a push. | Use the [local reminder check](#check-the-reminder) below. |
| **Hook registration** (`hooks.<event>[]`, optional `matcher` and a list of command hooks with `timeout` and `onFailure`) | `HOOKS` and `merge` in `scripts/register-claude-hooks.py` | A changed event or matcher can leave a registered hook inactive. | Review `python3 scripts/register-claude-hooks.py --dry-run` against the [hook list](../SETUP.md#claude-code-hooks). |
| **`claude` CLI launch flags** (`--print`, `--model`, `--effort`, `--permission-mode auto`, `--permission-prompts none`, `--settings` with `permissions.denyInsteadOfPrompting`, `permissions.blockWritesOutsideWorkingDirectories` and `sandbox` (`enabled`, `failIfUnavailable`, `allowUnsandboxedCommands`, `network.strictAllowlist`, `network.allowedDomains`, `network.allowMachLookup`, and for Xcode projects `filesystem.allowWrite`) and `env` with the cache variables of uv, pip and npm, all present from Claude Code 2.1.319 and checked on 2.1.322 on 2026-11-11; the prompt as the last positional argument, because `stdin_prompt = false`; env `CLAUDE_CODE_DISABLE_1M_CONTEXT`) | `[backends.claude]` of the template in `default_policy`; `backend_command` in `scripts/ai_task/runs.py` | runs exit at once with a flag error, or hang waiting for interactive input | pinned: `TestPinnedBackendCliContract`; live: `CanaryClaudeBinary` (`claude --version` is semver and the flags are still in `claude --help`); `quota doctor` fails its `permissions` check on a Claude Code older than 2.1.319. The settings JSON itself has the next row |
| **Worker settings JSON accepted and applied** (in print mode Claude Code silently ignores a settings file that fails validation, `claude --help`; `claude --settings <file> doctor` lists each invalid key with the file path, checked on 2.1.322 on 2026-11-14) | `claude_settings_canary`, `claude_settings_launch_block` in `scripts/ai_task/claude_settings.py`, called by `quota_doctor_report` and `run` in `scripts/ai_task/cli.py` and by the waiting-quota resume in `scripts/ai_task/lifecycle.py` | a retyped or renamed key drops the whole JSON: auto mode and `--permission-prompts none` stay, the write block, the Bash sandbox and the cache env go, and runs keep passing | operational, no model call: `quota doctor` fails its `settings` check and names the version the canary last passed on, `ai-task run` refuses the launch; pinned: `TestCanary`, `TestDoctorSettingsCheck`, `TestRunRefusesADroppedJson` in `tests/test_claude_settings_canary.py`; live: `CanaryWorkerSettingsAccepted` (the same check against the installed claude) and `CanaryWorkerSettingsApplied` (one `claude -p` call with the bundled argv in a git working tree under `.ai-task/`: a Bash write next to it and a request to example.com are refused). After a CLI upgrade, run `ai-task quota doctor`. A successful settings check confirms the expected schema. To test enforcement, use an authorized trial in a disposable worktree and confirm the worker cannot write beside it or reach a domain outside the allowlist. This trial uses a model call. |
| **Sign-in expiry fields** (Claude Code 2.1.318+: `loginExpiresAt` and `loggedIn` in `claude auth status --json`, `credential_expires_at` in the `claude -p --output-format json` result; recorded from 2.1.322 on 2026-11-11) | `parse_claude_login_payload`, `claude_login_expiry` in `scripts/ai_task/quota.py`, read by `quota doctor` and `quota probe` | a renamed field turns the `login` check into "expiry unknown" on a new CLI, so a lapsing headless login goes unnoticed again | pinned: anonymized real outputs in `tests/fixtures/claude_cli/`, `TestRecordedSamples` in `tests/test_claude_login_expiry.py`; by hand on a new CLI version: `claude auth status` still prints `loginExpiresAt` |
| **Claude Code session markers** (`CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT` in the environment of a Claude Code session) | `TEAMLEAD_MARKERS`, `teamlead_host` in `scripts/ai_task/runs.py` read them to pick the worker vendor; `backend_env` in `scripts/ai_task/lifecycle.py` strips them from a `claude` or `codex` worker and sets `AI_TASK_WORKER_BACKEND` | a renamed marker makes host inference fall back to the project order with the reason "unknown teamlead" in `status`; a pin or an explicit `--backend` is unaffected | pinned: `TestCodexRouting.test_host_inference_and_ambiguous_environment`, `TestCodexRouting.test_worker_environment_uses_selected_executor` in `tests/test_codex_backend.py` |

For current-attempt evidence, the direct unattended launcher checks the native Mach-O or ELF executable for the Claude Code `--session-id <uuid>` option declaration and its description. It uses that resolved executable with a fresh UUID. An unrecognized executable or script retains its existing invocation. Claude persists the session to `projects/<encoded-cwd>/<uuid>.jsonl` inside its config directory. In the 2.1.296 native probe, `queue-operation` rows preceded the first primary `user` row. That row independently recorded `sessionId`, `cwd`, `timestamp`, `uuid` and `isSidechain: false`. The adapter checks those metadata fields in a bounded prefix of the attempt's exact new file while the native process and worktree are current. Unknown option declarations, changed journal shapes, old inodes and delayed persistence leave the result unknown. The status omits journal data. [Current Claude attempt](ai-task.md#current-claude-attempt) · [Claude Code session storage](https://code.claude.com/docs/en/agent-sdk/sessions)

An isolated macOS Claude Code 2.1.296 loopback probe used a synthetic stream and an ephemeral config directory. It verified the CLI session ID and working-directory layout. With an explicit synthetic MCP permission host, it held an `AskUserQuestion` tool request, then observed the matching tool result after the host replied. A pending `Write` request through that host had no permission-specific journal event. The bundled unattended recipe has no such host and `--permission-prompts none` prevents Claude from offering question tools that require a person. The adapter therefore exposes unknown for owner input and permission waits. [Claude Code headless permission behavior](https://code.claude.com/docs/en/headless#turn-off-permission-prompts-in-unattended-runs)

The kit omits the probe fixture and the test suite. The following paths
identify the evidence behind the status contract. To check a local worker,
use the session and directory checks above.

The sanitized observations are in `tests/fixtures/claude_cli/owned-attempt-2.1.296.json`. The tests in `tests/test_claude_attempt_status.py` exercise persisted waited, detached and quota-relaunch states with an owned stand-in executable. They include a private journal payload and its matching result so the status contract cannot acquire wait semantics from either.

## Codex

| Touchpoint (vendor surface) | Consumed in code | Drift symptom | Detection |
| --- | --- | --- | --- |
| **`codex exec` launch flags** (`exec`, `--model`, `--json` for a JSONL log, `--color never`, `--sandbox workspace-write`, `--ignore-user-config`, `--strict-config`, `-c approval_policy="never"`, `-c model_reasoning_effort="high"`, `--ephemeral`; the packet on stdin, because `stdin_prompt = true`; minimal codex-cli 0.131.0, the release of `--strict-config`, read in the Codex tags on 2026-11-14: `--ephemeral` 0.99, `--ignore-user-config` 0.122) | `[backends.codex]` of the template in `default_policy`, whose comment names the minimal version; `backend_command`, `backend_input` in `scripts/ai_task/runs.py`; `read_policy` in `scripts/ai_task/policy.py` refuses an enabled backend whose args lack `exec` (the old placeholder); `POLICY_RETIRED_LIST_DEFAULTS` moves earlier template lists to the current one on sync | a flag error ends the run at start; a dropped sandbox or approval flag would let the worker write outside the workspace or stop on an approval prompt nobody answers; a dropped `--ignore-user-config` lets the personal config choose the model, MCP servers and notify command of a run | pinned: `TestCodexLifecycle` and `TestCodexReproducibleWorker` in `tests/test_codex_backend.py` run a stub `codex` and check argv, stdin and the final answer; by hand on a new CLI version: `codex exec --help` lists every flag of the table; live: a recorded worker run in a worktree |
| **Hook trust under `--ignore-user-config`** (Codex still loads `$CODEX_HOME/hooks.json` beside the ignored user config, and reads `hooks.state` from the `-c` layer as well as from the user layer: `hook_states_from_stack` in `codex-rs/hooks/src/config_rules.rs`, `discover_handlers` in `codex-rs/hooks/src/engine/discovery.rs`, codex-cli 0.167.1; a key with `.` inside cannot be a dotted `-c` path, so the value is one TOML inline table) | `codex_home_hook_trust_args` in `scripts/ai_task/runs.py`, switched on by `hook_trust_from_home` of `[backends.codex]` | Codex stops reading trust from `-c` or keys the trust differently: the worker skips our hooks as untrusted, with a warning in the log and no error | pinned: `TestCodexReproducibleWorker.test_home_hook_trust_reaches_the_worker`; inspect the [registered reminder and trust settings](../SETUP.md#the-same-hooks-in-codex) after a CLI update |
| **Worker sandbox settings** (`-c sandbox_workspace_write.network_access=true`, `-c features.network_proxy={enabled=true, mode="full", domains={"<host>"="allow", ...}}`, `-c sandbox_workspace_write.writable_roots=[...]`, `-c shell_environment_policy.set={...}`; the domain list of the managed proxy is applied whenever the sandbox allows network, legacy workspace-write included: `PreparedNetworkConfig::from_inputs` in `codex-rs/core/src/config/network_config.rs` of 0.167.1, the same branch in `config/mod.rs` of 0.131.0; `network_proxy` is marked experimental in `codex features list`) | `codex_sandbox_args` and `backend_command` in `scripts/ai_task/runs.py`, switched on by `worker_sandbox` of `[backends.codex]`; `apply_codex_sandbox_stacks` in `scripts/ai_task/policy.py` records the stacks | a renamed key stops the run at start under `--strict-config`; a proxy that stops filtering while `network_access` stays on gives the worker open network with no error; a dropped writable root fails an Xcode build with exit 65 | pinned: `TestCodexWorkerSandbox` in `tests/test_codex_backend.py` parses the argv per stack (Python, node, Xcode, override, off); live on a new CLI version: a negative probe (a host off the list refused, a write next to DerivedData refused) |
| **Final answer file** (`--output-last-message <file>`; ai-task passes `<run dir>/final.md`) | `output_last_message_arg` of `[backends.codex]`; `backend_command` in `scripts/ai_task/runs.py` appends it | the flag is renamed or the file stays empty: the run finishes without the worker's final answer, and review has no summary to read | pinned: `TestCodexLifecycle.test_waited_codex_captures_packet_model_and_final_answer`, `TestCodexLifecycle.test_detached_success_is_reaped_with_final_answer` |
| **Final report schema** (`--output-schema <file>`, a JSON Schema the final message must match; Codex sends it as a strict structured output, so every property is required and `additionalProperties` is false; ai-task passes `<run dir>/worker-done.schema.json`) | `output_schema_arg` of `[backends.codex]`; `WORKER_REPORT_SCHEMA`, `write_worker_report_schema` and `backend_command` in `scripts/ai_task/runs.py`; `parse_worker_report`, `apply_worker_report` in `scripts/ai_task/lifecycle.py` | the flag is dropped or the schema is not enforced: the final message is free text, the run records `worker_report.valid = false` and stays `needs_review` with a warning | pinned: `TestCodexReproducibleWorker` (valid, failure, limit, invalid, detached); live: a recorded worker run in a worktree |
| **Codex session markers** (`CODEX_THREAD_ID` in a Codex session, `CODEX_INTERNAL_ORIGINATOR_OVERRIDE`) | `TEAMLEAD_MARKERS`, `teamlead_host` in `scripts/ai_task/runs.py`; `backend_env` in `scripts/ai_task/lifecycle.py` strips both from a worker | a renamed marker makes a Codex teamlead fall back to the project order (Claude by default), with the reason in `status`; a leaked marker would make a worker look like a teamlead | pinned: `TestCodexRouting.test_host_inference_and_ambiguous_environment`, `TestCodexRouting.test_worker_environment_uses_selected_executor` |
| **Codex limit and login texts** | `limit_patterns`, `auth_patterns` and `auth_fix` of `[backends.codex]`; the Codex branch of `finalize_detached_run` in `scripts/ai_task/lifecycle.py` sets `quota_blocked` and a Codex cooldown | a limit that is not recognised marks the run failed; it never touches the Claude quota either way | pinned: `TestCodexLifecycle.test_limit_uses_codex_cooldown_and_never_claude_reset`, `TestCodexLifecycle.test_auth_failure_is_backend_unusable` |
| **Codex project instructions** (in each directory the first existing file of `AGENTS.override.md`, `AGENTS.md`; shared `project_doc_max_bytes`, default 32768; none in a project with `trust_level = "untrusted"`; read in `codex-rs/core/src/agents_md.rs`, 2026-11-11) | `OVERRIDE_FIRST_LINE` in `scripts/propagate-agents.sh`, the fixed first line of every override; `-c project_doc_max_bytes=262144` in `[backends.codex]` | a Codex worker never sees the canon, or gets an override cut mid-sentence; there is no error, the worker just ignores rules | pinned: `tests/test_override_first_line.py`, `TestCodexInstructionBudget` in `tests/test_codex_backend.py`; live: a `codex exec` probe asked to quote a canon line and an override line |
| **Codex user skill folders** (`$HOME/.agents/skills` and the older `$CODEX_HOME/skills`; directory symlinks followed for user, repo and admin scope; a skill is a folder with `SKILL.md`; read in `codex-rs/ext/skills/src/host_roots.rs` and `loader/host.rs`, 2026-11-14, codex-cli 0.167.1) | `scripts/link-codex-skills.py`, called by both link scripts and both third-party sync scripts, links each skill as `~/.agents/skills/<name>` to `~/.claude/skills/<name>` | Codex stops following links or moves the folder: Codex sessions run without the skills of this clone, with no error | pinned: `tests/test_link_codex_skills.py` (link set, foreign entries, reruns); live: `codex debug prompt-input </dev/null` lists the linked skills |
| **Codex hook input and output** (`PostToolUse`, `Bash`, `tool_input.command`, `hookSpecificOutput.additionalContext`) | `what_happened` and `main` in `hooks/closing-check-reminder.py` | A change to the event or output schema can suppress the reminder. | Compare the [local reminder check](#check-the-reminder) with the event schema for the installed CLI. |
| **Codex hooks config and trust** (`$CODEX_HOME/hooks.json` with top-level `hooks` and `description` only; groups with `matcher` (a regex) and `hooks[]` of `type` `command`, `command`, `timeout` in seconds, no `onFailure`; a command runs through `$SHELL -lc`; trust in `config.toml` as `hooks.state."<hooks.json path>:<event>:<group>:<handler>".trusted_hash`, a hash over the declaration; `codex app-server` methods `hooks/list` (key, `currentHash`, `trustStatus`) and `config/batchWrite` with `mergeStrategy` `upsert`; codex-cli 0.167.1, 2026-11-14) | `HOOKS`, `trust_hooks`, `our_untrusted` in `scripts/register-codex-hooks.py`, which reuses `merge` of `scripts/register-claude-hooks.py`; called by both link scripts | a renamed method or key makes the registrar exit 3 with "not trusted"; Codex then skips our hooks with a warning and the reminder does not run | pinned: `tests/test_codex_hooks.py` runs the registrar against a stub app-server; live: the registrar against a temporary `CODEX_HOME` |

## Devin

| Touchpoint (vendor surface) | Consumed in code | Drift symptom | Detection |
| --- | --- | --- | --- |
| **`devin` launch flags** (`--model swe`, `--permission-mode bypass`, `--respect-workspace-trust false`; the prompt after `-p`, which is headless print mode; `run --devin-model <id>` collapses every `--model`/`--model=` on that dispatch's argv to one canonical `--model <id>` — a dangling `--model` missing its value is consumed without eating the next option — recorded as `requested_model`/`requested_from`/`model_source = requested`; the recorded `model`/`effort` is read back from the recipe's `args`+`extra_args` in either flag form) | `[backends.devin]` of the template in `default_policy`, `prompt_arg = "-p"`; `backend_command` in `scripts/ai_task/runs.py`; `args_with_single_model` in `scripts/ai_task/policy.py`; `backend_model_info` in `scripts/ai_task/quota.py` | a flag error ends the run at start; without `--respect-workspace-trust false` a headless run in an untrusted directory waits for a trust prompt it cannot show | pinned: `TestBackendRouting.test_default_policy_devin_backend_shape` in `tests/test_unit.py`, `TestCliRunAndStatus.test_run_agent_devin_dispatches_devin_backend`, `TestCliRunAndStatus.test_devin_model_waited_dispatch_binds_the_requested_id` and `TestCliRunAndStatus.test_devin_model_collapses_duplicate_model_args_to_one` in `tests/test_cli.py`; by hand: `devin --help` |
| **`ACP_BACKEND` session variable** (a Devin or Windsurf agent session exports it, and a nested CLI then authenticates against that session) | `backend_env` in `scripts/ai_task/lifecycle.py` removes it for a `devin` worker | a nested `devin -p` dies with "Not logged in" although `devin auth status` passes in a plain shell | pinned: `TestBackendRouting.test_backend_env_devin_strips_acp_backend` |
| **Devin login text** | `auth_patterns`, `auth_fix` (`devin auth login`) of `[backends.devin]` | an unauthenticated host is counted as failed work instead of `backend_unusable` | pinned: `TestBackendRouting.test_default_policy_devin_backend_shape` checks the fix text; the auth detection itself is shared, `TestBackendRouting.test_detect_auth_failure_default_and_override` |
| **Devin terminal error envelope** (a headless `devin` can exit 1 with stderr `Error: Agent error: The model ended its turn without a response. Send a message to continue.: { "cognition.ai/errorKind": "empty_response", "cognition.ai/retryable": true }` — a complete typed JSON object as the last stderr frame; recorded from installed CLI **3000.14.30821**) | `detect_provider_error` and `provider_error_note` in `scripts/ai_task/runs.py`, fed stderr-only text (`read_run_stderr`) by the waited finalizer in `scripts/ai_task/cli.py` and by `finalize_detached_run` in `scripts/ai_task/lifecycle.py` (also native continuations). Limit/auth/envelope classification consumes only the current attempt's own top-level streams across supervision, finalization, continuations and worker-report corroboration; attempts[] history and run-dir glob logs never re-arm a cooldown or a credential-dead mark | a changed prefix, kind namespace or trailing output leaves the failure unclassified as an ordinary `failed` run; a looser match would invent provider errors out of truncated, quoted or superseded frames; a classifier reading history would re-block a healthy continuation from an ended attempt's limit | pinned: verbatim stderr in `tests/fixtures/devin-empty-response-stderr.txt` plus boundary fixtures in `tests/fixtures/devin_cli/`, exercised by `TestBackendRouting.test_detect_provider_error_*` in `tests/test_unit.py` and `TestCliRunAndStatus.test_devin_*` in `tests/test_cli.py`; history-isolation cases in `TestSupervisionAnalysis` (`test_supervision_limit_ignores_attempt_and_glob_history`, `test_status_refresh_repeated_never_cools_from_history`, `test_finalize_detached_ignores_limit_and_auth_history`) and the live-continuation probe `test_live_devin_continuation_status_never_cools_from_prior_limit` in `tests/test_native_sessions.py` |

Native continuation uses the documented
[`--export PATH` and `--resume ID`](https://docs.devin.ai/cli/reference/commands)
contract, checked against installed CLI **3000.11.234** help and re-confirmed
on **3000.14.30821** (`devin --help`). Export is ATIF JSON;
ai-task reads only its top-level `session_id`, fails closed for absent/changed
identity and preserves the original argv recipe. Private regression coverage
exercises a separate subprocess exporting that schema, limit then exact resume,
and no global credential mutation. This is fixture coverage, not a paid live
Devin acceptance or a claim that every failed first turn writes an export.

Feedback surface, checked account-free on installed CLI
**3000.14.30821** via `devin acp` JSON-RPC `initialize` and `session/list`: the
agent advertises `loadSession`, `sessionCapabilities` (`list`, `delete`,
`additionalDirectories`, `close` with a `force` marker) and the vendor
extension `cognition.ai/midTurnPrompts`, the capability behind interactive
steering. `session/list` reports `isLocked` and `lockHolderPid` — in the
inspected runs a `devin -p` held its session through its private in-process
`devin acp` child (ai-task pins no `--process-model`, and provider
configuration can select `daemon` shared background sessions instead). Mid-turn
prompts exist, but attaching a second client to a locked
session is unverified and not a supported feedback path: `ai-task note` stays
future-packet-only for Devin runs, and `session-resume` covers only inactive
runs. A live-feedback integration needs its own reviewed task pinning identity
(exact `sessionId`), acknowledgement, lock ownership and `session/cancel` /
`session/close` semantics.

## cursor-agent

| Touchpoint (vendor surface) | Consumed in code | Drift symptom | Detection |
| --- | --- | --- | --- |
| **`cursor-agent` launch flags** (`--model`, `--print`, `--trust`, `--yolo`; the prompt as the last positional argument; `--workspace <dir>` added when the run has a worktree) | `[backends.cursor_codex]` and `[backends.cursor_auto]` of the template in `default_policy`; `backend_command` in `scripts/ai_task/runs.py` adds `--workspace` for this command only | a flag error ends the run at start; a lost `--workspace` makes the agent edit the main tree instead of the run worktree | pinned: `TestBackendRouting.test_backend_command_cursor_workspace` in `tests/test_unit.py` |
| **Model ids** (`gpt-5.3-codex-high`, `auto`, as listed by `cursor-agent --list-models`) | `args` of `[backends.cursor_codex]` and `[backends.cursor_auto]` | a retired model id ends every run of the backend at start | by hand: `cursor-agent --list-models` before changing the pinned id; no automatic check |
| **Cursor API-pool limit** (a pool limit that does not clear on a timer) | `limit_patterns` of both tables; `CURSOR_COOLDOWN_BACKENDS` in `scripts/ai_task/runs.py` keeps their cooldown until the operator clears it | a limited pool is retried on every launch and fails each time | pinned: `TestBackendRouting.test_choose_backend_skips_sticky_cursor_cooldown` |

cursor-agent is opt-in: `Agent: cursor`, `--backend` or a pin. The default
policy ships `limit_fallback_order = []`, so a Claude limit no longer moves a
task to `cursor_auto`.

## In-session subagents

`claude_subagent` and `codex_subagent` launch no process, so they
have no CLI surface in this inventory. The teamlead session starts the
subagent through its own host and reports the result with
`ai-task worker-done`. Their only vendor dependency is the host's ability to
start a fresh subagent, which ai-task cannot observe.

## Check the reminder

From the kit root in Bash, send a synthetic event to the reminder. The
command inside the JSON is input text. The check makes no push or network
request.

```bash
printf '%s\n' '{"tool_name":"Bash","tool_input":{"command":"git push origin HEAD:main"},"tool_response":{"stdout":"ok"}}' |
  python3 hooks/closing-check-reminder.py
```

Look for `hookSpecificOutput.hookEventName` equal to `PostToolUse` and a
nonempty `additionalContext`. The reminder adds context after a command.
It cannot block the command. This tests the handler in isolation. Check
[client registration](../SETUP.md#claude-code-hooks) separately.

## Check a CLI upgrade

Compare the installed version and help output with the relevant table.
If a field or flag changed, keep a redacted example, review the parser or
launch recipe and check both the old and new formats. If the format still
matches, check local configuration and sign-in. Record which checks you
could run and which require a live account.

## ZCode

### Native usage observation

The stage collector consumes optional JSON usage with source=provider, including
inputTokens, outputTokens, totalTokens, cacheReadTokens, cacheWriteTokens,
reasoningTokens and modelRequestCount. The CLI emits it from the submission result;
the [JSON serializer](https://github.com/zai-org/ZCode/blob/v3.18.2/apps/zcode-cli/packages/cli/src/prompt-command.ts)
and [usage contract tests](https://github.com/zai-org/ZCode/blob/v3.18.2/apps/zcode-cli/packages/contracts/tests/model-usage.test.ts)
define the observed shape and the fact that cache counts are breakdowns. A summary
without this object remains unmeasured. projection.totalTokenCount is never used
as spend. Multi-turn summaries are refused because usage belongs to the last
submission. Upgrade fixtures cover missing usage, malformed counts and multi-turn
output; compare the installed version's native JSON before changing this parser.

Codex exec JSONL uses thread.started.thread_id and turn.completed.usage. The
[native event types](https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs)
declare input_tokens, cached_input_tokens and output_tokens, with optional newer
cache-write and reasoning breakdowns. Missing fields remain null. The desktop
rollout adapter separately consumes session_meta, turn_context and the last
event_msg/token_count.info.total_token_usage. It is an observed local contract,
not an assumption that every Codex host exports it. An invocation with multiple
completion counters, mixed session ids or a reset cumulative counter is refused.
Both adapters are pinned by tests/test_usage.py and the lifecycle fixtures.

### Backend contract

Supported CLI baseline: **0.17.1**, the version in the official app v3.18.2
[source package](https://github.com/zai-org/ZCode/blob/v3.18.2/apps/zcode-cli/package.json).
This is the integration's conservative supported floor, not a claim that every
flag first appeared there. The app's v3.18 numbering is separate from CLI semver.
The current qualification install is CLI **0.17.3** from the official app
v3.19.0, bundle SHA-256 `6b84e928d9258fe020c6ab8c75fa2c123b0cd658fe43c0ce141a13df677fb0ea`;
the capability/resolver and credential evidence below is pinned against that
producer, while older evidence rows keep their recorded 0.17.1 provenance.
The [official automation guide](https://github.com/zai-org/ZCode/blob/v3.18.2/apps/zcode-cli/docs/usage/13-automation.md)
requires separate user and data roots and states the permission boundary of yolo.
The [configuration guide](https://github.com/zai-org/ZCode/blob/v3.18.2/apps/zcode-cli/docs/usage/03-config.md)
describes provider state and supported managed credential inputs.

| Touchpoint | Consumed in code | Drift symptom | Detection |
| --- | --- | --- | --- |
| `--prompt`, `--cwd`, `--mode yolo`, `--json`, `--no-color`, `--disallowed-tools` | `[backends.zcode]` of the template in `default_policy`; `backend_command` in `scripts/ai_task/runs.py` | prompt flag errors, wrong workspace, interactive questions | `TestZCodeBackend` in `tests/test_zcode_backend.py`; live `--version`, `doctor --json`, and one file edit in a disposable worktree |
| `HOME`, `USERPROFILE`, `ZCODE_DATA_BASE_DIR`; `.zcode/v2/{provider_config.json,credentials.json,credential-secret,credential-source}`; `ZCODE_CREDENTIAL_SECRET_FILE` | `zcode_run_env` in `scripts/ai_task/zcode.py`, called by `backend_env` in `scripts/ai_task/lifecycle.py` | shared mutable session state or unreadable path-bound credentials | paired run-home fixtures, source bytes unchanged, 0600 files, staged `.zcode/v2.prepare`/`v2.retired` commit restoring a retained namespace on interruption, prep-failure fixtures across waited/detached/continuation owners, cleanup in waited and detached runs; repeat the managed-seed login and live edit on upgrades |
| Pretty JSON object with string `response`, sessionId and traceId | `capture_json_response` in `scripts/ai_task/zcode.py`, called by `apply_worker_report` in `scripts/ai_task/lifecycle.py` | invalid JSON fails the run; raw stdout remains available | successful/invalid JSON fixtures and detached final-answer capture |
| Nonzero exit with expired login/secure-store errors, project_token_login_failed/project_token_login_required, missing model selection, provider limits, or the weekly/monthly quota envelope | backend auth and limit patterns in `default_policy`; `detect_provider_error` and `_zcode_provider_error` in `scripts/ai_task/runs.py`; existing detectors and finalize paths | backend access/limit incorrectly consumes a failed-task attempt | waited and detached auth/limit fixtures; `TestZCodeQuotaEnvelope` in `tests/test_zcode_quota_envelope.py` pins the 1310 frame, reset timezone and stream gates; `policy backends` health includes the login fix |
| `--zcode-model`/`--zcode-effort`; native capability preflight and full launch binding; run-owned `defaultModelSelection.{providerId,modelId,options.reasoningLevel}`; installed built-in registry at `Contents/Resources/config/provider/zcode-builtin.json` (or the documented `ZCODE_BUILTIN_PROVIDER_CONFIG_FILE` bootstrap override — an explicit blank or unreadable value refuses without packaged fallback, and a bare `ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE` is not a native override and is discarded, as are caller personal-config, credential and storage/session variables for admission and runtime alike) | `zcode_selection_problem`, `zcode_launch_binding`, `zcode_binding_drift_problem` and `_apply_zcode_selection` in `scripts/ai_task/zcode.py`; run flag wiring in `scripts/ai_task/cli.py`; continuation rebinding in `scripts/ai_task/sessions.py` | an unsupported or unverifiable selection reaches dispatch — a provider/model the merged registry does not selectably list, a disabled or hidden provider/model, an unentitled account provider, an account access mode other than `individual-coding-plan`, an incomplete api configuration, an undeclared effort tier, or a missing reasoning level — a no-flag launch bypasses the same admission, or seed/registry drift after launch rebinds the retained session | `TestZCodeBackend` selection, refusal, binding and native-capability matrix cases and `test_resume_retains_the_bound_selection_and_refuses_rebind` in `tests/test_native_sessions.py`; verdicts pinned against the installed CLI 0.17.3 decoder/resolver oracle (bundle SHA `6b84e928…`); the worker fixture reads its own home configuration at execution time |
| Native `db.sqlite` tables `model_usage`/`turn_usage` (partial evidence when no final JSON arrives) | `capture_zcode_native_db_usage` and `_zcode_native_db_path` in `scripts/ai_task/usage.py`; session binding before capture in `scripts/ai_task/cli.py` | evidence attributed to another session or turn, double-counted continuations, or conversation content in the ledger | `TestZCodeBackend` db fixtures (quota, no-work, conflict, bad schema) and `TestZCodeNativeDbEvidence` in `tests/test_zcode_quota_envelope.py`; schema pinned from the retained CLI 0.17.1 database |

The ZCode limit detector excludes bare 429, which also occurs in successful
trace ids and numeric usage fields, and requires an error exit. Successful
answers discussing limits must not start a cooldown, and neither may an ended
attempt's limit text: current-attempt classification never reads attempts[]
history or run-directory glob logs. Real HTTP/provider limit
messages remain covered by fixtures.

The weekly/monthly quota envelope is read from the provider's own
`ProviderBusinessError: [code][message][request-id]` stderr frame, recorded
from standalone CLI 0.17.1: the last frame wins, a message carrying
the quota signature classifies as `quota_exhausted`, any other well-formed code
stays `provider_business_error`, and the reported reset keeps its timezone with
UNKNOWN when the provider reports none. The cooldown stays the backend's own
authority; the frame is evidence, never a retry or fallback trigger.

A per-invocation selection (`run --zcode-model/--zcode-effort`) is written into
the run-owned provider configuration only: the vendor CLI reads
`defaultModelSelection.providerId`, `defaultModelSelection.modelId` and
`defaultModelSelection.options.reasoningLevel` from the run home (the schema
the native probe verified on installed CLI 0.17.3, settings wrapped in a
`config` object), the seed stays byte-identical, and a selection the seed
cannot carry refuses before dispatch. Admission mirrors the vendor resolver on
the same inputs the CLI resolves — the seed's strict schemaVersion-1 decode,
the installed built-in registry's provider/template/model rules, the
standalone account catalog's entitlement from the credential store, and the
ordered model overlays — so a selection the CLI would silently replace with a
registry fallback refuses instead, on flagged and no-flag launches alike and
on every native continuation of a recorded binding. Pattern-gated rules and
the option-map DSL are checked with the vendor's own primitives — the wrapped
`new RegExp` compile and match in the bounded Node facts batch, the ASCII-only
number and ECMAScript-whitespace CEL lexer, raw `min(1)` on untrimmed fields —
never Python `re`/`strip()` approximations. The final JSON usage
summary carries no model identity fields (the model-usage contract above), so
the effective selection stays unknown without correlated native records.
For a final JSON, ai-task reads a unique turn under the run's owned session
and reported trace, checks the reported turn ID when present, and verifies
that the turn and trace are new against the complete pre-launch baseline.
Agreeing terminal model records can add effective model and effort to the
JSON observation. Its counters and observation ID still come from the final
JSON path. If the supplemental selection conflicts with earlier evidence,
ai-task retries with the final JSON data and applies the usual receipt checks.

When no final JSON arrives, the native database supplies the partial evidence:
every finalization path binds the owned session identity before
the usage capture; the reader verifies the pinned `model_usage`/`turn_usage`
columns, correlates every row to the owned session id, and imports one
observation per turn with the effective selection (`provider_id`/`model_id`
plus `variant` as the native effort) and the turn counters. Selection and
counters reconcile only with terminal model records on the turn's own trace;
an unfinished summary's zero defaults stay unknown with the terminal requests'
attributable counters standing in. The trace is part of the canonical
invocation identity, so a final JSON and its database rows never count twice.
Symlinked or foreign paths, unsupported schemas and oversized identities
refuse explicitly; `raw_usage_json` and `provider_metadata_json` are never
imported, and the ledger's session/turn key keeps repeated observations and
same-session continuations from double-counting.
Within that session, a current partial usage record also has to match the run,
attempt and turn. Earlier receipts remain available in history.

The seed uses the vendor's managed secret mechanism. ai-task never decrypts
credentials or clones OS-keychain entries. Raw seed/run credentials are not test
fixtures or acceptance artifacts. Keep the live probe and its limitations in a private acceptance record.

### Retained native context

The official automation guide above requires the same isolated data root for
explicit `--resume ID`. Installed CLI **0.17.1** stores sessions in
`.zcode/cli/db/db.sqlite`, table `session` (`id`, `directory`, `parent_id`,
`time_deleted`). ai-task binds one live root session for the exact cwd; absent or
multiple identities refuse. Explicit `ZCODE_STORAGE_DIR` and
`ZCODE_SESSION_DB_PATH` keep this database within the owned private home.
Finalization removes only `.zcode/v2`, including provider config and managed
credential secret, while retaining native context. Rehydration requires the
ownership marker and refuses symlinked storage/config namespaces. The same
no-follow barrier guards recovered launch evidence: a run without recorded
binding provenance may rebind only from a regular, size-bounded,
identity-pinned `provider_config.json` under the owned `.zcode/v2` — a
symlinked, escaped, special, oversized or mid-read-replaced source refuses
before any content becomes the run's selection.

An installed-producer loopback probe used synthetic OpenAI-compatible responses,
no real provider calls or user credentials: two native prompts returned the same
session ID, and the second request included the first assistant answer after
credential removal and rehydration. Native DB survived; retained files contained
neither synthetic API key nor synthetic managed secret. Private subprocess SQLite
fixtures follow this verified native table layout and pin limit/resume, ambiguous IDs,
refusals, timeout cleanup and current-attempt error classification. This verifies
wrapper lifecycle and native persistence, not live provider quota recovery.
