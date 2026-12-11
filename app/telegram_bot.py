from __future__ import annotations

import asyncio
import fcntl
import hmac
import logging
import threading
from http import HTTPStatus
from pathlib import Path

from flask import Blueprint, Response, current_app, request
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from .account_linking import is_linked_messenger, link_telegram_account
from .messenger_links import CONNECT_ACCOUNT_LABEL, build_connect_account_url, build_heroes_url, build_picker_url, build_voices_url
from .services.bot_chat import complete_bot_reply, prepare_bot_reply


telegram_bp = Blueprint("telegram", __name__)

_telegram_lock = threading.Lock()
_polling_started = False
_polling_lock_handle = None


def build_start_keyboard(flask_app) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text="Открыть миниапп",
                    web_app=WebAppInfo(url=build_picker_url(flask_app, platform="telegram")),
                )
            ]
        ]
    )


def build_connect_keyboard(flask_app) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        text=CONNECT_ACCOUNT_LABEL,
        web_app=WebAppInfo(url=build_connect_account_url(flask_app, "telegram")),
    )]])


def build_voices_keyboard(flask_app) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text="Управление голосами",
                    web_app=WebAppInfo(url=build_voices_url(flask_app, platform="telegram")),
                )
            ]
        ]
    )


def build_heroes_keyboard(flask_app) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text="Открыть Heroes",
                    web_app=WebAppInfo(url=build_heroes_url(flask_app, platform="telegram")),
                )
            ]
        ]
    )


def _acquire_polling_file_lock() -> bool:
    global _polling_lock_handle
    if _polling_lock_handle is not None:
        return True

    lock_path = Path("/tmp/call_me_ai_telegram_polling.lock")
    handle = lock_path.open("w")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return False

    handle.write(str(Path(__file__).resolve()))
    handle.flush()
    _polling_lock_handle = handle
    return True


async def command_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_chat or update.effective_chat.type != "private":
        return
    flask_app = context.application.bot_data["flask_app"]
    with flask_app.app_context():
        linked_user = link_telegram_account(
            payload=context.args[0] if context.args else None,
            telegram_user_id=update.effective_user.id,
            telegram_username=update.effective_user.username,
        )
        connected = bool(linked_user) or is_linked_messenger("telegram", update.effective_user.id)
    if linked_user:
        await update.effective_message.reply_text(
            "Ваш аккаунт подключен к Telegram.\n\nТеперь можно звонить. Открывайте приложение.",
            reply_markup=build_start_keyboard(flask_app),
        )
        return

    await update.effective_message.reply_text(
        "✨ Добро пожаловать в «Звонок другу»!\n"
        "Привет! Здесь ваш малыш может позвонить любимым сказочным персонажам и поговорить с ними в реальном времени. "
        "Это пространство, где магия становится осязаемой, а герои книг и мультфильмов всегда готовы выслушать.\n\n"
        "Для чего можно позвонить герою?\n\n"
        "🌙 Послушать сказку на ночь. Уютная история от доброго персонажа поможет настроиться на спокойный сон.\n\n"
        "🎈 Поделиться радостью. Рассказать о первой пятерке, победе в игре или просто хорошем дне.\n\n"
        "🧸 Найти поддержку. Если малышу грустно или одиноко, надежный друг всегда выслушает и подберет нужные слова.\n\n"
        "🌟 Задать важный вопрос. Узнать, как приручить дракона или о чем мечтают звезды.",
        reply_markup=build_start_keyboard(flask_app) if connected else build_connect_keyboard(flask_app),
    )


async def handle_telegram_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or update.effective_user.is_bot or not update.effective_message:
        return
    flask_app = context.application.bot_data["flask_app"]
    message = update.effective_message
    with flask_app.app_context():
        linked = is_linked_messenger("telegram", update.effective_user.id)
    if linked:
        text = (message.text or message.caption or "").strip()
        if not text or text.startswith("/"):
            return
        dialog_key = f"user:{update.effective_user.id}"
        message_id = f"{message.chat_id}:{message.message_id}"

        def prepare():
            with flask_app.app_context():
                return prepare_bot_reply("telegram", dialog_key, message_id, lambda: text)

        reply = await asyncio.to_thread(prepare)
        if not reply:
            return
        turn_id, reply_text = reply
        delivered = False
        try:
            await message.reply_text(reply_text)
            delivered = True
        except Exception as exc:
            flask_app.logger.warning("Telegram bot could not send a reply (%s)", type(exc).__name__)
        finally:
            with flask_app.app_context():
                complete_bot_reply("telegram", turn_id, delivered=delivered)
        return
    await update.effective_message.reply_text(
        "Подключите бота к своему аккаунту по электронной почте.",
        reply_markup=build_connect_keyboard(flask_app),
    )


async def command_voices(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    flask_app = context.application.bot_data["flask_app"]
    await update.effective_message.reply_text(
        "Откройте миниапп, чтобы создавать consent и custom voice по папкам из static/voices.",
        reply_markup=build_voices_keyboard(flask_app),
    )


async def command_heroes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    flask_app = context.application.bot_data["flask_app"]
    await update.effective_message.reply_text(
        "Откройте mini app и настройте каждого героя: имя, описание, база знаний, аватар, голос и параметры Realtime API.",
        reply_markup=build_heroes_keyboard(flask_app),
    )


def create_telegram_application(flask_app) -> Application:
    application = Application.builder().token(flask_app.config["TG_BOT_TOKEN"]).build()
    application.bot_data["flask_app"] = flask_app
    application.add_handler(CommandHandler("start", command_start))
    application.add_handler(CommandHandler("heroes", command_heroes))
    application.add_handler(CommandHandler("voices", command_voices))
    application.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.StatusUpdate.ALL, handle_telegram_message))
    return application


async def configure_telegram_bot(application: Application) -> None:
    await application.bot.set_my_commands(
        [
            BotCommand("start", "Выбрать персонажа"),
            BotCommand("heroes", "Настроить героев"),
            BotCommand("voices", "Управление голосами"),
        ]
    )


async def reset_telegram_webhook(application: Application) -> None:
    await application.bot.delete_webhook(drop_pending_updates=False)


async def process_webhook_update(flask_app, update_payload: dict) -> None:
    application = create_telegram_application(flask_app)
    try:
        await application.initialize()
        await configure_telegram_bot(application)
        update = Update.de_json(update_payload, application.bot)
        await application.process_update(update)
    finally:
        await application.shutdown()


@telegram_bp.post("/webhook")
def telegram_webhook() -> Response:
    if not current_app.config["TG_BOT_TOKEN"] or current_app.config.get("TG_BOT_MODE") == "polling":
        return Response(status=HTTPStatus.NO_CONTENT)
    secret = current_app.config["TG_WEBHOOK_SECRET"]
    if not secret or not hmac.compare_digest(
        secret.encode(), request.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode()
    ):
        return Response(status=HTTPStatus.FORBIDDEN)

    asyncio.run(process_webhook_update(current_app._get_current_object(), request.json))
    return Response(status=HTTPStatus.OK)


def run_polling_bot(flask_app) -> None:
    if not _acquire_polling_file_lock():
        logging.info("Telegram polling skipped: another polling process is already running")
        return
    application = create_telegram_application(flask_app)

    async def runner():
        await application.initialize()
        await configure_telegram_bot(application)
        await reset_telegram_webhook(application)
        await application.start()
        await application.updater.start_polling(drop_pending_updates=False)
        logging.info("Telegram polling started")
        try:
            while True:
                await asyncio.sleep(3600)
        finally:
            await application.updater.stop()
            await application.stop()
            await application.shutdown()

    asyncio.run(runner())


def start_polling_bot_once(flask_app) -> None:
    global _polling_started
    if _polling_started or flask_app.config["TG_BOT_MODE"] != "polling":
        return

    with _telegram_lock:
        if _polling_started:
            return

        def polling_worker():
            try:
                run_polling_bot(flask_app)
            except Exception as exc:  # pragma: no cover
                logging.exception("Telegram polling crashed: %s", exc)

        thread = threading.Thread(target=polling_worker, name="telegram-polling", daemon=True)
        thread.start()
        _polling_started = True
