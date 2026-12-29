#!/usr/bin/env bash
# Initialize/update third-party skill packs, then refresh shared skills links.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
UPDATE_REMOTE=0
INSTALL_TOOLS=0
# Scan new packs and pending gitlink changes, including retries without a pin.
ADDED_PACKS=()
CONFIG="$REPO/third-party-skills.json"
REPO_NAME="$(basename "$REPO")"
TOOL_VENV_ROOT="${AI_SDLC_KIT_TOOL_VENV_ROOT:-$HOME/.venv/$REPO_NAME}"

tool_path() {
  local name="$1" requires="$2"
  if command -v "$requires" >/dev/null 2>&1; then
    command -v "$requires"
    return 0
  fi
  if [[ -x "$TOOL_VENV_ROOT/$name/bin/$requires" ]]; then
    printf '%s\n' "$TOOL_VENV_ROOT/$name/bin/$requires"
    return 0
  fi
  if [[ -x "$TOOL_VENV_ROOT/$name/Scripts/$requires.exe" ]]; then
    printf '%s\n' "$TOOL_VENV_ROOT/$name/Scripts/$requires.exe"
    return 0
  fi
  return 1
}

install_python_tool() {
  local name="$1" python_package="$2" venv="$TOOL_VENV_ROOT/$name"
  if [[ ! -x "$venv/bin/python" && ! -x "$venv/Scripts/python.exe" ]]; then
    python3 -m venv "$venv"
  fi
  if [[ -x "$venv/bin/python" ]]; then
    "$venv/bin/python" -m pip install --upgrade pip
    "$venv/bin/python" -m pip install "$python_package"
  else
    "$venv/Scripts/python.exe" -m pip install --upgrade pip
    "$venv/Scripts/python.exe" -m pip install "$python_package"
  fi
}

for arg in "$@"; do
  case "$arg" in
    --remote)
      UPDATE_REMOTE=1
      echo "WARN: --remote pulls unreviewed upstream HEAD into third_party/ — review the resulting .gitmodules/gitlink diff before commit." >&2
      ;;
    --install-tools)
      INSTALL_TOOLS=1
      ;;
    -h|--help)
      echo "Usage: $0 [--remote] [--install-tools]"
      echo "  --remote         update submodules to their configured upstream branch before linking"
      echo "  --install-tools  install missing CLI tools declared in third-party-skills.json"
      echo "                  tools are installed under $TOOL_VENV_ROOT"
      exit 0
      ;;
    *)
      echo "error: unknown argument: $arg" >&2
      exit 1
      ;;
  esac
done

# --remote pulls unreviewed upstream HEAD, so the scanner must be there before
# anything moves.
if [[ "$UPDATE_REMOTE" -eq 1 ]] && ! "$SCRIPT_DIR/skill-scan.sh" --check; then
  echo "ERROR: --remote scans every pack with SkillSpector before linking; nothing was updated." >&2
  exit 1
fi

if [[ -f "$CONFIG" ]]; then
  while IFS=$'\t' read -r path repo revision; do
    if [[ -n "$revision" && ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
      echo "ERROR: expected a full commit ID for $path" >&2
      exit 1
    fi
    if [[ ! -e "$REPO/$path" ]]; then
      git -C "$REPO" submodule add "$repo" "$path"
      if [[ -n "$revision" ]]; then
        git -C "$REPO/$path" checkout --detach "$revision"
        git -C "$REPO" add -- "$path"
      fi
      ADDED_PACKS+=("$path")
    else
      # Read gitlink IDs. Their commit objects live in the submodules.
      staged="$(git -C "$REPO" rev-parse --verify ":$path")"
      committed="$(git -C "$REPO" rev-parse --verify --quiet "HEAD:$path" || true)"
      if [[ "$staged" != "$committed" ]]; then
        if [[ -n "$revision" && "$staged" != "$revision" ]]; then
          echo "ERROR: staged revision differs from the configured pin for $path" >&2
          exit 1
        fi
        ADDED_PACKS+=("$path")
      fi
    fi
  done < <(python3 -c '
import json
import sys

with open(sys.argv[1], encoding="utf-8") as f:
    data = json.load(f)

for pack in data.get("packs", []):
    path = pack.get("path", "")
    repo = pack.get("repo", "")
    if not path.startswith("third_party/"):
        raise SystemExit(f"invalid third-party path: {path}")
    if not (repo.startswith("https://") or repo.startswith("http://") or repo.startswith("git@")):
        raise SystemExit(f"invalid repo URL for {path}: {repo}")
    print(path, repo, pack.get("revision", ""), sep="\t")
' "$CONFIG"
  )

  while IFS=$'\t' read -r name requires python_package dest command_json; do
    dest_rest="${dest#third_party/}"
    pack="third_party/${dest_rest%%/*}"
    if [[ -f "$REPO/$dest/$name/SKILL.md" ]]; then
      # An interrupted or refused install may have left unlinked files.
      if [[ "$INSTALL_TOOLS" -eq 1 || ! -e "$REPO/skills/$name/SKILL.md" ]]; then
        ADDED_PACKS+=("$pack")
      fi
      continue
    fi
    if ! tool="$(tool_path "$name" "$requires")"; then
      if [[ "$INSTALL_TOOLS" -eq 1 && -n "$python_package" ]]; then
        install_python_tool "$name" "$python_package"
      fi
    fi
    if ! tool="$(tool_path "$name" "$requires")"; then
      echo "WARN: skipping installer '$name'; missing command: $requires" >&2
      continue
    fi
    python3 -c '
import json
import subprocess
import sys

repo = sys.argv[1]
requires = sys.argv[2]
tool = sys.argv[3]
command = json.loads(sys.argv[4])
if command[0] == requires:
    command[0] = tool
elif command[0] == "python3":
    command[0] = sys.executable
subprocess.run(command, cwd=repo, check=True)
' "$REPO" "$requires" "$tool" "$command_json"
    ADDED_PACKS+=("$pack")
  done < <(python3 -c '
import json
import sys

with open(sys.argv[1], encoding="utf-8") as f:
    data = json.load(f)

for installer in data.get("installers", []):
    name = installer.get("name", "")
    requires = installer.get("requires", "")
    python_package = installer.get("pythonPackage", "")
    dest = installer.get("dest", "")
    command = installer.get("command", [])
    if not name:
        raise SystemExit("installer missing name")
    if not requires:
        raise SystemExit(f"installer {name} missing requires")
    if not dest.startswith("third_party/"):
        raise SystemExit(f"invalid installer dest for {name}: {dest}")
    if not isinstance(command, list) or not command:
        raise SystemExit(f"installer {name} missing command")
    print(f"{name}\t{requires}\t{python_package}\t{dest}\t{json.dumps(command)}")
' "$CONFIG"
  )
fi

if [[ -f "$REPO/.gitmodules" ]]; then
  if [[ "$UPDATE_REMOTE" -eq 1 ]]; then
    git -C "$REPO" submodule update --init --remote --recursive
  else
    git -C "$REPO" submodule update --init --recursive
  fi
fi
scan_args=()
# Remote updates require a scan of every pack before linking.
if [[ "$UPDATE_REMOTE" -eq 1 ]]; then
  scan_args=(--all)
elif [[ "${#ADDED_PACKS[@]}" -gt 0 ]]; then
  scan_args=("${ADDED_PACKS[@]}")
fi
if [[ "${#scan_args[@]}" -gt 0 ]]; then
  echo "Scanning third-party skills with SkillSpector (static analysis only)..."
  scan_rc=0
  "$SCRIPT_DIR/skill-scan.sh" "${scan_args[@]}" || scan_rc=$?
  if [[ "$scan_rc" -ne 0 ]]; then
    case "$scan_rc" in
      1) echo "ERROR: SkillSpector marked a skill DO_NOT_INSTALL (named above with its findings). Nothing was linked." >&2 ;;
      3) echo "ERROR: the scan of new third-party skills needs SkillSpector. Nothing was linked; install it and run the sync again." >&2 ;;
      *) echo "ERROR: the SkillSpector scan failed or stayed incomplete (see above). Nothing was linked." >&2 ;;
    esac
    if [[ "$UPDATE_REMOTE" -eq 1 ]]; then
      # Existing links point into the submodules, so the pulled content must not stay checked out.
      git -C "$REPO" submodule update --init --recursive
      echo "  The packs are back at their pinned commits; the pulled upstream commits stay fetched for review." >&2
    fi
    if [[ "${#ADDED_PACKS[@]}" -gt 0 ]]; then
      echo "  A new pack that should not land: drop it from third-party-skills.json and run 'git rm -f third_party/<pack>'." >&2
    fi
    if [[ "$scan_rc" -ne 3 ]]; then
      echo "  A false positive or an accepted gap: record it with a reason, 'scripts/skill-scan.sh accept <skill folder> --reason \"...\"' (add '--what incomplete' for a gap), and run the sync again." >&2
      if [[ "$UPDATE_REMOTE" -eq 1 ]]; then
        echo "  The accept scans the checked-out commit, so first check the pulled one out again: 'git submodule update --init --remote third_party/<pack>'." >&2
      fi
    fi
    exit 1
  fi
fi

"$SCRIPT_DIR/link-third-party-skills.sh"

# pack skills this sync just filled get their Codex links in
# ~/.agents/skills too, without a second run of the link script.
if command -v python3 >/dev/null 2>&1; then
  python3 "$SCRIPT_DIR/link-codex-skills.py" \
    || echo "WARNING: Codex skills are not linked; run scripts/link-symbolic-folders.sh"
fi
