#!/data/data/com.termux/files/usr/bin/bash
# One-shot installer: official Claude Code CLI on Termux (glibc-runner) plus
# the Anthropic shim that connects it to a local NPU LLM. No root, no proot.
set -eu

VERSION="${CLAUDE_VERSION:-2.1.337}"
D="${CLAUDE_GRUN_DIR:-$HOME/claude-grun}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"
TARBALL="https://registry.npmjs.org/@anthropic-ai/claude-code-linux-arm64/-/claude-code-linux-arm64-$VERSION.tgz"

log() { echo "[install] $*"; }

log "1/5 packages (glibc-runner, curl, python)"
pkg install -y glibc-runner curl python >/dev/null 2>&1 || true

log "2/5 directories under $D"
mkdir -p "$D/native" "$D/shim" "$D/handoff" "$PREFIX/bin"

log "3/5 Claude Code $VERSION native arm64 binary"
if [ -x "$D/native/claude" ]; then
  log "already present"
else
  curl -fL --retry 3 "$TARBALL" -o "$D/cc.tgz"
  tar -xzf "$D/cc.tgz" -C "$D/native" --strip-components=1
  rm -f "$D/cc.tgz"
  chmod +x "$D/native/claude"
fi

log "4/5 shim + launcher"
cp -f "$SRC/shim/anthropic_shim.py" "$D/shim/anthropic_shim.py"
cp -f "$SRC/bin/claude-grun" "$PREFIX/bin/claude-grun"
chmod +x "$PREFIX/bin/claude-grun"

log "5/5 verification"
grun "$D/native/claude" --version

cat <<EOF

Done. Claude Code runs natively on Termux via glibc-runner.

Next steps:
  1. Start your local LLM (default: LFM3 on the NPU, http://127.0.0.1:8090).
     See https://github.com/saksham-991/hexagon-v73-npu-llm
  2. Run:  claude-grun
     First use starts the shim on :8095 automatically.
  3. Handoff state lives at: $D/handoff/state-handoff.md

Non-interactive example:
  echo "Create hello.py that prints hi, then run it" | claude-grun -p --dangerously-skip-permissions
EOF
