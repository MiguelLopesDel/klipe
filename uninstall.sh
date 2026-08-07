#!/usr/bin/env bash
# Removes everything install.sh put in place. Settings in ~/.config/klipe are
# kept, so a later reinstall remembers your output folder and preferences.
set -euo pipefail

# Everything lives in a function on purpose: this script deletes its own
# directory, and bash reads scripts incrementally. Wrapping the body forces
# bash to parse the whole file before running any of it.
main() {
    APP_ID="io.github.miguellopesdel.Klipe"
    DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
    INSTALL_DIR="$DATA_HOME/klipe"
    CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/klipe"

    say() { printf '\033[1;34m::\033[0m %s\n' "$*"; }

    for f in "$HOME/.local/bin/klipe" \
             "$DATA_HOME/applications/$APP_ID.desktop" \
             "$DATA_HOME/icons/hicolor/scalable/apps/$APP_ID.svg"; do
        if [ -e "$f" ]; then
            say "Removendo $f"
            rm -f "$f"
        fi
    done

    if command -v update-desktop-database >/dev/null; then
        update-desktop-database "$DATA_HOME/applications" 2>/dev/null || true
    fi

    if [ -d "$INSTALL_DIR" ]; then
        say "Removendo $INSTALL_DIR"
        rm -rf "$INSTALL_DIR"
    fi

    echo
    say "Klipe desinstalado."
    if [ -d "$CONFIG_DIR" ]; then
        say "Suas preferências continuam em $CONFIG_DIR (apague à mão se quiser)."
    fi
}

main "$@"
