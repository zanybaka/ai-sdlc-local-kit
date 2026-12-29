"""Accept an operator-reviewed local commit without granting any cleanup rights."""

from __future__ import annotations

import re
from pathlib import Path

from ai_task import issuance, writer_barrier
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.project_mode import LifecycleError, Project, _private, working_v2
from ai_task.resource_journal import Journal
from ai_task.worktree_lock import worktree_maintenance_lock


def _report(path: Path, expected: dict) -> tuple[str, str, str, str]:
    if path.resolve() != path:
        raise LifecycleError("aliased host report")
    raw = read_local_regular_file(path, 65536, expected=_private(path))
    data = decode_evidence(raw, max_entries=32)
    author = data.pop("author", None)
    summary = data.pop("summary", None)
    candidate = data.pop("candidate", None)
    commit = data.pop("commit", None)
    if (not isinstance(author, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,95}", author)
            or not isinstance(candidate, str) or not re.fullmatch("[0-9a-f]{64}", candidate)
            or not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit)
            or not isinstance(summary, str) or not summary.strip() or data != expected):
        raise LifecycleError(f"invalid host {expected['stage']} report")
    return author, candidate, commit, issuance._hash(raw)


def evidence(directory: Path) -> tuple[str, str, str, str]:
    """The review covers the exact verification bytes. Both cover the same issued commit."""
    _private(directory, directory=True)
    verifier, candidate, commit, verify_digest = _report(directory / "host-verify.json", {
        "stage": "verify", "verdict": "pass",
    })
    reviewer, reviewed, revision, review_digest = _report(directory / "host-review.json", {
        "stage": "review", "verdict": "approve", "verify_sha256": verify_digest,
    })
    if reviewer == verifier or (reviewed, revision) != (candidate, commit):
        raise LifecycleError("independent host review of the verified commit required")
    digest = issuance._digest({"candidate": candidate, "verify_sha256": verify_digest, "review_sha256": review_digest})
    return candidate, commit, review_digest, digest


def handoff(project: Project, args, *, deadline: float) -> dict:
    from ai_task.host_candidate import check_versions, observe
    from ai_task.run_acceptance import accept_host_run

    if (not working_v2(project) or not project.worktrees
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", args.run_id)
            or args.action not in ("host-candidate", "host-accept")):
        raise LifecycleError("expected an ordinary v2 worktree issuance")
    accepting = args.action == "host-accept"
    if accepting and not re.fullmatch("[0-9a-f]{64}", args.review_sha256):
        raise LifecycleError("expected exact SHA-256 from the independent reviewer")
    # Acceptance can repair its own interrupted state publication. The indexed
    # maintenance view rightly refuses writes until the decision is complete.
    store = Journal(project.root, timeout=0)
    if store.project != project:
        raise LifecycleError("stale host project binding")
    with worktree_maintenance_lock(project.root, create=False, read_only=not accepting) as held:
        writer_barrier.require_writers_open(store)
        versions = {}
        snapshot = observe(store, args.run_id, args.commit, deadline=deadline, integrated=accepting, retry=accepting,
                           versions=versions)
        directory = Path(".ai-task/runs") / args.run_id
        if not accepting:
            return dict(snapshot, verify_report=str(directory / "host-verify.json"),
                        review_report=str(directory / "host-review.json"), read_only=True)
        candidate, commit, review, digest = evidence(project.root / directory)
        if (candidate, commit, review) != (snapshot["candidate"], args.commit, args.review_sha256):
            raise LifecycleError("host approval differs from integrated candidate or review digest")

        def recheck() -> None:
            if evidence(project.root / directory) != (candidate, commit, review, digest):
                raise LifecycleError("host reports changed before publication")
            check_versions(versions)

        run = accept_host_run(store, args.run_id, evidence_sha256=digest, held=held, recheck=recheck)
        return dict(snapshot, status=run["status"], verdict=run["verdict"], completed_at=run["completed_at"],
                    evidence_sha256=digest, worktree_retained=True)
