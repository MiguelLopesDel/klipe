#!/usr/bin/env python3
"""Throwaway packaging spike for WF-0014 — NOT the product.

Purpose: validate, on a clean Arch via Flatpak (and AppImage), that the WF-0005
architecture packages and runs. It exercises exactly the sandbox-sensitive paths
the WF-0014 protocol checks:

  - portal-backed file OPEN (input) and folder SELECT (output), with NO
    --filesystem=home (Gtk.FileDialog routes through the document portal inside Flatpak);
  - network + yt-dlp download;
  - ffmpeg/ffprobe subprocess orchestration (trim + info) and `ffmpeg -buildconf` capture;
  - in-app video preview (playback + audio + GPU) via Gtk.Video.

It is deliberately ugly and minimal. Throw it away once WF-0014 is validated.
"""
import os
import shutil
import subprocess
import threading

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib  # noqa: E402


def which(binary):
    return shutil.which(binary)


class SpikeWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app,
                         title="Recortes — spike de empacotamento (WF-0014)")
        self.set_default_size(780, 640)
        self.infile = None
        self.outdir = os.path.expanduser("~")

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                       margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)
        self.set_child(root)

        # dependency probe (what the app orchestrates as external binaries)
        deps = "   ".join(f"{b}: {'ok' if which(b) else 'AUSENTE'}"
                          for b in ("ffmpeg", "ffprobe", "yt-dlp", "deno"))
        root.append(Gtk.Label(label=deps, xalign=0))

        # source row: local file (portal) or URL (yt-dlp)
        row1 = Gtk.Box(spacing=8)
        b_open = Gtk.Button(label="Abrir arquivo (portal)")
        b_open.connect("clicked", self.on_open)
        row1.append(b_open)
        self.url = Gtk.Entry(placeholder_text="ou cole uma URL pública do YouTube…",
                             hexpand=True)
        row1.append(self.url)
        b_dl = Gtk.Button(label="Baixar (yt-dlp)")
        b_dl.connect("clicked", self.on_download)
        row1.append(b_dl)
        root.append(row1)

        # output + actions row
        row2 = Gtk.Box(spacing=8)
        b_out = Gtk.Button(label="Pasta de saída (portal)")
        b_out.connect("clicked", self.on_pick_out)
        row2.append(b_out)
        b_trim = Gtk.Button(label="Recortar 0–5 s (ffmpeg)")
        b_trim.connect("clicked", self.on_trim)
        row2.append(b_trim)
        b_bc = Gtk.Button(label="ffmpeg -buildconf")
        b_bc.connect("clicked", self.on_buildconf)
        row2.append(b_bc)
        root.append(row2)

        # preview: playback + audio + GPU through the sandbox
        self.video = Gtk.Video()
        self.video.set_vexpand(True)
        root.append(self.video)

        # log
        self.buf = Gtk.TextBuffer()
        view = Gtk.TextView(buffer=self.buf, editable=False, monospace=True)
        scroller = Gtk.ScrolledWindow()
        scroller.set_min_content_height(150)
        scroller.set_child(view)
        root.append(scroller)
        self.log(f"saída em {self.outdir}")

    # -- helpers ------------------------------------------------------------
    def log(self, text):
        self.buf.insert(self.buf.get_end_iter(), text + "\n")

    def run_async(self, argv, done=None):
        def worker():
            try:
                proc = subprocess.run(argv, capture_output=True, text=True)
                out = ((proc.stdout or "") + (proc.stderr or "")).strip()
                GLib.idle_add(self.log, out[-1500:] or f"[{argv[0]}] rc={proc.returncode}")
                if done:
                    GLib.idle_add(done, proc.returncode)
            except Exception as exc:  # noqa: BLE001 — spike
                GLib.idle_add(self.log, f"erro: {exc}")
        threading.Thread(target=worker, daemon=True).start()

    # -- portal file open (input) ------------------------------------------
    def on_open(self, _btn):
        Gtk.FileDialog().open(self, None, self._opened)

    def _opened(self, dialog, result):
        try:
            gfile = dialog.open_finish(result)
            self.infile = gfile.get_path()
            self.log(f"origem: {self.infile}")
            self.video.set_file(gfile)  # exercises playback / audio / GPU
        except GLib.Error as err:
            self.log(f"cancelado/erro: {err.message}")

    # -- portal folder select (output) -------------------------------------
    def on_pick_out(self, _btn):
        Gtk.FileDialog().select_folder(self, None, self._picked_out)

    def _picked_out(self, dialog, result):
        try:
            self.outdir = dialog.select_folder_finish(result).get_path()
            self.log(f"saída: {self.outdir}")
        except GLib.Error as err:
            self.log(f"cancelado/erro: {err.message}")

    # -- yt-dlp download ----------------------------------------------------
    def on_download(self, _btn):
        url = self.url.get_text().strip()
        if not url:
            self.log("cole uma URL primeiro")
            return
        if not which("yt-dlp"):
            self.log("yt-dlp AUSENTE")
            return
        target = os.path.join(self.outdir, "spike_download.%(ext)s")
        self.log("baixando com yt-dlp…")
        self.run_async(["yt-dlp", "-f", "mp4", "-o", target, url],
                       done=lambda rc: self.log(f"download rc={rc}"))

    # -- ffmpeg trim (canonical profile) -----------------------------------
    def on_trim(self, _btn):
        if not self.infile:
            self.log("abra um arquivo primeiro")
            return
        if not which("ffmpeg"):
            self.log("ffmpeg AUSENTE")
            return
        out = os.path.join(self.outdir, "spike_recorte_01.mp4")
        self.log("recortando 0–5 s (H.264/AAC/yuv420p/+faststart)…")
        self.run_async(
            ["ffmpeg", "-y", "-i", self.infile, "-t", "5",
             "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-movflags", "+faststart", out],
            done=lambda rc: self.log(f"ok: {out}" if rc == 0 else f"falhou rc={rc}"))

    def on_buildconf(self, _btn):
        if not which("ffmpeg"):
            self.log("ffmpeg AUSENTE")
            return
        self.run_async(["ffmpeg", "-hide_banner", "-buildconf"])


def main():
    app = Gtk.Application(application_id="org.example.RecortesSpike")
    app.connect("activate", lambda a: SpikeWindow(a).present())
    app.run(None)


if __name__ == "__main__":
    main()
