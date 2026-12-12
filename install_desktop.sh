#!/usr/bin/env bash
# Adds Chess Analyser to the app menu and puts a launcher on the desktop.
# Re-run it if you move the project folder.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
APP_ID="chess-analyser"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
APPS_DIR="$HOME/.local/share/applications"
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"

mkdir -p "$ICON_DIR" "$APPS_DIR"
cp "$DIR/chessanalyser/assets/icon.svg" "$ICON_DIR/$APP_ID.svg"

cat > "$APPS_DIR/$APP_ID.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Chess Analyser
Comment=Analyse your chess.com games with Stockfish
Exec="$DIR/.venv/bin/python" -m chessanalyser
Path=$DIR
Icon=$ICON_DIR/$APP_ID.svg
Terminal=false
Categories=Game;BoardGame;
StartupWMClass=$APP_ID
DESKTOP
chmod +x "$APPS_DIR/$APP_ID.desktop"

if [ -d "$DESKTOP_DIR" ]; then
    cp "$APPS_DIR/$APP_ID.desktop" "$DESKTOP_DIR/$APP_ID.desktop"
    chmod +x "$DESKTOP_DIR/$APP_ID.desktop"
fi
update-desktop-database "$APPS_DIR" 2>/dev/null || true
kbuildsycoca6 2>/dev/null || true
echo "Installed: app menu entry + $DESKTOP_DIR/$APP_ID.desktop"
