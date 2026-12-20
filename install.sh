#!/usr/bin/env bash
# Install Atrium for the current user (or system-wide with PREFIX=/usr/local and sudo).
set -euo pipefail

PREFIX="${PREFIX:-$HOME/.local}"
case "$PREFIX" in
  *[\'\"\$\`\\]*) echo "PREFIX must not contain quotes, \$, \` or backslashes" >&2; exit 1 ;;
esac
SRC="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$PREFIX/share/atrium"
BIN="$PREFIX/bin/atrium"

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -rf "$APP_DIR" "$BIN" \
    "$PREFIX/share/applications/io.github.sergarsilla.Atrium.desktop" \
    "$PREFIX/share/icons/hicolor/scalable/apps/io.github.sergarsilla.Atrium.svg"
  echo "Atrium removed from $PREFIX"
  exit 0
fi

# Pin the interpreter checked below: the launcher may run under another PATH (a
# desktop session, a hotkey) where `python3` resolves to a Python without GObject.
PYTHON="$(command -v python3 || true)"
if [ -z "$PYTHON" ]; then
  echo "python3 not found" >&2
  exit 1
fi
PYTHON="$("$PYTHON" -I -c 'import sys; print(sys.executable)')"
case "$PYTHON" in
  *[\'\"\$\`\\]*) echo "The python3 path must not contain quotes, \$, \` or backslashes" >&2; exit 1 ;;
esac

# Present but too old (e.g. Debian 12, Ubuntu 24.04): say so instead of listing packages again.
versions=$("$PYTHON" -I -c 'import gi; gi.require_version("Gtk","4.0"); gi.require_version("Adw","1"); from gi.repository import Gtk, Adw; print(Gtk.get_minor_version(), Adw.MINOR_VERSION)' 2>/dev/null || true)
if [ -n "$versions" ]; then
  read -r gtk_minor adw_minor <<< "$versions"
  if [ "$gtk_minor" -lt 16 ] || [ "$adw_minor" -lt 6 ]; then
    echo "This system has GTK 4.$gtk_minor and libadwaita 1.$adw_minor; Atrium needs GTK 4.16+ and libadwaita 1.6+." >&2
    echo "Tested: Debian 13 and Ubuntu 25.04 or newer, Arch Linux." >&2
    exit 1
  fi
fi

if ! "$PYTHON" -I - <<'PY' 2>/dev/null
import gi
gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1"); gi.require_version("Vte", "3.91")
gi.require_version("GtkSource", "5")
from gi.repository import Adw, Gtk, GtkSource, Vte
import markdown_it
assert Adw.MINOR_VERSION >= 6 and Gtk.MINOR_VERSION >= 16, "GTK >= 4.16 and libadwaita >= 1.6 required"
PY
then
  cat >&2 <<'MSG'
Missing dependencies: Python GObject, GTK 4, GTK >= 4.16, libadwaita >= 1.6, VTE for GTK 4, GtkSourceView 5 and markdown-it-py.
  Arch:          sudo pacman -S --needed python-gobject gtk4 libadwaita vte4 gtksourceview5 libsecret python-markdown-it-py
  Debian/Ubuntu: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91 gir1.2-gtksource-5 gir1.2-secret-1 python3-markdown-it sound-theme-freedesktop
  Fedora:        sudo dnf install python3-gobject gtk4 libadwaita vte291-gtk4 gtksourceview5 libsecret python3-markdown-it-py
  openSUSE:      sudo zypper install python3-gobject typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1 typelib-1_0-Vte-3_91 typelib-1_0-GtkSource-5 typelib-1_0-Secret-1 python3-markdown-it-py
MSG
  exit 1
fi

mkdir -p "$APP_DIR" "$PREFIX/bin" "$PREFIX/share/applications" "$PREFIX/share/icons/hicolor/scalable/apps"
rm -rf "$APP_DIR/atrium"
cp -r "$SRC/atrium" "$APP_DIR/"
find "$APP_DIR" -name '__pycache__' -prune -exec rm -rf {} +

cat > "$BIN" <<LAUNCHER
#!/bin/sh
# -P: never import modules from the current directory.
PYTHONPATH='$APP_DIR' exec '$PYTHON' -P -m atrium "\$@"
LAUNCHER
chmod +x "$BIN"

while IFS= read -r line; do printf '%s\n' "${line//@BIN@/$BIN}"; done < "$SRC/data/io.github.sergarsilla.Atrium.desktop.in" > "$PREFIX/share/applications/io.github.sergarsilla.Atrium.desktop"
cp "$SRC/data/io.github.sergarsilla.Atrium.svg" "$PREFIX/share/icons/hicolor/scalable/apps/"
update-desktop-database "$PREFIX/share/applications" 2>/dev/null || true
gtk-update-icon-cache -q -t "$PREFIX/share/icons/hicolor" 2>/dev/null || true

echo "Atrium installed: launch it from your app menu or run $BIN"
