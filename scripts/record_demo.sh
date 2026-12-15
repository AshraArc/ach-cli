#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEMO_DIR="${1:-/tmp/ach-demo}"

eval "$(python3 "$REPO_ROOT/scripts/seed_demo_data.py" "$DEMO_DIR")"
export PATH="$REPO_ROOT:$PATH"

cd "$ACH_DEMO_REPO"
vhs "$REPO_ROOT/scripts/demo.tape"
echo "Generated $REPO_ROOT/docs/demo.gif"
