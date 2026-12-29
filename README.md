# ai-sdlc-local-kit

Use Claude Code, Cursor or Codex to plan a change, split it into tasks and
check the result in your own Git project. Start with [one worked example](docs/overview.md).
Choose one task in chat, a fresh session per task in the same checkout, or
a teamlead coordinating workers in separate Git worktrees.

[Set up the kit](SETUP.md) once per machine and [connect a project](SETUP_NEW_PROJECT.md).
Review the profile links, hook registrations and global Git settings before
running the installers. You can try `bin/ai-task --help` in the clone first.

## What changes in v2?

| If you used v1 | What to do in v2 |
|---|---|
| You worked from a backlog in chat | Keep that workflow. Refresh both shared rules files, including `AGENTS.conventions.md`. The new [closing check](skills/sdlc-closing-check/SKILL.md) covers pushes and rollouts. |
| You generated a backlog index | [Refresh the index and its CI guard together](docs/ai-task-backlog-contract.md#the-generated-index-root-backlogmd). The v2 marker gives the command for a standalone checkout. |
| You ran managed workers | Check `ai-task lifecycle status` in the primary checkout first. New projects get a resource journal. Existing legacy state needs [a separate migration during downtime](docs/ai-task.md#manual-migration-during-guaranteed-downtime). Updating the kit does not migrate a project. |
| You coordinated several sessions | Track actual worker events and [independent review against a commit](docs/ai-task.md#independent-review-and-timing-through-the-accepted-commit). You can also configure [ZCode](docs/ai-task.md#opt-in-zcode) explicitly. |
| You kept builds or verification copies outside the project | [Register and audit them](docs/ai-task.md#external-results), even without a runtime. You control retention separately. |
| You installed third-party skills | [Upgrade the profile beside v1](docs/external-skills.md#upgrade-the-profile-from-v1). Review the [pinned selection and exclusions](docs/external-skills.md#default-selection) before switching clients. |

## What is inside

| Folder | Role |
|--------|------|
| `skills/` | Agent skills (`*/SKILL.md`) for Claude Code, Cursor and Codex. |
| `cursor-commands/` | Cursor slash commands, linked at `~/.cursor/commands`. |
| `context/` | `AGENTS.md`, the shared policy for Cursor, Claude Code and Codex, plus `AGENTS.conventions.md` and `CLAUDE.md`. |
| `bin/ai-task`, `scripts/ai_task/` | The `ai-task` CLI: runs backlog tasks through Claude Code, Cursor or Codex in separate worktrees and records each run. |
| `scripts/link-*`, `scripts/sync-*` | Link the clone into your profiles and sync third-party packs. |
| `docs/` | How the parts work: the [overview](docs/overview.md), the [threat model](docs/threat-model.md), [connecting external skills](docs/external-skills.md) and the reference docs. |

Third-party skill packs are not vendored here. `third-party-skills.json` lists
their upstream repositories, and `scripts/sync-third-party-skills.sh` pulls them;
see [docs/external-skills.md](docs/external-skills.md).

The [project Stop hook](SETUP.md#the-project-stop-hook-of-this-repository)
checks for missing changelog entries when you maintain a backlog in the kit
clone itself. The installer leaves this check local to the clone.

## Which checks can I run?

Try the [CLI workflow](docs/overview.md#coordinate-workers-in-separate-checkouts)
in a disposable project. The kit omits the `tests/` suite, including the
Claude session fixtures and the Python test loader. References to those
files describe how a test checks behavior.

The isolated macOS acceptance harness needs its own trusted installation.
The kit omits its entry point (`tests/mac_delivery_smoke.py`), companion
`tests/fixtures.py` and issuance observer (`tests/mac_observer/`). Ordinary
Git worktrees need none of them. The separate
[macOS diagnostic](scripts/ai-task-macos/README.md) tests guest access
with a locally supplied kernel.

Other components you may see mentioned are also outside the kit.

- a pre-push privacy scan, a maintenance audit script, a lint gate and a
  CI-polling hook for Claude Code;
- skills for a pipeline that runs tasks from GitHub issues on a build host
  (`ai-wave-*`), host setup skills (`infra-*`) and a web UI design skill
  (`dev-web-ui-design`);
- architecture decision records (ADRs), task reports and a backlog.

Skills such as `ai-task-retro` call your clone "the profile repository" and file
improvement tasks into its `BACKLOG.md`. Create that backlog with the
`sdlc-backlog-add` skill when you first need it.

## Slides

`docs/ai-sdlc-overview.build.js` is a short deck about the approach, in Russian.
`scripts/build-decks.sh` builds it into `docs/ai-sdlc-overview.pptx` with Node.js.
Install LibreOffice to produce a PDF too.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Issues are welcome, and an accepted pull
request comes into the next release with credit to you.

## License

MIT, see [LICENSE](LICENSE).
