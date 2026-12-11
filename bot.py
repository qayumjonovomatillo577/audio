"""Telegram bot: ovozli xabar va audio fayllarni belgilangan hajmgacha siqadi.

Ishga tushirish:
    py -3 bot.py
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import config
from compressor import CompressionResult, FFmpegError, compress_to_target, ensure_ffmpeg

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
log = logging.getLogger("audio-bot")

router = Router()
dp = Dispatcher()
dp.include_router(router)

# user_id -> maqsad hajm (bayt). Xotirada saqlanadi (bot qayta ishga tushsa, default).
_user_targets: dict[int, int] = {}
_awaiting_custom: set[int] = set()

AUDIO_EXTENSIONS = {
    ".mp3", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".wav", ".flac",
    ".wma", ".amr", ".webm", ".mp4", ".mov", ".mkv", ".m4v", ".3gp",
}
VIDEO_MIME_TYPES = {"video/mp4", "video/quicktime", "video/webm", "video/x-matroska"}


# --------------------------------------------------------------------------- #
# Yordamchi funksiyalar
# --------------------------------------------------------------------------- #

def human_size(num_bytes: int | float) -> str:
    num = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(num)} {unit}"
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"


def human_duration(seconds: float) -> str:
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def mb_label(megabytes: int) -> str:
    if megabytes >= 1024:
        value = f"{megabytes / 1024:.2f}".rstrip("0").rstrip(".")
        return f"{value} GB"
    return f"{megabytes} MB"


def _disk_space_problem(needed_bytes: int) -> str | None:
    try:
        free = shutil.disk_usage(tempfile.gettempdir()).free
    except OSError:
        return None
    if free < needed_bytes:
        return (
            f"⚠️ Diskda joy yetarli emas.\n"
            f"Kerak: ~{human_size(needed_bytes)}, bo'sh: {human_size(free)}.\n"
            "Joy bo'shatib, qayta urinib ko'ring."
        )
    return None


def user_target_bytes(user_id: int) -> int:
    return _user_targets.get(user_id, config.DEFAULT_TARGET_MB * config.MB)


def set_user_target(user_id: int, megabytes: int) -> None:
    megabytes = max(1, min(config.MAX_INPUT_MB, megabytes))
    _user_targets[user_id] = megabytes * config.MB


def size_keyboard(user_id: int) -> InlineKeyboardMarkup:
    current = user_target_bytes(user_id) // config.MB
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for mb in config.SIZE_PRESETS_MB:
        label = f"{'✅ ' if mb == current else ''}{mb_label(mb)}"
        row.append(InlineKeyboardButton(text=label, callback_data=f"sz:{mb}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="✏️ Boshqa hajm", callback_data="sz:custom")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def size_prompt_text(user_id: int) -> str:
    current = user_target_bytes(user_id) // config.MB
    presets = ", ".join(mb_label(mb) for mb in config.SIZE_PRESETS_MB)
    if config.USE_LOCAL_API:
        limit_note = (
            f"Lokal Bot API server ulangan: <b>{mb_label(config.MAX_INPUT_MB)}</b> "
            "gacha fayl qabul qilinadi."
        )
    else:
        limit_note = (
            f"<i>Eslatma: rasmiy Bot API orqali {mb_label(config.MAX_INPUT_MB)} dan "
            "katta faylni yuklab bo'lmaydi.</i>"
        )
    return (
        "<b>Maqsad hajmni tanlang</b>\n\n"
        f"Hozirgi tanlov: <b>{mb_label(current)}</b>\n"
        f"Tayyor variantlar: {presets}\n\n"
        "Ovozli xabar yoki audio yuborganingizda bot uni shu hajmdan oshmaydigan "
        "MP3 qilib qaytaradi.\n\n"
        f"{limit_note}"
    )


def caption_for(result: CompressionResult, target_bytes: int) -> str:
    lines = [
        "✅ <b>Siqildi</b>",
        f"📦 {human_size(result.src_bytes)} → <b>{human_size(result.dst_bytes)}</b> "
        f"(−{result.saved_percent:.0f}%)",
        f"🎚 {result.bitrate_kbps} kbps · {result.sample_rate / 1000:g} kHz · "
        f"{'mono' if result.channels == 1 else 'stereo'}",
        f"⏱ {human_duration(result.duration)} · maqsad {mb_label(target_bytes // config.MB)}",
    ]
    if not result.fits(target_bytes):
        lines.append("⚠️ Belgilangan hajmga to'liq sig'madi (juda uzun audio).")
    return "\n".join(lines)


def safe_filename(name: str | None, fallback: str) -> str:
    if not name:
        return fallback
    stem = Path(name).stem
    stem = re.sub(r"[^\w\-. ]+", "_", stem).strip(" ._") or fallback
    return stem[:80]


class _Typing:
    """Ketma-ket chat action yuborib turadi (yuklab olish/u yuklash davomida)."""

    def __init__(self, bot: Bot, chat_id: int, action: str) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.action = action
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def _loop(self) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(Exception):
                await self.bot.send_chat_action(self.chat_id, self.action)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=4.5)

    async def __aenter__(self) -> "_Typing":
        self._task = asyncio.create_task(self._loop())
        return self

    async def __aexit__(self, *exc_info) -> None:
        self._stop.set()
        if self._task:
            with contextlib.suppress(Exception):
                await self._task


class _Heartbeat:
    """Status xabarini vaqti-vaqti bilan yangilab turadi (uzoq operatsiyalar uchun)."""

    def __init__(self, status: Message, phase: str, interval: float = 12.0) -> None:
        self.status = status
        self.phase = phase
        self.interval = interval
        self.started = time.monotonic()
        self.hb_stopped = False
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    def text(self) -> str:
        return f"{self.phase}\n⏱ {human_duration(time.monotonic() - self.started)}"

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._stop.wait(), self.interval)
                return
            except asyncio.TimeoutError:
                pass
            with contextlib.suppress(Exception):
                await self.status.edit_text(self.text())

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self.hb_stopped:
            return
        self.hb_stopped = True
        self._stop.set()
        if self._task:
            with contextlib.suppress(Exception):
                await self._task


def _media_payload(message: Message) -> dict | None:
    """Xabardan audio fayl ma'lumotlarini ajratib oladi."""
    if message.voice:
        return {
            "file_id": message.voice.file_id,
            "file_size": message.voice.file_size or 0,
            "suffix": ".ogg",
            "is_voice": True,
            "title": None,
            "performer": None,
            "default_name": "ovozli_xabar",
        }
    if message.audio:
        return {
            "file_id": message.audio.file_id,
            "file_size": message.audio.file_size or 0,
            "suffix": Path(message.audio.file_name or "").suffix or ".mp3",
            "is_voice": False,
            "title": message.audio.title,
            "performer": message.audio.performer,
            "default_name": safe_filename(message.audio.file_name, "audio"),
        }
    if message.video_note:
        return {
            "file_id": message.video_note.file_id,
            "file_size": message.video_note.file_size or 0,
            "suffix": ".mp4",
            "is_voice": True,
            "title": None,
            "performer": None,
            "default_name": "video_xabar",
        }
    if message.video:
        return {
            "file_id": message.video.file_id,
            "file_size": message.video.file_size or 0,
            "suffix": Path(message.video.file_name or "").suffix or ".mp4",
            "is_voice": False,
            "title": None,
            "performer": None,
            "default_name": safe_filename(message.video.file_name, "video"),
        }
    if message.document:
        doc = message.document
        suffix = Path(doc.file_name or "").suffix.lower()
        mime = (doc.mime_type or "").lower()
        looks_audio = mime.startswith("audio/") or suffix in AUDIO_EXTENSIONS or (
            mime in VIDEO_MIME_TYPES and suffix in AUDIO_EXTENSIONS
        )
        if not looks_audio:
            return None
        return {
            "file_id": doc.file_id,
            "file_size": doc.file_size or 0,
            "suffix": suffix or ".bin",
            "is_voice": suffix in {".ogg", ".oga", ".opus"},
            "title": None,
            "performer": None,
            "default_name": safe_filename(doc.file_name, "audio"),
        }
    return None


# --------------------------------------------------------------------------- #
# Handlerlar
# --------------------------------------------------------------------------- #

@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    text = (
        "👋 <b>Salom! Men audio siqish botiman.</b>\n\n"
        "Menga <b>ovozli xabar</b>, <b>MP3</b> yoki boshqa audio fayl yuboring — "
        "men uni siz tanlagan hajmgacha kichraytirib, MP3 qilib qaytaraman.\n\n"
        f"Joriy maqsad hajm: <b>{mb_label(user_target_bytes(message.from_user.id) // config.MB)}</b>\n\n"
        "Hajmni o'zgartirish uchun /size buyrug'ini bosing yoki pastdagi tugmalardan tanlang."
    )
    await message.answer(text, reply_markup=size_keyboard(message.from_user.id))


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    if config.USE_LOCAL_API:
        limit_line = (
            f"<b>Cheklov</b>: kirish fayli {mb_label(config.MAX_INPUT_MB)} gacha "
            "(lokal Bot API server)."
        )
    else:
        limit_line = (
            f"<b>Cheklov</b>: kirish fayli {mb_label(config.MAX_INPUT_MB)} gacha "
            "(rasmiy Bot API cheklovi)."
        )
    text = (
        "<b>Qanday ishlaydi?</b>\n"
        "1. /size orqali maqsad hajmni tanlaysiz (masalan 5 MB).\n"
        "2. Ovozli xabar yoki audio fayl yuborasiz.\n"
        "3. Bot faylni MP3'ga qayta kodlab, belgilangan hajmdan oshmaydigan qilib qaytaradi.\n\n"
        "<b>Buyruqlar</b>\n"
        "/start — boshlash\n"
        "/size — maqsad hajmni tanlash (/size 7 ham mumkin)\n"
        "/help — yordam\n\n"
        "<b>Formatlar</b>: ogg/opus, mp3, m4a, wav, flac, aac, video ichidagi audio.\n"
        f"{limit_line}"
    )
    await message.answer(text)


@router.message(Command("size"))
async def cmd_size(message: Message) -> None:
    args = (message.text or "").split(maxsplit=1)
    if len(args) > 1 and args[1].strip().isdigit():
        value = int(args[1].strip())
        if not 1 <= value <= config.MAX_INPUT_MB:
            await message.answer(
                f"⚠️ Hajm 1 MB dan {mb_label(config.MAX_INPUT_MB)} gacha bo'lishi kerak."
            )
            return
        set_user_target(message.from_user.id, value)
        _awaiting_custom.discard(message.from_user.id)
        await message.answer(
            f"✅ Maqsad hajm: <b>{mb_label(value)}</b>\nEndi audio yuboring.",
            reply_markup=size_keyboard(message.from_user.id),
        )
        return

    await message.answer(size_prompt_text(message.from_user.id), reply_markup=size_keyboard(message.from_user.id))


@router.callback_query(F.data.startswith("sz:"))
async def on_size_callback(callback: CallbackQuery) -> None:
    value = (callback.data or "sz:custom").split(":", 1)[1]
    user_id = callback.from_user.id

    if value == "custom":
        _awaiting_custom.add(user_id)
        await callback.answer()
        await callback.message.answer(
            f"✏️ Maqsad hajmni MB da yozing (1–{config.MAX_INPUT_MB}), masalan: <code>7</code>"
        )
        return

    if not value.isdigit():
        await callback.answer("Noma'lum tanlov", show_alert=True)
        return

    megabytes = int(value)
    set_user_target(user_id, megabytes)
    _awaiting_custom.discard(user_id)
    await callback.answer(f"{mb_label(megabytes)} tanlandi")
    with contextlib.suppress(Exception):
        await callback.message.edit_text(
            f"✅ Maqsad hajm: <b>{mb_label(megabytes)}</b>\nEndi ovozli xabar yoki audio yuboring.",
            reply_markup=size_keyboard(user_id),
        )


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message) -> None:
    user_id = message.from_user.id
    text = (message.text or "").strip()

    if user_id in _awaiting_custom:
        if not text.isdigit():
            await message.answer(f"Faqat raqam yozing (1–{config.MAX_INPUT_MB}), masalan: <code>7</code>")
            return
        value = int(text)
        if not 1 <= value <= config.MAX_INPUT_MB:
            await message.answer(
                f"⚠️ Hajm 1 MB dan {mb_label(config.MAX_INPUT_MB)} gacha bo'lishi kerak."
            )
            return
        set_user_target(user_id, value)
        _awaiting_custom.discard(user_id)
        await message.answer(
            f"✅ Maqsad hajm: <b>{mb_label(value)}</b>\nEndi audio yuboring.",
            reply_markup=size_keyboard(user_id),
        )
        return

    await message.answer(
        "🎧 Menga <b>ovozli xabar</b> yoki <b>audio fayl</b> yuboring.\n"
        "Hajmni o'zgartirish uchun /size."
    )


@router.message(F.voice | F.audio | F.video_note | F.video | F.document)
async def on_media(message: Message, bot: Bot) -> None:
    payload = _media_payload(message)
    if payload is None:
        await message.reply(
            "🤔 Bu fayl audio emasga o'xshaydi. Ovozli xabar, MP3 yoki boshqa audio yuboring."
        )
        return

    user_id = message.from_user.id
    target_bytes = user_target_bytes(user_id)
    file_size = int(payload["file_size"] or 0)

    if file_size > config.MAX_TARGET_BYTES:
        await message.reply(
            f"⚠️ Fayl juda katta ({human_size(file_size)}).\n"
            f"Ruxsat etilgan maksimal hajm: {mb_label(config.MAX_INPUT_MB)}."
        )
        return

    if file_size and file_size <= target_bytes:
        await message.reply(
            f"ℹ️ Bu fayl allaqachon kichik: <b>{human_size(file_size)}</b> "
            f"(maqsad {mb_label(target_bytes // config.MB)}).\n"
            "Siqish shart emas. Kichikroq hajm tanlamoqchi bo'lsangiz /size.",
            reply_markup=size_keyboard(user_id),
        )
        return

    if file_size:
        problem = _disk_space_problem(file_size * 2 + 200 * config.MB)
        if problem:
            await message.reply(problem)
            return

    status = await message.reply(
        "⏳ Yuklab olinmoqda...\n"
        f"🎯 Maqsad: <b>{mb_label(target_bytes // config.MB)}</b>"
        + (f"\n📦 Fayl: {human_size(file_size)}" if file_size else "")
    )
    started = time.monotonic()
    heartbeat = _Heartbeat(status, "⏳ Yuklab olinmoqda...")
    await heartbeat.start()

    try:
        with tempfile.TemporaryDirectory(prefix="audio_bot_") as tmp:
            tmp_dir = Path(tmp)
            src_path = tmp_dir / f"input_{message.message_id}{payload['suffix']}"
            dst_path = tmp_dir / f"output_{message.message_id}.mp3"

            async with _Typing(bot, message.chat.id, ChatAction.TYPING):
                await bot.download(
                    payload["file_id"],
                    destination=src_path,
                    timeout=config.REQUEST_TIMEOUT,
                )

            heartbeat.phase = "🎛 Siqilmoqda, biroz kuting..."
            result = await asyncio.to_thread(
                compress_to_target,
                src_path,
                dst_path,
                target_bytes,
                prefer_mono=payload["is_voice"],
            )

            heartbeat.phase = "📤 Yuborilmoqda..."
            out_name = f"{payload['default_name']}_compressed.mp3"
            title = payload["title"] or safe_filename(payload["default_name"], "Audio")
            performer = payload["performer"] or "Audio Compressor Bot"

            async with _Typing(bot, message.chat.id, ChatAction.UPLOAD_VOICE):
                await message.reply_audio(
                    FSInputFile(dst_path, filename=out_name),
                    title=title,
                    performer=performer,
                    duration=int(round(result.duration)),
                    caption=caption_for(result, target_bytes),
                )

        await heartbeat.stop()
        log.info(
            "user=%s %s -> %s (%.1fs, %d kbps)",
            user_id,
            human_size(result.src_bytes),
            human_size(result.dst_bytes),
            time.monotonic() - started,
            result.bitrate_kbps,
        )
        with contextlib.suppress(Exception):
            await status.delete()

    except TelegramBadRequest as exc:
        log.warning("Telegram xatosi: %s", exc)
        message_text = "❌ Telegram so'rovni qabul qilmadi. Qayta urinib ko'ring."
        if "too big" in str(exc).lower():
            message_text = (
                "❌ Fayl hajmi Telegram uchun juda katta.\n"
                "Lokal Bot API server ishlayotganini tekshiring (LOCAL_API_URL) "
                "yoki kichikroq maqsad tanlang."
            )
        with contextlib.suppress(Exception):
            await status.edit_text(message_text)
    except FFmpegError as exc:
        log.exception("ffmpeg xatosi")
        with contextlib.suppress(Exception):
            await status.edit_text(f"❌ Xato: {html.escape(str(exc))[:900]}")
    except Exception:
        log.exception("Kutilmagan xato")
        with contextlib.suppress(Exception):
            await status.edit_text(
                "❌ Kechirasiz, faylni qayta ishlashda xato yuz berdi.\n"
                "Boshqa formatda yoki kichikroq fayl bilan urinib ko'ring."
            )
    finally:
        await heartbeat.stop()


# --------------------------------------------------------------------------- #
# Ishga tushirish
# --------------------------------------------------------------------------- #

def build_bot() -> Bot:
    default = DefaultBotProperties(parse_mode=ParseMode.HTML)
    if config.USE_LOCAL_API:
        # Server `--local` rejimida fayllarni o'z diskida saqlaydi. Bot ham
        # WSL ichida ishlasa, `is_local=True` faylni to'g'ridan-to'g'ri
        # diskdan o'qiydi (20 MB dan katta fayllar ham ishlaydi).
        api = TelegramAPIServer.from_base(
            config.LOCAL_API_URL, is_local=config.LOCAL_API_LOCAL_FILES
        )
        session = AiohttpSession(api=api, timeout=config.REQUEST_TIMEOUT)
        log.info(
            "Lokal Bot API server ishlatiladi: %s (lokal fayl rejimi: %s)",
            config.LOCAL_API_URL,
            "ha" if config.LOCAL_API_LOCAL_FILES else "yo'q",
        )
        return Bot(config.BOT_TOKEN, session=session, default=default)
    return Bot(config.BOT_TOKEN, default=default)


async def _connect(bot: Bot) -> object:
    """Lokal server ko'tarilishini kutib, getMe bilan ulanishni tekshiradi."""
    attempts = 20 if config.USE_LOCAL_API else 1
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await bot.get_me()
        except Exception as exc:  # noqa: BLE001 - qayta urinish uchun
            last_error = exc
            if attempt == 1 or attempt % 5 == 0:
                log.warning("Telegram API javob bermadi (%d/%d): %s", attempt, attempts, exc)
            if attempt < attempts:
                await asyncio.sleep(3)
    raise SystemExit(f"❌ Telegram API'ga ulanib bo'lmadi: {last_error}")


async def main() -> None:
    # Windows konsolida emoji/utf-8 matn yozish uchun
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            if stream is not None:
                stream.reconfigure(encoding="utf-8", errors="replace")

    if not config.BOT_TOKEN:
        raise SystemExit(
            "❌ BOT_TOKEN topilmadi.\n"
            "   .env.example dan .env yasab, ichiga @BotFather bergan tokenni yozing."
        )

    try:
        ensure_ffmpeg()
    except FFmpegError as exc:
        raise SystemExit(f"❌ {exc}") from exc

    bot = build_bot()
    try:
        me = await _connect(bot)
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Boshlash"),
                BotCommand(command="size", description="Maqsad hajmni tanlash"),
                BotCommand(command="help", description="Yordam"),
            ]
        )
        log.info(
            "Bot @%s ishga tushdi (limit: %s)",
            getattr(me, "username", "?"),
            mb_label(config.MAX_INPUT_MB),
        )
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except SystemExit as exc:
        if exc.code:
            print(exc.code)
            sys.exit(1)
    except KeyboardInterrupt:
        print("Bot to'xtatildi.")
