#!/bin/bash
# Install the `voiceclip` command and its SwiftBar item (Jarvis #1107).
#
#   ~/.local/bin/voiceclip                                 on, off, status
#   ~/.config/swiftbar-plugins/voiceclip-closed.10s.sh     shows only while closed
#
# Both are copies, like scripts/install-watchdog.sh, so removing a worktree never
# breaks them. Idempotent: safe to re-run after every pull.
#
# Set SWIFTBAR_PLUGIN_DIR to install the plugin somewhere else.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="$HOME/.local/bin"
PLUGINS="${SWIFTBAR_PLUGIN_DIR:-$HOME/.config/swiftbar-plugins}"
PLUGIN="voiceclip-closed.10s.sh"

mkdir -p "$BIN" "$PLUGINS"

install -m 755 "$REPO/scripts/voiceclip" "$BIN/voiceclip"
echo "==> installed $BIN/voiceclip"

install -m 755 "$REPO/scripts/swiftbar/$PLUGIN" "$PLUGINS/$PLUGIN"
echo "==> installed $PLUGINS/$PLUGIN"

# Ask a running SwiftBar to pick up the new plugin. Harmless if it is not running.
# Skipped for a custom plugin folder (the tests use one), which SwiftBar is not
# watching anyway.
if [ -z "${SWIFTBAR_PLUGIN_DIR:-}" ] && pgrep -xq SwiftBar; then
  open -g "swiftbar://refreshallplugins" 2>/dev/null || true
  echo "==> asked SwiftBar to refresh its plugins"
fi
