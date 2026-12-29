"""Private Telegram assistant. Run from the repository root with python agent/run_bot.py."""

import argparse
import asyncio
import logging
import os

from openai import APIConnectionError, APITimeoutError
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import Conflict, TelegramError, TimedOut
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters

from llm.config import ConfigError, load_config
from memory.workspace import Store
from observability.grading_trace import open_langfuse
from observability.usage_report import DEFAULT_TRACE_DIR
from teaching.dialogue import Dialogue
from teaching.documents import InputError, checked_suffix
from teaching.planner import ModelError, Planner
from teaching.search import SearchError


CONFIRMATIONS = {
    "confirm_draft": ("Составить критерии", "generate"),
    "confirm_search": ("Искать", "search"),
    "confirm_new": ("Начать новое задание", "confirm_new"),
    "confirm_edit": ("Сбросить оценки", "confirm_edit"),
    "confirm_smart": ("Сменить шкалу и сбросить оценки", "confirm_smart"),
    **{f"confirm_recalc_{mode}": ("Утвердить и пересчитать", f"confirm_recalc_{mode}")
       for mode in ("rounded_mean", "mean", "sum")},
}


def keyboard(space):
    def button(label, cmd):
        return InlineKeyboardButton(label, callback_data=f"{space.menu}:{cmd}")

    if space.pending in CONFIRMATIONS:
        rows = [[button(*CONFIRMATIONS[space.pending]), button("Отмена", "cancel")]]
    elif space.pending == "choose_assignment":
        rows = [
            [button("Начать новое задание", "new")],
            [button("Добавить работу к текущему заданию", "work")],
            [button("Отмена", "cancel")],
        ]
    elif space.pending_table:
        row = []
        if space.pending_table.plan.answers:
            row.append(button("Подтвердить столбцы", "use_table"))
        rows = [row + [button("Отменить загрузку", "discard_table")]]
    elif space.pending:
        return None
    elif space.found and not any(p.result for p in space.papers):
        rows = [[button(f"Источник {i}", f"use_sources {i}") for i in range(1, len(space.found)+1)]]
    elif space.rubric and not space.approved:
        rows = [[button("Утвердить критерии", "approve")]]
    else:
        return None
    return InlineKeyboardMarkup(rows)


def chunks(text):
    while len(text) > 1900:
        end = text.rfind("\n", 0, 1900)
        if end < 400:
            end = 1900
        yield text[:end]
        text = text[end:].lstrip("\n")
    if text:
        yield text


async def download_document(document, name):
    for attempt in range(2):
        try:
            file = await document.get_file(read_timeout=20)
            return name, bytes(await file.download_as_bytearray(read_timeout=25))
        except TimedOut:
            if attempt == 1:
                raise InputError("Telegram не передал файл вовремя. Таблица не загружена. Пришлите файл ещё раз.") from None


def telegram_progress(msg):
    loop = asyncio.get_running_loop()
    indicator = None

    async def update(done, total):
        nonlocal indicator
        label = f"Проверяю работы. Сохранено {done} из {total}." if done < total else f"Обработано {done} из {total}."
        try:
            if indicator is None:
                indicator = await msg.reply_text(label)
            else:
                await indicator.edit_text(label)
        except TelegramError:
            logging.warning("Telegram progress update failed")

    def notify(done, total):
        future = asyncio.run_coroutine_threadsafe(update(done, total), loop)
        try:
            future.result(timeout=8)
        except TimeoutError:
            future.cancel()

    return notify


def build_app(token, allowed, dialogue):
    async def setup(app):
        await app.bot.set_my_commands([
            BotCommand("start", "Начать общение"),
            BotCommand("new", "Начать новое задание"),
        ])

    async def receive(update: Update, context):
        msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if not msg or not user or not chat or chat.type != ChatType.PRIVATE:
            return
        callback = update.callback_query
        if callback:
            try:
                await callback.answer()
            except TelegramError:
                pass
        if user.id not in allowed:
            await msg.reply_text(f"Доступ пока не настроен. Ваш Telegram ID — {user.id}.")
            return
        async with context.user_data.setdefault("lock", asyncio.Lock()):
            attachment = None
            action = ""
            hide_buttons = False
            try:
                if callback:
                    current = keyboard(dialogue.store.load(user.id))
                    buttons = [b.callback_data for row in current.inline_keyboard for b in row] if current else []
                    try:
                        await callback.edit_message_reply_markup(reply_markup=None)
                    except TelegramError as exc:
                        logging.debug("Could not remove Telegram buttons: %s", type(exc).__name__)
                    if callback.data not in buttons:
                        return
                    action, _, text = callback.data.split(":", 1)[1].partition(" ")
                else:
                    text = msg.text or msg.caption or ""
                    if msg.document:
                        doc = msg.document
                        name = doc.file_name or ""
                        checked_suffix(name, doc.file_size)
                        hide_buttons = True
                        attachment = await download_document(doc, name)
                    elif not msg.text:
                        raise InputError("Пришлите текст или документ. Изображения и голосовые сообщения пока не поддерживаются.")
                try:
                    await chat.send_action("typing")
                except TelegramError:
                    pass
                reply = await asyncio.to_thread(dialogue.handle, user.id, text, attachment,
                                                action=action, progress=telegram_progress(msg))
                hide_buttons = False
                answer = reply.text
                if reply.filename:
                    try:
                        await msg.reply_document(document=reply.data, filename=reply.filename,
                                                 read_timeout=35, write_timeout=35)
                    except TelegramError:
                        logging.warning("Telegram document delivery failed")
                        answer += "\nTelegram не подтвердил доставку файла. Для повтора напишите «Пришли Excel»."
            except (InputError, ModelError, SearchError) as exc:
                answer = str(exc)
            except ConfigError:
                answer = "Не хватает настроек модели. Проверьте MODEL_STRONG, MODEL_CHEAP и настройки API."
            except APITimeoutError:
                answer = ("Модель не ответила вовремя. Напишите /status, чтобы посмотреть сохранённое состояние, "
                          "затем повторите действие.")
            except APIConnectionError:
                answer = "Нет связи с провайдером модели. Проверьте сеть и VPN. Состояние задания — /status."
            except Exception as exc:
                logging.error("Telegram workflow error: %s", type(exc).__name__)
                answer = "Действие не завершено. Можно попросить показать текущее состояние. " + type(exc).__name__
            space = dialogue.store.load(user.id)
            if callback and action and space.menu == callback.data.partition(":")[0]:
                dialogue.store.save(user.id, space)
                hide_buttons = True
            markup = None if hide_buttons else keyboard(space)
            parts = list(chunks(answer))
            for index, part in enumerate(parts):
                try:
                    await msg.reply_text(part, reply_markup=markup if index == len(parts)-1 else None,
                                         disable_web_page_preview=True, read_timeout=25)
                except TelegramError as exc:
                    logging.error("Telegram reply delivery failed: %s", type(exc).__name__)
                    await msg.reply_text("Telegram не подтвердил доставку. Состояние задания — /status. "
                                         "Для выгрузки напишите «Пришли Excel».")
                    break

    async def failed(update, context):
        if update is None and isinstance(context.error, Conflict):
            logging.error("Telegram не разрешил опрос обновлений. Остановите другой экземпляр бота "
                          "с тем же токеном и запустите один. Если конфликт останется, проверьте webhook.")
            context.application.stop_running()
            return
        logging.error("Telegram update error: %s", type(context.error).__name__)

    app = Application.builder().token(token).post_init(setup).concurrent_updates(8).build()
    app.add_handler(CallbackQueryHandler(receive))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE, receive))
    app.add_error_handler(failed)
    return app


def main():
    parser = argparse.ArgumentParser(description="Telegram-ассистент преподавателя")
    parser.add_argument("--config", action="store_true", help="Загрузить корневой .env при запуске")
    args = parser.parse_args()
    if args.config:
        load_config()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        parser.error("Задайте TELEGRAM_BOT_TOKEN.")
    try:
        allowed = {int(s.strip()) for s in os.getenv("TELEGRAM_ALLOWED_IDS", "").split(",") if s.strip()}
    except ValueError:
        parser.error("В TELEGRAM_ALLOWED_IDS нужны числовые ID через запятую.")
    if not allowed:
        print("Напишите боту, чтобы узнать свой ID. Добавьте его в TELEGRAM_ALLOWED_IDS и перезапустите бота.")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.CRITICAL)
    langfuse = open_langfuse() if os.getenv("TELEGRAM_LANGFUSE") == "1" else None
    store = Store(DEFAULT_TRACE_DIR / "telegram.sqlite3")
    try:
        app = build_app(token, allowed, Dialogue(store, Planner(langfuse=langfuse)))
        print("Бот запускается. Остановка — Ctrl+C.", flush=True)
        app.run_polling(allowed_updates=["message", "callback_query"])
    except Exception as exc:
        raise SystemExit(f"Не удалось запустить бота ({type(exc).__name__}). Проверьте токен и сеть.") from None
    finally:
        if langfuse:
            langfuse.flush()


if __name__ == "__main__":
    main()
