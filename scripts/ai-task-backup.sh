#!/usr/bin/env bash
# ai-task-backup.sh — archive/restore the legacy `.ai-task` data set.
#
# A lost disk can cost months of local decision history and telemetry.
# Check Git exclusions separately. This helper archives the
# recoverable-valuable subset (decisions.jsonl, quota-telemetry.jsonl,
# config.toml, state.json, policies/, reports/) from one or many repos into a
# timestamped tar. Sources are only ever read. See docs/ai-task.md
# "Data durability" for the per-file inventory.
#
# Usage:
#   ai-task-backup.sh [--target DIR] REPO [REPO...]
#   ai-task-backup.sh --restore ARCHIVE --repo PATH [--from NAME] [--force]
#
# Backup target dir default: ~/Backups/ai-task (override with --target or the
# AI_TASK_BACKUP_DIR env var). Each repo lands in a per-repo subdir inside the
# tar, named "<basename>" or "<basename>__<project_id>" when config.toml has a
# readable project_id. Repos without .ai-task are skipped with a notice.
#
# Restore extracts one repo subdir into PATH/.ai-task. It refuses to write
# into a non-empty .ai-task unless --force is given. When the archive holds
# several repos, pick one with --from NAME (names are listed on error).
# Note: leases/locks inside a restored state.json are machine-local stale data.
set -euo pipefail

BACKUP_ITEMS="decisions.jsonl quota-telemetry.jsonl config.toml state.json policies reports"

usage() {
  cat <<'EOF'
usage: ai-task-backup.sh [--target DIR] REPO [REPO...]
       ai-task-backup.sh --restore ARCHIVE --repo PATH [--from NAME] [--force]

Backs up the durable .ai-task set (decisions.jsonl, quota-telemetry.jsonl,
config.toml, state.json, policies/, reports/) into a timestamped tar under
--target (default ~/Backups/ai-task, env override AI_TASK_BACKUP_DIR).
Legacy projects only. Restore refuses a non-empty .ai-task without --force.
EOF
}

TARGET="${AI_TASK_BACKUP_DIR:-$HOME/Backups/ai-task}"
MODE="backup"
ARCHIVE=""
RESTORE_REPO=""
FROM_NAME=""
FORCE=0
REPOS=()

while [ $# -gt 0 ]; do
  case "$1" in
    --target)  [ $# -ge 2 ] || { echo "ERROR: --target needs a value" >&2; exit 2; }
               TARGET="$2"; shift 2 ;;
    --restore) [ $# -ge 2 ] || { echo "ERROR: --restore needs an archive path" >&2; exit 2; }
               MODE="restore"; ARCHIVE="$2"; shift 2 ;;
    --repo)    [ $# -ge 2 ] || { echo "ERROR: --repo needs a path" >&2; exit 2; }
               RESTORE_REPO="$2"; shift 2 ;;
    --from)    [ $# -ge 2 ] || { echo "ERROR: --from needs a name" >&2; exit 2; }
               FROM_NAME="$2"; shift 2 ;;
    --force)   FORCE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    --*)       echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
    *)         REPOS+=("$1"); shift ;;
  esac
done

STAGE="$(mktemp -d "${TMPDIR:-/tmp}/ai-task-backup.XXXXXX")"
cleanup() { rm -rf "$STAGE"; }
trap cleanup EXIT

# The legacy archive omits both Git lifecycle markers. Check the coordinator
# before reading files and again with the staged payload before publication.
check_legacy() {
  python3 -I -c '
import stat
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from ai_task import project_mode as mode
from ai_task.local_storage import decode_evidence, read_local_regular_file

action, repo, items, stage, pick = sys.argv[2:]
root = Path(repo).resolve()
app = root / ".ai-task"

def check_version(data):
    version = data.get("schema_version", 1)
    if not data or type(version) is not int or version != 1 or "lifecycle_binding" in data:
        raise mode.LifecycleError("unsupported archive metadata")

def check_state(folder):
    # Historical exports can omit state.json or store runs as a list.
    state = folder / "state.json"
    if mode.present(state):
        data = decode_evidence(read_local_regular_file(state, mode.WORKTREE_PASS_BYTES), max_entries=100000)
        mode.validate_state_payload(data, archive=True)
        return data["runs"]

def check_payload():
    source = Path(stage) / pick
    if Path(pick).name != pick or pick == ".." or source.is_symlink() or not source.is_dir():
        raise mode.LifecycleError("unsafe archive entry")
    names = {path.name for path in source.iterdir()}
    if not names or not names <= set(items.split()):
        raise mode.LifecycleError("unexpected files in legacy archive")
    for path in source.rglob("*"):
        target = app / path.relative_to(source)
        for item in (path, target):
            if not mode.present(item):
                continue
            info = item.lstat()
            if not (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
                raise mode.LifecycleError("unsafe archive file or destination")
    if mode.present(source / "config.toml"):
        check_version(mode._config(source))
    if (isinstance(check_state(source), list) and action == "restore"
            and isinstance(check_state(app), dict)):
        raise mode.LifecycleError("historical runs list cannot replace runtime state")

try:
    project = mode.resolve_project(root, check_state=False, strict_registration=True)
    if project.mode != "legacy" or project.root != root:
        raise mode.LifecycleError("expected a legacy project coordinator")
    if pick:
        check_payload()
    else:
        check_state(app)
except (mode.LifecycleError, OSError, ValueError, TypeError) as exc:
    sys.exit(f"{action} refused: {exc}")
' "$(cd "$(dirname "$0")" && pwd)" "$MODE" "$1" "$BACKUP_ITEMS" "$STAGE" "${2:-}"
}

if [ "$MODE" = "restore" ]; then
  [ -n "$RESTORE_REPO" ] || { echo "ERROR: --restore requires --repo PATH" >&2; exit 2; }
  [ -f "$ARCHIVE" ] || { echo "ERROR: archive not found: $ARCHIVE" >&2; exit 1; }
  [ -d "$RESTORE_REPO" ] || { echo "ERROR: repo path is not a directory: $RESTORE_REPO" >&2; exit 1; }
  check_legacy "$RESTORE_REPO"
  dest="$RESTORE_REPO/.ai-task"
  if [ -d "$dest" ] && [ -n "$(find "$dest" -mindepth 1 -print 2>/dev/null | head -1)" ] \
    && [ "$FORCE" -ne 1 ]; then
    echo "ERROR: $dest is not empty — pass --force to overwrite existing files" >&2
    exit 1
  fi
  tar -xzf "$ARCHIVE" -C "$STAGE"
  subs=()
  while IFS= read -r d; do
    [ -n "$d" ] && subs+=("$(basename "$d")")
  done <<EOF_SUBS
$(find "$STAGE" -mindepth 1 -maxdepth 1 -type d | sort)
EOF_SUBS
  [ "${#subs[@]}" -gt 0 ] || { echo "ERROR: no repo subdirs inside $ARCHIVE" >&2; exit 1; }
  pick=""
  if [ -n "$FROM_NAME" ]; then
    for s in "${subs[@]}"; do
      [ "$s" = "$FROM_NAME" ] && pick="$s"
    done
    [ -n "$pick" ] || { echo "ERROR: no subdir '$FROM_NAME' in archive; available: ${subs[*]}" >&2; exit 1; }
  elif [ "${#subs[@]}" -eq 1 ]; then
    pick="${subs[0]}"
  else
    echo "ERROR: archive holds several repos — pick one with --from NAME; available: ${subs[*]}" >&2
    exit 1
  fi
  check_legacy "$RESTORE_REPO" "$pick"
  mkdir -p "$dest"
  cp -Rp "$STAGE/$pick/." "$dest/"
  echo "restored $pick into $dest"
  echo "note: leases/locks inside state.json are machine-local; verify with 'ai-task status'"
  exit 0
fi

# --- backup mode -------------------------------------------------------------
[ "${#REPOS[@]}" -gt 0 ] || { usage >&2; exit 2; }

MANIFEST="$STAGE/MANIFEST.txt"
printf 'ai-task backup %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" > "$MANIFEST"
archived=0

for repo in "${REPOS[@]}"; do
  repo_abs="$(cd "$repo" 2>/dev/null && pwd)" || {
    echo "NOTICE: $repo is not a directory — skipped" >&2
    continue
  }
  src="$repo_abs/.ai-task"
  if [ ! -d "$src" ]; then
    echo "NOTICE: $repo_abs has no .ai-task — skipped" >&2
    continue
  fi
  check_legacy "$repo_abs"
  name="$(basename "$repo_abs")"
  project_id=""
  if [ -f "$src/config.toml" ]; then
    project_id="$(sed -n 's/^[[:space:]]*project_id[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' \
      "$src/config.toml" | head -1)"
  fi
  if [ -n "$project_id" ] && [ "$project_id" != "$name" ]; then
    case "$project_id" in */*) echo "backup refused: unsafe project_id" >&2; exit 1 ;; esac
    name="${name}__${project_id}"
  fi
  sub="$name"
  n=2
  while [ -e "$STAGE/$sub" ]; do
    sub="${name}-${n}"
    n=$((n + 1))
  done
  mkdir -p "$STAGE/$sub"
  copied=0
  for item in $BACKUP_ITEMS; do
    if [ -e "$src/$item" ]; then
      cp -Rp "$src/$item" "$STAGE/$sub/$item"
      copied=$((copied + 1))
    fi
  done
  if [ "$copied" -eq 0 ]; then
    echo "NOTICE: $src holds none of the backup set — skipped" >&2
    rmdir "$STAGE/$sub"
    continue
  fi
  check_legacy "$repo_abs" "$sub"
  printf '%s\t%s\n' "$sub" "$repo_abs" >> "$MANIFEST"
  echo "archived $sub ($copied item(s)) from $repo_abs"
  archived=$((archived + 1))
done

if [ "$archived" -eq 0 ]; then
  echo "ERROR: nothing to archive (no given repo has .ai-task data)" >&2
  exit 1
fi

mkdir -p "$TARGET"
TARGET="$(cd "$TARGET" && pwd)"
stamp="$(date '+%Y%m%d-%H%M%S')"
out="$TARGET/ai-task-backup-${stamp}.tar.gz"
n=2
while [ -e "$out" ]; do
  out="$TARGET/ai-task-backup-${stamp}-${n}.tar.gz"
  n=$((n + 1))
done
(cd "$STAGE" && tar -czf "$out" .)
echo "wrote $out ($archived repo(s))"
