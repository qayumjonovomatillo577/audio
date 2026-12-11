"""ffmpeg yordamida audioni belgilangan hajmgacha siqish.

Ishlash tartibi:
1. ffprobe bilan davomiylik aniqlanadi.
2. Maqsad hajmga sig'ishi uchun kerakli bitrate hisoblanadi.
3. ffmpeg bilan MP3 ga qayta kodlanadi.
4. Natija hali ham katta bo'lsa, bitrate pasaytirilib qayta uriniladi.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

# MP3 konteyner uchun kichik zaxira (kbps)
OVERHEAD_KBPS = 6
MIN_BITRATE = 24
MAX_BITRATE = 320
MAX_ATTEMPTS = 5

FFMPEG_MISSING_HELP = (
    "ffmpeg topilmadi. Variantlar:\n"
    "  1) `pip install static-ffmpeg` (avtomatik yuklab oladi) — tavsiya etiladi;\n"
    "  2) ffmpeg'ni qo'lda o'rnatib, FFMPEG_BIN / FFPROBE_BIN env o'zgaruvchilarini ko'rsating."
)


class FFmpegError(RuntimeError):
    """ffmpeg/ffprobe bilan bog'liq xato."""


@dataclass(slots=True)
class AudioInfo:
    duration: float
    sample_rate: int
    channels: int


@dataclass(slots=True)
class CompressionResult:
    src_path: Path
    dst_path: Path
    src_bytes: int
    dst_bytes: int
    duration: float
    bitrate_kbps: int
    sample_rate: int
    channels: int
    attempts: int

    @property
    def saved_bytes(self) -> int:
        return max(0, self.src_bytes - self.dst_bytes)

    @property
    def saved_percent(self) -> float:
        if not self.src_bytes:
            return 0.0
        return max(0.0, 1.0 - self.dst_bytes / self.src_bytes) * 100

    def fits(self, target_bytes: int) -> bool:
        return self.dst_bytes <= target_bytes


@lru_cache(maxsize=None)
def find_tool(name: str) -> str:
    """ffmpeg/ffprobe yo'lini topadi (env -> PATH -> static-ffmpeg)."""
    env_value = (os.getenv(f"{name.upper()}_BIN") or "").strip()
    if env_value and Path(env_value).expanduser().exists():
        return str(Path(env_value).expanduser())

    found = shutil.which(name)
    if found:
        return found

    try:
        from static_ffmpeg import run as static_run

        ffmpeg_path, ffprobe_path = static_run.get_or_fetch_platform_executables_else_raise()
        candidate = ffmpeg_path if name == "ffmpeg" else ffprobe_path
        if candidate and Path(candidate).exists():
            return str(candidate)
    except Exception as exc:  # noqa: BLE001 - sabab foydalanuvchiga ko'rsatiladi
        raise FFmpegError(FFMPEG_MISSING_HELP) from exc

    raise FFmpegError(FFMPEG_MISSING_HELP)


def ensure_ffmpeg() -> None:
    """Startupda ffmpeg/ffprobe borligini tekshiradi."""
    find_tool("ffmpeg")
    find_tool("ffprobe")


def probe_audio(path: str | Path) -> AudioInfo:
    cmd = [
        find_tool("ffprobe"),
        "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,sample_rate,channels",
        "-of", "json",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise FFmpegError(f"ffprobe xatosi: {proc.stderr.strip()[:400]}")

    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise FFmpegError("ffprobe javobini o'qib bo'lmadi") from exc

    duration = 0.0
    try:
        duration = float(data.get("format", {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0

    sample_rate = 0
    channels = 0
    for stream in data.get("streams", []):
        if stream.get("codec_type") != "audio":
            continue
        try:
            sample_rate = int(stream.get("sample_rate") or 0)
        except (TypeError, ValueError):
            sample_rate = 0
        try:
            channels = int(stream.get("channels") or 0)
        except (TypeError, ValueError):
            channels = 0
        break

    if duration <= 0 and sample_rate <= 0:
        raise FFmpegError("Faylda audio oqim topilmadi.")

    return AudioInfo(duration=duration, sample_rate=sample_rate, channels=channels)


def _pick_sample_rate(bitrate: int, original: int) -> int:
    if bitrate <= 48:
        return 24000
    if bitrate <= 80:
        return 32000
    if original and original <= 48000:
        return original
    return 44100


def _pick_channels(bitrate: int, original: int, prefer_mono: bool) -> int:
    if prefer_mono or original == 1 or bitrate < 96:
        return 1
    return 2


def _run_ffmpeg(src: Path, dst: Path, bitrate: int, sample_rate: int, channels: int) -> None:
    cmd = [
        find_tool("ffmpeg"),
        "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-i", str(src),
        "-vn",
        "-map_metadata", "0",
        "-codec:a", "libmp3lame",
        "-b:a", f"{bitrate}k",
        "-ar", str(sample_rate),
        "-ac", str(channels),
        "-id3v2_version", "3",
        str(dst),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
    if proc.returncode != 0 or not dst.exists():
        raise FFmpegError(f"ffmpeg xatosi: {proc.stderr.strip()[:400]}")


def compress_to_target(
    src: str | Path,
    dst: str | Path,
    target_bytes: int,
    *,
    prefer_mono: bool = False,
) -> CompressionResult:
    """Audioni `target_bytes` hajmdan oshmaydigan MP3 ga aylantiradi."""
    src_path = Path(src)
    dst_path = Path(dst)
    if target_bytes <= 0:
        raise ValueError("target_bytes musbat bo'lishi kerak")
    if not src_path.exists():
        raise FileNotFoundError(src_path)

    src_bytes = src_path.stat().st_size
    info = probe_audio(src_path)
    if info.duration <= 0:
        raise FFmpegError("Davomiylikni aniqlab bo'lmadi (buzilgan fayl?)")

    # Maqsad hajmga sig'adigan umumiy bitrate (konteyner zaxirasini hisobga olgan holda)
    total_kbps = target_bytes * 8 / 1000 / info.duration
    bitrate = int(total_kbps - OVERHEAD_KBPS)
    bitrate = max(MIN_BITRATE, min(MAX_BITRATE, bitrate))

    attempts = 0
    last_sample_rate = info.sample_rate
    last_channels = info.channels
    for attempts in range(1, MAX_ATTEMPTS + 1):
        last_sample_rate = _pick_sample_rate(bitrate, info.sample_rate)
        last_channels = _pick_channels(bitrate, info.channels, prefer_mono)
        _run_ffmpeg(src_path, dst_path, bitrate, last_sample_rate, last_channels)

        dst_bytes = dst_path.stat().st_size
        if dst_bytes <= target_bytes or bitrate <= MIN_BITRATE:
            break

        # Biroz kattaroq chiqdi — bitrate'ni proporsional pasaytiramiz
        ratio = target_bytes / dst_bytes
        new_bitrate = max(MIN_BITRATE, int(bitrate * ratio * 0.92))
        if new_bitrate >= bitrate:
            new_bitrate = max(MIN_BITRATE, bitrate - 8)
        bitrate = new_bitrate

    dst_bytes = dst_path.stat().st_size
    actual_kbps = int(round(dst_bytes * 8 / 1000 / info.duration))

    return CompressionResult(
        src_path=src_path,
        dst_path=dst_path,
        src_bytes=src_bytes,
        dst_bytes=dst_bytes,
        duration=info.duration,
        bitrate_kbps=actual_kbps,
        sample_rate=last_sample_rate,
        channels=last_channels,
        attempts=attempts,
    )
