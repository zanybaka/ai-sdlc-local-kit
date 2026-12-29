"""Render or check the complete recurring instruction against the original delegation."""

import argparse
import hashlib
import json
import re
import sys

OBSERVE = "Observe only. Report evidence. Do not write, retry, delegate or deploy."
DELIVER = """Continue delivering the original intent in parallel with repairs. Keep all approval gates.
Every pass reconcile returned FOLLOW-UP children per ai-task-teamlead, including needs-refinement.
Act only within the original grant. On a stall diagnose the last failure, reproduce it, correct it
when authorized and verify actual pickup and progress. Find or file the systemic gap and missed check
within that grant. Check the target backlog for duplicates. Follow an active executor without duplicating
work. If no one is working on the task, resume the linked session or, if none exists, start a separate
one. Both actions require authorization.
Pass related findings, evidence and acceptance checks. Require reproduction, a fix and tests.
Save the session link and last verified step. If permission is missing, request it separately and
continue authorized work. If issue labels trigger work, headless workers must follow this rule.
Never self-start an improvement by applying the ai-task issue label. Local ai-task CLI use follows
the original grant. Follow a closed transfer into its backlog. Verify implementation, tests,
rollout permission, delivery and live effect separately. Never infer deployment consent from delegation.
Finish only after personally testing user scenarios against the original goal. A closed issue or
unavailable product cannot establish success."""
DELIVER += """
On each pass track platform-specific requirements and regressions. Run intent_schedule.py platform
per ai-task-teamlead before acceptance for each required OS, browser set and current revision.
Keep gaps open and continue independent work. Never execute untrusted PR code on the owner's machine."""


def render(mode: str, goal: str, limits: str) -> str:
    if mode not in ("deliver", "observe") or not goal.strip() or not limits.strip():
        raise ValueError("Confirm the original goal, authority and limits first")
    instruction = OBSERVE if mode == "observe" else PENDING + "\n" + DELIVER
    return f"{goal}\n{limits}\n{instruction}"


PENDING = """On every deliver pass scan all open pages for worker-created Followup-Scope: pending
with needs-owner, including late children outside Children. Check these before returned work or stalls.
Use intent_schedule.py scope-list then intent_schedule.py scope per ai-task-teamlead. Independently verify origin, current links, idle
child, normal source merge on checked SHAs, matched base/head failures and no regression or goal gap.
Hold on missing checks, drift, pauses or active work. No link authority by default. Prepare evidence
for the owner only. Never close, retry, launch work or grant consent through this check."""


def _references(record, names):
    return all(isinstance(record.get(k), str) and record[k].strip() for k in names)


def _idle_child(snapshot, receipt):
    positive = ("open", "intent_open", "links_verified")
    negative = ("executor", "pr", "paused", "approval", "tests_red")
    return (
        isinstance(snapshot, dict)
        and snapshot.get("labels") == ["needs-owner"]
        and all(snapshot.get(k) is True for k in positive)
        and all(snapshot.get(k) is False for k in negative)
        and _references(snapshot, ("updated",))
        and all(type(snapshot.get(k)) is type(v) and snapshot[k] == v for k, v in receipt.items())
        and all(isinstance(snapshot.get(k), str) and re.fullmatch("[0-9a-f]{40}", snapshot[k])
                for k in ("base", "head", "merge", "tip"))
    )


def _pending_binding(target, receipt):
    if len(target) != 3 or not isinstance(receipt, dict):
        return False
    repo, parent, child = target
    ids = ("parent", "child", "source", "source_pr")
    if (not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or set(receipt) != {"repo", "body", *ids} or receipt["repo"] != repo
            or any(type(receipt[k]) is not int or receipt[k] <= 0 for k in ids)
            or len({receipt[k] for k in ids}) != len(ids)
            or parent != str(receipt["parent"]) or child != str(receipt["child"])
            or not isinstance(receipt["body"], str)):
        return False
    source = receipt["source"]
    url = f"https://github.com/{repo}/pull/{receipt['source_pr']}"
    lines = receipt["body"].splitlines()
    if lines[:1] != ["Followup-Scope: pending"]:
        return False
    start = 2 if lines[1:2] == [f"Depends: #{source}"] else 1
    # Match the worker envelope only. Quoted report lines are never evidence.
    header = [f"Parent: #{parent}", "",
              f"Сбой при проверке задачи #{source} (PR {url}). Нужна независимая сверка.", ""]
    report = lines[start + len(header):]
    return (lines[start:start + len(header)] == header and bool(report)
            and all(line.startswith("| ") for line in report)
            and any(line[2:].strip() for line in report))


def pending_children(target, data):
    """Match complete local issue pages to independently verified open receipts for one epic."""
    hold = {"action": "hold"}
    if (len(target) != 2 or not isinstance(data, dict) or data.get("complete") is not True
            or data.get("repo") != target[0] or not re.fullmatch(r"[1-9][0-9]*", target[1])):
        return hold
    pages, receipts = data.get("pages"), data.get("receipts")
    if not isinstance(pages, list) or not pages or not isinstance(receipts, list):
        return hold
    expected = {}
    for item in receipts:
        if not isinstance(item, dict):
            return hold
        child = item.get("child")
        if not _pending_binding((*target, str(child)), item) or child in expected:
            return hold
        expected[child] = item["body"]
    seen, matched, unverified = set(), [], []
    for index, page in enumerate(pages):
        last = index == len(pages) - 1
        if not isinstance(page, list) or len(page) > 100 or last != (len(page) < 100):
            return hold
        for issue in page:
            if not isinstance(issue, dict):
                return hold
            number = issue.get("number")
            if type(number) is not int or number <= 0 or number in seen:
                return hold
            seen.add(number)
            if number in expected:
                if ("pull_request" in issue or issue.get("state") != "open"
                        or issue.get("body") != expected[number] or issue.get("labels") != ["needs-owner"]):
                    return hold
                matched.append(number)
            elif "pull_request" not in issue and isinstance(issue.get("body"), str):
                lines = issue["body"].splitlines()
                if lines[:1] == ["Followup-Scope: pending"] and f"Parent: #{target[1]}" in lines[1:3]:
                    unverified.append(number)
    if set(matched) != set(expected):
        return hold
    return {"action": "inspect", "children": matched, "unverified": unverified}


def pending_scope(target, row):
    """Check independent teamlead observations. No action on GitHub, even with a grant."""
    hold = {"action": "hold"}
    if not isinstance(row, dict) or not _pending_binding(target, row.get("receipt")):
        return hold
    checks = ("authenticated", "complete", "stable", "merged", "normal_merge", "ancestor",
              "gates_passed", "outside_goal", "no_regression")
    refs = ("worker_event", "timeline", "scope_evidence", "regression_evidence")
    if (not all(row.get(k) is True for k in checks) or not _references(row, refs)
            or len({row[k].strip() for k in refs}) != len(refs)):
        return hold
    current = row.get("current")
    if (not all(_idle_child(row.get(key), row["receipt"]) for key in ("current", "fresh"))
            or current != row["fresh"] or current["base"] in (current["head"], current["merge"])
            or any(current[k] != row.get("checked_" + k) for k in ("base", "head", "merge"))):
        return hold
    fields = ("command", "environment", "test", "failure")
    for revision in ("base", "head"):
        run = row.get(revision + "_run")
        if (not isinstance(run, dict) or run.get("independent") is not True
                or run.get("sha") != current[revision] or run.get("result") != "failed"
                or not _references(run, (*fields, "trace"))):
            return hold
    before, after = row["base_run"], row["head_run"]
    if (before["trace"].strip() == after["trace"].strip()
            or any(before[k] != after[k] for k in fields)):
        return hold
    return {"action": "prepare"}


def followup(row: object) -> dict:
    """Classify a teamlead's independent observations. This grants no authority."""
    hold = {"action": "hold"}
    if not isinstance(row, dict):
        return hold
    # Mixed routes cannot turn a pending observation into a returned-child verdict.
    if ("receipt" in row or "scope" in row or "Followup-Scope:" in str(row.get("body", ""))
            or "needs-owner" in str(row.get("labels", ""))):
        return hold
    if row.get("open") is False or row.get("tests_red") is True or row.get("kind") == "ordinary":
        return {"action": "skip"}
    positive = ("open", "authorized", "intent_open", "authenticated", "timeline", "dependency", "ancestor", "stable")
    negative = ("executor", "pr", "paused", "approval", "tests_red")
    if (any(row.get(k) is not True for k in positive)
            or any(row.get(k) is not False for k in negative)
            or row.get("kind") != "followup" or row.get("state") != "needs-refinement"):
        return hold
    for key in ("return_sha", "head"):
        if not isinstance(row.get(key), str) or not re.fullmatch("[0-9a-f]{40}", row[key]):
            return hold
    if row.get("marker") != "AI-WORKER-ALREADY-DONE: " + row["return_sha"] or row.get("tested") != row["head"]:
        return hold
    criteria, results = row.get("criteria"), row.get("results")
    if (not isinstance(criteria, list) or not criteria or not isinstance(results, dict)
            or not all(isinstance(item, str) and item.strip() for item in criteria)
            or len(criteria) != len(results) or set(criteria) != set(results)
            or any(result not in ("pass", "missing") for result in results.values())):
        return hold
    missing = [key for key in criteria if results[key] == "missing"]
    return {"action": "refine", "missing": missing} if missing else {"action": "close"}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError("Invalid JSON constant")


def _positive(value):
    return type(value) is int and value > 0


def _version(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", value)


def platform_check(target, raw, digest):
    """Match independently pinned observations. The caller authenticates the observer."""
    def hold(reason):
        return {"action": "hold", "reason": reason}

    if not re.fullmatch("[a-f0-9]{64}", digest) or hashlib.sha256(raw).hexdigest() != digest:
        return hold("missing or mismatched observer digest")
    try:
        plan = json.loads(target, object_pairs_hook=_unique)
        report = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return hold("invalid or ambiguous JSON")
    fields = {"project", "session", "head", "platform", "browsers", "scenarios", "min_checks"}
    if (not isinstance(plan, dict) or set(plan) - {"os_version"} != fields
            or ("os_version" in plan and not _version(plan["os_version"]))
            or not all(isinstance(plan[k], str) and plan[k].strip() for k in ("project", "session", "head", "platform"))
            or not re.fullmatch("[a-f0-9]{40}", plan["head"]) or not _positive(plan["min_checks"])):
        return hold("incomplete platform contract")
    browsers, scenarios = plan["browsers"], plan["scenarios"]
    if (not isinstance(browsers, dict) or not browsers or not isinstance(scenarios, dict) or not scenarios
            or not all(k.strip() and _version(v) for k, v in browsers.items())
            or not all(k.strip() and v in ("controlled", "real") for k, v in scenarios.items())):
        return hold("missing browser versions or scenarios")
    if (not isinstance(report, dict) or set(report) != {"project", "session", "runs"}
            or report["project"] != plan["project"] or report["session"] != plan["session"]
            or not isinstance(report["runs"], dict) or set(report["runs"]) != set(browsers)):
        return hold("wrong project, observer session or browser set")

    checks = {}
    required = {"head", "platform", "os_version", "version", "launched", "exit_code", "errors", "skipped", "results"}
    for browser, version in browsers.items():
        run = report["runs"][browser]
        if not isinstance(run, dict) or set(run) != required:
            return hold(f"{browser} missing or unexpected fields")
        if run["head"] != plan["head"]:
            return hold(f"{browser} wrong revision")
        if (run["platform"] != plan["platform"] or not _version(run["os_version"])
                or ("os_version" in plan and plan["os_version"] != run["os_version"])):
            return hold(f"{browser} wrong platform or OS version")
        if run["version"] != version or run["launched"] is not True:
            return hold(f"{browser} wrong version or launch not observed")
        if any(type(run[k]) is not int or run[k] != 0 for k in ("errors", "skipped", "exit_code")):
            return hold(f"{browser} failed, skipped or unknown checks")
        results = run["results"]
        if not isinstance(results, dict):
            return hold(f"{browser} invalid results")
        missing = sorted(set(scenarios) - set(results))
        if missing:
            return hold(f"{browser} missing scenarios " + ", ".join(missing))
        if set(results) != set(scenarios):
            return hold(f"{browser} unexpected scenario")
        checks[browser] = 0
        for name, clock in scenarios.items():
            case = results[name]
            if (not isinstance(case, dict) or set(case) != {"status", "clock", "checks"}
                    or case["status"] != "pass" or case["clock"] != clock or not _positive(case["checks"])):
                return hold(f"{browser} incomplete scenario {name}")
            checks[browser] += case["checks"]
        if checks[browser] < plan["min_checks"]:
            return hold(f"{browser} insufficient checks")
    return {"action": "matched", "head": plan["head"], "platform": plan["platform"], "checks": checks}


def main() -> int:
    if sys.argv[1:2] == ["platform"]:
        if len(sys.argv) != 4:
            print(json.dumps({"action": "hold", "reason": "need independent target and digest"}))
            return 1
        result = platform_check(sys.argv[2], sys.stdin.buffer.read(), sys.argv[3])
        print(json.dumps(result))
        return int(result["action"] != "matched")
    if sys.argv[1:2] == ["followup"]:
        parser = argparse.ArgumentParser(
            prog=f"{sys.argv[0]} followup",
            description=(
                "Classify one UTF-8 JSON object from stdin without writing to the tracker. "
                "Invalid JSON or duplicate keys at any depth yield hold."
            ),
        )
        parser.parse_args(sys.argv[2:])
        try:
            row = json.loads(
                sys.stdin.buffer.read().decode("utf-8"),
                object_pairs_hook=_unique,
                parse_constant=_reject_constant,
            )
        except (ValueError, RecursionError, OSError):
            row = None
        print(json.dumps(followup(row), ensure_ascii=False))
        return 0
    if sys.argv[1:2] in (["scope"], ["scope-list"]):
        classify = pending_children if sys.argv[1] == "scope-list" else pending_scope
        try:
            row = json.loads(sys.stdin.buffer.read(), object_pairs_hook=_unique)
            result = classify(sys.argv[2:], row)
        except (ValueError, RecursionError, OSError):
            result = {"action": "hold"}
        print(json.dumps(result))
        return int(result["action"] == "hold")
    parser = argparse.ArgumentParser(description=__doc__, epilog="Use followup --help to classify returned work.")
    parser.add_argument("mode", choices=("deliver", "observe"))
    parser.add_argument("goal")
    parser.add_argument("limits")
    parser.add_argument("--check", action="store_true", help="compare proposed or saved prompt on stdin")
    args = parser.parse_args()
    expected = render(args.mode, args.goal, args.limits)
    if not args.check:
        print(expected)
    elif sys.stdin.read().strip() != expected.strip():
        print("Instruction changed. Stop activation and reconcile with the original request.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
