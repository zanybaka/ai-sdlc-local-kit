# New project setup (shared agent rules)

Use this after [SETUP.md](SETUP.md), once the ai-sdlc-local-kit clone is linked into your profile. Here you connect a project to the shared rules.

A project needs copies of the shared `AGENTS.md` and `AGENTS.conventions.md`. You may add an `AGENTS.override.md` for project rules. `scripts/propagate-agents.sh` installs both copies. In a public project it does not touch `.gitignore`, so add the lines yourself, or a later `git add .` publishes the copies:

```bash
printf '/AGENTS.md\n/AGENTS.conventions.md\n' >> <project>/.gitignore
```

The project's root `AGENTS.md` is a real file, a copy of `ai-sdlc-local-kit/context/AGENTS.md`. `AGENTS.conventions.md` sits beside it as a copy of `ai-sdlc-local-kit/context/AGENTS.conventions.md`. Cursor and Claude Code read the root `AGENTS.md`, which points to the conventions file. In a trusted project, Codex loads the root `AGENTS.override.md` if present and otherwise loads `AGENTS.md`. Start each override with the [required first line](context/AGENTS.md#project-specific-overrides) so Codex opens the shared rules too. The shared writing rule lives inside `AGENTS.md`, so a project needs no `.cursor/rules/*.mdc` and no links into ai-sdlc-local-kit.

Where the copies live depends on the repository's visibility.

- **Private repository:** the copies are committed. Because they are real files, they also work in cloud and mobile checkouts, where ai-sdlc-local-kit is absent.
- **Public repository:** the copies stay on your machine, `/AGENTS.md` and `/AGENTS.conventions.md` are in `.gitignore`, and nothing commits them. The canon is not published there and has no short public version. A cloud session in a public repository runs without the canon.

`propagate-agents.sh` reads visibility with `gh repo view --json isPrivate`. Without an answer (no `gh`, no access, an origin outside GitHub) it treats the repository as public, as the canon requires.

Run `scripts/propagate-agents.sh` from the kit root. For project Git operations and `ai-task` commands, use the target project’s primary checkout.

Use the script in the primary checkout. A copy in a linked worktree would read that tree's rules and look for projects beside it. In every mode it exits with status 1 before scanning or writing, even if you specify a project. The error shows a Bash command with `--check`. If Git cannot confirm the primary checkout path, as can happen with `--separate-git-dir`, go to the primary checkout root and run `bash scripts/propagate-agents.sh --check`. Review the results before choosing a write mode.

## Connect or refresh one project

```bash
scripts/propagate-agents.sh <project>      # folder name (sibling of ai-sdlc-local-kit) or a path
```

The script creates `<project>/AGENTS.md` and `<project>/AGENTS.conventions.md` as copies of the shared sources, or reports "up to date" when they already match. For a public repository it also prints `local copy only (...)` and warns when a copy is tracked or not ignored. Add the `.gitignore` lines yourself. Running it again changes nothing that is already right.

## Refresh every connected project at once

After an edit of `context/AGENTS.md` or `context/AGENTS.conventions.md`, refresh all projects that already carry a copy:

```bash
scripts/propagate-agents.sh            # refresh local files and show the changes without committing
scripts/propagate-agents.sh --check    # report only: which copies are stale, exit 1 if any
scripts/propagate-agents.sh --commit   # writes, then commits and pushes each private project
```

For public projects and projects with unknown visibility, both the default mode and `--commit` refresh local copies and can update `.prettierignore` in projects that use Prettier. Neither mode commits or pushes changes in these projects. Their summary lists the projects under `local only (never committed):`. The `--check` mode reports differences without writing files. It exits before checking visibility or printing that summary.

When `--commit` cannot push a project's sync commit, the summary lists that project after `committed but NOT pushed:` and the run exits 1. The commit stays in the project's local branch; push it after resolving the divergence, then run `--check`.

The scan touches only projects that are already connected, whose `AGENTS.md` is a copy of the shared source. A project with no `AGENTS.md`, or with its own unrelated one, is left alone. In a real terminal the default and commit modes then offer to connect each unconnected git project (`connect <name>? [y/N]`); a non-interactive run only lists them. The single-project form above connects one explicitly.

Projects that declare Prettier in their root package manifest or scripts receive additive `/AGENTS.md` and `/AGENTS.conventions.md` rules in `.prettierignore`. The shared copies keep their exact bytes while the project's ordinary source files retain their formatting checks. Sync adds the rules after existing patterns, preserves their contents and does not duplicate its own final rules. The review and commit modes also repair a missing exclusion when the canon copy is already current. A commit refuses unrelated local edits to `.prettierignore`; a prior review run's exact generated addition is accepted.

`--check` writes nothing and names each incompatible project. When that project's local `node_modules/.bin/prettier` is installed, it runs `--check` on the shared-rules files present there with a ten-second limit. It never downloads a formatter or runs a package-manager command. Without an installed formatter, it checks the explicit final exclusions and reports a missing rule with an installation diagnostic; this fallback does not claim to have run the formatter. A project with custom `--ignore-path` options needs its own matching exclusions. The existing red-CI skip covers `.prettierignore` too, so fix the failing formatter in that project before asking ordinary `--commit` to sync it.

### `--commit` safety

`--commit` checks every private project it would touch before it commits anything: each one has to be on its default branch, with no unpushed commits and a clean index. If one fails, the script lists the offenders and does nothing, so a sync never lands on your feature branch or carries unrelated local commits along.

## Taking a committed copy out of git in a public repository

A public repository may still have `AGENTS.md` or `AGENTS.conventions.md` in git, and `propagate-agents.sh` warns about it. You move them out by hand, once per repository.

```bash
cd <project>
git switch main && git pull --ff-only
git rm --cached --ignore-unmatch AGENTS.md AGENTS.conventions.md  # the files stay on disk
printf '/AGENTS.md\n/AGENTS.conventions.md\n' >> .gitignore
git add .gitignore
git commit -m "chore: keep the shared agent rules out of git"
git push
git check-ignore -q AGENTS.md && git check-ignore -q AGENTS.conventions.md && echo "ignored"
git ls-files -- AGENTS.md AGENTS.conventions.md  # expect no output
```

Git history keeps every old version of the file, and anyone can still read it in earlier commits. That is accepted, because the canon is written for public readers. Purging the history would rewrite every commit of the repository and is not part of this migration.

## Runtime directories and project linters

After opting into `.ai-task`, keep its runtime tree out of project lint discovery
as well as Git. ESLint flat config does not read `.gitignore` or `.git/info/exclude`.
For JavaScript/TypeScript, add a separate global object to the exported config array:

```javascript
{ ignores: ["**/.ai-task/**"] },
```

The owned additive template is
`skills/ai-task-init/templates/eslint-runtime-ignore.mjs`. Keep its object free of
`files`, `rules` and other keys so it excludes runtime scripts and nested worktrees
globally, retaining ordinary source checks and the project's TS parser.
Init reports existing ESLint coverage as `unknown` and gives this advisory without
rewriting configuration, installing tools or creating a gate. For custom configs
check the actual `--config` target; legacy ESLint uses `ignorePatterns` with the
same pattern. Confirm with an installed linter that invalid runtime files at root
and nested depths are ignored and the same invalid ordinary source fails.
Other stacks need their own exclusion rules; see `docs/ai-task.md`, "Runtime
exclusion from lint discovery".



### Local storage for repositories and runtime artifacts

For local development with ai-task, use Git worktrees on the host. No virtual
machine setup is required. See [planning storage and maintenance windows](docs/ai-task.md#planning-storage-and-maintenance-windows)
for storage limits. Host delivery requires Git with `show-ref --exists` and
reflogs. From the target project's primary Git checkout, check `ai-task lifecycle status`
and inspect any existing runtime before setup. For a new project opting into
managed delivery, run `ai-task init` there. In a working v2 project, preview
`ai-task plan --strict --batch 1 --json` and use `ai-task run TASK` only for
an eligible task, replacing `TASK` with its ID. An existing legacy project requires
[forward-only migration](docs/ai-task.md#manual-migration-during-guaranteed-downtime)
in a planned idle window. Never reinitialize it to bypass the migration.
The [managed output trial](docs/ai-task.md#managed-outputs-on-an-isolated-mac)
uses a separate protected volume and no VM. The installed storage owner
requires an independent installer to authenticate the session and confirm
that the volume is detached. A normal setup grants no removal rights to
a new checkout. Do not copy test markers or credentials into a project.

Keep repositories, `.ai-task` artifacts and rebuildable caches outside synchronized storage. A `.nosync` suffix is not independent storage: Apple warns that excluded items remain bound to the synchronized parent, including its deletion or local eviction ([iCloud Design Guide](https://developer.apple.com/library/archive/documentation/General/Conceptual/iCloudDesignGuide/Chapters/iCloudFundametals.html)). Choose the location explicitly; setup never renames projects or changes cloud/security preferences. On Darwin, explicit cleanup/preservation retains metadata-proven `SF_DATALESS` placeholders with unverified contents instead of reading, copying or materializing them. A native removal timeout leaves a compact removal receipt and stops automatic retries; inspect the receipt, remaining source and restore records before retrying. See `docs/ai-task.md` for cooperative metadata bounds and provider limits.
