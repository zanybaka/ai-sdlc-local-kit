#!/usr/bin/env python3
"""Scan third-party skill packs with SkillSpector before they are linked.

The scan covers the skills the link script would link from a pack: the
``skillPaths`` of ``third-party-skills.json`` or the pack layouts, minus the
names a local folder in ``skills/`` already takes. A pack that is a git
submodule is scanned as committed at its HEAD (``git archive``), so files the
owner's own runs leave in the work tree (``node_modules``, ``__pycache__``) do
not count; any other pack is scanned in place.

It runs the static analysis only (``--no-llm``), so no file content leaves the
machine; SkillSpector sends only dependency names and versions to OSV.dev.
Every scan is bounded in time.

The baseline (``third-party-skills.baseline.json``) keeps, per skill, the
accepted findings as SkillSpector fingerprints and the accepted gaps of an
incomplete analysis, each with a reason.

Usage:
  skill-scan.py [--timeout SEC] [--baseline FILE] [--report-dir DIR] (--all | PACK ...)
  skill-scan.py --check
  skill-scan.py --link-plan
  skill-scan.py accept SKILL_DIR --reason TEXT [--rule ID ...] [--what findings|incomplete|all]

Exit codes of a scan: 0 every skill is SAFE or CAUTION, 1 at least one skill is
DO_NOT_INSTALL, 2 a scan failed, timed out or stayed incomplete, 3 SkillSpector
is not installed.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

PINNED_VERSION = "2.13.4"
INSTALL_COMMAND = (
    f"uv tool install --python 3.13 'git+https://github.com/NVIDIA/skillspector.git@v{PINNED_VERSION}'"
)
DEFAULT_TIMEOUT = 300
REPO = Path(__file__).resolve().parent.parent
LLM_ENV = ("SKILLSPECTOR_PROVIDER", "SKILLSPECTOR_MODEL")
# Ledger entries that do not make an analysis incomplete in our gate: a path the
# skill mentions but does not ship, and paths SkillSpector leaves out by design.
HARMLESS_GAPS = {"reference_missing"}

EXIT_OK, EXIT_BLOCK, EXIT_ERROR, EXIT_MISSING = 0, 1, 2, 3


def rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def load_config() -> dict:
    config = REPO / "third-party-skills.json"
    if not config.is_file():
        return {}
    return json.loads(config.read_text(encoding="utf-8"))


def configured_paths(config: dict, pack_rel: str) -> list[tuple[str, str]] | None:
    for pack in config.get("packs", []):
        if pack.get("path") != pack_rel:
            continue
        entries = pack.get("skillPaths")
        if not entries:
            return None
        result = []
        for entry in entries:
            if isinstance(entry, str):
                result.append((entry, ""))
            else:
                result.append((entry.get("path", ""), entry.get("name", "")))
        return result
    return None


def shadowed(name: str, src: Path) -> bool:
    """True when skills/<name> is a local folder or a foreign link, so the pack skill is not linked."""
    dest = REPO / "skills" / name
    if not (dest.exists() or dest.is_symlink()):
        return False
    # Resolve junctions as well as symlinks. A local copy resolves outside third_party.
    target = Path(os.path.realpath(dest))
    if target == Path(os.path.realpath(src)):
        return False
    return not target.is_relative_to(Path(os.path.realpath(REPO / "third_party")))


def pack_skills(pack: Path, config: dict) -> tuple[list[tuple[str, Path]], list[str]]:
    """Skills the link script would link from a pack, and the names a local skill shadows."""
    candidates: list[tuple[str, Path]] = []
    paths = configured_paths(config, rel(pack))
    if paths is not None:
        for skill_path, name in paths:
            src = pack / skill_path
            if (src / "SKILL.md").is_file():
                candidates.append((name or src.resolve().name, src))
    else:
        for layout in (pack / "skills", pack / ".agents" / "skills", pack):
            if not layout.is_dir():
                continue
            for src in sorted(layout.iterdir()):
                if src.is_dir() and (src / "SKILL.md").is_file():
                    candidates.append((src.name, src))
    seen: set[str] = set()
    linked, skipped = [], []
    for name, src in candidates:
        if name in seen:
            continue
        seen.add(name)
        if shadowed(name, src):
            skipped.append(name)
        else:
            linked.append((name, src))
    return linked, skipped


def find_scanner() -> str | None:
    override = os.environ.get("SKILLSPECTOR")
    if override:
        return override if Path(override).is_file() else None
    found = shutil.which("skillspector")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "skillspector"
    return str(fallback) if fallback.is_file() else None


def scanner_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in LLM_ENV}


def check_version(scanner: str, timeout: int) -> None:
    try:
        out = subprocess.run(
            [scanner, "--version"], capture_output=True, text=True, timeout=timeout, env=scanner_env(), check=False
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    if PINNED_VERSION not in out:
        print(
            f"WARN: SkillSpector {out.strip() or '(unknown version)'} is not the pinned "
            f"v{PINNED_VERSION}; baseline fingerprints are bound to the version, so accepted "
            f"findings may come back. Install the pinned one: {INSTALL_COMMAND}",
            file=sys.stderr,
        )


def missing_scanner() -> int:
    print(f"ERROR: SkillSpector is not installed. Install the pinned version:\n  {INSTALL_COMMAND}")
    return EXIT_MISSING


def git_root(src: Path) -> tuple[Path, str] | None:
    """The submodule that holds src and the path of src inside it, or None outside a submodule."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(src), "rev-parse", "--show-toplevel", "--show-prefix"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    lines = [*proc.stdout.splitlines(), ""]
    top = Path(lines[0]).resolve()
    third_party = (REPO / "third_party").resolve()
    if not top.is_relative_to(third_party) or top == third_party:
        return None
    return top, lines[1].rstrip("/")


def materialize(src: Path, name: str, folder: Path, timeout: int) -> Path:
    """Copy of src as committed at the submodule HEAD, or src itself outside a submodule."""
    found = git_root(src)
    if not found:
        return src
    top, prefix = found
    cmd = ["git", "-C", str(top), "archive", "--format=tar", "HEAD"]
    if prefix:
        cmd += ["--", prefix]
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git archive failed: {proc.stderr.decode(errors='replace').strip()[-200:]}")
    out = folder / "tree"
    # Semgrep tarfile-extractall-traversal is a false positive: filter="data" refuses absolute
    # paths, ".." members and links that leave the target, and the archive is our own git archive.
    # nosemgrep: trailofbits.python.tarfile-extractall-traversal.tarfile-extractall-traversal
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        tar.extractall(out, filter="data")
    target = folder / name
    (out / prefix if prefix else out).rename(target)
    return target


def load_baseline(path: Path) -> dict:
    if not path.is_file():
        return {"scanner_version": PINNED_VERSION, "skills": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("skills", {})
    return data


def write_skill_baseline(baseline: dict, skill_rel: str, folder: Path) -> Path | None:
    entry = baseline["skills"].get(skill_rel)
    if not entry or not entry.get("fingerprints"):
        return None
    path = folder / "baseline.json"
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "scanner_version": baseline.get("scanner_version", PINNED_VERSION),
                "rules": [],
                "fingerprints": entry["fingerprints"],
            }
        ),
        encoding="utf-8",
    )
    return path


def gaps(report: dict) -> list[dict]:
    """Ledger entries that left the analysis partial, without the harmless ones."""
    completeness = report.get("analysis_completeness", {})
    if completeness.get("is_complete", True) and report.get("execution_successful", True):
        return []
    found = []
    for entry in completeness.get("ledger_exceptions", []):
        if entry.get("outcome") == "out_of_scope" or entry.get("reason_code") in HARMLESS_GAPS:
            continue
        found.append({"phase": entry.get("phase", ""), "reason_code": entry.get("reason_code", ""),
                      "path": entry.get("path", "")})
    if not found:
        found.append({"phase": "", "reason_code": completeness.get("status", "incomplete"), "path": ""})
    return found


def open_gaps(report: dict, entry: dict) -> list[dict]:
    accepted = {(g.get("phase"), g.get("reason_code"), g.get("path")) for g in entry.get("incomplete", [])}
    return [g for g in gaps(report) if (g["phase"], g["reason_code"], g["path"]) not in accepted]


def run_scanner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=scanner_env(), check=False)


def scan_skill(
    scanner: str, name: str, src: Path, baseline: dict, timeout: int, report_dir: Path | None = None
) -> tuple[str, dict | None, str]:
    """Return (status, report, detail). Status is a recommendation, INCOMPLETE or ERROR."""
    entry = baseline["skills"].get(rel(src), {})
    with tempfile.TemporaryDirectory(prefix="skill-scan-") as tmp:
        folder = Path(tmp)
        report_path = folder / "report.json"
        try:
            target = materialize(src, name, folder, timeout)
            cmd = [scanner, "scan", str(target), "--no-llm", "--fail-on-incomplete", "--format", "json"]
            cmd += ["--output", str(report_path)]
            skill_baseline = write_skill_baseline(baseline, rel(src), folder)
            if skill_baseline:
                cmd += ["--baseline", str(skill_baseline)]
            proc = run_scanner(cmd, timeout)
        except subprocess.TimeoutExpired:
            return "ERROR", None, f"scan did not finish in {timeout} s"
        except (OSError, RuntimeError, tarfile.TarError) as exc:
            return "ERROR", None, str(exc)
        if proc.returncode not in (0, 1) or not report_path.is_file():
            tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
            return "ERROR", None, f"scanner exit {proc.returncode}: {' | '.join(tail)}"
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return "ERROR", None, f"report is not JSON: {exc}"
        if report_dir:
            report_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(report_path, report_dir / (rel(src).replace("/", "__") + ".json"))
    if report.get("metadata", {}).get("llm_requested"):
        return "ERROR", report, "the scan asked for an LLM pass; only --no-llm is allowed here"
    risk = report.get("risk_assessment", {})
    recommendation = str(risk.get("recommendation", "ERROR"))
    detail = f"score {risk.get('score', '?')}"
    unaccepted = open_gaps(report, entry)
    if unaccepted:
        detail += ", incomplete: " + "; ".join(
            f"{g['reason_code']} {g['path']}".strip() for g in unaccepted
        )
        if recommendation != "DO_NOT_INSTALL":
            return "INCOMPLETE", report, detail
    elif gaps(report):
        detail += ", incomplete analysis accepted in the baseline"
    return recommendation, report, detail


def finding_lines(report: dict) -> list[str]:
    lines = []
    for issue in report.get("issues", []):
        loc = issue.get("location", {})
        where = loc.get("file", "?")
        if loc.get("start_line"):
            where += f":{loc['start_line']}"
        text = " ".join(str(issue.get("finding", "")).split())[:100]
        pattern = issue.get("pattern") or issue.get("category") or ""
        lines.append(f"    {issue.get('severity', '?'):8} {issue.get('id', '?'):5} {where}  {pattern}: {text}")
    return lines


def link_plan() -> int:
    """Use the scan's skill selection in both linkers. Only configured packs qualify."""
    config = load_config()
    paths = {pack["path"] for pack in config.get("packs", [])}
    paths.update("/".join(item["dest"].split("/")[:2]) for item in config.get("installers", []))
    for path in sorted(paths):
        pack = REPO / path
        if pack.parent != REPO / "third_party" or pack.resolve() != pack:
            raise SystemExit(f"Invalid pack path: {path}")
        if not pack.is_dir():
            continue
        skills, skipped = pack_skills(pack, config)
        for name in skipped:
            print(f"WARN: refusing to overwrite local skill or link: skills/{name}", file=sys.stderr)
        for name, src in skills:
            if not name or name in {".", ".."} or any(c in name for c in "/\\:"):
                raise SystemExit(f"Invalid skill name: {name}")
            if not src.resolve().is_relative_to(pack) or any(c in name + str(src) for c in "\t\r\n"):
                raise SystemExit(f"Invalid skill path: {src}")
            print(f"{name}\t{src.relative_to(REPO).as_posix()}")
    return EXIT_OK


def cmd_scan(args: argparse.Namespace) -> int:
    scanner = find_scanner()
    if not scanner:
        return missing_scanner()
    check_version(scanner, args.timeout)
    if args.check:
        return EXIT_OK
    config = load_config()
    baseline = load_baseline(args.baseline)
    if args.all:
        root = REPO / "third_party"
        packs = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    else:
        packs = [Path(p) if Path(p).is_absolute() else REPO / p for p in args.packs]
    worst = EXIT_OK
    for pack in packs:
        if not pack.is_dir():
            print(f"ERROR          {rel(pack)}: pack folder not found")
            worst = max(worst, EXIT_ERROR)
            continue
        skills, skipped = pack_skills(pack, config)
        for name in skipped:
            print(f"SKIP           {rel(pack)} {name}: a local skills/{name} takes its place")
        if not skills:
            print(f"NONE           {rel(pack)}: no linkable skills")
            continue
        for name, src in skills:
            status, report, detail = scan_skill(scanner, name, src, baseline, args.timeout, args.report_dir)
            print(f"{status:14} {rel(src)} ({detail})")
            lines = finding_lines(report) if report and status != "SAFE" else []
            if lines:
                print("\n".join(lines))
            if status == "DO_NOT_INSTALL":
                worst = max(worst, EXIT_BLOCK)
            elif status not in ("SAFE", "CAUTION"):
                worst = EXIT_ERROR
    return worst


def cmd_accept(args: argparse.Namespace) -> int:
    scanner = find_scanner()
    if not scanner:
        return missing_scanner()
    check_version(scanner, args.timeout)
    src = Path(args.skill) if Path(args.skill).is_absolute() else REPO / args.skill
    if not (src / "SKILL.md").is_file():
        print(f"ERROR: {rel(src)} has no SKILL.md")
        return EXIT_ERROR
    baseline = load_baseline(args.baseline)
    baseline["scanner_version"] = PINNED_VERSION
    entry = baseline["skills"].setdefault(rel(src), {"fingerprints": []})
    entry.setdefault("fingerprints", [])
    with tempfile.TemporaryDirectory(prefix="skill-scan-") as tmp:
        folder = Path(tmp)
        try:
            target = materialize(src, src.resolve().name, folder, args.timeout)
            out = folder / "baseline.json"
            report_path = folder / "report.json"
            proc = run_scanner(
                [scanner, "baseline", str(target), "--no-llm", "--output", str(out), "--reason", args.reason],
                args.timeout,
            )
            scan = run_scanner(
                [scanner, "scan", str(target), "--no-llm", "--fail-on-incomplete", "--format", "json",
                 "--output", str(report_path)],
                args.timeout,
            )
        except subprocess.TimeoutExpired:
            print(f"ERROR: the scan did not finish in {args.timeout} s")
            return EXIT_ERROR
        except (OSError, RuntimeError, tarfile.TarError) as exc:
            print(f"ERROR: {exc}")
            return EXIT_ERROR
        if proc.returncode != 0 or not out.is_file() or scan.returncode not in (0, 1) or not report_path.is_file():
            print(f"ERROR: SkillSpector failed: {(proc.stderr or scan.stderr).strip()[-300:]}")
            return EXIT_ERROR
        fresh = json.loads(out.read_text(encoding="utf-8")).get("fingerprints", [])
        report = json.loads(report_path.read_text(encoding="utf-8"))
    added = 0
    if args.what in ("findings", "all"):
        if args.rule:
            fresh = [f for f in fresh if f.get("rule_id") in set(args.rule)]
        known = {f["hash"] for f in entry["fingerprints"]}
        new = [f for f in fresh if f["hash"] not in known]
        entry["fingerprints"].extend(new)
        added += len(new)
    if args.what in ("incomplete", "all"):
        new_gaps = open_gaps(report, entry)
        entry.setdefault("incomplete", []).extend({**g, "reason": args.reason} for g in new_gaps)
        added += len(new_gaps)
    baseline["skills"] = dict(sorted(baseline["skills"].items()))
    args.baseline.write_text(json.dumps(baseline, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"accepted {added} entr{'y' if added == 1 else 'ies'} of {rel(src)} into {rel(args.baseline)}")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--baseline", type=Path, default=REPO / "third-party-skills.baseline.json")
    parser.add_argument(
        "--timeout", type=int, default=int(os.environ.get("SKILL_SCAN_TIMEOUT", DEFAULT_TIMEOUT)),
        help=f"seconds per scanner call (default {DEFAULT_TIMEOUT}, env SKILL_SCAN_TIMEOUT)",
    )
    if argv == ["--link-plan"]:
        return link_plan()
    if argv and argv[0] == "accept":
        parser.add_argument("skill")
        parser.add_argument("--reason", required=True)
        parser.add_argument("--rule", action="append", help="accept only findings of this rule id")
        parser.add_argument("--what", choices=("findings", "incomplete", "all"), default="findings")
        return cmd_accept(parser.parse_args(argv[1:]))
    parser.add_argument("--all", action="store_true", help="scan every pack under third_party/")
    parser.add_argument("--report-dir", type=Path, help="keep each SkillSpector JSON report in this folder")
    parser.add_argument("packs", nargs="*", help="pack folders such as third_party/<name>")
    parser.add_argument("--check", action="store_true", help="only check that SkillSpector is installed")
    args = parser.parse_args(argv)
    if not args.check and not args.all and not args.packs:
        parser.error("name packs to scan or pass --all")
    return cmd_scan(args)


if __name__ == "__main__":
    sys.exit(main())
