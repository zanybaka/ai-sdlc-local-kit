#!/usr/bin/env bash
# Scan third-party skill packs with SkillSpector (static analysis only, bounded
# in time) and print each skill's recommendation. See scripts/skill-scan.py.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$SCRIPT_DIR/skill-scan.py" "$@"
