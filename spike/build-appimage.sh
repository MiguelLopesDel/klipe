#!/usr/bin/env bash
# AppImage recipe — throwaway packaging spike for WF-0014 (secondary/fallback artifact).
#
# Scope of this spike: validate the AppImage *mechanics* on Arch that the WF-0014
# protocol asks about — runs with and without fuse2, exec bit, desktop/menu
# integration, signature — using the SYSTEM GTK4/PyGObject/GStreamer.
#
# NOT portable as written: it relies on the host having gtk4 + python-gobject +
# gstreamer installed (true on a normal Arch desktop). A fully self-contained,
# host-independent AppImage of a PyGObject app needs linuxdeploy +
# linuxdeploy-plugin-gtk + a python bundling step — left as a documented TODO,
# consistent with WF-0004 treating AppImage as the less-uniform fallback.
#
# Requires on Arch: gtk4, python-gobject, gst-plugins-{base,good,bad,libav},
#   ffmpeg, yt-dlp, and appimagetool (AUR: appimagetool-bin). fuse2 for the run test.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
APPDIR="$here/AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/applications" "$APPDIR/usr/share/metainfo"

# app
install -Dm755 "$here/recortes_spike.py" "$APPDIR/usr/bin/recortes-spike"
install -Dm644 "$here/org.example.RecortesSpike.desktop" "$APPDIR/org.example.RecortesSpike.desktop"
install -Dm644 "$here/org.example.RecortesSpike.desktop" "$APPDIR/usr/share/applications/org.example.RecortesSpike.desktop"
install -Dm644 "$here/org.example.RecortesSpike.metainfo.xml" "$APPDIR/usr/share/metainfo/org.example.RecortesSpike.metainfo.xml"

# bundle the pipeline binaries the app orchestrates (host copies for the spike)
for b in ffmpeg ffprobe yt-dlp; do
  src="$(command -v "$b" || true)"
  [ -n "$src" ] && install -Dm755 "$src" "$APPDIR/usr/bin/$b" || echo "WARN: $b não encontrado no host"
done

# minimal icon (AppImage requires one)
: > "$APPDIR/org.example.RecortesSpike.png" || true   # TODO: real 256x256 icon

# AppRun: put bundled binaries first, then exec the app via the host python3
cat > "$APPDIR/AppRun" <<'RUN'
#!/usr/bin/env bash
HERE="$(dirname "$(readlink -f "$0")")"
export PATH="$HERE/usr/bin:$PATH"
exec /usr/bin/env python3 "$HERE/usr/bin/recortes-spike" "$@"
RUN
chmod +x "$APPDIR/AppRun"

# package
ARCH=x86_64 appimagetool "$APPDIR" "$here/RecortesSpike-x86_64.AppImage"
echo "OK: $here/RecortesSpike-x86_64.AppImage"
echo "Teste (WF-0014 §8): rode com e sem fuse2 —"
echo "  ./RecortesSpike-x86_64.AppImage           # requer fuse2"
echo "  ./RecortesSpike-x86_64.AppImage --appimage-extract-and-run   # sem FUSE"
