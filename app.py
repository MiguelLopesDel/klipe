"""GTK4 desktop UI for the clip-preparation pipeline.

Runs directly on the system (no Flatpak): needs GTK4 + PyGObject + GStreamer for
the preview, and the ffmpeg / ffprobe / yt-dlp binaries on PATH.
    Arch: sudo pacman -S gtk4 python-gobject gst-plugins-base gst-plugins-good \
                        gst-plugins-bad gst-libav ffmpeg yt-dlp
"""

from __future__ import annotations

import json
import tempfile
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

import deps  # noqa: E402
import pipeline as P  # noqa: E402
import updater  # noqa: E402

CONFIG_PATH = Path(GLib.get_user_config_dir()) / "klipe" / "config.json"

# Browsers yt-dlp can read live cookies from (--cookies-from-browser).
BROWSERS = ["firefox", "chromium", "chrome", "brave", "edge", "vivaldi", "opera"]


def _fmt(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    if h:
        return f"{h:d}:{m:02d}:{s:06.3f}"
    return f"{m:02d}:{s:06.3f}"


def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    except OSError:
        pass


class Window(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application):
        super().__init__(application=app, title="Klipe")
        self.set_default_size(860, 720)

        self.cfg = load_config()
        self.input_path: Path | None = None
        self.out_dir = Path(self.cfg.get("last_output_dir", str(Path.home())))
        self.in_time = 0.0
        self.out_time = 0.0
        self.duration = 0.0
        self.cancel_event: threading.Event | None = None
        self.worker: threading.Thread | None = None
        self.update_applied = False
        self.encoders: list = []          # filled by the background probe
        self.backend_keys = ["cpu"]
        self._syncing = False             # True while we rewrite the dropdown
        self._tmp = Path(tempfile.mkdtemp(prefix="klipe-"))

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        root.set_margin_top(12)
        root.set_margin_bottom(12)
        root.set_margin_start(12)
        root.set_margin_end(12)
        self.set_child(root)

        # --- update banner: hidden until a newer version is found ----------
        self.update_bar = Gtk.Revealer(
            transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        for m in (banner.set_margin_top, banner.set_margin_bottom,
                  banner.set_margin_start, banner.set_margin_end):
            m(8)
        self.update_lbl = Gtk.Label(xalign=0, wrap=True, hexpand=True)
        banner.append(self.update_lbl)
        self.update_btn = Gtk.Button(label="Atualizar")
        self.update_btn.add_css_class("suggested-action")
        self.update_btn.set_valign(Gtk.Align.CENTER)
        self.update_btn.connect("clicked", self.on_update)
        banner.append(self.update_btn)
        later_btn = Gtk.Button(label="Depois")
        later_btn.add_css_class("flat")
        later_btn.set_valign(Gtk.Align.CENTER)
        later_btn.connect("clicked",
                          lambda *_: self.update_bar.set_reveal_child(False))
        banner.append(later_btn)
        banner_frame = Gtk.Frame()
        banner_frame.set_child(banner)
        self.update_bar.set_child(banner_frame)
        root.append(self.update_bar)

        # --- source row: open file / youtube url --------------------------
        src = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        open_btn = Gtk.Button(label="Abrir arquivo…")
        open_btn.connect("clicked", self.on_open)
        src.append(open_btn)

        self.url_entry = Gtk.Entry()
        self.url_entry.set_placeholder_text("ou cole uma URL (YouTube, etc.)")
        self.url_entry.set_hexpand(True)
        src.append(self.url_entry)

        self.dl_btn = Gtk.Button(label="Baixar")
        self.dl_btn.connect("clicked", self.on_download)
        src.append(self.dl_btn)
        root.append(src)

        # --- login row: use browser cookies for premium/members content ----
        login = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.login_check = Gtk.CheckButton(label="Usar minha conta (login do navegador)")
        self.login_check.set_active(bool(self.cfg.get("use_login", False)))
        login.append(self.login_check)

        self.browser_dd = Gtk.DropDown.new_from_strings(BROWSERS)
        saved_browser = self.cfg.get("browser", "firefox")
        if saved_browser in BROWSERS:
            self.browser_dd.set_selected(BROWSERS.index(saved_browser))
        login.append(self.browser_dd)

        login.append(Gtk.Label(label="Perfil/chaveiro:", xalign=0))
        self.browser_options = Gtk.Entry()
        self.browser_options.set_width_chars(25)
        self.browser_options.set_text(self.cfg.get("browser_options", ""))
        self.browser_options.set_placeholder_text("+gnomekeyring:Default")
        self.browser_options.set_tooltip_text(
            "Opcional. No Chrome/Linux, use por exemplo "
            "+gnomekeyring:Default. Deixe vazio para a detecção automática.")
        login.append(self.browser_options)

        hint = Gtk.Label(
            label="cookies lidos ao vivo, não são salvos · Chrome/Linux: +gnomekeyring:Default")
        hint.add_css_class("dim-label")
        hint.set_wrap(True)
        hint.set_xalign(0)
        hint.set_hexpand(True)
        login.append(hint)
        root.append(login)

        # --- preview -------------------------------------------------------
        self.video = Gtk.Video()
        self.video.set_autoplay(False)
        self.video.set_vexpand(True)
        root.append(self.video)

        # --- marking row ---------------------------------------------------
        mark = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        in_btn = Gtk.Button(label="Marcar início")
        in_btn.connect("clicked", lambda *_: self.set_mark("in"))
        mark.append(in_btn)
        self.in_lbl = Gtk.Label(label="início 00:00.000")
        mark.append(self.in_lbl)

        out_btn = Gtk.Button(label="Marcar fim")
        out_btn.connect("clicked", lambda *_: self.set_mark("out"))
        mark.append(out_btn)
        self.out_lbl = Gtk.Label(label="fim --:--")
        mark.append(self.out_lbl)

        reset_btn = Gtk.Button(label="Seleção inteira")
        reset_btn.connect("clicked", lambda *_: self.reset_marks())
        mark.append(reset_btn)
        root.append(mark)

        # --- settings ------------------------------------------------------
        grid = Gtk.Grid(column_spacing=10, row_spacing=8)

        grid.attach(Gtk.Label(label="Limite (MiB):", xalign=0), 0, 0, 1, 1)
        self.limit_spin = Gtk.SpinButton.new_with_range(0.5, 500, 0.5)
        self.limit_spin.set_value(float(self.cfg.get("size_limit_mib", 10.0)))
        grid.attach(self.limit_spin, 1, 0, 1, 1)

        grid.attach(Gtk.Label(label="Nome base:", xalign=0), 0, 1, 1, 1)
        self.name_entry = Gtk.Entry()
        self.name_entry.set_hexpand(True)
        grid.attach(self.name_entry, 1, 1, 2, 1)

        grid.attach(Gtk.Label(label="Pasta de saída:", xalign=0), 0, 2, 1, 1)
        self.outdir_btn = Gtk.Button(label=str(self.out_dir))
        self.outdir_btn.connect("clicked", self.on_pick_outdir)
        grid.attach(self.outdir_btn, 1, 2, 2, 1)

        self.quality_check = Gtk.CheckButton(label="Máxima qualidade (mais lento)")
        self.quality_check.set_active(bool(self.cfg.get("max_quality", False)))
        grid.attach(self.quality_check, 1, 3, 2, 1)

        # --- codec + processing backend ------------------------------------
        grid.attach(Gtk.Label(label="Codec:", xalign=0), 0, 4, 1, 1)
        self.codec_keys = list(P.CODECS)
        self.codec_dd = Gtk.DropDown.new_from_strings(
            [P.CODECS[k][0] for k in self.codec_keys])
        saved_codec = self.cfg.get("codec", "h264")
        if saved_codec in self.codec_keys:
            self.codec_dd.set_selected(self.codec_keys.index(saved_codec))
        self.codec_dd.connect("notify::selected", self.on_codec_changed)
        grid.attach(self.codec_dd, 1, 4, 1, 1)

        self.codec_note = Gtk.Label(xalign=0, wrap=True, hexpand=True)
        self.codec_note.add_css_class("dim-label")
        grid.attach(self.codec_note, 2, 4, 1, 1)

        grid.attach(Gtk.Label(label="Processamento:", xalign=0), 0, 5, 1, 1)
        self.backend_dd = Gtk.DropDown.new_from_strings([P.BACKENDS["cpu"]])
        self.backend_dd.connect("notify::selected", self.on_backend_changed)
        grid.attach(self.backend_dd, 1, 5, 1, 1)

        self.backend_note = Gtk.Label(
            label="procurando aceleração por GPU…", xalign=0, wrap=True, hexpand=True)
        self.backend_note.add_css_class("dim-label")
        grid.attach(self.backend_note, 2, 5, 1, 1)
        root.append(grid)

        # --- action + progress --------------------------------------------
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.process_btn = Gtk.Button(label="Processar")
        self.process_btn.add_css_class("suggested-action")
        self.process_btn.connect("clicked", self.on_process)
        actions.append(self.process_btn)

        self.cancel_btn = Gtk.Button(label="Cancelar")
        self.cancel_btn.set_sensitive(False)
        self.cancel_btn.connect("clicked", self.on_cancel)
        actions.append(self.cancel_btn)
        root.append(actions)

        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(True)
        self.progress.set_text("pronto")
        root.append(self.progress)

        # --- log -----------------------------------------------------------
        scroller = Gtk.ScrolledWindow()
        scroller.set_min_content_height(140)
        self.log_view = Gtk.TextView(editable=False, monospace=True)
        self.log_buf = self.log_view.get_buffer()
        scroller.set_child(self.log_view)
        root.append(scroller)

        # Check optional runtime tools once the window is up.
        GLib.idle_add(self.check_startup_deps)
        self.start_update_check()
        self.update_notes()
        self.start_encoder_probe()

    # --- codec / backend selection ----------------------------------------

    def _selected(self, dropdown: Gtk.DropDown, keys: list, default: str) -> str:
        idx = dropdown.get_selected()
        return keys[idx] if 0 <= idx < len(keys) else default

    def start_encoder_probe(self) -> None:
        """Find the usable encoders off the UI thread: the probe runs real
        one-second test encodes, so it costs a couple of seconds."""
        def worker():
            try:
                found = P.available_encoders()
            except Exception as exc:  # noqa: BLE001 — a failed probe means "CPU only"
                found = []
                self._ui_log(f"Não deu para detectar os encoders: {exc}")
            GLib.idle_add(lambda: (self.set_encoders(found), False)[1])

        threading.Thread(target=worker, daemon=True).start()

    def set_encoders(self, found: list) -> None:
        self.encoders = found
        self.refresh_backends()

    def refresh_backends(self) -> None:
        """Offer only the backends that can actually encode the chosen codec."""
        codec = self._selected(self.codec_dd, self.codec_keys, "h264")
        keys = [b for b in P.BACKENDS
                if any(e.codec == codec and e.backend == b for e in self.encoders)]
        if not keys:
            keys = ["cpu"]
        wanted = self.cfg.get("backend", "cpu")
        self.backend_keys = keys
        # Repopulating fires notify::selected. Those are our own writes, not the
        # user's: persisting them would let a codec that only runs on the CPU
        # erase a GPU preference that is still valid for the other codecs.
        self._syncing = True
        try:
            self.backend_dd.set_model(
                Gtk.StringList.new([P.BACKENDS[k] for k in keys]))
            self.backend_dd.set_selected(keys.index(wanted) if wanted in keys else 0)
        finally:
            self._syncing = False
        self.update_notes()

    def update_notes(self) -> None:
        codec = self._selected(self.codec_dd, self.codec_keys, "h264")
        self.codec_note.set_text(P.CODECS[codec][1])
        if not self.encoders:
            return
        gpus = [P.BACKENDS[k] for k in self.backend_keys if k != "cpu"]
        if gpus:
            self.backend_note.set_text("disponível: " + ", ".join(gpus))
        else:
            self.backend_note.set_text(
                f"nenhuma GPU desta máquina faz {P.CODECS[codec][0]} — só CPU")

    def on_codec_changed(self, *_a) -> None:
        self.cfg["codec"] = self._selected(self.codec_dd, self.codec_keys, "h264")
        save_config(self.cfg)
        self.refresh_backends()

    def on_backend_changed(self, *_a) -> None:
        if self._syncing:
            return
        self.cfg["backend"] = self._selected(self.backend_dd, self.backend_keys, "cpu")
        save_config(self.cfg)
        self.update_notes()

    # --- self-update ------------------------------------------------------

    def start_update_check(self) -> None:
        """Ask the origin repo for newer commits, off the UI thread so a slow
        or unreachable network never delays the window."""
        if not updater.enabled():
            return
        self.log(f"Klipe {updater.current_revision()}")

        def worker():
            status = updater.check()
            GLib.idle_add(lambda: (self.show_update(status), False)[1])

        threading.Thread(target=worker, daemon=True).start()

    def show_update(self, status: updater.Status) -> None:
        if status.error:
            self.log(f"Sem checagem de atualização: {status.error}")
            return
        if not status.available:
            return

        newest = status.subjects[0] if status.subjects else ""
        plural = "" if status.behind == 1 else "s"
        text = f"Nova versão do Klipe disponível ({status.behind} mudança{plural})."
        if newest:
            text += f" Última: {newest}"
        if status.blocked:
            text += f"\nNão dá para atualizar automaticamente: {status.blocked}."
            self.update_btn.set_visible(False)
        self.update_lbl.set_text(text)
        self.update_bar.set_reveal_child(True)

    def on_update(self, btn: Gtk.Button) -> None:
        # Same button, two jobs: it becomes "Reiniciar agora" once applied.
        if self.update_applied:
            self.restart_app()
            return
        btn.set_sensitive(False)
        self.update_lbl.set_text("Atualizando…")

        def worker():
            ok, detail = updater.apply()
            GLib.idle_add(lambda: (self.update_finished(ok, detail), False)[1])

        threading.Thread(target=worker, daemon=True).start()

    def update_finished(self, ok: bool, detail: str) -> None:
        self.update_btn.set_sensitive(True)
        if not ok:
            self.update_lbl.set_text(f"Falha ao atualizar: {detail}")
            self.update_btn.set_label("Tentar de novo")
            return
        self.update_applied = True
        self.update_lbl.set_text(
            f"Atualizado para {detail}. Reinicie para usar a nova versão.")
        self.update_btn.set_label("Reiniciar agora")

    def restart_app(self) -> None:
        if self.worker is not None and self.worker.is_alive():
            self.log("Há um trabalho em andamento — cancele antes de reiniciar.")
            return
        updater.restart()

    # --- dependency checking ---------------------------------------------

    def check_startup_deps(self) -> bool:
        miss = deps.missing(deps.RUNTIME_DEPS)
        if miss:
            self.show_deps_dialog(
                miss, "Para o Klipe funcionar por completo, faltam estas "
                "dependências. Você pode instalar agora ou seguir sem elas "
                "(alguns recursos ficam indisponíveis).")
        return False

    def ensure_deps(self, keys: list[str], intro: str) -> bool:
        miss = [d for d in deps.by_keys(keys) if not d.ok()]
        if miss:
            self.show_deps_dialog(miss, intro)
            return False
        return True

    def show_deps_dialog(self, miss: list, intro: str) -> None:
        dlg = Gtk.Window(title="Dependências")
        dlg.set_transient_for(self)
        dlg.set_modal(True)
        dlg.set_default_size(600, -1)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for m in (box.set_margin_top, box.set_margin_bottom,
                  box.set_margin_start, box.set_margin_end):
            m(14)
        dlg.set_child(box)

        head = Gtk.Label(label=intro, wrap=True, xalign=0)
        box.append(head)

        for d in miss:
            txt = f"•  <b>{GLib.markup_escape_text(d.label)}</b> — {GLib.markup_escape_text(d.purpose)}"
            if d.note:
                txt += f"\n    <i>{GLib.markup_escape_text(d.note)}</i>"
            lbl = Gtk.Label(xalign=0, wrap=True)
            lbl.set_markup(txt)
            box.append(lbl)

        cmd = deps.install_command_str(miss)
        cmd_lbl = Gtk.Label(xalign=0, selectable=True, wrap=True)
        cmd_lbl.set_markup(f"<tt>{GLib.markup_escape_text(cmd)}</tt>")
        box.append(cmd_lbl)

        log_scroll = Gtk.ScrolledWindow()
        log_scroll.set_min_content_height(120)
        log_scroll.set_visible(False)
        log_view = Gtk.TextView(editable=False, monospace=True)
        log_buf = log_view.get_buffer()
        log_scroll.set_child(log_view)
        box.append(log_scroll)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                       halign=Gtk.Align.END)
        install_btn = Gtk.Button(label="Instalar com pacman")
        install_btn.add_css_class("suggested-action")
        copy_btn = Gtk.Button(label="Copiar comando")
        close_btn = Gtk.Button(label="Fechar")
        if not deps.has_pacman():
            install_btn.set_sensitive(False)
            install_btn.set_tooltip_text("pacman não encontrado (não é Arch?)")
        btns.append(install_btn)
        btns.append(copy_btn)
        btns.append(close_btn)
        box.append(btns)

        def append_log(msg: str) -> None:
            log_buf.insert(log_buf.get_end_iter(), msg + "\n")
            mark = log_buf.create_mark(None, log_buf.get_end_iter(), False)
            log_view.scroll_mark_onscreen(mark)

        def on_copy(_b):
            self.get_clipboard().set(cmd)
            copy_btn.set_label("Copiado ✓")

        def on_install(_b):
            install_btn.set_sensitive(False)
            close_btn.set_sensitive(False)
            log_scroll.set_visible(True)

            def worker():
                ok = deps.install(
                    miss, log=lambda m: GLib.idle_add(
                        lambda mm=m: (append_log(mm), False)[1]))

                def done():
                    close_btn.set_sensitive(True)
                    if ok and not deps.missing(miss):
                        install_btn.set_label("Instalado ✓")
                        append_log("Tudo pronto — pode fechar.")
                    else:
                        install_btn.set_sensitive(True)
                    return False
                GLib.idle_add(done)

            threading.Thread(target=worker, daemon=True).start()

        install_btn.connect("clicked", on_install)
        copy_btn.connect("clicked", on_copy)
        close_btn.connect("clicked", lambda _b: dlg.close())
        dlg.present()

    # --- helpers ----------------------------------------------------------

    def log(self, msg: str) -> None:
        end = self.log_buf.get_end_iter()
        self.log_buf.insert(end, msg + "\n")
        mark = self.log_buf.create_mark(None, self.log_buf.get_end_iter(), False)
        self.log_view.scroll_mark_onscreen(mark)

    def stream_pos(self) -> float:
        media = self.video.get_media_stream()
        if media is None:
            return 0.0
        return media.get_timestamp() / 1_000_000.0

    def load_media(self, path: Path) -> None:
        self.input_path = path
        self.video.set_file(Gio.File.new_for_path(str(path)))
        try:
            info = P.probe(path)
            self.duration = info.duration
        except Exception as exc:  # noqa: BLE001
            self.log(f"Aviso ao ler duração: {exc}")
            self.duration = 0.0
        self.reset_marks()
        self.name_entry.set_text(path.stem)
        self.log(f"Carregado: {path.name}  ({_fmt(self.duration)})")

    def reset_marks(self) -> None:
        self.in_time = 0.0
        self.out_time = self.duration
        self.in_lbl.set_text(f"início {_fmt(self.in_time)}")
        self.out_lbl.set_text(f"fim {_fmt(self.out_time)}")

    def set_mark(self, which: str) -> None:
        pos = self.stream_pos()
        if which == "in":
            self.in_time = pos
            self.in_lbl.set_text(f"início {_fmt(pos)}")
        else:
            self.out_time = pos
            self.out_lbl.set_text(f"fim {_fmt(pos)}")

    def set_busy(self, busy: bool) -> None:
        self.process_btn.set_sensitive(not busy)
        self.dl_btn.set_sensitive(not busy)
        self.cancel_btn.set_sensitive(busy)

    # --- file / folder dialogs -------------------------------------------

    def on_open(self, _btn: Gtk.Button) -> None:
        dialog = Gtk.FileDialog(title="Escolher vídeo")
        last = self.cfg.get("last_input_dir")
        if last and Path(last).is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(last))

        def done(dlg, res):
            try:
                gfile = dlg.open_finish(res)
            except GLib.Error:
                return
            path = Path(gfile.get_path())
            self.cfg["last_input_dir"] = str(path.parent)
            save_config(self.cfg)
            self.load_media(path)

        dialog.open(self, None, done)

    def on_pick_outdir(self, _btn: Gtk.Button) -> None:
        dialog = Gtk.FileDialog(title="Pasta de saída")
        if self.out_dir.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(self.out_dir)))

        def done(dlg, res):
            try:
                gfile = dlg.select_folder_finish(res)
            except GLib.Error:
                return
            self.out_dir = Path(gfile.get_path())
            self.outdir_btn.set_label(str(self.out_dir))
            self.cfg["last_output_dir"] = str(self.out_dir)
            save_config(self.cfg)

        dialog.select_folder(self, None, done)

    # --- background job plumbing -----------------------------------------

    def _ui_progress(self, frac: float, label: str) -> None:
        def apply():
            self.progress.set_fraction(max(0.0, min(1.0, frac)))
            self.progress.set_text(label or f"{frac*100:.0f}%")
            return False
        GLib.idle_add(apply)

    def _ui_log(self, msg: str) -> None:
        GLib.idle_add(lambda: (self.log(msg), False)[1])

    def _cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _start_worker(self, fn) -> None:
        self.cancel_event = threading.Event()
        self.set_busy(True)
        self.worker = threading.Thread(target=fn, daemon=True)
        self.worker.start()

    def _finish(self, message: str, error: bool = False) -> None:
        def apply():
            self.set_busy(False)
            self.log(message)
            if not error:
                self.progress.set_text(message)
            return False
        GLib.idle_add(apply)

    # --- actions ----------------------------------------------------------

    def on_download(self, _btn: Gtk.Button) -> None:
        url = self.url_entry.get_text().strip()
        if not url:
            self.log("Cole uma URL primeiro.")
            return

        need = ["yt-dlp"]
        if "youtu" in url.lower():
            need.append("js")
        if not self.ensure_deps(need, "Para baixar, faltam dependências:"):
            return

        browser = BROWSERS[self.browser_dd.get_selected()]
        browser_options = self.browser_options.get_text().strip()
        if (self.login_check.get_active() and browser_options
                and not browser_options.startswith(("+", ":"))):
            self.log("Perfil/chaveiro deve começar com '+' ou ':'. "
                     "Exemplo: +gnomekeyring:Default")
            return

        cookies = None
        if self.login_check.get_active():
            cookies = browser + browser_options
        self.cfg["use_login"] = self.login_check.get_active()
        self.cfg["browser"] = browser
        self.cfg["browser_options"] = browser_options
        save_config(self.cfg)

        def job():
            try:
                path = P.download_url(
                    url, self._tmp,
                    progress=self._ui_progress, log=self._ui_log,
                    should_cancel=self._cancelled,
                    cookies_from_browser=cookies,
                )
                GLib.idle_add(lambda: (self.load_media(path), False)[1])
                self._finish("Download concluído.")
            except P.Cancelled:
                self._finish("Download cancelado.")
            except Exception as exc:  # noqa: BLE001
                self._finish(f"Erro no download: {exc}", error=True)

        self._start_worker(job)

    def on_process(self, _btn: Gtk.Button) -> None:
        if not self.input_path:
            self.log("Abra um arquivo ou baixe uma URL primeiro.")
            return
        if not self.ensure_deps(["ffmpeg"], "Para processar, instale o FFmpeg:"):
            return
        start, end = self.in_time, self.out_time
        if end <= 0:
            end = self.duration
        if end - start <= 0:
            self.log("Seleção inválida: o fim precisa ser depois do início.")
            return

        base = self.name_entry.get_text().strip() or self.input_path.stem
        limit = int(self.limit_spin.get_value() * 1024 * 1024)
        preset = P.QUALITY_PRESET if self.quality_check.get_active() else P.DEFAULT_PRESET
        out_dir = self.out_dir
        src = self.input_path

        codec = self._selected(self.codec_dd, self.codec_keys, "h264")
        backend = self._selected(self.backend_dd, self.backend_keys, "cpu")

        self.cfg["size_limit_mib"] = self.limit_spin.get_value()
        self.cfg["max_quality"] = self.quality_check.get_active()
        self.cfg["last_output_dir"] = str(out_dir)
        # codec/backend are persisted by their own handlers — writing the
        # effective values here would overwrite a preference the current codec
        # merely happens not to support.
        save_config(self.cfg)

        def job():
            try:
                outs = P.process_clip(
                    src, start, end, out_dir, base,
                    limit=limit, preset=preset,
                    codec=codec, backend=backend,
                    progress=self._ui_progress, log=self._ui_log,
                    should_cancel=self._cancelled,
                )
                self._finish(f"Pronto: {len(outs)} arquivo(s) em {out_dir}")
            except P.Cancelled:
                self._finish("Processamento cancelado.")
            except Exception as exc:  # noqa: BLE001
                self._finish(f"Erro: {exc}", error=True)

        self._start_worker(job)

    def on_cancel(self, _btn: Gtk.Button) -> None:
        if self.cancel_event:
            self.cancel_event.set()
            self.log("Cancelando…")


class KlipeApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="io.github.miguellopesdel.Klipe")

    def do_activate(self):
        win = self.props.active_window or Window(self)
        win.present()


def main() -> int:
    return KlipeApp().run(None)


if __name__ == "__main__":
    raise SystemExit(main())
