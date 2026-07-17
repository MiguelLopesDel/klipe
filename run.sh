#!/usr/bin/env bash
# Launcher — runs the GTK4 app from the repo without installing anything.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m recortes "$@"
