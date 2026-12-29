# External skills

This kit ships only its own skills. Skills from other authors stay in their
upstream repositories. The first sync checks out the commits listed in
`third-party-skills.json` under each author's license. Review the staged
submodule pointers before committing them in a fork.

## Default selection

With `--install-tools` the kit installs seven pinned Git packs and the two
Gradio skills. Both linkers use SkillSpector's selection from the configured
packs. They skip unrelated directories under `third_party/`. Review each
`CAUTION`, including any known gaps recorded in the [scan baseline](../third-party-skills.baseline.json).
A refusal or an unaccepted gap stops installation.

Three upstream skills are outside the default set. SkillSpector refused
`py-git-hooks` and `adr-skill` and could not finish checking `kaizen`. Use the
project's ADR format for decisions and the built-in retrospective procedure
for routine tuning. References to these optional skills apply only when you
have separately reviewed and installed them. To revisit the selection, review
the upstream files, run the scanner and update the pack list in your fork.

## Upgrade the profile from v1

Keep your v1 checkout in place and install v2 beside it. This works whether
the first v1 sync stopped because Git ignored `third_party/` or you already
have local submodules. Updating in place can leave old skill links active,
reuse an older Gradio pack or stop on a staged commit that differs from a pin.

1. Close your agent clients. In the v1 checkout, inspect `git status --short`,
   `git diff --cached --submodule` and `git submodule foreach 'git status --short'`.
   Keep local edits, ignored settings and submodule checkouts there.
2. In the parent directory, use an unused destination. Run this block in Bash.

   ```bash
   git clone https://github.com/zanybaka/ai-sdlc-local-kit.git ai-sdlc-local-kit-v2 &&
     cd ai-sdlc-local-kit-v2 &&
     uv tool install --python 3.13 'git+https://github.com/NVIDIA/skillspector.git@v2.13.4' &&
     ./scripts/sync-third-party-skills.sh --install-tools
   ```

   Review each `CAUTION` and the staged pointers. Stop on a failed scan.
   Until you switch profiles, the Codex linker can warn that the profile
   still points to the old checkout. The new skills stay in the new checkout.
3. Review any local `ai-task-profile.local.toml` against the new example.
   Carry over your settings and your own reviewed skills individually. Keep
   generated links, submodules and downloaded skills in the old checkout.
   Run the following in the new checkout to switch clients.

   ```bash
   ./scripts/link-symbolic-folders.sh &&
     ./scripts/install-identity-guard.sh &&
     export PATH="$HOME/.local/bin:$PATH" &&
     ai-task --help
   ```

   On Windows use the PowerShell commands in [Setup](../SETUP.md#quickstart)
   in the same order as above, with the sync before the profile linker.
4. Check that the profile links lead to the new clone. Inspect any collisions
   reported by the Codex linker. A separately installed skill under
   `~/.agents/skills` can still take precedence. Restart clients after checking
   your skills. Keep v1 for comparison.

The profile switch leaves project data alone. In a project that already
uses `ai-task`, follow [the project migration instructions](ai-task.md#start-or-continue-a-project)
before running new work. Changing a profile link cannot reverse a project migration.

## Connect a skill pack

1. Add the pack to `third-party-skills.json`:

   ```json
   {
     "path": "third_party/<pack-name>",
     "repo": "https://github.com/<owner>/<repo>",
     "skillPaths": ["skills/<skill-name>"]
   }
   ```

   `skillPaths` is optional. Without it the link script takes every folder with
   a `SKILL.md` from the pack's `skills/`, `.agents/skills/` or root. An entry
   may also be `{"path": ".", "name": "<skill-name>"}`
   when the whole repository is one skill.

   Set `revision` to a reviewed full commit ID to pin the first checkout.
   Without it, Git initially checks out the upstream default branch.

2. Run the sync script:

   ```bash
   ./scripts/sync-third-party-skills.sh
   ```

   On Windows:

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\sync-third-party-skills.ps1
   ```

   The script adds the pack as a Git submodule under `third_party/` and scans
   the selected skills before linking them into `skills/`. If the scan stops,
   keep the pointer uncommitted. Each retry scans a new or changed staged
   pointer even when the pack has no `revision`. A staged change that conflicts
   with a configured pin stops the sync. Close clients before an explicit
   `--remote` or `-Remote` update. Existing links can expose upstream changes
   before the scan finishes.

3. Review `git diff --cached --submodule`. On first sync Git stages `.gitmodules`
   and the submodule pointers under `third_party/`. Keep those together with
   `third-party-skills.json` if you commit the configuration in a fork. The
   installed Gradio files stay local.

The `installers` entry for Gradio uses a Python script to fetch and verify
the skill files from a fixed revision. When the pack is missing, sync checks
for the `gradio` command on `PATH` and in the kit’s tool environment.
If the command is missing, use `--install-tools` or `-InstallTools` to install
it in a virtual environment under `~/.venv/` by default. Set
`AI_SDLC_KIT_TOOL_VENV_ROOT` to choose another location.

## Change an external skill for yourself

Close your clients and inspect `skills/<skill-name>` in the kit. If it is a
symbolic link or junction, verify its target under `third_party/` and remove
only the link or junction. Leave an existing local directory or unfamiliar
link untouched. Copy the reviewed upstream files into a new, empty local
directory at `skills/<skill-name>/` and keep the upstream license alongside
them. Check that the files you plan to edit resolve inside the new directory.
The next sync preserves that local copy.

Keep such a copy in your fork only if its license allows that. A copy stops
receiving upstream updates, so note at the top of its `SKILL.md` what you changed
and why.
