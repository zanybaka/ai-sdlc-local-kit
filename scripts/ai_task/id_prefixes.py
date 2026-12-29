"""Task id prefixes of one repository, and the pattern that matches its ids.

The scripts that read commit subjects and branch names (``check-delivery-artifacts.py``,
``worktree-preflight.py``) must know which ``PREFIX-NNN`` tokens are task ids of the
repository they look at. The prefixes are the repository's own, never a list inside the
script. They are the union of two sources: the ``[prefixes.NAME]`` tables of
``backlog/id-registry.toml`` (the registry the backlog store keeps) and the prefixes
derived from the task file names and the checkbox lines of ``BACKLOG.md``. The union is
deliberate: a registry that went stale does not hide the prefix of a newer task, and a
repository without a registry still gets its prefixes. A repository with neither has no
task ids, and the pattern matches nothing.

The registry is read by its table headers, with a regular expression, so the result does
not depend on the Python version (``tomllib`` exists only from Python 3.11).

The module imports only the standard library, so a script loads it by path without
importing the whole ``ai_task`` package.
"""

from __future__ import annotations

import re
from pathlib import Path

REGISTRY_REL = "backlog/id-registry.toml"
STORE_DIRS = ("backlog/tasks", "backlog/archive/tasks")
INDEX_FILES = ("BACKLOG.md",)
INDEX_GLOB = "backlog/archive/BACKLOG-*.md"

# ``[prefixes.NAME]`` (or ``[prefixes."NAME"]``) at the start of a line of the registry.
_REGISTRY_HEADER_RE = re.compile(
    r"""^[ \t]*\[[ \t]*prefixes[ \t]*\.[ \t]*(?:"([^"\n]+)"|'([^'\n]+)'|([A-Za-z0-9_-]+))[ \t]*\]""",
    re.MULTILINE,
)
# ``PREFIX-NNN`` as a whole file name of a task file.
_FILE_ID_RE = re.compile(r"^([A-Z][A-Z0-9-]*)-\d+$")
# The first id token of a task checkbox line (``- [ ]``, ``- [x]``, ``- [~]``, ``- [c]``).
_LINE_ID_RE = re.compile(r"^\s*-\s*\[[ xX~c]\]\s+(?:\[)?([A-Z][A-Z0-9-]*)-\d+")

NEVER_MATCHES = re.compile(r"(?!)")


def registry_prefixes(repo: Path) -> set[str]:
    """Prefixes named in the id registry of ``repo``; empty when it is absent or unreadable."""
    try:
        text = (repo / REGISTRY_REL).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return set()
    return {m.group(1) or m.group(2) or m.group(3) for m in _REGISTRY_HEADER_RE.finditer(text)}


def derived_prefixes(repo: Path) -> set[str]:
    """Prefixes read from the task file names and the backlog checkbox lines."""
    found: set[str] = set()
    for rel in STORE_DIRS:
        folder = repo / rel
        if not folder.is_dir():
            continue
        for path in folder.glob("*.md"):
            match = _FILE_ID_RE.match(path.stem)
            if match:
                found.add(match.group(1))
    texts = [repo / name for name in INDEX_FILES] + sorted(repo.glob(INDEX_GLOB))
    for path in texts:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for line in lines:
            match = _LINE_ID_RE.match(line)
            if match:
                found.add(match.group(1))
    return found


def task_prefixes(repo: Path) -> set[str]:
    """Task id prefixes of ``repo``: the registry and the files together."""
    return registry_prefixes(repo) | derived_prefixes(repo)


def id_pattern(prefixes: set[str] | frozenset[str]) -> re.Pattern[str]:
    """Pattern whose group 1 is a task id with one of ``prefixes``; matches nothing for none."""
    if not prefixes:
        return NEVER_MATCHES
    # The longest prefix first, so ``RETRO-CMD`` wins over a shorter ``RETRO``.
    alternatives = "|".join(re.escape(p) for p in sorted(prefixes, key=lambda p: (-len(p), p)))
    return re.compile(rf"\b((?:{alternatives})-\d+)\b")


def task_id_pattern(repo: Path) -> re.Pattern[str]:
    """The task id pattern of ``repo``."""
    return id_pattern(task_prefixes(repo))
