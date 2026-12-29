"""Apply read-only historical holds at the ordinary v2 admission boundaries."""

from __future__ import annotations

import sys
import time
import unicodedata
from collections import defaultdict, deque
from pathlib import Path

from ai_task.project_mode import LifecycleError, _private


def inspect(project, *, deadline=None, planning=False):
    """Read from the saved source, outside the mutable worker view.

    Use the immutable transition anchor even if a subsequent v2 publication
    has a new state/index pair. Never accept a command-line list of holds.
    """
    if not project or project.generation != 2 or project.profiled:
        return None
    from ai_task import migration

    record = migration._active_record(project)
    if record.get("work") != "in-place":
        return None
    from ai_task import inplace_history

    if deadline is None:
        deadline = time.monotonic() + 30
    saved = project.root / migration._CONTROL / "saved-state.json"
    try:
        if record["binding"] != project.binding:
            raise LifecycleError("project binding mismatch, preserve all copies")
        activated = None
        if planning and sys.platform == "darwin":
            # The active receipt follows the mandatory absence check. Use
            # the later timestamp so backdating mtime cannot lower the bound.
            receipt = _private(saved.parent / "progress.json")
            activated = max(receipt.st_mtime_ns, receipt.st_ctime_ns) // 1_000_000_000
        summary = inplace_history.inspect(project.root, deadline=deadline, state_path=saved, activated=activated)
        # The source hash is available even if decoding failed. A partial
        # inventory cannot establish a history mismatch.
        if summary["blockers"] == [inplace_history.READ_DENIED]:
            raise LifecycleError("history read denied, preserve all copies")
        source = summary["state_sha256"]
        if source and source != record["source"]:
            raise LifecycleError("historical state changed (source mismatch), preserve all copies")
        if summary["blockers"] or not source:
            raise LifecycleError("cannot verify whether historical state changed, preserve all copies")
        if record["legacy_identity"]["history"] != migration._digest(summary):
            raise LifecycleError("historical state changed (history binding mismatch), preserve all copies")
        return summary
    except PermissionError as exc:
        raise LifecycleError("history read denied, preserve all copies") from exc
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise LifecycleError("unreadable historical state, preserve all copies") from exc


def public(summary):
    return {key: summary[key] for key in ("counts", "blocked_tasks", "dispatch_blockers", "holds", "output_roots")}


def cards_for_holds(root):
    from ai_task.backlog import archive_id_sources, parse_backlog, parse_backlog_blocks
    from ai_task.v2_commands import _backlog_reader

    # A closed intermediary may have rotated out of the active store.
    lines = _backlog_reader()
    cards = parse_backlog(root, read_lines=lines)
    for paths in archive_id_sources(root):
        for path in paths:
            cards.extend(parse_backlog_blocks(lines(path)))
    return cards


def propagated(cards, direct):
    held = set(direct)
    dependents = defaultdict(set)
    for card in cards:
        for predecessor in card.depends_on:
            dependents[predecessor].add(card.id)
    pending = deque(held)
    while pending:
        newly_held = dependents[pending.popleft()] - held
        held.update(newly_held)
        pending.extend(newly_held)
    return held


def available(tasks, summary, project):
    if not summary:
        return tasks
    if summary["dispatch_blockers"]:
        return []
    direct = set(summary["blocked_tasks"])
    held = direct
    if direct and any(task.depends_on for task in tasks):
        from ai_task import history_dependency

        cards = cards_for_holds(project.root)
        decision = history_dependency.current(project, summary, cards, time.monotonic() + 30)
        held = propagated(cards, direct)
        if decision:
            # Only the reviewed edges can use this exception. Never remove a
            # direct hold or silently authorize a newly supplied task.
            allowed = decision["edges"]
            return [
                task for task in tasks
                if task.id not in direct and (
                    (task.id not in held and held.isdisjoint(task.depends_on))
                    or allowed.get(task.id) == list(task.depends_on)
                )
            ]
    return [task for task in tasks if task.id not in held and held.isdisjoint(task.depends_on)]


def require_task(project, task, *, worker=False):
    if not available([task], inspect(project, planning=worker), project):
        raise LifecycleError("legacy attempt or dependency held for inspection, see resume-plan")


def require_output(project, paths):
    summary = inspect(project)
    if not summary:
        return

    def canonical(value):
        return Path(unicodedata.normalize("NFD", value).casefold())

    for path in map(canonical, paths):
        for protected in map(canonical, summary["output_roots"]):
            if path.is_relative_to(protected) or protected.is_relative_to(path):
                raise LifecycleError("historical output retained, resolve its legacy ownership first")
