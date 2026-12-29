# Setup (this repo on a machine)

Do this once per machine. After it, Claude Code and Cursor load the skills, commands and hooks of this clone in every project, and the `ai-task` command works from any folder. To give a project the shared rules after that, continue with [SETUP_NEW_PROJECT.md](SETUP_NEW_PROJECT.md).

Check that `python3 --version` reports Python 3.11 or newer for the CLI.

After a rename, rerun the link script and restart a client that still lists the old name. Load the current skill from the catalog. Operational maintenance uses the same short direct route in every client; `.ai-task` is not an automatic wave request.

- You need `git`, `python3` and the GitHub CLI `gh`, logged in with `gh auth login`. `scripts/propagate-agents.sh` asks `gh` whether a project is private, and without an answer it treats every project as public, so a private project's copy of the rules is never committed.
- [uv](https://docs.astral.sh/uv/) installs SkillSpector, the scanner the sync script runs on third-party skill packs (see [Scanning third-party packs](#scanning-third-party-packs)).

## Quickstart

Already using v1? [Install v2 beside it](docs/external-skills.md#upgrade-the-profile-from-v1) before switching your profile.

macOS or Linux, from any folder:

```bash
git clone https://github.com/zanybaka/ai-sdlc-local-kit.git && cd ai-sdlc-local-kit
./scripts/link-symbolic-folders.sh
uv tool install --python 3.13 'git+https://github.com/NVIDIA/skillspector.git@v2.13.4'
./scripts/sync-third-party-skills.sh --install-tools
scripts/install-identity-guard.sh
export PATH="$HOME/.local/bin:$PATH"
```

The first script links your profile folders to this clone (the table below lists them). The `uv` line installs SkillSpector, which the sync script needs whenever a pack arrives from upstream. The second script fills the `third_party/` submodules and links those packs into `skills/`. With `--install-tools` it also installs the command-line tools some packs declare in `third-party-skills.json`: today that is the `gradio` package from PyPI into its own virtual environment, followed by the two skills from a fixed revision of the Gradio repository. The third installs the [global identity guard](#global-identity-guard-every-github-repository), which protects every GitHub repository on the machine. A plain clone is enough, because the sync script initializes the submodules. Put the `PATH` line into `~/.zshrc` or `~/.bashrc` if `ai-task` is not found in a new terminal.

Windows, from the repository root:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\link-symbolic-folders.ps1
uv tool install --python 3.13 'git+https://github.com/NVIDIA/skillspector.git@v2.13.4'
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\sync-third-party-skills.ps1 -InstallTools
```

Check the result. Each line has to behave as its comment says:

```bash
ls -la ~/.claude/skills ~/.claude/CLAUDE.md ~/.cursor/commands   # links into this clone
find skills -type l ! -exec test -e {} \; -print                  # prints nothing
ai-task --help                                                     # usage text, not "command not found"
```

The profile uses symbolic links rather than Claude Code plugins: one working copy serves Claude Code and Cursor at once and an edit takes effect immediately, while a plugin serves only Claude Code and adds a prefix to skill names.

## What the link script sets up

The script creates any missing folder of the clone, links the profile folders to it and moves a real folder that was in the way to a `.bak.<date>` name. Then it registers the Claude Code hooks in `~/.claude/settings.json`, merged into the entries you already have (see [Claude Code hooks](#claude-code-hooks)), registers the closing-check reminder for Codex in `~/.codex/hooks.json` and requests trust for it (see [The same hooks in Codex](#the-same-hooks-in-codex)), and gives Codex one link per skill in `~/.agents/skills` (see [Codex](#codex)). Running it again changes nothing. Run it again after you move the clone.

| Link | Target in this clone | Who reads it |
|------|----------------------|--------------|
| `~/.claude/skills` | `skills/` | Claude Code |
| `~/.claude/CLAUDE.md` | `context/CLAUDE.md` | Claude Code, as the global context of every session |
| `~/.claude/hooks` | `hooks/` | Claude Code, through the entries the script adds to `~/.claude/settings.json` (see [Claude Code hooks](#claude-code-hooks)), and Codex through `~/.codex/hooks.json` |
| `~/.claude/context` | `context/` | tools that read the shared files from the profile |
| `~/.cursor/skills` | `skills/` | Cursor |
| `~/.agents/skills/<name>`, one per skill | `~/.claude/skills/<name>` | Codex. Other entries of that folder stay as they are, see [Codex](#codex) |
| `~/.cursor/commands` | `cursor-commands/` | Cursor slash commands such as `/make-prd`, in every workspace including a new empty folder |
| `~/.cursor/context` | `context/` | tools that read the shared files from the profile |
| `~/.cursor/rules` | `cursor-rules/shared/` | profile-wide Cursor rules. The folder is empty |
| `AGENTS.md` in the clone root | `context/AGENTS.md` | agents working on this repository, which reads its own canon like any project. The link is in `.gitignore` |
| `AGENTS.conventions.md` in the clone root | `context/AGENTS.conventions.md` | shared working conventions the canon points to. The link is in `.gitignore` |
| `~/.local/bin/ai-task` | `bin/ai-task` | your shell. On Windows the script writes `ai-task.cmd`, which calls `scripts/ai-task.ps1` |

Claude Code and Cursor take the rules of a project from that project's root `AGENTS.md`, a copy of `context/AGENTS.md` that [SETUP_NEW_PROJECT.md](SETUP_NEW_PROJECT.md) puts there. The canon points to `AGENTS.conventions.md`, copied beside it, for shared working conventions. The shared writing rule is part of `AGENTS.md`, so Cursor needs no User Rules line for it. Add a User Rules line such as `@~/.cursor/rules/<your-rule>.mdc` only if you put a Cursor-only rule into `cursor-rules/shared/`, and use an absolute path if your Cursor build does not expand `~` there.

`scripts/propagate-agents.sh` keeps the synchronized copy outside Prettier by adding `/AGENTS.md` to a detected formatter project's `.prettierignore`. Its `--check` mode names incompatible copies using the project's installed formatter with a ten-second limit; it installs nothing. Without the formatter it verifies the explicit exclusion and diagnoses a missing rule. The commit preflight refuses unrelated local `.prettierignore` edits and keeps the red-CI skip for both the copy and its formatter exclusion. See [project setup](SETUP_NEW_PROJECT.md) for review, adoption and custom ignore paths.

### Codex

Codex reads the project's root `AGENTS.md` by itself too. In a repository that also has an `AGENTS.override.md`, Codex reads only the override, and the first line of every override sends the agent to open `AGENTS.md`.

Codex takes user skills from `~/.agents/skills` and follows links there. Other tools install their own skills into the same folder, so the link script runs `scripts/link-codex-skills.py`, which gives every skill of this clone its own link `~/.agents/skills/<name>` pointing at `~/.claude/skills/<name>`. The script considers a link its own when the link leads into `~/.claude/skills` or into `skills/` of this clone. It creates missing links, repoints its own links with a wrong target and removes its own links whose skill is gone. A folder, a file or a link to anywhere else stays as it is, even under the name of one of our skills, and the script names it in its output, because Codex then loads that entry instead of ours. A copy of one of our skills left by hand in `~/.codex/skills/<name>`, the older Codex folder, would load next to the link and drift from the source, so the script moves it to `~/.codex/skills.bak.<date>/`. `python3 scripts/link-codex-skills.py --dry-run` prints what it would change. The sync script of third-party skills runs it too, so pack skills reach Codex as soon as their submodules are filled. Codex shows some pack skills with a prefix of the pack, such as `modern-python:modern-python`. `codex debug prompt-input </dev/null` prints the skill list Codex gives the model.

When the linker reports a collision for a skill that you know is an old copy of this profile, adopt that copy explicitly: `python3 scripts/link-codex-skills.py --adopt-copy ai-task-teamlead --dry-run`, then repeat without `--dry-run`. Repeat `--adopt-copy NAME` for each selected skill. The complete local directory, including local edits and references, is saved outside skill discovery in `~/.agents/skills.bak.<date>/NAME`, then replaced with the profile link. Other entries stay untouched; unknown names, ordinary files and foreign links are refused. A second run changes nothing for the adopted skill. A collision warning means Codex still loads the local copy; it does not mean that copy is current. Already running agents may retain loaded instructions; use a fresh context to evaluate the linked version.

To use Codex as an `ai-task` worker, follow "Native Codex CLI" in [docs/ai-task.md](docs/ai-task.md). Codex loads instruction files only up to `project_doc_max_bytes`, 32768 bytes by default, and cuts the rest. That section gives the larger value the `ai-task` policy passes to its Codex workers and the same setting for an interactive Codex in `~/.codex/config.toml`. Set it before a repository's override grows past the default.

## Keeping a second machine in sync

Two clones of this repository share the remote but not the machine-local files: the root shared-rules links, the Codex links in `~/.agents/skills`, the identity guard copy in your global hooks folder and `.venv`. A `git pull` does not run the link scripts, but the per-skill links in `~/.agents/skills` rebuild themselves at the start of the next Claude Code or ZCode session (`session-relink-skills.py`), so a skill added or renamed upstream becomes loadable without a manual relink; a Codex session picks it up after any Claude Code or ZCode session on the same machine. The rest still needs the block below. Run this on the second machine whenever you sit down at it:

```bash
git pull
./scripts/link-symbolic-folders.sh
./scripts/sync-third-party-skills.sh
scripts/install-identity-guard.sh
```

The link script points the profile at the pulled tree, and after a skill rename upstream it replaces the old-name Codex links with the new ones. The sync script links new or moved third-party skills. The installer copies the guard rather than linking it, so a fixed guard reaches your hooks folder only when you run it again.

## Third-party skills

External skill packs are listed in `third-party-skills.json` and live as submodules under `third_party/`. The sync script initializes the submodules, installs the declared Python tools into `~/.venv/<repo-name>/` virtual environments when you pass `--install-tools` (`-InstallTools` on Windows), runs the declared installers and links the skills into `skills/`. `AI_SDLC_KIT_TOOL_VENV_ROOT` moves the virtual environments elsewhere.

**Close agent clients before using `--remote` or `-Remote`.** The sync
checks out unreviewed upstream revisions before scanning. Existing skill
links already point into those directories. To request an upstream update,
run the following command.

```bash
./scripts/sync-third-party-skills.sh --remote
```

Review `git diff --submodule` and `git diff --cached --submodule` before
committing changes or reopening clients. See the [threat model](docs/threat-model.md).

### Scanning third-party packs

The sync script scans third-party skills with [SkillSpector](https://github.com/NVIDIA/SkillSpector) before it links them: every pack after `--remote`, and a pack the run adds, either a new entry of `third-party-skills.json` or an installer's output. A plain sync skips the scan for a Git pack only when its staged submodule pointer matches the pointer in HEAD. For a new or changed pointer, the sync checks any configured pin and repeats the scan before linking, even for a pack without `revision`. Gradio follows the installer rules below. Install the pinned version once:

```bash
uv tool install --python 3.13 'git+https://github.com/NVIDIA/skillspector.git@v2.13.4'
```

Use Python 3.13 for the scanner on macOS. With Python 3.14, building its yara-python dependency from source can fail on the OpenSSL headers. The development environment can keep Python 3.14.

A pack in `third-party-skills.json` can set `revision` to a full commit ID for the first checkout. Git stages that revision and the sync scans it before linking. On a retry with a staged submodule and no committed pointer, the sync checks the pin again and repeats the scan. Once the pointer is committed, Git provides the version. An explicit `--remote` still requests an upstream update.

The Gradio CLI fetches skills from a moving branch even when the CLI version is fixed. The sync instead downloads the five files listed in `scripts/install-gradio-skills.py` from one upstream commit and verifies each SHA-256 before placing the pack. To change the pin, review all five files, update the revision and hashes together and test a fresh install with both skills scanned. Existing packs stay in place. A full tools sync or a retry with an unlinked pack scans it again. If an earlier install left an incomplete pack, preserve it outside `third_party/` before retrying. Do not waive a failed scan.

The version is pinned because the accepted findings in `third-party-skills.baseline.json` are SkillSpector fingerprints, and another version may compute them differently, so accepted findings would come back as new ones. To move to a newer release, change the version in `scripts/skill-scan.py`, install it, rerun the scan with `--all` and accept the findings again.

`scripts/skill-scan.sh --all` runs the same scan by hand, and `scripts/skill-scan.sh third_party/<pack>` scans one pack. The scan covers the skills the link script would link from a pack. It reads a submodule as committed at its HEAD, so `node_modules` or `__pycache__` left by your own runs do not count, and it skips a skill whose name a local folder in `skills/` already takes. Each scan runs only the static analysis (`--no-llm`), so no file content leaves the machine; SkillSpector sends only dependency names and versions to OSV.dev. A scan stops after 300 seconds per skill, and `SKILL_SCAN_TIMEOUT` changes that.

Every skill gets one of three answers. SAFE and CAUTION let the sync go on, and CAUTION prints the findings. DO_NOT_INSTALL stops the sync before linking and names the skill and its findings, and so does a scan that failed or could not inspect everything (INCOMPLETE). After `--remote` the sync then returns the submodules to their pinned commits, because the existing links in `skills/` already point into them. Without SkillSpector, `--remote` stops before it pulls anything and prints the install command.

You triage each finding yourself. A pack that should not land is dropped from `third-party-skills.json` or stays at its old pin. A false positive, or a finding you accept, goes into the baseline with its reason:

```bash
scripts/skill-scan.sh accept third_party/<pack>/<skill folder> --reason "why this is fine" --rule <rule id>
```

Without `--rule` the command accepts every current finding of that skill. `--what incomplete` accepts the gaps of an incomplete analysis instead, after you have read those files yourself. After `--remote` the accept reads the checked-out commit, so first check the pulled one out again with `git submodule update --init --remote third_party/<pack>`. Commit the baseline together with the new pin.

SkillSpector can also ask a model to read the skill. That pass sends file contents to the model provider, so the scripts never run it. To run it by hand on one skill, use your local Claude login: `SKILLSPECTOR_PROVIDER=claude_cli skillspector scan <skill folder>`.

The kit keeps no copies of other authors' skills: every pack comes from its upstream repository. To change an external skill for yourself, see [docs/external-skills.md](docs/external-skills.md).

### Playwright browser automation (`playwright-skill`)

The pack comes from [lackeyjb/playwright-skill](https://github.com/lackeyjb/playwright-skill) into `third_party/playwright-skill`. Agents load `skills/playwright-skill` from the profile only, and `ai-task` never installs Playwright into a project. To use it:

1. Run `./scripts/sync-third-party-skills.sh` so the submodule is filled.
2. Install the browsers in the project where you run the end-to-end tests, usually `npx playwright install` from that project's `package.json`.
3. Set the `web-e2e` verify profile in that project's `.ai-task/policies/default.toml`, see [docs/ai-task-verify.md](docs/ai-task-verify.md).

### Retro skills (kaizen, lessons-learned)

The sync installs `lessons-learned`. The table also lists `kaizen` for context. It remains optional and outside the automatic install. See [external skills](docs/external-skills.md) for the scan results.

| Skill | Upstream |
|--------------|----------|
| `skills/kaizen` | [NeoLabHQ/context-engineering-kit](https://github.com/NeoLabHQ/context-engineering-kit) (`plugins/kaizen/skills/kaizen`) |
| `skills/lessons-learned` | [aplaceforallmystuff/claude-lessons-learned](https://github.com/aplaceforallmystuff/claude-lessons-learned) |

For an analysis of Claude Code session transcripts, see [agent-retro](https://github.com/giannimassi/agent-retro) in [docs/ai-task-decisions.md](docs/ai-task-decisions.md). It is not a submodule here.

## Claude Code hooks

The link script makes the hooks available as `~/.claude/hooks` and then registers them in `~/.claude/settings.json` through `scripts/register-claude-hooks.py`. You do not edit the file by hand. This kit ships three hooks, `telegram-notify.py`, `closing-check-reminder.py` and `session-relink-skills.py`. The registrars also know a lint gate (`lint-gate.py`) and a guard against CI polling loops (`no-expensive-ci-polling.py`), which this kit does not ship, and skip them while their files are missing from `~/.claude/hooks`.

| Hook | Event | When it fails | What it does |
|------|-------|---------------|--------------|
| `closing-check-reminder.py` | `PostToolUse`, matcher `Bash` | lets the call through (`onFailure: "continue"`, timeout 10 s). The hook runs after every shell command, so a hook that cannot start must not break the shell, and the reminder is advice, not a gate | After a `git push` to `main` or `master` (an explicit refspec such as `HEAD:main`, or a bare push from a checkout on that branch) and after `gh release create`, it adds a reminder to the agent context: run the `sdlc-closing-check` skill before reporting the work done, starting with a retroactive backlog task if the work has none. It stays silent for other branches, tags, `--delete`, a rejected push and text in quotes or here-documents. It exists because the skill relies on the agent remembering it, and a push looks like the end of the work. Codex and ZCode get the same hook (see the sections below); Cursor and Devin have no local hooks |
| `session-relink-skills.py` | `SessionStart` | lets the session start (`onFailure: "continue"`, timeout 30 s). A session must never fail over a profile repair | Rebuilds the per-skill links in `~/.agents/skills` so they match `skills/` of the current checkout (it runs `scripts/link-codex-skills.py`). A `git pull` that brought a new or renamed skill leaves those links stale. The hook refreshes them at session start. The hook writes nothing to stdout, prints at most one stderr line, and exits 0 on every failure, including a profile that does not point at this clone |
| `telegram-notify.py` | `Notification` and `Stop` | lets the session go on (timeout 30 s) | Sends a Telegram message when Claude Code shows a notification, and when a turn ends in a session that has changed at least one file. A notification and the stop of the same turn within 25 seconds give one message. A backlog whose closed tasks are done, deferred or canceled (`- [x]`, `- [~]`, `- [c]`) with none open counts as fully delivered. Registered only when its config exists, see below |

The registrar only adds and updates. Every key, event and hook you already have stays where it is. A hook of this repository that is already registered, found by its file name in a command of the same event, keeps its command and extra keys such as `statusMessage`; the script sets only `timeout` and `onFailure`. A hook whose file is missing from `~/.claude/hooks` is skipped. Before a write it saves the old file as `settings.json.bak.<date>`, and a run with nothing to add does not touch the file. A file that is not valid JSON, or whose `hooks` has an unexpected shape, is left as it was, and the link script prints a warning.

To see the change before it is made, run the registrar alone:

```bash
python3 scripts/register-claude-hooks.py --dry-run
```

The resulting entries look like this (the Telegram ones only with its config):

```json
{
  "hooks": {
    "PostToolUse": [
      { "matcher": "Bash",
        "hooks": [{ "type": "command", "command": "python3 \"$HOME/.claude/hooks/closing-check-reminder.py\"", "timeout": 10, "onFailure": "continue" }] }
    ],
    "SessionStart": [
      { "hooks": [{ "type": "command", "command": "python3 \"$HOME/.claude/hooks/session-relink-skills.py\"", "timeout": 30, "onFailure": "continue" }] }
    ],
    "Stop": [
      { "hooks": [
        { "type": "command", "command": "python3 \"$HOME/.claude/hooks/telegram-notify.py\"", "timeout": 30 } ] }
    ],
    "Notification": [
      { "hooks": [{ "type": "command", "command": "python3 \"$HOME/.claude/hooks/telegram-notify.py\"", "timeout": 30 }] }
    ]
  }
}
```

The Telegram hook reads the bot token from `~/.claude/channels/telegram/.env` (`TELEGRAM_BOT_TOKEN=...`) and the chat id from the first entry of `allowFrom` in `~/.claude/channels/telegram/access.json`. Install the Telegram channel plugin of Claude Code and run its pairing command, `/telegram:access` in a Claude Code terminal: it writes both files. Then run the link script again, and it registers the hook.

The project Stop hook below stays in the project file `.claude/settings.json` and is never copied into your user settings.

### The same hooks in Codex

In the same step the link script runs `scripts/register-codex-hooks.py`, which gives Codex the closing-check reminder. Codex registers the same script from `~/.claude/hooks` in `~/.codex/hooks.json` (or `$CODEX_HOME/hooks.json`). The merge works as for Claude: your entries stay, our entries are found by file name, and only `timeout` is set.

| Hook | Codex event | What changes against Claude Code |
|------|-------------|----------------------------------|
| `closing-check-reminder.py` | `PostToolUse`, matcher `^Bash$`, timeout 10 s | the same script as under Claude Code. Codex sends a shell call as `tool_name` `Bash` with `tool_input.command` and a string `tool_response`; the script reads both. Delivery of `additionalContext` to the model remains unverified |

Codex runs a hook from `hooks.json` only after you trust it, and it stores the trust in `~/.codex/config.toml` under `[hooks.state."<path>/hooks.json:<event>:<group>:<handler>"]` as `trusted_hash`. The registrar asks Codex for the key and hash of each of our hooks (`codex app-server`, method `hooks/list`) and writes the trust through Codex's own config writer, which keeps the comments and layout of `config.toml`. It trusts only entries of our `hooks.json` whose command names one of our scripts, leaves a hook you disabled disabled, and does nothing when everything is already trusted. Without the `codex` binary it registers the hooks and says they are not trusted yet. The `ai-task` Codex worker runs with the same Codex home, so it gets the saved trust and needs no `--dangerously-bypass-hook-trust`. That flag would also run any hook that the project under work carries in its own `.codex` folder.

The hash covers the declaration (event, matcher, command, timeout), not the script file, so a `git pull` of a hook keeps it trusted. A changed command, or a new group of yours placed before ours in `hooks.json`, makes the hook untrusted, and Codex then skips it with a warning. Run the link script again in that case, or run the registrar alone; `--dry-run` prints the change of `hooks.json` and asks Codex nothing:

```bash
python3 scripts/register-codex-hooks.py --dry-run
```

### The session hook in ZCode

ZCode reads the same `~/.agents/skills` as Codex and has no Codex trust gate, so the same link step runs `scripts/register-zcode-hooks.py`, which merges the session hook and the closing-check reminder into `~/.zcode/cli/config.json` and switches the hook runner on (`"hooks": {"enabled": true}`); without `enabled` a configuration hook never fires. The merge works as for Claude: every other key of the config and every event, matcher group and hook you already have stays, and only `timeout` is set. Before a write the old file is saved as `config.json.bak.<date>`, and a run with nothing to add does not touch it.

| Hook | ZCode event | What it does |
|------|-------------|--------------|
| `closing-check-reminder.py` | `PostToolUse`, matcher `^Bash$`, timeout 10 s | the same script as under Claude Code. ZCode names its shell tool `Bash` in its own logs and sends `tool_name`, `tool_input` and `tool_response` in the hook input (read from the bundled ZCode CLI 0.17.x); it has the same `additionalContext` output field in its hook schema. Confirmed in an isolated CLI 0.17.3 session with this hook enabled (see below) |
| `session-relink-skills.py` | `SessionStart`, no matcher, timeout 30 s | the same relink of `~/.agents/skills` as in Claude Code (see the table above). The hook exits 0 on every failure, so a broken relink never blocks a session start |

Codex has no session-start event, so a Codex-only stretch between pulls keeps the old links until a Claude Code or ZCode session starts on the same machine or you run the link script. The hook covers that gap in practice, because the tools that read `~/.agents/skills` are the ones that rebuild it.

### Running the bundled ZCode CLI on macOS

If a direct link to `glm/zcode.cjs` reports `cannot locate CLI ZCode Built-in Provider Config`, check that both files below exist. Save the old link before replacing it. Install this script as a new executable file at `~/.local/bin/zcode`. Writing through the link would overwrite the application bundle.

```sh
#!/bin/sh
resources=/Applications/ZCode.app/Contents/Resources
if [ -z "${ZCODE_BUILTIN_PROVIDER_CONFIG_FILE+x}" ]; then
    export ZCODE_BUILTIN_PROVIDER_CONFIG_FILE="$resources/config/provider/zcode-builtin.json"
fi
exec "$resources/glm/zcode.cjs" "$@"
```

The wrapper preserves an explicit configuration path. Check `command -v zcode` and `zcode --version` after an update. To undo the change, replace the wrapper with the saved link.

A plain `zcode --prompt` still needs a model in the personal profile. If you see `Select a model before sending a message`, choose an available model in that profile. Check registration with `python3 scripts/register-zcode-hooks.py --dry-run`.

For a managed task, use the [existing login seed](docs/ai-task.md) and select the model for that run. If the bundled catalogue lacks the model, set `catalog` to the absolute path of the matching official `zcode-builtin.json` from the desktop installation. On Apple silicon with ZCode 3.19.0, look under `~/.zcode/v2/runtime/provider/darwin-aarch64/3.19.0/` in the directory for your endpoint. Verify the catalogue and account before running. The example uses revision 48 and an existing Individual Coding Plan. Set `task` to the intended task ID.

```sh
ZCODE_BUILTIN_PROVIDER_CONFIG_FILE="${catalog:?set catalog}" \
  ai-task run "${task:?set task}" --backend zcode \
  --zcode-model account:zai-individual-coding-plan/GLM-5.4 --zcode-effort high
```

The runner checks model availability and writes the selection to its private copy. The seed and personal defaults stay unchanged. Managed tasks normally disable hooks.

To check the reminder, enable the Bash `PostToolUse` hook in a disposable profile and use a local bare Git remote. Confirm that a successful push targeting `main` or `master` emits the reminder in `additionalContext`. A rejected push or a push targeting only another branch should produce no reminder. The hook checks these names even when the remote has a different default branch. Delivery alone cannot prove the agent followed the reminder.

### The project Stop hook of this repository

The project hook in `.claude/settings.json` runs `scripts/check-delivery-artifacts.py --stop-hook` when Claude Code stops here. It looks for task IDs newly marked `[x]` in changed or new Markdown files in `BACKLOG.md` and `backlog/`. A missing `CHANGELOG.md` counts as having no entries.

The comparison uses the first available commit among `@{upstream}`, `origin/HEAD`, `origin/main` and `HEAD`. A remote-tracking base includes unpushed changes in the comparison. With only `HEAD`, the check covers uncommitted changes. Without a base commit it returns no reminder.

With a readable transcript, the hook filters missing entries to IDs in the session’s tool inputs. If the transcript path is missing or the file cannot be opened, it checks **all** newly closed IDs, including other sessions’ work. A readable transcript with no matching tool inputs selects none. Invalid UTF-8 stops the check without a reminder.

A missing entry in scope triggers a block decision with the task IDs. Check who closed each task before editing shared files. The hook skips a repeat stop with `stop_hook_active` set. Local `.claude/settings.local.json` and `.claude/worktrees/` stay untracked.

## Global identity guard (every GitHub repository)

The identity guard is a global pre-push hook for every repository on the machine. On a push to a `github.com` remote it searches the pushed tree for the strings of your denylist, such as an employer or client name, and blocks the push on a match. A leaked identity on a public remote cannot be taken back, so the guard blocks rather than warns.

The quickstart installs it:

```bash
scripts/install-identity-guard.sh
```

The installer copies `scripts/git-hooks/identity-guard-pre-push.sh` to `pre-push` in your global hooks folder, by default `~/.config/git/hooks/pre-push`. It creates `~/.config/git/identity-denylist.txt` from the placeholder file `scripts/git-hooks/identity-denylist.example.txt` when you have none. It sets the global `core.hooksPath` only when it is unset, and otherwise installs into the folder that value names. Running it again changes nothing when the guard is current and updates an older copy of it. When the folder already holds a different `pre-push`, the installer refuses and exits 1. Merge the two hooks by hand. The guard runs only each repository's own `.git/hooks/pre-push` after its check, so a global hook you move aside stops running unless you put it there. Fill the denylist with your real strings, one per line. The real denylist is never committed.

After its check the guard runs the repository's own `.git/hooks/pre-push`, found through the common git folder, and returns its exit code.

A global `core.hooksPath` has a side effect in every repository on the machine: git then ignores `.git/hooks`. The guard hands over only `pre-push`, so repository-local `pre-commit` or `commit-msg` hooks stop running. A repository that needs them sets them up in the global hooks folder, or uses a hook manager that writes there. `IDENTITY_GUARD=warn git push` turns a match into a warning, and `git push --no-verify` skips all hooks. `bash scripts/git-hooks/identity-guard-selftest.sh` checks the guard in a temporary home folder and never touches your real configuration.

## The ai-task CLI

Use `ai-task backlog-order` to sort a backlog without initializing the project. You can also [track external results](docs/ai-task.md#external-results) in a manual Git project. Managed runs use a separate project runtime.

The link script installed the shim. Check it:

```bash
ai-task --help
```

If the shell answers `command not found`, add `~/.local/bin` to PATH as in the quickstart. Without PATH you can run `scripts/ai-task.sh --help` from the clone.

From the project's main checkout run `ai-task lifecycle status`. For a new project that needs managed runs, use `ai-task init` or the `ai-task-init` skill. A legacy runtime needs a separate [migration during downtime](docs/ai-task.md#manual-migration-during-guaranteed-downtime). Read the [platform requirements](docs/overview.md#check-the-platform) before opting in. The executable stays in the kit clone.

After updating this clone, an existing opt-in project keeps missing retention sections legacy-disabled during ordinary `ai-task policy sync`. If the project already authorizes standing bounded housekeeping, review and apply the coordinated migration explicitly:

```bash
ai-task policy sync --adopt-retention --dry-run
ai-task policy sync --adopt-retention
ai-task policy sync --adopt-retention  # repeating the command refreshes the baseline and keeps the current receipt
```

The preview names legacy gaps and explicit custom choices; the apply preserves false gates, zero/custom budgets, local limits, recipes and producer declarations. It writes an anonymized receipt below `.ai-task/cleanup/`. Keep the generated policy diff in a tracked policy repository, but do not commit the runtime receipt. Without prior standing authorization, stop after the preview and obtain the project choice.
