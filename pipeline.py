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

# Abstract quality tiers. Each encoder maps them onto its own preset vocabulary
# (libx264 has "medium"/"slow", NVENC has p1..p7, VAAPI has none at all).
DEFAULT_PRESET = "balanced"
QUALITY_PRESET = "quality"                # "max quality" toggle

PROBE_TIMEOUT = 20                        # seconds for one encoder smoke test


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


# --- encoders: codec x backend ------------------------------------------------

# Codec -> (label, what it costs you). The whole point of Klipe is a file that
# Discord plays inline, and that is H.264 + AAC. The denser codecs buy real
# quality at 10 MiB but Discord often falls back to "download this attachment",
# so the trade-off is stated wherever the choice is offered.
CODECS = {
    "h264": ("H.264", "toca em qualquer lugar — o Discord exibe direto na conversa"),
    "hevc": ("H.265 / HEVC", "~30% menor que H.264, mas o Discord costuma não exibir inline"),
    "av1": ("AV1", "o menor de todos; lento na CPU e com preview limitado no Discord"),
}

BACKENDS = {
    "cpu": "CPU",
    "nvenc": "GPU NVIDIA (NVENC)",
    "vaapi": "GPU AMD/Intel (VAAPI)",
    "qsv": "GPU Intel (QuickSync)",
    "amf": "GPU AMD (AMF)",
}

# Render nodes tried when opening a VAAPI session, in order.
VAAPI_DEVICES = ("/dev/dri/renderD128", "/dev/dri/renderD129")


def _cbr(kbps: int) -> List[str]:
    return ["-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k"]


@dataclass(frozen=True)
class Encoder:
    """One usable way to encode: a codec on a backend, plus how to drive it."""
    codec: str
    backend: str
    name: str                              # the ffmpeg encoder name
    presets: dict                          # quality tier -> ffmpeg args
    quality: List[str]                     # constant-quality args (pass A)
    rate: Callable[[int], List[str]]       # kbps -> rate-control args (pass B)
    two_pass: bool = False                 # supports ffmpeg's log-file 2-pass
    hw_frames: bool = False                # needs frames uploaded to the GPU

    @property
    def key(self) -> str:
        return f"{self.codec}/{self.backend}"

    @property
    def label(self) -> str:
        return f"{CODECS[self.codec][0]} — {BACKENDS[self.backend]}"


# Only the software encoders do a true 2-pass: the hardware ones have no
# log-file mode, so they hit the size target with capped single-pass CBR.
ENCODERS: List[Encoder] = [
    Encoder("h264", "cpu", "libx264",
            {"balanced": ["-preset", "medium"], "quality": ["-preset", "slow"]},
            ["-crf", "20"], lambda k: ["-b:v", f"{k}k"], two_pass=True),
    Encoder("hevc", "cpu", "libx265",
            {"balanced": ["-preset", "medium"], "quality": ["-preset", "slow"]},
            ["-crf", "24"], lambda k: ["-b:v", f"{k}k"], two_pass=True),
    Encoder("av1", "cpu", "libsvtav1",
            {"balanced": ["-preset", "8"], "quality": ["-preset", "6"]},
            ["-crf", "30"], lambda k: ["-b:v", f"{k}k"], two_pass=True),

    # NVENC: -multipass fullres buys back most of what the missing 2-pass costs.
    Encoder("h264", "nvenc", "h264_nvenc",
            {"balanced": ["-preset", "p4"],
             "quality": ["-preset", "p6", "-tune", "hq"]},
            ["-rc", "vbr", "-cq", "23", "-b:v", "0"],
            lambda k: ["-rc", "cbr", "-multipass", "fullres", *_cbr(k)]),
    Encoder("hevc", "nvenc", "hevc_nvenc",
            {"balanced": ["-preset", "p4"],
             "quality": ["-preset", "p6", "-tune", "hq"]},
            ["-rc", "vbr", "-cq", "25", "-b:v", "0"],
            lambda k: ["-rc", "cbr", "-multipass", "fullres", *_cbr(k)]),
    Encoder("av1", "nvenc", "av1_nvenc",
            {"balanced": ["-preset", "p4"],
             "quality": ["-preset", "p6", "-tune", "hq"]},
            ["-rc", "vbr", "-cq", "27", "-b:v", "0"],
            lambda k: ["-rc", "cbr", "-multipass", "fullres", *_cbr(k)]),

    Encoder("h264", "vaapi", "h264_vaapi", {"balanced": [], "quality": []},
            ["-rc_mode", "CQP", "-qp", "24"],
            lambda k: ["-rc_mode", "CBR", *_cbr(k)], hw_frames=True),
    Encoder("hevc", "vaapi", "hevc_vaapi", {"balanced": [], "quality": []},
            ["-rc_mode", "CQP", "-qp", "26"],
            lambda k: ["-rc_mode", "CBR", *_cbr(k)], hw_frames=True),
    Encoder("av1", "vaapi", "av1_vaapi", {"balanced": [], "quality": []},
            ["-rc_mode", "CQP", "-qp", "28"],
            lambda k: ["-rc_mode", "CBR", *_cbr(k)], hw_frames=True),

    Encoder("h264", "qsv", "h264_qsv",
            {"balanced": ["-preset", "medium"], "quality": ["-preset", "slower"]},
            ["-global_quality", "24"], _cbr),
    Encoder("hevc", "qsv", "hevc_qsv",
            {"balanced": ["-preset", "medium"], "quality": ["-preset", "slower"]},
            ["-global_quality", "26"], _cbr),
    Encoder("av1", "qsv", "av1_qsv",
            {"balanced": ["-preset", "medium"], "quality": ["-preset", "slower"]},
            ["-global_quality", "28"], _cbr),

    Encoder("h264", "amf", "h264_amf",
            {"balanced": ["-quality", "balanced"], "quality": ["-quality", "quality"]},
            ["-rc", "cqp", "-qp_i", "24", "-qp_p", "24"],
            lambda k: ["-rc", "cbr", *_cbr(k)]),
    Encoder("hevc", "amf", "hevc_amf",
            {"balanced": ["-quality", "balanced"], "quality": ["-quality", "quality"]},
            ["-rc", "cqp", "-qp_i", "26", "-qp_p", "26"],
            lambda k: ["-rc", "cbr", *_cbr(k)]),
    Encoder("av1", "amf", "av1_amf",
            {"balanced": ["-quality", "balanced"], "quality": ["-quality", "quality"]},
            ["-rc", "cqp", "-qp_i", "28", "-qp_p", "28"],
            lambda k: ["-rc", "cbr", *_cbr(k)]),
]


# --- encoder detection -------------------------------------------------------

_compiled: Optional[set] = None
_probed: dict = {}
_vaapi_dev: Optional[str] = None


def _compiled_encoders() -> set:
    """Encoder names this ffmpeg build knows about. Cheap: one ffmpeg call."""
    global _compiled
    if _compiled is None:
        names: set = set()
        try:
            out = subprocess.run([_tool("ffmpeg"), "-hide_banner", "-encoders"],
                                 capture_output=True, text=True, timeout=PROBE_TIMEOUT)
            for line in out.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].startswith("V"):
                    names.add(parts[1])
        except (OSError, subprocess.SubprocessError, ToolMissing):
            pass
        _compiled = names
    return _compiled


def _smoke_test(enc: Encoder) -> bool:
    """Actually encode a second of test video with it.

    Being compiled in says nothing about the hardware being present — an
    ffmpeg with av1_nvenc on a GPU without an AV1 engine reports "No capable
    devices found" only when you try. The test frame is 640x480 rather than
    something tiny because some encoders reject undersized input and would
    look broken for the wrong reason.
    """
    global _vaapi_dev
    for dev in (VAAPI_DEVICES if enc.hw_frames else (None,)):
        cmd = [_tool("ffmpeg"), "-hide_banner", "-loglevel", "error"]
        if dev:
            cmd += ["-vaapi_device", dev]
        cmd += ["-f", "lavfi", "-i", "testsrc=size=640x480:rate=30:duration=1"]
        if enc.hw_frames:
            cmd += ["-vf", "format=nv12,hwupload"]
        cmd += ["-c:v", enc.name, "-f", "null", "-"]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=PROBE_TIMEOUT)
        except (OSError, subprocess.SubprocessError, ToolMissing):
            continue
        if proc.returncode == 0:
            if dev:
                _vaapi_dev = dev
            return True
    return False


def available_encoders() -> List[Encoder]:
    """Every codec/backend combination that runs on this machine. Results are
    cached, but the first call spends a second or two probing."""
    out = []
    compiled = _compiled_encoders()
    for enc in ENCODERS:
        if enc.name not in compiled:
            continue
        if enc.key not in _probed:
            _probed[enc.key] = _smoke_test(enc)
        if _probed[enc.key]:
            out.append(enc)
    return out


def pick_encoder(codec: str, backend: str, log: LogCB = _noop_log) -> Encoder:
    """Resolve a request to something that actually runs, degrading from the
    asked-for backend to the same codec on CPU, and finally to H.264 on CPU."""
    by_key = {e.key: e for e in available_encoders()}
    wanted = f"{codec}/{backend}"
    for key in (wanted, f"{codec}/cpu", "h264/cpu"):
        if key in by_key:
            if key != wanted:
                log(f"{wanted} indisponível nesta máquina — usando {key}.")
            return by_key[key]
    raise ToolMissing("nenhum encoder de vídeo utilizável foi encontrado.")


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
                                               "stream_", "max_bitrate",
                                               # SVT-AV1 greets on every pass.
                                               "Svt[info]:")):
                log(line.rstrip())
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg terminou com código {rc}")
    finally:
        if proc.poll() is None:
            proc.kill()


# --- encoding one part -------------------------------------------------------

def _preset_args(enc: Encoder, preset: str) -> List[str]:
    """Map a quality tier onto this encoder's presets, tolerating the libx264
    preset names older callers passed in."""
    if preset in enc.presets:
        return enc.presets[preset]
    tier = "quality" if preset in ("slow", "slower", "veryslow") else "balanced"
    return enc.presets[tier]


def _input_args(enc: Encoder) -> List[str]:
    return ["-vaapi_device", _vaapi_dev] if (enc.hw_frames and _vaapi_dev) else []


def _video_filter(enc: Encoder, height: int) -> str:
    """Scaling stays in software for every backend, and the frames are uploaded
    afterwards when the encoder wants them on the GPU. A fully hardware filter
    chain would need a different scaler per backend and save little: the encode
    dominates, not the scale."""
    chain = f"scale=-2:{height}:flags=lanczos"
    return chain + ",format=nv12,hwupload" if enc.hw_frames else chain


def _common_out_args(info: MediaInfo, height: int, enc: Encoder) -> List[str]:
    args = ["-map", "0:v:0"]
    if info.has_audio:
        args += ["-map", "0:a:0"]
    args += ["-sn", "-dn", "-vf", _video_filter(enc, height)]
    if not enc.hw_frames:
        # VAAPI frames live on the GPU as nv12 already; naming a software pixel
        # format there breaks the chain instead of converting it.
        args += ["-pix_fmt", "yuv420p"]
    args += ["-movflags", "+faststart"]
    return args


def encode_part(input_path: Path, part: Part, out_path: Path,
                info: MediaInfo, limit: int, preset: str,
                progress: ProgressCB, should_cancel: CancelCB,
                log: LogCB, encoder: Optional[Encoder] = None) -> None:
    """Quality-first encode; re-compress to fit only if over the limit."""
    enc = encoder or pick_encoder("h264", "cpu", log)
    budget = limit - margin_bytes(limit)
    total_us = part.length * 1_000_000

    cap_h = min(1080, info.height) if info.height else 1080
    cap_h -= cap_h % 2

    # Pass A: constant quality at (capped) source resolution.
    def prog_a(frac: float, _l: str) -> None:
        progress(0.5 * frac, "qualidade máxima")

    def quality_pass(e: Encoder) -> None:
        args = [*_input_args(e),
                "-ss", f"{part.start:.3f}", "-i", str(input_path),
                "-t", f"{part.length:.3f}",
                "-c:v", e.name, *_preset_args(e, preset), *e.quality,
                *_common_out_args(info, cap_h, e),
                "-c:a", "aac", "-b:a", "128k",
                "-y", str(out_path)]
        _run_ffmpeg(args, total_us, prog_a, should_cancel, log)

    log(f"Parte {part.index}/{part.total}: codificando em qualidade máxima "
        f"({enc.label})…")
    try:
        quality_pass(enc)
    except RuntimeError as exc:
        # A hardware encoder can pass the startup probe and still die on real
        # input (busy session, driver hiccup, unsupported resolution). Finish
        # the job on the CPU rather than losing it.
        if enc.backend == "cpu":
            raise
        log(f"O encoder {enc.name} falhou ({exc}) — refazendo na CPU.")
        enc = pick_encoder(enc.codec, "cpu", log)
        quality_pass(enc)

    size = out_path.stat().st_size
    if size <= limit:
        log(f"Parte {part.index}: {size/1024/1024:.2f} MiB — dentro do limite ✓")
        progress(1.0, "pronto")
        return

    # Pass B: size-targeted, resolution down the ladder.
    v_kbps, a_kbps, height = target_encode(part.length, budget, info.height)
    log(f"Parte {part.index}: {size/1024/1024:.2f} MiB excede o limite — "
        f"comprimindo p/ ~{height}p, vídeo {v_kbps}k / áudio {a_kbps}k…")

    base_in = [*_input_args(enc),
               "-ss", f"{part.start:.3f}", "-i", str(input_path),
               "-t", f"{part.length:.3f}"]
    audio_args = ["-c:a", "aac", "-b:a", f"{a_kbps}k"] if info.has_audio else []

    if not enc.two_pass:
        # Hardware encoders have no log-file 2-pass: capped CBR in one go.
        def prog_b(frac: float, _l: str) -> None:
            progress(0.5 + 0.5 * frac, "comprimindo")

        single = [*base_in,
                  "-c:v", enc.name, *_preset_args(enc, preset), *enc.rate(v_kbps),
                  *_common_out_args(info, height, enc),
                  *audio_args, "-y", str(out_path)]
        _run_ffmpeg(single, total_us, prog_b, should_cancel, log)
    else:
        def prog_b1(frac: float, _l: str) -> None:
            progress(0.5 + 0.25 * frac, "comprimindo (passo 1/2)")

        def prog_b2(frac: float, _l: str) -> None:
            progress(0.75 + 0.25 * frac, "comprimindo (passo 2/2)")

        passlog = str(out_path.with_suffix(".2pass"))
        try:
            pass1 = [*base_in,
                     "-c:v", enc.name, *_preset_args(enc, preset), *enc.rate(v_kbps),
                     "-vf", _video_filter(enc, height), "-pix_fmt", "yuv420p",
                     "-pass", "1", "-passlogfile", passlog,
                     "-an", "-f", "mp4", "-y", os.devnull]
            _run_ffmpeg(pass1, total_us, prog_b1, should_cancel, log)

            pass2 = [*base_in,
                     "-c:v", enc.name, *_preset_args(enc, preset), *enc.rate(v_kbps),
                     *_common_out_args(info, height, enc),
                     "-pass", "2", "-passlogfile", passlog,
                     *audio_args, "-y", str(out_path)]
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
                 codec: str = "h264",
                 backend: str = "cpu",
                 progress: ProgressCB = _noop_progress,
                 log: LogCB = _noop_log,
                 should_cancel: CancelCB = _never_cancel) -> List[Path]:
    """Prepare [start, end] of input into Discord-ready MP4 parts."""
    input_path = Path(input_path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    encoder = pick_encoder(codec, backend, log)
    log(f"Encoder: {encoder.label} ({encoder.name})")
    if encoder.codec != "h264":
        log("Aviso: fora do H.264 o Discord costuma anexar o arquivo em vez "
            "de tocar direto na conversa.")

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
                    part_progress, should_cancel, log, encoder=encoder)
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
    ap = argparse.ArgumentParser(description="Klipe — núcleo do pipeline (headless).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("process", help="recortar/comprimir um arquivo")
    p.add_argument("input")
    p.add_argument("--start", type=float, default=0.0)
    p.add_argument("--end", type=float, default=0.0, help="0 = até o fim")
    p.add_argument("--out", default=".")
    p.add_argument("--name", default=None, help="nome base (padrão: do arquivo)")
    p.add_argument("--limit-mib", type=float, default=10.0)
    p.add_argument("--max-quality", action="store_true")
    p.add_argument("--codec", default="h264", choices=sorted(CODECS),
                   help="padrão: h264 (o único que o Discord toca inline)")
    p.add_argument("--backend", default="cpu", choices=sorted(BACKENDS),
                   help="padrão: cpu; cai para a CPU se o escolhido não existir")

    sub.add_parser("encoders", help="listar os encoders utilizáveis nesta máquina")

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

    if args.cmd == "encoders":
        found = available_encoders()
        usable = {e.key for e in found}
        for codec in CODECS:
            for backend in BACKENDS:
                enc = next((e for e in ENCODERS
                            if e.codec == codec and e.backend == backend), None)
                if enc is None:
                    continue
                mark = "ok " if enc.key in usable else "-- "
                print(f"[{mark}] {enc.key:12s} {enc.name}")
        if not found:
            print("\nNenhum encoder utilizável — o ffmpeg está instalado?")
            return 1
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
            codec=args.codec, backend=args.backend,
            progress=prog, log=log,
        )
        print()
        for o in outs:
            print(f"{o}  ({o.stat().st_size/1024/1024:.2f} MiB)")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(_main())
