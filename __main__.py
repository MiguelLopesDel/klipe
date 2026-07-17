"""Entry point: `python -m klipe` launches the GTK4 app.

Runs a dependency preflight first: if PyGObject/GTK itself is missing the GUI
can't open, so we print install instructions to the terminal and exit. Runtime
tools (ffmpeg, yt-dlp, deno, gstreamer) are checked from inside the app, which
can then offer to install them.
"""

import sys

from . import deps


def main() -> int:
    gui_missing = deps.missing(deps.GUI_DEPS)
    if gui_missing:
        deps.print_terminal_instructions(gui_missing)
        return 1
    from .app import main as app_main
    return app_main()


if __name__ == "__main__":
    raise SystemExit(main())
