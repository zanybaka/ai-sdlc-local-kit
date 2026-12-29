#!/usr/bin/env python3
"""Refresh the per-skill Codex links at session start.

Claude Code and ZCode run this script from their SessionStart hook
(scripts/register-claude-hooks.py, scripts/register-zcode-hooks.py), so after
a pull the links match skills/ of the pulled head before a new session reads
them. Codex has no session-start hook; its sessions pick the links up after
any ZCode or Claude session has started on the same machine, or after the
manual link script. scripts/link-codex-skills.py owns what "match" means and
leaves every foreign entry of ~/.agents/skills alone.

The hook must never break or slow a session start. It writes nothing to
stdout (Claude Code adds SessionStart stdout to the session context, and
ZCode parses it as JSON), it reports problems on stderr, and every failure,
including a profile that does not point at this clone, ends with exit code 0.

Usage: run by the SessionStart hook entries; no arguments, no output when
the links already match.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LINKER = REPO / "scripts" / "link-codex-skills.py"


def main() -> int:
    if not LINKER.is_file():
        print("session relink: no link script beside this hook", file=sys.stderr)
        return 0
    try:
        done = subprocess.run(
            [sys.executable, str(LINKER)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"session relink: did not run: {exc}", file=sys.stderr)
        return 0
    if done.returncode == 2:
        print(
            "session relink: the profile does not point at this clone;"
            " run the link script (SETUP.md)",
            file=sys.stderr,
        )
        return 0
    if done.returncode != 0:
        detail = done.stderr.strip().splitlines()[-1] if done.stderr.strip() else ""
        print(
            f"session relink: linker exited {done.returncode}: {detail}",
            file=sys.stderr,
        )
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
