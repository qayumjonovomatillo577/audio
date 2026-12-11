"""Bot sozlamalari — barchasi .env faylidan o'qiladi."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


BOT_TOKEN: str = (os.getenv("BOT_TOKEN") or "").strip()

# Lokal Bot API server manzili. Bo'sh bo'lsa, rasmiy api.telegram.org ishlatiladi
# (u holda 20 MB dan katta faylni yuklab bo'lmaydi).
LOCAL_API_URL: str = (os.getenv("LOCAL_API_URL") or "").strip().rstrip("/")
USE_LOCAL_API: bool = bool(LOCAL_API_URL)


def _running_in_wsl() -> bool:
    """Bot WSL ichida yoki kontayyer (Docker) ichida ishlayaptimi?"""
    try:
        if "microsoft" in Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8").lower():
            return True
    except OSError:
        pass
    try:
        return Path("/.dockerenv").exists()
    except OSError:
        return False


# `--local` rejimidagi server fayllarni o'z diskida saqlaydi. Bot shu diskni
# ko'ra olsagina (ya'ni bot ham WSL ichida bo'lsa) `is_local=True` ishlatiladi.
# Kontayner (Docker/Railway) da ham is_local=True kerak: bot va server bir
# fayl tizimini ko'radi.
LOCAL_API_LOCAL_FILES: bool = USE_LOCAL_API and (
    _running_in_wsl() or os.getenv("LOCAL_API_LOCAL", "").strip() == "1"
)

# Telegram Bot API orqali yuklab olish mumkin bo'lgan maksimal hajm (MB).
# Lokal Bot API server bilan 2000 MB (2 GB) gacha ishlaydi.
MAX_INPUT_MB: int = _int("MAX_INPUT_MB", 2000 if USE_LOCAL_API else 20)

# Standart maqsad hajm (MB)
DEFAULT_TARGET_MB: int = min(
    _int("DEFAULT_TARGET_MB", 25 if USE_LOCAL_API else 5), MAX_INPUT_MB
)

# Klaviaturadagi tayyor variantlar (MB)
_default_presets = "10,25,50,100,250" if USE_LOCAL_API else "1,3,5,10,16"
_presets_raw = (os.getenv("SIZE_PRESETS_MB") or "").strip() or _default_presets
SIZE_PRESETS_MB: list[int] = [
    int(part) for part in _presets_raw.split(",") if part.strip().isdigit()
] or [DEFAULT_TARGET_MB]

# Presetlar input limitidan oshmasin
SIZE_PRESETS_MB = [mb for mb in SIZE_PRESETS_MB if mb <= MAX_INPUT_MB] or [MAX_INPUT_MB]

# Katta fayllar uchun so'rov (yuklab olish/yuklash) timeouti, sekundlarda
REQUEST_TIMEOUT: int = _int("REQUEST_TIMEOUT", 7200 if USE_LOCAL_API else 300)

MB = 1024 * 1024
MAX_TARGET_BYTES: int = MAX_INPUT_MB * MB
