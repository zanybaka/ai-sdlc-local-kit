#!/usr/bin/env python3
"""Register the ZCode hooks of this repository in the user config.

ZCode reads skills from ~/.agents/skills, so a skill that arrived with a git
pull of this clone stays invisible until the per-skill links there are
rebuilt. The link scripts cannot run from a pull, so ZCode runs the rebuild
as a SessionStart hook (hooks/session-relink-skills.py). ZCode configuration
hooks live in the top-level "hooks" key of ~/.zcode/cli/config.json and are
disabled by default, so this script both merges the hook entry and enables
the hook runner.

It merges, it never replaces, the same way scripts/register-claude-hooks.py
merges ~/.claude/settings.json: every other key of the config file and every
event, matcher group and hook the user already has stays where it is, a hook
of ours that is already registered (its file name appears in a command of the
same event) keeps its command, and only "timeout" is set. The hook runner is
switched on ("hooks": {"enabled": true}) because without it a configuration
hook never fires; a user who turns it off afterwards keeps every entry and
loses only execution.

The link scripts (scripts/link-symbolic-folders.sh and .ps1) call this right
after scripts/register-codex-hooks.py, in the same step. ZCode has no trust
gate for configuration hooks, so there is nothing else to ask for.

Usage:
    python3 scripts/register-zcode-hooks.py            # merge and write
    python3 scripts/register-zcode-hooks.py --dry-run  # print the diff only

Exit codes: 0 done or nothing to do, 2 the config file cannot be merged
(invalid JSON or an unexpected shape); the file is then left untouched.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "register_claude_hooks", Path(__file__).with_name("register-claude-hooks.py")
)
assert _spec is not None and _spec.loader is not None
claude = importlib.util.module_from_spec(_spec)
# Registered before exec_module: a @dataclass in the loaded module resolves
# its module through sys.modules on Python 3.14.
sys.modules[_spec.name] = claude
_spec.loader.exec_module(claude)

HookSpec = claude.HookSpec

HOOKS: tuple[HookSpec, ...] = (
    # Fail open by design: a session must never fail to start because the
    # relink could not run. The hook script itself also exits 0 on every
    # problem and writes diagnostics to stderr only.
    HookSpec(
        event="SessionStart",
        script="session-relink-skills.py",
        timeout=30,
    ),
    # the closing-check reminder. ZCode names its shell tool "Bash"
    # (its own logs), so the Claude matcher and the same script apply. The hook
    # speaks only after a push to the default branch or a release.
    HookSpec(
        event="PostToolUse",
        matcher="^Bash$",
        script="closing-check-reminder.py",
        timeout=10,
    ),
)


def merge_config(
    config: dict,
    *,
    claude_dir: Path,
    hooks_dir: Path,
    hooks_ref: str,
    python: str,
    specs: tuple[HookSpec, ...] = HOOKS,
) -> tuple[dict, list[str]]:
    """Return the merged config and one human-readable line per decision."""
    if not isinstance(config, dict):
        raise claude.SettingsError("the config file is not a JSON object")
    hooks_block = config.get("hooks")
    if hooks_block is None:
        hooks_block = {}
    if not isinstance(hooks_block, dict):
        raise claude.SettingsError("hooks is not an object")
    events = hooks_block.get("events", {})
    if not isinstance(events, dict):
        raise claude.SettingsError("hooks.events is not an object")
    # claude.merge works on the settings-file shape {"hooks": {Event: [...]}}
    # and deep-copies its input, so the events view survives untouched.
    merged_view, notes = claude.merge(
        {"hooks": copy.deepcopy(events)},
        claude_dir=claude_dir,
        hooks_dir=hooks_dir,
        hooks_ref=hooks_ref,
        python=python,
        specs=specs,
    )
    result = copy.deepcopy(config)
    new_block = copy.deepcopy(hooks_block)
    # claude.merge keeps an empty events container when its input view carried
    # the "hooks" key, so the key's presence is decided here: it stays when it
    # was there before or has content now, and is never created empty.
    merged_events = merged_view.get("hooks", {})
    if merged_events or "events" in hooks_block:
        new_block["events"] = merged_events
    if new_block.get("events"):
        was_off = new_block.get("enabled") is False
        new_block["enabled"] = True
        if was_off:
            notes.append("hook runner enabled: it was off; your entries stayed")
    if new_block or "hooks" in config:
        result["hooks"] = new_block
    return result, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--zcode-home", type=Path, help="default: ~/.zcode/cli (the config directory)"
    )
    parser.add_argument("--hooks-dir", type=Path, help="default: ~/.claude/hooks")
    parser.add_argument(
        "--python", default="python3", help="interpreter named in hook commands"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the diff, write nothing"
    )
    args = parser.parse_args(argv)

    zcode_home = args.zcode_home or Path.home() / ".zcode" / "cli"
    default_hooks = Path.home() / ".claude" / "hooks"
    hooks_dir = (args.hooks_dir or default_hooks).expanduser().absolute()
    # A ZCode command hook runs through a shell, so $HOME expands; on Windows
    # the absolute path is safer than a shell variable.
    hooks_ref = (
        "$HOME/.claude/hooks"
        if hooks_dir == default_hooks and os.name != "nt"
        else hooks_dir.as_posix()
    )
    config_path = zcode_home / "config.json"

    old_text = (
        config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    )
    try:
        old = json.loads(old_text) if old_text.strip() else {}
        new, notes = merge_config(
            old,
            claude_dir=zcode_home,
            hooks_dir=hooks_dir,
            hooks_ref=hooks_ref,
            python=args.python,
        )
    except (ValueError, claude.SettingsError) as exc:
        print(f"ZCode hooks: {config_path} left untouched: {exc}", file=sys.stderr)
        return 2

    for note in notes:
        print(f"ZCode hooks: {note}")
    if new == old:
        print(f"ZCode hooks: {config_path} is up to date")
        return 0
    if args.dry_run:
        sys.stdout.writelines(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                claude.render(new).splitlines(keepends=True),
                fromfile=f"{config_path} (now)",
                tofile=f"{config_path} (after)",
            )
        )
        return 0
    if config_path.exists():
        backup = config_path.with_name(
            f"config.json.bak.{time.strftime('%Y%m%d_%H%M%S')}"
        )
        backup.write_text(old_text, encoding="utf-8")
        print(f"ZCode hooks: backup {backup}")
    claude.write_atomic(config_path, claude.render(new))
    print(f"ZCode hooks: wrote {config_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
