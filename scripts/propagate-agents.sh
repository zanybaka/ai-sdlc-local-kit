#!/usr/bin/env bash
set -euo pipefail

# Hook-local Git paths would override git -C for both the source and the projects.
unset CDPATH GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"

# A gitfile can also point to a separate Git directory in a primary checkout.
is_linked_worktree() (
  cd "$1" || exit 2
  gd="$(git rev-parse --absolute-git-dir)" || exit 2
  common="$(git rev-parse --git-common-dir)" || exit 2
  [[ ! "$gd" -ef "$common" ]]
)

if [[ -f "$REPO/.git" ]]; then
  if is_linked_worktree "$REPO"; then
    echo "error: this script is in a linked worktree. Run it from the primary checkout to use its rules and project collection." >&2
    # With a separate Git directory, the first entry can name the metadata folder.
    if IFS= read -r -d '' first < <(git -C "$REPO" worktree list --porcelain -z); then
      primary="${first#worktree }"
      if [[ -f "$primary/scripts/propagate-agents.sh" ]] &&
         common="$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir)" &&
         [[ "$primary/.git" -ef "$common" && ! "$primary" -ef "$common" ]] &&
         top="$(git -C "$primary" rev-parse --show-toplevel 2>/dev/null)" &&
         [[ "$primary" -ef "$top" ]]; then
        printf 'bash %q --check\n' "$primary/scripts/propagate-agents.sh" >&2
        exit 1
      fi
    fi
    echo "From the primary checkout root, run: bash scripts/propagate-agents.sh --check" >&2
    exit 1
  elif [[ $? == 2 ]]; then
    echo "error: cannot verify the primary checkout" >&2
    exit 1
  fi
fi

COLLECTION="$(cd "$REPO/.." && pwd)"
SRC="$REPO/context/AGENTS.md"
CONVENTIONS_SRC="$REPO/context/AGENTS.conventions.md"

GH="${GH:-gh}"

# Paths this tool is allowed to stage in a project commit.
COMMIT_PATHS=(AGENTS.md AGENTS.conventions.md .gitignore .prettierignore .cursor/rules/writing-style.mdc)
PRETTIER_HELPER="$SCRIPT_DIR/agents-prettier.py"

OVERRIDE_FIRST_LINE='Read AGENTS.md at the repository root first: it is the shared canon, and this file only adds the rules of this repository and wins on conflict.'

mode="write"
one=""
for arg in "$@"; do
  case "$arg" in
    --check) mode="check" ;;
    --commit) mode="commit" ;;
    --*) echo "usage: $(basename "$0") [--check|--commit] [<project>]" >&2; exit 2 ;;
    *) one="$arg" ;;
  esac
done

[[ -f "$SRC" ]] || { echo "error: missing source $SRC" >&2; exit 1; }
SRC_REAL="$(cd "$(dirname "$SRC")" && pwd)/$(basename "$SRC")"
CONVENTIONS_SRC_REAL=""
if [[ -f "$CONVENTIONS_SRC" ]]; then
  CONVENTIONS_SRC_REAL="$(cd "$(dirname "$CONVENTIONS_SRC")" && pwd)/$(basename "$CONVENTIONS_SRC")"
fi

realp() {
  if command -v python3 >/dev/null 2>&1; then python3 -c 'import os,sys;print(os.path.realpath(sys.argv[1]))' "$1"
  elif command -v realpath >/dev/null 2>&1; then realpath "$1"
  else readlink -f "$1"; fi
}

is_git() { git -C "$1" rev-parse --is-inside-work-tree >/dev/null 2>&1; }

# True if FILE matches ANY committed version of SOURCE_REL in the ai-sdlc-local-kit repo —
# a known (possibly stale) copy of a shared source, safe to refresh.
is_known_shared_copy() {
  local file="$1" source_rel="$2" dest_hash commit blob_hash
  dest_hash="$(git -C "$REPO" hash-object "$file" 2>/dev/null)" || return 1
  while IFS= read -r commit; do
    blob_hash="$(git -C "$REPO" rev-parse "$commit:$source_rel" 2>/dev/null)" || continue
    [[ "$blob_hash" == "$dest_hash" ]] && return 0
  done < <(git -C "$REPO" rev-list HEAD -- "$source_rel" 2>/dev/null)
  return 1
}

# classify_file <dest> <source-rel> <source-abs> <source-real>
classify_file() {
  local dest="$1" source_rel="$2" source_abs="$3" source_real="$4" tgt
  if [[ -L "$dest" ]]; then
    tgt="$(realp "$dest" 2>/dev/null || true)"
    [[ "$tgt" == "$source_real" ]] && { echo symlink; return; }
    echo unknown; return
  fi
  if [[ -f "$dest" ]]; then
    cmp -s "$source_abs" "$dest" && { echo uptodate; return; }
    is_known_shared_copy "$dest" "$source_rel" && { echo stalecopy; return; }
    echo unknown; return
  fi
  echo absent
}

# classify <proj> -> uptodate | symlink | stalecopy | absent | unknown
classify() {
  local proj="$1" agents conventions
  agents="$(classify_file "$proj/AGENTS.md" context/AGENTS.md "$SRC" "$SRC_REAL")"
  conventions="skip"
  if [[ -f "$CONVENTIONS_SRC" ]]; then
    conventions="$(classify_file "$proj/AGENTS.conventions.md" context/AGENTS.conventions.md "$CONVENTIONS_SRC" "$CONVENTIONS_SRC_REAL")"
  fi
  if [[ "$agents" == "unknown" || "$conventions" == "unknown" ]]; then
    echo unknown; return
  fi
  if [[ "$agents" == "absent" ]]; then
    [[ "$conventions" == "absent" || "$conventions" == "skip" ]] && echo absent || echo unknown
    return
  fi
  if [[ "$agents" == "uptodate" && ( "$conventions" == "uptodate" || "$conventions" == "skip" ) ]]; then
    echo uptodate; return
  fi
  if [[ "$agents" == "symlink" || "$conventions" == "symlink" ]]; then
    echo symlink; return
  fi
  echo stalecopy
}

default_branch() {
  local proj="$1" d
  d="$(git -C "$proj" symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null | sed 's#^origin/##')"
  if [[ -z "$d" ]]; then
    for b in main master; do
      git -C "$proj" show-ref --verify --quiet "refs/heads/$b" && { d="$b"; break; }
    done
  fi
  printf '%s' "$d"
}

# github_slug <proj>: owner/repo of a github.com origin, empty otherwise. Reads the
# raw config value, so a local url.insteadOf rewrite does not hide the slug.
github_slug() {
  local url
  url="$(git -C "$1" config --get remote.origin.url 2>/dev/null || true)"
  printf '%s\n' "$url" \
    | sed -nE 's#^(https?://([^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+/[^/]+)$#\3#p' \
    | sed 's#\.git$##'
}

ci_state() {
  local proj="$1" def="$2" slug sha runs out
  command -v "$GH" >/dev/null 2>&1 || { echo "unchecked no gh CLI"; return; }
  command -v python3 >/dev/null 2>&1 || { echo "unchecked no python3"; return; }
  slug="$(github_slug "$proj")"
  [[ -n "$slug" ]] || { echo "unchecked origin is not a GitHub repo"; return; }
  [[ -n "$def" ]] || { echo "unchecked no default branch"; return; }
  sha="$("$GH" api "repos/$slug/commits/$def" --jq .sha 2>/dev/null)" || sha=""
  [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { echo "unchecked no access to $slug through gh"; return; }
  runs="$("$GH" api "repos/$slug/actions/runs?head_sha=$sha&status=completed&per_page=100" 2>/dev/null)" \
    || { echo "unchecked no access to the CI runs of $slug"; return; }
  out="$(printf '%s' "$runs" | python3 "$SCRIPT_DIR/ci-head-state.py" 2>/dev/null)" \
    || { echo "unchecked unreadable CI answer for $slug"; return; }
  case "$out" in
    red\ * | green\ *) echo "$out" ;;
    *) echo "unchecked ${out#none }" ;;
  esac
}

# visibility <proj>: "private", "public" or "unknown <reason>". Unknown is
# treated as public by the caller: the canon fails closed on visibility.
visibility() {
  local slug ans
  command -v "$GH" >/dev/null 2>&1 || { echo "unknown no gh CLI"; return; }
  slug="$(github_slug "$1")"
  [[ -n "$slug" ]] || { echo "unknown origin is not a GitHub repo"; return; }
  ans="$("$GH" repo view "$slug" --json isPrivate --jq .isPrivate 2>/dev/null)" || ans=""
  case "$ans" in
    true) echo private ;;
    false) echo public ;;
    *) echo "unknown no answer from gh for $slug" ;;
  esac
}

# Connected projects whose copy stays local (public or unknown visibility).
public=()
is_public() {
  local p
  ((${#public[@]})) || return 1
  for p in "${public[@]}"; do [[ "$p" == "$1" ]] && return 0; done
  return 1
}

# git_dirty <proj>: any uncommitted change to the paths this tool manages.
git_dirty() {
  [[ -n "$(git -C "$1" status --porcelain -- "${COMMIT_PATHS[@]}" 2>/dev/null)" ]]
}

review() {
  local proj="$1" name cur
  name="$(basename "$proj")"
  cur="$(git -C "$proj" rev-parse --abbrev-ref HEAD 2>/dev/null || echo '?')"
  echo "=== $name  (branch: $cur) ==="
  if is_public "$proj"; then
    echo "    (local copy, never committed — $(wc -l < "$proj/AGENTS.md" | tr -d ' ') lines)"
  elif git -C "$proj" ls-files --error-unmatch AGENTS.md >/dev/null 2>&1; then
    git -C "$proj" --no-pager diff -- AGENTS.md AGENTS.conventions.md | sed 's/^/    /' || true
  else
    echo "    (new committed AGENTS.md — $(wc -l < "$proj/AGENTS.md" | tr -d ' ') lines)"
  fi
  git -C "$proj" --no-pager diff -- .prettierignore | sed 's/^/    /' || true
}

# Build the target project list (absolute paths).
targets=()
if [[ -n "$one" ]]; then
  if [[ -d "$one" ]]; then targets+=("$(cd "$one" && pwd)")
  elif [[ -d "$COLLECTION/$one" ]]; then targets+=("$COLLECTION/$one")
  else echo "error: no such project: $one" >&2; exit 1; fi
else
  for d in "$COLLECTION"/*/; do
    proj="${d%/}"
    [[ "$proj" == "$REPO" ]] && continue
    is_git "$proj" || continue
    # A linked worktree shares the repository of its main checkout, which the scan
    # syncs on its own; its feature branch would fail the preflight.
    if is_linked_worktree "$proj"; then
      echo "skip (linked worktree, its main checkout is synced instead): $(basename "$proj")"
      continue
    fi
    targets+=("$proj")
  done
fi

# Pass 1: classify + report; collect connected projects and the write list (todo).
connected=()
todo=()
unconnected=()
stale=0
if ((${#targets[@]})); then
  for proj in "${targets[@]}"; do
    name="$(basename "$proj")"
    kind="$(classify "$proj")"
    case "$kind" in
      uptodate) echo "up to date: $name"; connected+=("$proj") ;;
      unknown)  echo "skip (own AGENTS.md, not touched): $name" ;;
      symlink)  echo "stale (symlink -> copy): $name"; connected+=("$proj"); todo+=("$proj"); stale=1 ;;
      stalecopy) echo "stale (old copy): $name"; connected+=("$proj"); todo+=("$proj"); stale=1 ;;
      absent)
        if [[ -n "$one" ]]; then echo "new (connect): $name"; connected+=("$proj"); todo+=("$proj"); stale=1
        else echo "not connected (no AGENTS.md): $name"; unconnected+=("$proj"); fi
        ;;
    esac
  done
fi

# Override first line: a root AGENTS.override.md of a connected project,
# and of ai-sdlc-local-kit itself on a scan, must open with OVERRIDE_FIRST_LINE. Reported in
# every mode; only --check turns it into a failing exit.
override_bad=0
check_override() {
  local proj="$1" ov first
  ov="$proj/AGENTS.override.md"
  [[ -f "$ov" ]] || return 0
  IFS= read -r first < "$ov" || first=""
  first="${first%$'\r'}"
  [[ "$first" == "$OVERRIDE_FIRST_LINE" ]] && return 0
  echo "override lacks the first line (Codex reads it instead of AGENTS.md): $(basename "$proj")"
  override_bad=1
}
[[ -z "$one" ]] && check_override "$REPO"
if ((${#connected[@]})); then
  for proj in "${connected[@]}"; do check_override "$proj"; done
fi

# Offer to connect unconnected git projects — scan mode, real terminal only (a
# non-interactive run, e.g. from tasks.json or CI, just reports them above and
# moves on). Answer y to connect a project (it joins this run), anything else skips.
if [[ -z "$one" && "$mode" != "check" && -t 0 && ${#unconnected[@]} -gt 0 ]]; then
  echo "" >&2
  echo "Unconnected git projects (no shared AGENTS.md yet):" >&2
  for proj in "${unconnected[@]}"; do
    name="$(basename "$proj")"
    printf "  connect %s? [y/N] " "$name" >&2
    if read -r ans </dev/tty; then :; else ans=""; fi
    case "$ans" in
      y|Y|yes|YES) connected+=("$proj"); todo+=("$proj"); stale=1; echo "    -> will connect $name" >&2 ;;
      *) echo "    -> skipped $name" >&2 ;;
    esac
  done
fi

# Include projects connected by the interactive prompt as well as existing ones.
# A byte-for-byte shared copy follows the canon, independently of its formatter.
format_todo=()
if ((${#connected[@]})); then
  for proj in "${connected[@]}"; do
    if python3 "$PRETTIER_HELPER" needed "$proj"; then
      format_todo+=("$proj")
    else
      helper_status=$?
      [[ "$helper_status" == "1" ]] || exit "$helper_status"
    fi
  done
fi

if [[ "$mode" == "check" ]]; then
  format_bad=0
  if ((${#connected[@]})); then
    for proj in "${connected[@]}"; do
      python3 "$PRETTIER_HELPER" check "$proj" || format_bad=1
    done
  fi
  if [[ "$override_bad" != "0" ]]; then
    echo "some overrides lack the first line — put it as line 1 of each AGENTS.override.md named above:" >&2
    echo "  $OVERRIDE_FIRST_LINE" >&2
  fi
  [[ "$stale" == "0" && "$override_bad" == "0" && "$format_bad" == "0" ]] && { echo "all connected copies up to date"; exit 0; }
  [[ "$stale" == "0" ]] || echo "some copies need an update — run: scripts/propagate-agents.sh   (review), then --commit" >&2
  exit 1
fi

# Visibility of every connected project: a public one keeps a local copy only.
if ((${#connected[@]})); then
  for proj in "${connected[@]}"; do
    vis="$(visibility "$proj")"
    [[ "$vis" == "private" ]] && continue
    public+=("$proj")
    name="$(basename "$proj")"
    if [[ "$vis" == "public" ]]; then why="public repository"
    else why="visibility unknown: ${vis#unknown }, treated as public"; fi
    echo "local copy only ($why; shared AGENTS copies are never committed or pushed): $name"
    shared_files=(AGENTS.md)
    [[ -f "$CONVENTIONS_SRC" ]] && shared_files+=("AGENTS.conventions.md")
    tracked_shared=""
    unignored_shared=""
    for shared in "${shared_files[@]}"; do
      if git -C "$proj" ls-files --error-unmatch "$shared" >/dev/null 2>&1; then
        tracked_shared="$tracked_shared $shared"
      elif ! git -C "$proj" check-ignore -q "$shared" 2>/dev/null; then
        unignored_shared="$unignored_shared $shared"
      fi
    done
    if [[ -n "$tracked_shared" ]]; then
      echo "    warning: shared copies still tracked in git in $name:$tracked_shared; the migration out of git is manual (see SETUP_NEW_PROJECT.md)" >&2
    elif [[ -n "$unignored_shared" ]]; then
      echo "    warning: shared copies not in .gitignore of $name:$unignored_shared; add the matching /... lines" >&2
    fi
  done
fi

# Commit set = connected PRIVATE projects that need a fresh write OR have uncommitted changes
# to the managed paths (e.g. a copy already materialised by a prior review run).
commit_set=()
if [[ "$mode" == "commit" ]] && ((${#connected[@]})); then
  for proj in "${connected[@]}"; do
    is_public "$proj" && continue
    member=0
    if ((${#todo[@]})); then
      for t in "${todo[@]}"; do [[ "$t" == "$proj" ]] && { member=1; break; }; done
    fi
    if ((${#format_todo[@]})); then
      for t in "${format_todo[@]}"; do [[ "$t" == "$proj" ]] && { member=1; break; }; done
    fi
    if [[ "$member" == "1" ]] || git_dirty "$proj"; then commit_set+=("$proj"); fi
  done
fi

# Preflight: all-or-nothing across every project we would commit.
if [[ "$mode" == "commit" ]] && ((${#commit_set[@]})); then
  blockers=()
  for proj in "${commit_set[@]}"; do
    name="$(basename "$proj")"
    cur="$(git -C "$proj" rev-parse --abbrev-ref HEAD 2>/dev/null || echo '?')"
    def="$(default_branch "$proj")"
    [[ -n "$def" && "$cur" == "$def" ]] || { blockers+=("$name: on '$cur', not default '${def:-?}'"); continue; }
    if ! ahead="$(git -C "$proj" rev-list --count '@{upstream}..HEAD' 2>/dev/null)"; then
      blockers+=("$name: no upstream tracking for '$cur'"); continue
    fi
    [[ "$ahead" == "0" ]] || blockers+=("$name: $ahead unpushed commit(s) on '$cur'")
    git -C "$proj" diff --cached --quiet 2>/dev/null || blockers+=("$name: staged changes in the index")
    if ! prettier_safety="$(python3 "$PRETTIER_HELPER" safe "$proj" 2>&1)"; then
      blockers+=("$prettier_safety")
    fi
  done
  if ((${#blockers[@]})); then
    echo "" >&2
    echo "preflight FAILED — nothing synced. Fix these, then re-run --commit:" >&2
    printf '  - %s\n' "${blockers[@]}" >&2
    exit 1
  fi
fi

# CI gate: a red default-branch head skips that project; the others sync.
red_skipped=()
if [[ "$mode" == "commit" ]] && ((${#commit_set[@]})); then
  kept=()
  for proj in "${commit_set[@]}"; do
    name="$(basename "$proj")"
    state="$(ci_state "$proj" "$(default_branch "$proj")")"
    case "$state" in
      red\ *)
        echo "skip (default branch CI is red: ${state#red }; push only the fix there): $name"
        red_skipped+=("$proj"); continue ;;
      green\ *) echo "ci green: $name (${state#green })" ;;
      *) echo "ci not checked: $name (${state#unchecked }), syncing anyway" ;;
    esac
    kept+=("$proj")
  done
  commit_set=()
  if ((${#kept[@]})); then commit_set=("${kept[@]}"); fi
  # A skipped project is left exactly as it was: no fresh copy is written into it.
  if ((${#red_skipped[@]})) && ((${#todo[@]})); then
    kept=()
    for t in "${todo[@]}"; do
      skip=0
      for r in "${red_skipped[@]}"; do [[ "$t" == "$r" ]] && { skip=1; break; }; done
      [[ "$skip" == "1" ]] || kept+=("$t")
    done
    todo=()
    if ((${#kept[@]})); then todo=("${kept[@]}"); fi
  fi
fi

# The CI skip applies to formatter configuration too: no writes into a red head.
if ((${#red_skipped[@]})) && ((${#format_todo[@]})); then
  kept=()
  for t in "${format_todo[@]}"; do
    skip=0
    for r in "${red_skipped[@]}"; do [[ "$t" == "$r" ]] && { skip=1; break; }; done
    [[ "$skip" == "1" ]] || kept+=("$t")
  done
  format_todo=()
  if ((${#kept[@]})); then format_todo=("${kept[@]}"); fi
fi

# Materialise the stale copies.
if ((${#todo[@]})); then
  for proj in "${todo[@]}"; do
    dest="$proj/AGENTS.md"
    [[ -L "$dest" ]] && rm "$dest"
    cp "$SRC" "$dest"
    if [[ -f "$CONVENTIONS_SRC" ]]; then
      conventions_dest="$proj/AGENTS.conventions.md"
      [[ -L "$conventions_dest" ]] && rm "$conventions_dest"
      cp "$CONVENTIONS_SRC" "$conventions_dest"
    fi
  done
fi
if ((${#format_todo[@]})); then
  for proj in "${format_todo[@]}"; do
    python3 "$PRETTIER_HELPER" write "$proj"
    echo "Prettier excludes the shared AGENTS.md: $(basename "$proj")"
  done
fi

changed="${#todo[@]}"
local_note=""
if ((${#public[@]})); then
  local_note=", local only (never committed):"
  for p in "${public[@]}"; do local_note="$local_note $(basename "$p")"; done
fi
if [[ "$mode" == "commit" ]]; then
  committed=0
  push_failed=()
  if ((${#commit_set[@]})); then
    for proj in "${commit_set[@]}"; do
      review "$proj"
      push_rc=0
      (
        cd "$proj"
        for f in "${COMMIT_PATHS[@]}"; do git add -- "$f" 2>/dev/null || true; done
        # The message goes into public repositories too, so it names no repository.
        if git commit -q -m "chore: sync shared AGENTS.md"; then
          if git push -q 2>/dev/null; then
            echo "    committed + pushed"
          elif git pull --rebase -q 2>/dev/null && git push -q 2>/dev/null; then
            echo "    committed + pushed (rebased onto remote)"
          else
            git rebase --abort 2>/dev/null || true
            echo "    committed, push FAILED (remote diverged — resolve with: git -C '$proj' pull --rebase && git push)" >&2
            exit 3
          fi
        else
          echo "    nothing to commit"
        fi
      ) || push_rc=$?
      if [[ "$push_rc" == "3" ]]; then
        push_failed+=("$proj")
      elif [[ "$push_rc" != "0" ]]; then
        exit "$push_rc"
      else
        committed=$((committed + 1))
      fi
    done
  fi
  skipped_note=""
  if ((${#red_skipped[@]})); then
    skipped_note=", ${#red_skipped[@]} skipped on red CI:"
    for r in "${red_skipped[@]}"; do skipped_note="$skipped_note $(basename "$r")"; done
  fi
  failed_note=""
  if ((${#push_failed[@]})); then
    failed_note=", ${#push_failed[@]} committed but NOT pushed:"
    for r in "${push_failed[@]}"; do failed_note="$failed_note $(basename "$r")"; done
  fi
  echo "done (${changed} refreshed, ${committed} projects committed + pushed${failed_note}${skipped_note}${local_note})"
  if ((${#push_failed[@]})); then
    echo "error: ${#push_failed[@]} project(s) hold the sync commit unpushed; push each one (lines above) and re-run --check" >&2
    exit 1
  fi
else
  if ((${#todo[@]})); then for proj in "${todo[@]}"; do review "$proj"; done; fi
  echo "done (${changed} refreshed — review above; run --commit to commit + push${local_note})"
fi
