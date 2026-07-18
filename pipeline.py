"""Core clip-preparation pipeline: probe, plan, trim, compress.

No GUI dependencies. Orchestrates the system ffmpeg/ffprobe/yt-dlp binaries by
subprocess so it also runs headless (see the CLI at the bottom).

Design decisions carried over from the earlier research (kept, the process
around them was dropped):
  - Discord free-tier size limit: 10 MiB. A safety margin of max(512 KiB, 5%)
    is reserved so muxing overhead never pushes a file over.
  - A clip longer than 6 min is split into balanced parts of <= 6 min.
  - Quality first: each part is encoded at a high-quality CRF; only parts that
    still exceed the size budget are re-compressed with a size-targeted 2-pass
    encode, scaling resolution down a calibrated ladder.
  - Canonical Discord-friendly profile: H.264 (libx264) + AAC, yuv420p,
    +faststart, non-fragmented MP4.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple

# --- constants ---------------------------------------------------------------

DISCORD_LIMIT_BYTES = 10 * 1024 * 1024   # 10 MiB, Discord free tier
MAX_PART_SECONDS = 360                    # 6 min
DEFAULT_PRESET = "medium"                 # good speed/quality for testing
QUALITY_PRESET = "slow"                   # "max quality" toggle
CRF = 20                                  # quality-first first pass


def margin_bytes(limit: int) -> int:
    """Overhead reserve: the larger of 512 KiB and 5% of the limit."""
    return max(512 * 1024, int(limit * 0.05))


# --- types -------------------------------------------------------------------

class Cancelled(Exception):
    """Raised when a running job is cancelled."""


class ToolMissing(Exception):
    """A required external binary (ffmpeg/ffprobe/yt-dlp) was not found."""


@dataclass
class MediaInfo:
    duration: float
    vcodec: str
    acodec: str
    width: int
    height: int
    has_audio: bool


# Callbacks the caller may pass in.
ProgressCB = Callable[[float, str], None]   # (0..1, human label)
LogCB = Callable[[str], None]
CancelCB = Callable[[], bool]


def _noop_progress(_frac: float, _label: str) -> None:
    pass


def _noop_log(_msg: str) -> None:
    pass


def _never_cancel() -> bool:
    return False


# --- tool discovery ----------------------------------------------------------

def _tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise ToolMissing(
            f"'{name}' não encontrado no PATH. Instale-o "
            f"(Arch: sudo pacman -S {'yt-dlp' if name == 'yt-dlp' else 'ffmpeg'})."
        )
    return path


# --- probing -----------------------------------------------------------------

def probe(path: os.PathLike | str) -> MediaInfo:
    """Read duration and stream info with ffprobe."""
    ffprobe = _tool("ffprobe")
    out = subprocess.run(
        [ffprobe, "-v", "error", "-of", "json",
         "-show_entries", "format=duration:stream=codec_type,codec_name,width,height",
         str(path)],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        raise RuntimeError(f"ffprobe falhou: {out.stderr.strip()}")
    data = json.loads(out.stdout)
    duration = float(data.get("format", {}).get("duration", 0.0) or 0.0)
    vcodec = acodec = ""
    width = height = 0
    has_audio = False
    for st in data.get("streams", []):
        if st.get("codec_type") == "video" and not vcodec:
            vcodec = st.get("codec_name", "")
            width = int(st.get("width", 0) or 0)
            height = int(st.get("height", 0) or 0)
        elif st.get("codec_type") == "audio" and not acodec:
            acodec = st.get("codec_name", "")
            has_audio = True
    return MediaInfo(duration, vcodec, acodec, width, height, has_audio)


# --- planning ----------------------------------------------------------------

@dataclass
class Part:
    index: int
    total: int
    start: float
    length: float


def plan_parts(start: float, end: float,
               max_part: float = MAX_PART_SECONDS) -> List[Part]:
    """Split [start, end] into balanced parts, each <= max_part seconds."""
    import math
    total_len = max(0.0, end - start)
    if total_len <= 0:
        raise ValueError("Seleção vazia: o fim precisa ser depois do início.")
    n = max(1, math.ceil(total_len / max_part))
    part_len = total_len / n
    parts = []
    for i in range(n):
        parts.append(Part(index=i + 1, total=n,
                          start=start + i * part_len,
                          length=part_len))
    return parts


# --- bitrate targeting -------------------------------------------------------

def target_encode(part_len: float, budget: int, src_h: int) -> Tuple[int, int, int]:
    """For a size-constrained encode, return (video_kbps, audio_kbps, height).

    Resolution ladder (by video bitrate) and audio scaling come from the
    earlier VMAF calibration.
    """
    total_kbps = (budget * 8) / part_len / 1000.0

    if total_kbps < 150:
        audio = 48
    elif total_kbps < 250:
        audio = 64
    elif total_kbps < 400:
        audio = 96
    else:
        audio = 128

    video = max(60, int(total_kbps - audio))   # best-effort floor

    if video < 300:
        ladder_h = 360
    elif video < 600:
        ladder_h = 540
    elif video < 1200:
        ladder_h = 720
    else:
        ladder_h = 1080

    height = min(ladder_h, src_h) if src_h else ladder_h
    height -= height % 2  # keep even
    return video, audio, height


# --- ffmpeg runner with progress --------------------------------------------

_TIME_RE = re.compile(r"out_time_us=(\d+)")


def _run_ffmpeg(args: List[str], total_us: float,
                progress: ProgressCB, should_cancel: CancelCB,
                log: LogCB) -> None:
    """Run ffmpeg, stream -progress, forward fraction to `progress`."""
    ffmpeg = _tool("ffmpeg")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
           "-progress", "pipe:1", "-nostats", *args]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1)
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if should_cancel():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise Cancelled()
            m = _TIME_RE.search(line)
            if m and total_us > 0:
                frac = min(1.0, int(m.group(1)) / total_us)
                progress(frac, "")
            elif line and not line.startswith(("frame=", "fps=", "bitrate=",
                                               "total_size=", "out_time",
                                               "dup_frames=", "drop_frames=",
                                               "speed=", "progress=",
                                               "stream_", "max_bitrate")):
                log(line.rstrip())
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg terminou com código {rc}")
    finally:
        if proc.poll() is None:
            proc.kill()


# --- encoding one part -------------------------------------------------------

def _common_out_args(info: MediaInfo, height: int) -> List[str]:
    args = ["-map", "0:v:0"]
    if info.has_audio:
        args += ["-map", "0:a:0"]
    args += ["-sn", "-dn",
             "-vf", f"scale=-2:{height}:flags=lanczos",
             "-pix_fmt", "yuv420p",
             "-movflags", "+faststart"]
    return args


def encode_part(input_path: Path, part: Part, out_path: Path,
                info: MediaInfo, limit: int, preset: str,
                progress: ProgressCB, should_cancel: CancelCB,
                log: LogCB) -> None:
    """Quality-first encode; re-compress with 2-pass only if over the limit."""
    budget = limit - margin_bytes(limit)
    total_us = part.length * 1_000_000

    cap_h = min(1080, info.height) if info.height else 1080
    cap_h -= cap_h % 2

    # Pass A: high-quality CRF at (capped) source resolution.
    def prog_a(frac: float, _l: str) -> None:
        progress(0.5 * frac, "qualidade máxima")

    crf_args = ["-ss", f"{part.start:.3f}", "-i", str(input_path),
                "-t", f"{part.length:.3f}",
                "-c:v", "libx264", "-preset", preset, "-crf", str(CRF),
                *_common_out_args(info, cap_h),
                "-c:a", "aac", "-b:a", "128k",
                "-y", str(out_path)]
    log(f"Parte {part.index}/{part.total}: codificando em qualidade máxima…")
    _run_ffmpeg(crf_args, total_us, prog_a, should_cancel, log)

    size = out_path.stat().st_size
    if size <= limit:
        log(f"Parte {part.index}: {size/1024/1024:.2f} MiB — dentro do limite ✓")
        progress(1.0, "pronto")
        return

    # Pass B: size-targeted 2-pass, resolution down the ladder.
    v_kbps, a_kbps, height = target_encode(part.length, budget, info.height)
    log(f"Parte {part.index}: {size/1024/1024:.2f} MiB excede o limite — "
        f"comprimindo p/ ~{height}p, vídeo {v_kbps}k / áudio {a_kbps}k…")

    passlog = str(out_path.with_suffix(".2pass"))
    base_in = ["-ss", f"{part.start:.3f}", "-i", str(input_path),
               "-t", f"{part.length:.3f}"]

    def prog_b1(frac: float, _l: str) -> None:
        progress(0.5 + 0.25 * frac, "comprimindo (passo 1/2)")

    def prog_b2(frac: float, _l: str) -> None:
        progress(0.75 + 0.25 * frac, "comprimindo (passo 2/2)")

    try:
        pass1 = [*base_in,
                 "-c:v", "libx264", "-preset", preset, "-b:v", f"{v_kbps}k",
                 "-vf", f"scale=-2:{height}:flags=lanczos", "-pix_fmt", "yuv420p",
                 "-pass", "1", "-passlogfile", passlog,
                 "-an", "-f", "mp4", "-y", os.devnull]
        _run_ffmpeg(pass1, total_us, prog_b1, should_cancel, log)

        pass2 = [*base_in,
                 "-c:v", "libx264", "-preset", preset, "-b:v", f"{v_kbps}k",
                 *_common_out_args(info, height),
                 "-pass", "2", "-passlogfile", passlog]
        if info.has_audio:
            pass2 += ["-c:a", "aac", "-b:a", f"{a_kbps}k"]
        pass2 += ["-y", str(out_path)]
        _run_ffmpeg(pass2, total_us, prog_b2, should_cancel, log)
    finally:
        for junk in Path(out_path.parent).glob(Path(passlog).name + "*"):
            try:
                junk.unlink()
            except OSError:
                pass

    final = out_path.stat().st_size
    if final > limit:
        log(f"⚠ Parte {part.index}: {final/1024/1024:.2f} MiB ainda acima do "
            f"limite mesmo na menor qualidade útil (melhor esforço).")
    else:
        log(f"Parte {part.index}: {final/1024/1024:.2f} MiB ✓")
    progress(1.0, "pronto")


# --- naming ------------------------------------------------------------------

def unique_path(path: Path) -> Path:
    """Never overwrite: if `path` exists, append -1, -2, … before the suffix."""
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    i = 1
    while True:
        cand = path.with_name(f"{stem}-{i}{suffix}")
        if not cand.exists():
            return cand
        i += 1


# --- top-level orchestration -------------------------------------------------

def process_clip(input_path: os.PathLike | str, start: float, end: float,
                 out_dir: os.PathLike | str, base_name: str,
                 limit: int = DISCORD_LIMIT_BYTES,
                 preset: str = DEFAULT_PRESET,
                 max_part: float = MAX_PART_SECONDS,
                 progress: ProgressCB = _noop_progress,
                 log: LogCB = _noop_log,
                 should_cancel: CancelCB = _never_cancel) -> List[Path]:
    """Prepare [start, end] of input into Discord-ready MP4 parts."""
    input_path = Path(input_path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    info = probe(input_path)
    if end <= 0 or end > info.duration + 0.05:
        end = info.duration
    parts = plan_parts(start, end, max_part)
    log(f"Plano: {len(parts)} parte(s) de ~{(end-start)/len(parts):.0f}s cada.")

    results: List[Path] = []
    for part in parts:
        if should_cancel():
            raise Cancelled()
        suffix = f"_{part.index:02d}" if part.total > 1 else ""
        out = unique_path(out_dir / f"{base_name}{suffix}.mp4")

        def part_progress(frac: float, label: str, _p=part) -> None:
            overall = (_p.index - 1 + frac) / _p.total
            progress(overall, f"Parte {_p.index}/{_p.total} — {label}")

        encode_part(input_path, part, out, info, limit, preset,
                    part_progress, should_cancel, log)
        results.append(out)

    progress(1.0, "Concluído")
    return results


# --- youtube download --------------------------------------------------------

# yt-dlp --newline output. Progress arrives per stream (video, then audio),
# each 0->100%, followed by a Merger/Remux step. We map the streams into
# non-overlapping bar ranges so the bar advances monotonically instead of
# resetting between streams.
_DEST_RE = re.compile(r'^\[download\]\s+Destination:\s+(.+)$')
_PCT_RE = re.compile(r'^\[download\]\s+([\d.]+)%')
_MERGE_RE = re.compile(r'^\[Merger\] Merging formats into "(.+)"$')
_REMUX_RE = re.compile(r'^\[(?:VideoRemuxer|VideoConvertor)\].*into "(.+)"$')
_EXTRACT_RE = re.compile(r'^\[ExtractAudio\] Destination:\s+(.+)$')
_ALREADY_RE = re.compile(r'^\[download\]\s+(.+?) has already been downloaded')

# (lo, hi) bar range per stream index; extra streams clamp to the last band.
_STREAM_BANDS = [(0.0, 0.85), (0.85, 0.97)]


def download_url(url: str, out_dir: os.PathLike | str,
                 progress: ProgressCB = _noop_progress,
                 log: LogCB = _noop_log,
                 should_cancel: CancelCB = _never_cancel,
                 cookies_from_browser: Optional[str] = None) -> Path:
    """Download `url` with yt-dlp into out_dir, return the final file path.

    `cookies_from_browser` (e.g. "firefox" or
    "chrome+gnomekeyring:Default") reads the logged-in session from that
    browser so subscriber/members-only/purchased content you have access to can
    be downloaded. Cookies are read live and never stored.
    """
    ytdlp = _tool("yt-dlp")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    template = str(out_dir / "%(id)s.%(ext)s")

    cmd = [ytdlp, "--no-playlist", "--newline",
           "-f", "bv*+ba/b",
           "--merge-output-format", "mp4",   # container when merging streams
           "--remux-video", "mp4",           # ensure mp4 for single-file too
           "-o", template, url]
    if cookies_from_browser:
        cmd[1:1] = ["--cookies-from-browser", cookies_from_browser]
        log(f"Login: usando cookies do {cookies_from_browser}.")

    log(f"Baixando: {url}")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1)

    final_path: Optional[str] = None
    cookie_key_missing = False
    stream_idx = -1
    label = "baixando"
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            if should_cancel():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise Cancelled()
            line = raw.rstrip()

            m = _DEST_RE.match(line)
            if m:
                stream_idx += 1
                label = {0: "baixando vídeo", 1: "baixando áudio"}.get(
                    stream_idx, "baixando")
                continue

            m = _PCT_RE.match(line)
            if m:
                pct = float(m.group(1)) / 100.0
                lo, hi = (_STREAM_BANDS[min(stream_idx, len(_STREAM_BANDS) - 1)]
                          if stream_idx >= 0 else (0.0, 0.97))
                progress(lo + (hi - lo) * pct, label)
                continue

            m = (_MERGE_RE.match(line) or _REMUX_RE.match(line)
                 or _EXTRACT_RE.match(line) or _ALREADY_RE.match(line))
            if m:
                final_path = m.group(1)
                progress(0.98, "finalizando")
                continue

            # Surface warnings/errors; hide routine extractor chatter.
            if line.startswith(("WARNING", "ERROR")):
                log(line)
                if "cannot decrypt v11 cookies: no key found" in line:
                    cookie_key_missing = True
        rc = proc.wait()
        if rc != 0:
            if cookie_key_missing:
                raise RuntimeError(
                    "yt-dlp não conseguiu descriptografar os cookies Chrome v11. "
                    "Configure o perfil/chaveiro, por exemplo "
                    "chrome+gnomekeyring:Default.")
            raise RuntimeError(f"yt-dlp terminou com código {rc}")
    finally:
        if proc.poll() is None:
            proc.kill()

    # Resolve the final file: prefer the parsed path, else newest mp4/mkv.
    result: Optional[Path] = None
    if final_path:
        cand = Path(final_path)
        if not cand.is_absolute():
            cand = out_dir / cand.name
        if cand.exists():
            result = cand
    if result is None:
        vids = sorted(
            (p for ext in ("*.mp4", "*.mkv", "*.webm") for p in out_dir.glob(ext)),
            key=lambda p: p.stat().st_mtime)
        result = vids[-1] if vids else None
    if result is None:
        raise RuntimeError("Download concluído mas não localizei o arquivo final.")

    progress(1.0, "download concluído")
    return result


# --- CLI (headless testing) --------------------------------------------------

def _main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Recortes — núcleo do pipeline (headless).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("process", help="recortar/comprimir um arquivo")
    p.add_argument("input")
    p.add_argument("--start", type=float, default=0.0)
    p.add_argument("--end", type=float, default=0.0, help="0 = até o fim")
    p.add_argument("--out", default=".")
    p.add_argument("--name", default=None, help="nome base (padrão: do arquivo)")
    p.add_argument("--limit-mib", type=float, default=10.0)
    p.add_argument("--max-quality", action="store_true")

    d = sub.add_parser("download", help="baixar uma URL com yt-dlp")
    d.add_argument("url")
    d.add_argument("--out", default=".")
    d.add_argument("--cookies-from-browser", default=None,
                   help=("ex.: firefox ou chrome+gnomekeyring:Default "
                         "(login p/ Premium/membros)"))

    pr = sub.add_parser("probe", help="mostrar info do arquivo")
    pr.add_argument("input")

    args = ap.parse_args(argv)

    def log(m: str) -> None:
        print(m, file=sys.stderr)

    def prog(frac: float, label: str) -> None:
        print(f"\r{frac*100:5.1f}%  {label:<32}", end="", file=sys.stderr, flush=True)

    if args.cmd == "probe":
        info = probe(args.input)
        print(json.dumps(info.__dict__, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "download":
        path = download_url(args.url, args.out, prog, log,
                            cookies_from_browser=args.cookies_from_browser)
        print()
        print(path)
        return 0

    if args.cmd == "process":
        name = args.name or Path(args.input).stem
        outs = process_clip(
            args.input, args.start, args.end, args.out, name,
            limit=int(args.limit_mib * 1024 * 1024),
            preset=QUALITY_PRESET if args.max_quality else DEFAULT_PRESET,
            progress=prog, log=log,
        )
        print()
        for o in outs:
            print(f"{o}  ({o.stat().st_size/1024/1024:.2f} MiB)")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(_main())
