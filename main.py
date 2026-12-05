from __future__ import annotations

import asyncio
import json
import logging
import html
import threading
from dataclasses import dataclass
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import ForceReply

from config import AppConfig, ROOT
from downloader import cookie_option
from route import build_router
from runtime import RuntimeSettings
from storage import Storage

import shutil
import sys

BASE_DIR = Path(__file__).resolve().parent

TOKEN_FILE = BASE_DIR / "token.env"
TOKEN_EXAMPLE = BASE_DIR / "token.env.example"

if not TOKEN_FILE.exists():
    if not TOKEN_EXAMPLE.is_file():
        raise SystemExit(
            "Error: token.env and token.env.example were not found!"
        )

    shutil.copy2(TOKEN_EXAMPLE, TOKEN_FILE)

    print("[tg-dlp] Created token.env from token.env.example.")
    print("[tg-dlp] Please configure your credentials and restart the bot.")

    sys.exit(1)

@dataclass(slots=True)
class AppContext:
    config: AppConfig
    storage: Storage
    runtime: RuntimeSettings
    locales: dict


def setup_logging(config: AppConfig) -> None:
    config.log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        handlers=[logging.FileHandler(config.log_path, encoding="utf-8"), logging.StreamHandler()],
        force=True,
    )
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    logging.getLogger("yt_dlp").setLevel(logging.WARNING)


def _say(bot: Bot, ctx: AppContext, username: str, text: str) -> tuple | str:
    user = ctx.storage.find_user(username)
    if not user:
        return f"Пользователь @{username.lstrip('@')} не найден. Он должен хотя бы один раз написать боту."
    user_id, canonical = user
    locale = "en" if ctx.config.locale.startswith("en") else "ru"
    notice = ctx.locales.get(locale, ctx.locales["ru"]).get(
        "say_prompt_notice",
        "Ответьте именно на это сообщение — ваш ответ получит владелец бота. Остальные сообщения не пересылаются.",
    )

    async def send():
        sent = await bot.send_message(
            user_id,
            f"{html.escape(text)}\n\n{notice}",
            reply_markup=ForceReply(
                force_reply=True,
                selective=True,
                input_field_placeholder="Ваш ответ…" if locale == "ru" else "Your reply…",
            ),
        )
        ctx.storage.add_say_prompt(user_id, sent.message_id, text, ttl_seconds=24 * 60 * 60)
        return sent

    return user_id, canonical, send


def console_loop(bot: Bot, loop: asyncio.AbstractEventLoop, ctx: AppContext) -> None:
    print("\n╭────────────────────────────────────────────╮")
    print("│            tg-dlp · console                │")
    print("╰────────────────────────────────────────────╯")
    print("Введите help для списка команд.\n")
    while True:
        try:
            raw = input("tg-dlp> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nКонсоль остановлена. Бот продолжает работу.")
            return
        if not raw:
            continue
        parts = raw.split(maxsplit=2)
        command = parts[0].lower()

        if command == "help":
            print("Команды:")
            print("  help                         — помощь")
            print("  say username текст           — отправить сообщение; явный ответ придёт владельцу")
            print("  Для say нужен OWNER_ID в token.env; пересылаются только ответы на это сообщение (24 часа).")
            print("  cookie                       — показать выбранный браузер cookies")
            print("  cookie firefox|chrome|brave|waterfox|librewolf|off")
            print("  status                       — состояние бота и последние загрузки")
            print("  recent                       — последние 10 запросов на скачивание")
        elif command == "say":
            if not ctx.config.owner_id:
                print("Обратная связь отключена: добавьте свой числовой Telegram ID в OWNER_ID в token.env и перезапустите бота.")
                continue
            if len(parts) < 3:
                print("Использование: say username Привет")
                continue
            target = _say(bot, ctx, parts[1], parts[2])
            if isinstance(target, str):
                print(target)
                continue
            user_id, canonical, sender = target
            future = asyncio.run_coroutine_threadsafe(sender(), loop)
            try:
                future.result(timeout=20)
                print(f"Сообщение отправлено @{canonical or user_id}. Ответы на него будут пересылаться OWNER_ID={ctx.config.owner_id} в течение 24 часов.")
            except Exception as exc:
                print(f"Не удалось отправить сообщение: {exc}")
        elif command == "cookie":
            if len(parts) == 1:
                print(f"Текущий браузер cookies по умолчанию: {ctx.runtime.get_cookie_browser()}")
                continue
            browser = parts[1].lower()
            if browser in {"off", "none"}:
                browser = "none"
            if browser not in {"firefox", "chrome", "brave", "waterfox", "librewolf", "none"}:
                print("Доступно: firefox, chrome, brave, waterfox, librewolf, off")
                continue
            try:
                cookie_option(ctx.config, browser)
            except Exception as exc:
                print(f"Не удалось выбрать браузер: {exc}")
                continue
            ctx.runtime.set_cookie_browser(browser)
            print(f"Браузер cookies по умолчанию: {browser}")
            print("Этот браузер cookies используется для загрузок ВСЕХ Telegram-пользователей.")
        elif command == "status":
            print(f"Бот: запущен | Пользователей в базе: {ctx.storage.user_count()}")
            print(f"Прокси загрузчика: {ctx.config.proxy or 'выключен'}")
            print(f"Cookies по умолчанию: {ctx.runtime.get_cookie_browser()}")
            print(f"Папка загрузок: {ctx.config.download_dir}")
            print(f"Обратная связь через say: {'включена' if ctx.config.owner_id else 'выключена (нет OWNER_ID)'}")
        elif command == "recent":
            rows = ctx.storage.recent_downloads(10)
            if not rows:
                print("Загрузок пока нет.")
            for row in rows:
                username = "@" + row["username"] if row["username"] else str(row["user_id"])
                print(f"[{row['status']}] {username} | {row['url']}")
        else:
            print("Неизвестная команда. Введите help.")


async def main() -> None:
    config = AppConfig.load()
    setup_logging(config)
    logger = logging.getLogger("tg-dlp")

    locale_file = ROOT / "locales.json"
    with locale_file.open("r", encoding="utf-8") as file:
        locales = json.load(file)

    storage = Storage(config.database_path)
    runtime = RuntimeSettings(config.default_cookie_browser)
    ctx = AppContext(config=config, storage=storage, runtime=runtime, locales=locales)

    bot = Bot(token=config.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dispatcher = Dispatcher()
    dispatcher.include_router(build_router(ctx))

    loop = asyncio.get_running_loop()
    threading.Thread(target=console_loop, args=(bot, loop, ctx), name="tg-dlp-console", daemon=True).start()

    logger.info("tg-dlp started | proxy=%s | temp=%s", config.proxy or "off", config.download_dir)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
            close_bot_session=False,
        )
    finally:
        await bot.session.close()
        logger.info("tg-dlp stopped")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
