#!/usr/bin/env bash
set -euo pipefail
BIN="$HOME/.local/bin"
DEST="$HOME/.local/share/wallflow"
CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
PANEL_UUID="wallflow-panel@wallflow.local"
PANEL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$PANEL_UUID"
if command -v gnome-extensions >/dev/null 2>&1; then
    gnome-extensions disable "$PANEL_UUID" >/dev/null 2>&1 || true
fi
rm -f -- "$PANEL_DIR/metadata.json" "$PANEL_DIR/extension.js" "$PANEL_DIR/panel-model.js"
rmdir "$PANEL_DIR" 2>/dev/null || true
if [[ -x "$BIN/wallflow" ]]; then
    "$BIN/wallflow" shutdown >/dev/null 2>&1 || true
fi
rm -f -- "$BIN/wallflow" "$APPS/wallflow.desktop" "$CONFIG/autostart/wallflow.desktop"
rm -f -- "$DEST/core.py" "$DEST/app.py" "$DEST/README.md" "$DEST/uninstall.sh"
# Python may have created its own bytecode files. Remove only the known app cache.
if [[ -d "$DEST/__pycache__" ]]; then
    find "$DEST/__pycache__" -maxdepth 1 -type f \( -name 'core.cpython-*.pyc' -o -name 'app.cpython-*.pyc' \) -delete
    rmdir "$DEST/__pycache__" 2>/dev/null || true
fi
rmdir "$DEST" 2>/dev/null || true
echo "Wallflow removed. Your videos, preferences, and logs were preserved."
