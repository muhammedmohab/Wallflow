#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/.local/share/wallflow"
BIN="$HOME/.local/bin"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
PANEL_UUID="wallflow-panel@wallflow.local"
PANEL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$PANEL_UUID"
missing=()
for exe in mpv xrandr xprop xwininfo gdbus ffmpeg ffprobe; do
    command -v "$exe" >/dev/null 2>&1 || missing+=("$exe")
done
if ! /usr/bin/python3 -c "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk" 2>/dev/null; then
    missing+=("Python GTK3")
fi
if (( ${#missing[@]} )); then
    printf 'Missing: %s\n' "${missing[*]}"
    echo "Install dependencies: sudo apt install python3-gi gir1.2-gtk-3.0 mpv x11-xserver-utils x11-utils libglib2.0-bin ffmpeg"
    echo "Optional: sudo apt install gir1.2-ayatanaappindicator3-0.1"
    exit 1
fi
if ! command -v xwinwrap >/dev/null 2>&1 && [[ ! -x "$BIN/xwinwrap" ]]; then
    echo "Xwinwrap not found. Install the working Xwinwrap build first; see README.md."
    exit 1
fi
if [[ -x "$BIN/wallflow" ]]; then
    "$BIN/wallflow" shutdown >/dev/null 2>&1 || true
fi
# The companion is a native GNOME 46 extension. No sudo, no Shell restart.
# Only reload the panel when its files actually changed.
panel_changed=0
for file in metadata.json extension.js panel-model.js; do
    if ! cmp -s "$HERE/extension/$file" "$PANEL_DIR/$file"; then
        panel_changed=1
    fi
done
mkdir -p -- "$DEST" "$BIN" "$APPS" "$PANEL_DIR"
if (( panel_changed )); then
    if command -v gnome-extensions >/dev/null 2>&1; then
        gnome-extensions disable "$PANEL_UUID" >/dev/null 2>&1 || true
    fi
    install -m 644 "$HERE/extension/metadata.json" "$HERE/extension/extension.js" "$HERE/extension/panel-model.js" "$PANEL_DIR/"
fi
install -m 644 "$HERE/core.py" "$HERE/app.py" "$HERE/README.md" "$DEST/"
install -m 755 "$HERE/uninstall.sh" "$DEST/uninstall.sh"
cat > "$BIN/wallflow" <<'WRAPPER'
#!/bin/sh
exec /usr/bin/python3 "$HOME/.local/share/wallflow/app.py" "$@"
WRAPPER
chmod 755 "$BIN/wallflow"
# Desktop Exec is not a shell command. Escape special characters in quoted executable.
DESKTOP_EXEC=$(/usr/bin/python3 -c 'import os; s=os.path.expanduser("~/.local/bin/wallflow"); print(s.replace("\\","\\\\").replace("\"","\\\"").replace("$","\\$").replace("`","\\`").replace("%","%%"))')
cat > "$APPS/wallflow.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Wallflow
Comment=Low-overhead live wallpapers for X11
Exec="$DESKTOP_EXEC"
Icon=video-display
Terminal=false
Categories=Utility;
StartupNotify=true
EOF
echo "Wallflow installed for your user. No root changes or autostart enabled."
echo "Launch: $BIN/wallflow"
if (( panel_changed )); then
    echo "GNOME 46: reload GNOME Shell (Alt+F2, r, Enter on X11), then:"
    echo "  gnome-extensions enable $PANEL_UUID"
else
    echo "GNOME panel unchanged; no Shell reload needed."
fi
echo "The extension does not auto-start playback; your existing settings are retained."
