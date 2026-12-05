#!/data/data/com.termux/files/usr/bin/bash
# Remove the CLI, shim and handoff state. Keeps the glibc-runner package.
set -eu
D="${CLAUDE_GRUN_DIR:-$HOME/claude-grun}"
rm -f "$PREFIX/bin/claude-grun"
rm -rf "$D"
echo "removed $PREFIX/bin/claude-grun and $D"
