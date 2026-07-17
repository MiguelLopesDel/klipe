"""Dependency detection and installation helper.

Deliberately free of any `gi`/GTK import so it can run as a preflight *before*
GTK is imported — if PyGObject itself is missing we still need to tell the user
what to install. Targets Arch (pacman); on other distros it falls back to just
listing the packages.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable, List


@dataclass
class Dep:
    key: str
    label: str
    purpose: str
    packages: List[str]
    check: Callable[[], bool]
    note: str = ""

    def ok(self) -> bool:
        try:
            return bool(self.check())
        except Exception:  # noqa: BLE001 — a failing probe means "missing"
            return False


# --- individual probes -------------------------------------------------------

def _has(binary: str) -> bool:
    return shutil.which(binary) is not None


def _gtk_ok() -> bool:
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _gst_h264_ok() -> bool:
    """gst-libav's avdec_h264 is what Gtk.Video uses to decode the preview."""
    inspect = shutil.which("gst-inspect-1.0")
    if not inspect:
        return False
    try:
        r = subprocess.run([inspect, "avdec_h264"],
                           capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


# --- dependency catalog ------------------------------------------------------

# Hard requirement to even open the GUI.
GUI_DEPS: List[Dep] = [
    Dep("gtk", "GTK4 + PyGObject", "abrir a interface gráfica",
        ["gtk4", "python-gobject"], _gtk_ok),
]

# Checked once the GUI is up; each unlocks a feature.
RUNTIME_DEPS: List[Dep] = [
    Dep("ffmpeg", "FFmpeg", "recortar e comprimir os clipes",
        ["ffmpeg"], lambda: _has("ffmpeg") and _has("ffprobe")),
    Dep("preview", "GStreamer (gst-libav)", "pré-visualizar o vídeo",
        ["gst-plugins-base", "gst-plugins-good", "gst-plugins-bad", "gst-libav"],
        _gst_h264_ok),
    Dep("yt-dlp", "yt-dlp", "baixar vídeos de URL",
        ["yt-dlp"], lambda: _has("yt-dlp")),
    Dep("js", "deno (runtime JS)", "extrair vídeos do YouTube",
        ["deno"], lambda: _has("deno"),
        note="sem ele o download do YouTube falha ou vem incompleto"),
]

ALL_DEPS = GUI_DEPS + RUNTIME_DEPS


def missing(deps: List[Dep]) -> List[Dep]:
    return [d for d in deps if not d.ok()]


def by_keys(keys: List[str]) -> List[Dep]:
    return [d for d in ALL_DEPS if d.key in keys]


# --- installation ------------------------------------------------------------

def has_pacman() -> bool:
    return _has("pacman")


def packages_for(deps: List[Dep]) -> List[str]:
    out: List[str] = []
    for d in deps:
        for p in d.packages:
            if p not in out:
                out.append(p)
    return out


def install_command_str(deps: List[Dep]) -> str:
    return "sudo pacman -S --needed " + " ".join(packages_for(deps))


def _install_argv(deps: List[Dep]) -> List[str]:
    # pkexec raises a graphical polkit password prompt, so no terminal needed.
    return ["pkexec", "pacman", "-S", "--needed", "--noconfirm",
            *packages_for(deps)]


def install(deps: List[Dep],
            log: Callable[[str], None] = lambda _m: None) -> bool:
    """Install the given deps' packages via pkexec+pacman. Returns success."""
    if not has_pacman():
        log("pacman não encontrado — instale manualmente: "
            + install_command_str(deps))
        return False
    if not _has("pkexec"):
        log("pkexec não encontrado (pacote polkit). Rode no terminal:\n  "
            + install_command_str(deps))
        return False

    argv = _install_argv(deps)
    log("Executando: " + " ".join(argv))
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
    except OSError as exc:
        log(f"Falha ao iniciar a instalação: {exc}")
        return False
    assert proc.stdout is not None
    for line in proc.stdout:
        log(line.rstrip())
    rc = proc.wait()
    if rc == 0:
        log("Instalação concluída.")
        return True
    log(f"Instalação terminou com código {rc}.")
    return False


# --- terminal preflight (used when GTK itself is missing) --------------------

def print_terminal_instructions(deps: List[Dep], file=sys.stderr) -> None:
    print("Recortes: faltam dependências para abrir a interface:\n", file=file)
    for d in deps:
        line = f"  • {d.label} — {d.purpose}"
        if d.note:
            line += f" ({d.note})"
        print(line, file=file)
    print("\nInstale com:\n  " + install_command_str(deps) + "\n", file=file)


if __name__ == "__main__":
    # `python -m klipe.deps` — quick status report.
    for d in ALL_DEPS:
        mark = "ok " if d.ok() else "FALTA"
        print(f"[{mark}] {d.label:24s} — {d.purpose}")
    miss = missing(ALL_DEPS)
    if miss:
        print("\n" + install_command_str(miss))
        raise SystemExit(1)
    print("\nTudo instalado.")
