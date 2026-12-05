from __future__ import annotations

import hmac
import asyncio
import html
import logging
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aiogram import F, Router, types
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from downloader import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS, DownloadResult, download_url

LOGGER = logging.getLogger("tg-dlp.bot")

QUALITY_OPTIONS = ["Best", "SD(480p)", "HD(720p)", "FullHD(1080p)", "2K(1440p)", "4K(2160p)", "8K(4320p)"]
CODEC_OPTIONS = ["Best", "AVC (h.264)", "VP9 / AV1"]

QUALITY_IDS = {
    "best": "Best", "480": "SD(480p)", "720": "HD(720p)", "1080": "FullHD(1080p)",
    "1440": "2K(1440p)", "2160": "4K(2160p)", "4320": "8K(4320p)"
}
CODEC_IDS = {"best": "Best", "avc": "AVC (h.264)", "vp": "VP9 / AV1"}


class AuthState(StatesGroup):
    waiting_language = State()


def _language_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🇺🇸"), KeyboardButton(text="🇷🇺")]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def _is_password_skipped(ctx) -> bool:
    return ctx.config.password.strip().upper() == "SKIP"

def _locale(ctx, user) -> str:
    if user:
        saved = ctx.storage.get_user_locale(user.id)
        if saved in {"ru", "en"}:
            return saved
    code = getattr(user, "language_code", None) or ctx.config.locale
    return "en" if code and code.lower().startswith("en") else "ru"

def tr(ctx, telegram_user, key: str, **kwargs) -> str:
    """Translate a message; `telegram_user` is kept separate from format placeholders."""
    locale = _locale(ctx, telegram_user)
    text = ctx.locales.get(locale, ctx.locales["ru"]).get(key, ctx.locales["ru"].get(key, key))
    try:
        return text.format(**kwargs)
    except (KeyError, ValueError):
        return text


def _user_label(user) -> str:
    username = f"@{user.username}" if user.username else f"id:{user.id}"
    return f"{html.escape(user.full_name)} ({html.escape(username)})"


def _is_blacklisted(ctx, user) -> bool:
    entries = ctx.config.blacklist
    return str(user.id) in entries or bool(user.username and user.username.casefold() in entries)


def _defaults(ctx) -> dict[str, Any]:
    return {
        "quality": ctx.config.default_quality,
        "codec": ctx.config.default_codec,
        "audio_only": ctx.config.default_audio_only,
    }


def _get_prefs(ctx, user_id: int) -> dict[str, Any]:
    prefs = ctx.storage.get_preferences(user_id, _defaults(ctx))
    return prefs


def _settings_keyboard(prefs: dict) -> InlineKeyboardMarkup:
    quality_rows = []
    buttons = []
    for key, label in [("best", "Best"), ("480", "480p"), ("720", "720p"), ("1080", "1080p"),
                       ("1440", "1440p"), ("2160", "2160p"), ("4320", "4320p")]:
        selected = prefs["quality"] == QUALITY_IDS[key]
        buttons.append(InlineKeyboardButton(text=("✓ " if selected else "") + label, callback_data=f"q:{key}"))
    quality_rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    codec_rows = [[InlineKeyboardButton(text=("✓ " if prefs["codec"] == name else "") + label,
                                        callback_data=f"c:{key}")
                   for key, name, label in [("best", "Best", "Best"), ("avc", "AVC (h.264)", "AVC"), ("vp", "VP9 / AV1", "VP9 / AV1")]]]
    audio_label = "ONLY AUDIO: ON" if prefs["audio_only"] else "ONLY AUDIO: OFF"
    rows = quality_rows + codec_rows + [[InlineKeyboardButton(text=audio_label, callback_data="a:toggle")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _settings_text(ctx, user, prefs) -> str:
    return tr(ctx, user, "settings", quality=prefs["quality"], codec=prefs["codec"],
              audio=tr(ctx, user, "audio_on" if prefs["audio_only"] else "audio_off"))


async def _ensure_access(ctx, message: Message) -> bool:
    user = message.from_user
    if not user:
        return False
    ctx.storage.touch_user(user.id, user.username, user.full_name)
    if _is_blacklisted(ctx, user):
        await message.answer(tr(ctx, user, "blacklisted"))
        LOGGER.warning("Blacklisted access attempt: %s (%s)", _user_label(user), user.id)
        return False
    if _is_password_skipped(ctx):
        if not ctx.storage.is_authorized(user.id):
            ctx.storage.set_authorized(user.id, True)
        return True
    return ctx.storage.is_authorized(user.id)



async def _send_settings(ctx, message: Message) -> None:
    prefs = _get_prefs(ctx, message.from_user.id)
    await message.answer(_settings_text(ctx, message.from_user, prefs), reply_markup=_settings_keyboard(prefs))


def _validate_url(text: str) -> bool:
    parsed = urlparse(text.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _format_size(path: Path) -> float:
    return path.stat().st_size / (1024 * 1024)


async def _send_download_result(message: Message, ctx, result: DownloadResult, user) -> int:
    max_bytes = ctx.config.max_upload_mb * 1024 * 1024
    sent = 0
    photos: list[Path] = []
    others: list[Path] = []
    # A TikTok photo carousel is a single post; send every slide (up to 50)
    # even when the ordinary playlist/file limit is lower.
    file_limit = 50 if result.kind == "photo_gallery" else ctx.config.max_files_per_job
    for path in result.files[:file_limit]:
        try:
            if path.stat().st_size > max_bytes:
                await message.answer(tr(ctx, user, "file_too_large", name=html.escape(path.name),
                                        size=_format_size(path), limit=ctx.config.max_upload_mb))
                continue
        except OSError:
            continue
        if path.suffix.lower() in {".jpg", ".jpeg", ".png"}:
            photos.append(path)
        else:
            others.append(path)

    # Telegram media groups support up to 10 photos; send in safe-sized batches.
    for offset in range(0, len(photos), 10):
        batch = photos[offset:offset + 10]
        if len(batch) == 1:
            await message.answer_photo(FSInputFile(batch[0]))
        else:
            media = [InputMediaPhoto(media=FSInputFile(path)) for path in batch]
            await message.answer_media_group(media=media)
        sent += len(batch)

    for path in others:
        ext = path.suffix.lower()
        if ext in VIDEO_EXTENSIONS:
            await message.answer_video(FSInputFile(path), supports_streaming=True)
        elif ext in AUDIO_EXTENSIONS:
            await message.answer_audio(FSInputFile(path))
        else:
            await message.answer_document(FSInputFile(path))
        sent += 1

    skipped = max(0, len(result.files) - file_limit)
    if skipped:
        await message.answer(tr(ctx, user, "more_files", count=skipped))
    return sent


async def _run_download(message: Message, ctx, url: str) -> None:
    user = message.from_user
    prefs = _get_prefs(ctx, user.id)
    job_id = uuid.uuid4().hex[:12]
    download_id = ctx.storage.start_download(user.id, user.username, url)
    user_label = _user_label(user)
    host_cookie_browser = ctx.runtime.get_cookie_browser()
    LOGGER.info("DOWNLOAD START user=%s user_id=%s url=%s quality=%s codec=%s audio_only=%s host_cookies=%s",
                user_label, user.id, url, prefs["quality"], prefs["codec"], prefs["audio_only"], host_cookie_browser)

    status = await message.answer(tr(ctx, user, "download_started", user=user_label, url=html.escape(url)))
    loop = asyncio.get_running_loop()
    last_progress = {"value": -10, "updated_at": 0.0}

    def progress_callback(percent: int) -> None:
        # Avoid Telegram edit flood limits: update each 10% and at most once per second.
        rounded = min(100, (percent // 10) * 10)
        now = time.monotonic()
        if rounded <= last_progress["value"] or now - last_progress["updated_at"] < 1.0:
            return
        last_progress["value"] = rounded
        last_progress["updated_at"] = now
        async def edit_progress():
            try:
                await status.edit_text(tr(ctx, user, "progress", percent=rounded))
            except Exception:
                pass
        loop.call_soon_threadsafe(lambda: asyncio.create_task(edit_progress()))

    try:
        result = await asyncio.to_thread(
            download_url, url, ctx.config, prefs, job_id, progress_callback,
            host_cookie_browser=host_cookie_browser,
        )
        ctx.storage.finish_download(download_id, "downloaded", [str(p) for p in result.files])
    except Exception as exc:
        ctx.storage.finish_download(download_id, "failed")
        LOGGER.exception("DOWNLOAD FAILED user=%s url=%s", user_label, url)
        await status.edit_text(tr(ctx, user, "download_error", error=html.escape(str(exc)[:2500])))
        return

    try:
        sent = await _send_download_result(message, ctx, result, user)
        await status.edit_text(tr(ctx, user, "download_done", title=html.escape(result.title or "media"), count=sent))
        ctx.storage.finish_download(download_id, "sent" if sent else "downloaded", [str(p) for p in result.files])
        LOGGER.info("DOWNLOAD DONE user=%s user_id=%s url=%s files=%s sent=%s folder=%s",
                    user_label, user.id, url, len(result.files), sent, result.folder)
        # Files remain in ./temp as requested; users/admin may clean them manually.
    except Exception as exc:
        LOGGER.exception("TELEGRAM UPLOAD FAILED user=%s url=%s", user_label, url)
        await status.edit_text(tr(ctx, user, "upload_failed", error=html.escape(str(exc)[:1500])))



def build_router(ctx) -> Router:
    router = Router(name="tg-dlp-routes")

    @router.message(CommandStart())
    async def start_handler(message: Message, state: FSMContext):
        user = message.from_user
        if not user:
            return
        ctx.storage.touch_user(user.id, user.username, user.full_name)
        if _is_blacklisted(ctx, user):
            await message.answer(tr(ctx, user, "blacklisted"))
            return
        if _is_password_skipped(ctx) and not ctx.storage.is_authorized(user.id):
            ctx.storage.set_authorized(user.id, True)

        # If user not select language manual - view buttons
        if not ctx.storage.get_user_locale(user.id):
            await state.set_state(AuthState.waiting_language)
            await message.answer(
                tr(ctx, user, "language_prompt"),
                reply_markup=_language_keyboard(),
            )
            return

        if ctx.storage.is_authorized(user.id):
            await message.answer(tr(ctx, user, "welcome_auth"))
        else:
            await message.answer(tr(ctx, user, "welcome"))

    @router.message(Command("lang"))
    async def lang_handler(message: Message, state: FSMContext):
        user = message.from_user
        if not user:
            return
        ctx.storage.touch_user(user.id, user.username, user.full_name)
        if _is_blacklisted(ctx, user):
            await message.answer(tr(ctx, user, "blacklisted"))
            return
        await state.set_state(AuthState.waiting_language)
        await message.answer(
            tr(ctx, user, "language_prompt"),
            reply_markup=_language_keyboard(),
        )

    @router.message(AuthState.waiting_language, F.text.in_(["🇺🇸", "🇷🇺"]))
    async def set_language_handler(message: Message, state: FSMContext):
        user = message.from_user
        if not user:
            return
        lang = "en" if message.text == "🇺🇸" else "ru"
        ctx.storage.set_preference(user.id, "locale", lang)
        await state.clear()

        if _is_blacklisted(ctx, user):
            await message.answer(tr(ctx, user, "blacklisted"), reply_markup=ReplyKeyboardRemove())
            return

        if _is_password_skipped(ctx) and not ctx.storage.is_authorized(user.id):
            ctx.storage.set_authorized(user.id, True)

        await message.answer(tr(ctx, user, "language_saved"), reply_markup=ReplyKeyboardRemove())
        if ctx.storage.is_authorized(user.id):
            await message.answer(tr(ctx, user, "welcome_auth"))
        else:
            await message.answer(tr(ctx, user, "welcome"))

    @router.message(AuthState.waiting_language, F.text, ~F.text.startswith("/"))
    async def invalid_language_handler(message: Message):
        await message.answer(
            tr(ctx, message.from_user, "invalid_language"),
            reply_markup=_language_keyboard(),
        )


    @router.message(Command("help"))
    async def help_handler(message: Message):
        if await _ensure_access(ctx, message):
            await message.answer(tr(ctx, message.from_user, "help"))
        else:
            await message.answer(tr(ctx, message.from_user, "welcome"))

    @router.message(Command("settings"))
    async def settings_handler(message: Message):
        if await _ensure_access(ctx, message):
            await _send_settings(ctx, message)
        else:
            await message.answer(tr(ctx, message.from_user, "welcome"))

    @router.callback_query(F.data.startswith(("q:", "c:", "a:")))
    async def settings_callback(callback: CallbackQuery):
        user = callback.from_user
        ctx.storage.touch_user(user.id, user.username, user.full_name)
        if _is_blacklisted(ctx, user) or not ctx.storage.is_authorized(user.id):
            await callback.answer(tr(ctx, user, "blacklisted") if _is_blacklisted(ctx, user) else tr(ctx, user, "welcome"), show_alert=True)
            return
        if callback.message is None:
            await callback.answer()
            return
        data = callback.data or ""
        prefs = _get_prefs(ctx, user.id)
        if data.startswith("q:"):
            value = QUALITY_IDS.get(data.split(":", 1)[1])
            if value:
                ctx.storage.set_preference(user.id, "quality", value)
        elif data.startswith("c:"):
            value = CODEC_IDS.get(data.split(":", 1)[1])
            if value:
                ctx.storage.set_preference(user.id, "codec", value)
        elif data == "a:toggle":
            ctx.storage.set_preference(user.id, "audio_only", not prefs["audio_only"])
        prefs = _get_prefs(ctx, user.id)
        await callback.message.edit_text(_settings_text(ctx, user, prefs), reply_markup=_settings_keyboard(prefs))
        await callback.answer(tr(ctx, user, "settings_saved"))

    @router.message(F.text)
    async def text_handler(message: Message):
        user = message.from_user
        if not user or not message.text:
            return
        ctx.storage.touch_user(user.id, user.username, user.full_name)
        if _is_blacklisted(ctx, user):
            await message.answer(tr(ctx, user, "blacklisted"))
            return

        # Only an explicit reply to a host-issued `say` message is relayed.
        # Ordinary user messages are never copied to the bot owner.
        if message.reply_to_message and ctx.config.owner_id:
            prompt_text = ctx.storage.get_say_prompt(user.id, message.reply_to_message.message_id)
            if prompt_text is not None:
                owner_id = ctx.config.owner_id
                sender = _user_label(user)
                header = (
                    "↩️ <b>Ответ на сообщение tg-dlp</b>\n"
                    f"От: {sender}\n"
                    f"ID: <code>{user.id}</code>\n"
                    f"Контекст: {html.escape(prompt_text[:700])}"
                )
                try:
                    await message.bot.send_message(owner_id, header)
                    await message.bot.copy_message(
                        chat_id=owner_id,
                        from_chat_id=message.chat.id,
                        message_id=message.message_id,
                    )
                    LOGGER.info("SAY REPLY relayed user=%s user_id=%s owner_id=%s", sender, user.id, owner_id)
                    await message.answer(tr(ctx, user, "say_reply_sent"))
                except Exception:
                    LOGGER.exception("SAY REPLY relay failed user=%s user_id=%s owner_id=%s", sender, user.id, owner_id)
                    await message.answer(tr(ctx, user, "say_reply_failed"))
                return

        if _is_password_skipped(ctx) or ctx.storage.is_authorized(user.id):
            if not ctx.storage.is_authorized(user.id):
                ctx.storage.set_authorized(user.id, True)
            text = message.text.strip()
            if text.startswith("/"):
                await message.answer(tr(ctx, user, "unknown_command"))
                return
            if not _validate_url(text):
                await message.answer(tr(ctx, user, "send_url"))
                return
            await _run_download(message, ctx, text)
            return

        locked = ctx.storage.auth_lock_remaining(user.id)
        if locked > 0:
            await message.answer(tr(ctx, user, "password_locked", seconds=locked))
            return
        if hmac.compare_digest(message.text.strip(), ctx.config.password):
            ctx.storage.clear_bad_passwords(user.id)
            ctx.storage.set_authorized(user.id, True)
            LOGGER.info("AUTH SUCCESS user=%s user_id=%s", _user_label(user), user.id)
            await message.answer(tr(ctx, user, "password_ok") + "\n\n" + tr(ctx, user, "welcome_auth"))
        else:
            failures, locked_seconds = ctx.storage.register_bad_password(
                user.id, ctx.config.max_failed_attempts, ctx.config.lock_minutes * 60
            )
            LOGGER.warning("AUTH FAILED user=%s user_id=%s failures=%s", _user_label(user), user.id, failures)
            if locked_seconds:
                await message.answer(tr(ctx, user, "password_locked", seconds=locked_seconds))
            else:
                await message.answer(tr(ctx, user, "password_bad", left=max(0, ctx.config.max_failed_attempts - failures)))

    return router
