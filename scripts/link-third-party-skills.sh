#!/usr/bin/env bash
# Link third-party skill folders into this repo's skills/.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
THIRD_PARTY="$REPO/third_party"
DEST="$REPO/skills"

realp() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$1"
  elif command -v realpath >/dev/null 2>&1; then
    realpath "$1"
  else
    readlink -f "$1"
  fi
}

relpath() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' "$1" "$2"
  else
    printf '%s\n' "$1"
  fi
}

is_managed_link() {
  local link="$1" target=""
  [[ -L "$link" ]] || return 1
  target="$(realp "$link" 2>/dev/null || true)"
  [[ -n "$target" ]] || return 1
  [[ "$target" == "$THIRD_PARTY_ABS"/* ]] || return 1
  [[ -f "$target/SKILL.md" ]]
}

link_skill() {
  local src="$1" name="${2:-}" src_abs="" dest="" current="" target_rel=""
  [[ -d "$src" ]] || return 0
  [[ -f "$src/SKILL.md" ]] || return 0

  if [[ -z "$name" ]]; then
    name="$(basename "$src")"
  fi
  src_abs="$(realp "$src")"
  dest="$DEST/$name"

  case "$seen_names" in
    *"|$name|"*)
      echo "WARN: duplicate third-party skill name '$name'; keeping the first match."
      skipped=$((skipped + 1))
      return 0
      ;;
  esac
  seen_names="${seen_names}${name}|"

  if [[ -e "$dest" || -L "$dest" ]]; then
    if [[ -L "$dest" ]]; then
      current="$(realp "$dest" 2>/dev/null || true)"
      if [[ "$current" == "$src_abs" ]]; then
        echo "OK (unchanged): skills/$name"
        linked=$((linked + 1))
        return 0
      fi
      if is_managed_link "$dest"; then
        rm "$dest"
        echo "Refreshed managed link: skills/$name"
      else
        echo "WARN: refusing to overwrite non-managed link: skills/$name"
        skipped=$((skipped + 1))
        return 0
      fi
    else
      echo "WARN: refusing to overwrite local skill or file: skills/$name"
      skipped=$((skipped + 1))
      return 0
    fi
  fi

  target_rel="$(relpath "$src_abs" "$DEST_ABS")"
  ln -s "$target_rel" "$dest"
  echo "Linked: skills/$name -> $target_rel"
  linked=$((linked + 1))
}

mkdir -p "$DEST"

if [[ ! -d "$THIRD_PARTY" ]]; then
  echo "No third_party directory found - nothing to link."
  exit 0
fi

THIRD_PARTY_ABS="$(realp "$THIRD_PARTY")"
DEST_ABS="$(realp "$DEST")"
seen_names="|"
linked=0
skipped=0

plan="$(python3 "$SCRIPT_DIR/skill-scan.py" --link-plan)"
while IFS=$'\t' read -r name src; do
  [[ -n "$name" ]] || continue
  link_skill "$REPO/$src" "$name"
done <<< "$plan"

if [[ "$linked" -eq 0 && "$skipped" -eq 0 ]]; then
  echo "No third-party skills found under supported third_party layouts."
fi
