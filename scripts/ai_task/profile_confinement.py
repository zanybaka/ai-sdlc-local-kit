"""The launcher must close all descriptors except its private protocol and
standard pipes. Inherited sockets still work. Only trusted peers may own
their other ends, and must reject ancillary data. Refuse on any missing
platform feature. This profile does not cover Virtualization.framework.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from ai_task.project_mode import LifecycleError

SANDBOX = "/usr/bin/sandbox-exec"
_SAFE = re.compile(r"/[A-Za-z0-9@._/-]+")


def _literal(path: Path) -> str:
    value = str(path)
    if not _SAFE.fullmatch(value) or ".." in path.parts or value.startswith("//") or value == "/":
        raise LifecycleError("unsupported confinement path")
    return f'"{value}"'


def _rules(runtime: Path, binary: Path, area: Path, *, installer: bool = False) -> str:
    """No executable mapping from any project, no named channels or new children."""
    package, program, private = map(_literal, (runtime, binary, area))
    # Only the mount point itself is opened for volume metadata. No
    # subpath grants on siblings or in the parent of the mount.
    mount = _literal(area.parent)
    operations = "file-read*" if installer else "file-read* file-write*"
    return f"""(version 1)
(deny default (with no-log))
(import "system.sb")
(deny network* mach-lookup mach-register process-fork (with no-log))
(allow process-exec (literal {program}))
(allow sysctl-read file-read-metadata file-test-existence)
(allow file-map-executable file-read* (subpath {package}))
(allow file-read* (literal {mount}))
(allow file-read* (literal "/dev/urandom") (literal "/dev/random"))
(allow file-read* file-write-data (literal "/dev/null"))
(allow {operations} (subpath {private}))
"""


def entry(root: Path, *, role: str) -> tuple[str, ...]:
    """Trusted installer only. Append fixed arguments, never client input."""
    from ai_task.profile_volume import native_path

    if sys.platform != "darwin" or not native_path(root) or role not in ("pin", "coordinator", "git", "status"):
        raise LifecycleError("unsupported confinement role")
    runtime = root.parents[2] / "runtime"
    target = runtime / ("bin/git" if role == "git" else "python/bin/python3")
    binary = target.resolve(strict=True)
    if binary.parent != target.parent or (role == "git" and binary != target):
        raise LifecycleError("untrusted confinement executable")
    area = root if role == "git" else root.parent
    profile = _rules(runtime, binary, area, installer=role in ("pin", "status"))
    if role == "status":
        # A preview has no operation receipts. Its only effect is mkdir for
        # the new empty ledger. No writes in the project or the old ledger.
        location = _literal(area / "home/receipts-2")
        profile += f'(allow file-write-create (literal {location}))\n'
    return SANDBOX, "-p", profile, str(target)
