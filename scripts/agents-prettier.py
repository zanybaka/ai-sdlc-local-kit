#!/usr/bin/env python3
"""Keep a copied canon outside a project's installed Prettier checks."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

RULES = ("/AGENTS.md", "/AGENTS.conventions.md")
ADDITION = b"# Shared agent rules are synchronized byte for byte.\n" + "\n".join(RULES).encode() + b"\n"


def appended(before: bytes) -> bytes:
    return before + (b"\n" if before and not before.endswith(b"\n") else b"") + ADDITION


def uses_prettier(root: Path) -> bool:
    package = root / "package.json"
    if not package.is_file():
        return (root / "node_modules/.bin/prettier").is_file()
    data = json.loads(package.read_text(encoding="utf-8"))
    return any("prettier" in data.get(key, {}) for key in (
        "dependencies", "devDependencies", "optionalDependencies",
    )) or any(re.search(r"\bprettier\b", value) for value in data.get("scripts", {}).values()
             if isinstance(value, str))


def needs_ignore(root: Path) -> bool:
    if not uses_prettier(root):
        return False
    path = root / ".prettierignore"
    if path.is_symlink():
        raise ValueError("symlinked .prettierignore requires manual review")
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    # Append after negations as well. Never infer a partial gitignore parser.
    rules = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    return rules[-len(RULES):] != list(RULES)


def main() -> int:
    action, raw = sys.argv[1:]
    root = Path(raw)
    if action == "needed":
        return 0 if needs_ignore(root) else 1
    if action == "write":
        if needs_ignore(root):
            path = root / ".prettierignore"
            before = path.read_bytes() if path.exists() else b""
            path.write_bytes(appended(before))
        return 0
    if action == "safe":
        path = root / ".prettierignore"
        if path.is_symlink():
            raise ValueError("symlinked .prettierignore requires manual review")
        original = subprocess.run(["git", "show", "HEAD:.prettierignore"], cwd=root,
                                  capture_output=True, timeout=5, check=False)
        before = original.stdout if original.returncode == 0 else b""
        current = path.read_bytes() if path.exists() else b""
        if current not in (before, appended(before)):
            print(f"{root.name}: unrelated local edits in .prettierignore; commit them separately")
            return 1
        return 0
    if action != "check":
        raise ValueError("expected needed, write, safe or check")
    if not uses_prettier(root):
        return 0
    local = root / "node_modules/.bin/prettier"
    if local.is_file():
        files = ["AGENTS.md"]
        if (root / "AGENTS.conventions.md").is_file():
            files.append("AGENTS.conventions.md")
        try:
            result = subprocess.run([str(local), "--check", *files], cwd=root,
                                    capture_output=True, text=True, timeout=10, check=False)
        except subprocess.TimeoutExpired:
            print(f"Prettier check timed out: {root.name} (10 seconds)")
            return 1
        if result.returncode:
            print(f"shared agent rules do not pass Prettier: {root.name}")
            print((result.stdout + result.stderr).strip())
            return 1
        return 0
    if needs_ignore(root):
        print(f"shared agent rules have no Prettier exclusion: {root.name}; local Prettier is not installed")
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError) as exc:
        print(f"AGENTS.md Prettier preflight refused: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
