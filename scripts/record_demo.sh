#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEMO_DIR="${1:-/tmp/ach-demo}"

eval "$(python3 "$REPO_ROOT/scripts/seed_demo_data.py" "$DEMO_DIR")"

BIN_DIR="$DEMO_DIR/bin"
mkdir -p "$BIN_DIR"
cat <<EOF > "$BIN_DIR/ach"
#!/usr/bin/env bash
exec python3 "$REPO_ROOT/ach.py" "\$@"
EOF
cat <<EOF > "$BIN_DIR/ach-h"
#!/usr/bin/env bash
exec python3 "$REPO_ROOT/ach.py" --list "\$@"
EOF
cat <<EOF > "$BIN_DIR/ach-m"
#!/usr/bin/env bash
exec python3 "$REPO_ROOT/ach.py" --menu "\$@"
EOF
chmod +x "$BIN_DIR/ach" "$BIN_DIR/ach-h" "$BIN_DIR/ach-m"

export ACH_NO_AUTO_SYNC=1
export PATH="$BIN_DIR:$REPO_ROOT:$PATH"

cd "$ACH_DEMO_REPO"
vhs "$REPO_ROOT/scripts/demo.tape"
if [ -f "$ACH_DEMO_REPO/docs/demo.gif" ]; then
    mkdir -p "$REPO_ROOT/docs"
    cp -f "$ACH_DEMO_REPO/docs/demo.gif" "$REPO_ROOT/docs/demo.gif"
fi
echo "Generated $REPO_ROOT/docs/demo.gif"
