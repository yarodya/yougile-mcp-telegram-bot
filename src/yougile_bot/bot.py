import asyncio
import contextlib
import json
import logging
import time

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from . import codex_auth
from .audio import transcribe
from .errors import OperationError, api_failure
from .formatting import task_html_chunks
from .planner import Planner
from .service import Service
from .store import Store
from .yougile import connection

log = logging.getLogger(__name__)


def authorized(message, settings):
    return (
        message.chat.type == "private"
        and message.from_user is not None
        and message.from_user.id in settings.allowed_ids
    )


def preview(proposal, rid, token):
    if proposal.candidates:
        text = "Нашёл похожие задачи. Выберите дополнение:\n\n"
        buttons = []
        for i, c in enumerate(proposal.candidates):
            text += f"{i + 1}. {c.title}\nПочему: {c.reason}\nКомментарий:\n{c.comment}\n\n"
            buttons.append(
                [InlineKeyboardButton(text=f"Дополнить №{i + 1}", callback_data=f"confirm:{rid}:{token}:{i}")]
            )
    else:
        text = f"Предлагаю создать задачу:\n\n{proposal.title}\n\n{proposal.description}"
        buttons = [[InlineKeyboardButton(text="Создать задачу", callback_data=f"confirm:{rid}:{token}:-1")]]
    buttons.append([InlineKeyboardButton(text="Отмена", callback_data=f"cancel:{rid}:{token}")])
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


async def send_long(bot, chat_id, text, **last_kwargs):
    for start in range(0, len(text), 3500):
        kwargs = last_kwargs if start + 3500 >= len(text) else {}
        await bot.send_message(chat_id, text[start : start + 3500], **kwargs)


async def run(settings):
    log.info(
        "Startup audio_enabled=%s model=%s",
        settings.audio_transcription_enabled,
        settings.transcription_model,
    )
    settings.ensure_configured()
    store = Store(settings.data_dir / "journal.sqlite3")
    store.recover()
    # Remove only our own interrupted temporary audio directories after a process crash.
    import shutil

    for folder in settings.data_dir.glob("audio-*"):
        if folder.is_dir() and not folder.is_symlink():
            shutil.rmtree(folder)
    planner = Planner(settings, store)
    service = Service(settings, store)
    bot = Bot(settings.telegram_bot_token.get_secret_value())
    router = Router()
    wake = asyncio.Event()
    busy = asyncio.Lock()

    @router.message(CommandStart())
    async def start(message):
        if not authorized(message, settings):
            await message.answer("Доступ не разрешён. Обратитесь к администратору.")
            return
        inputs = (
            "Пришлите текст, голосовое или аудиофайл. "
            if settings.audio_transcription_enabled
            else "Пришлите текст. Голосовое можно распознать в Telegram и прислать расшифровку. "
        )
        await message.answer(
            inputs + "Я проверю Inbox и связанные задачи, предложу новую карточку или комментарий. "
            "Запишу только после вашей кнопки. Одна мысль — одно сообщение. /status — последние обращения."
        )

    @router.message(Command("status"))
    async def status(message):
        if not authorized(message, settings):
            return
        with store.connect() as db:
            rows = db.execute(
                "SELECT * FROM requests WHERE user_id=? ORDER BY created DESC LIMIT 5",
                (message.from_user.id,),
            ).fetchall()
        await message.answer("\n\n".join(Service.status(dict(r)) for r in rows) or "Обращений пока нет.")

    @router.message(Command("health"))
    async def health(message):
        if not authorized(message, settings) or message.from_user.id != settings.admin_telegram_id:
            return
        try:
            async with connection(settings) as api:
                count = len(api.tools)
        except Exception:
            await message.answer("Бот работает, MCP недоступен. Проверьте токен и doctor.")
            return
        try:
            auth = await codex_auth.status(settings)
        except OperationError as error:
            auth = str(error)
        except Exception:
            auth = "Не удалось проверить Codex. Выполните codex-status в контейнере."
        audio = "включено" if settings.audio_transcription_enabled else "отключено"
        await message.answer(
            f"Бот работает. MCP подключён, доступно инструментов: {count}.\n{auth}\nРаспознавание аудио: {audio}."
        )

    @router.message(F.text | F.voice | F.audio | F.document)
    async def intake(message):
        if not authorized(message, settings):
            await message.answer("Доступ не разрешён. Обратитесь к администратору.")
            return
        if message.text and message.text.startswith("/"):
            return
        if len(store.pending()) >= settings.max_pending_requests:
            await message.answer("Очередь заполнена. Попробуйте позже.")
            return
        text = (message.text or "").strip()
        if len(text) > 12000:
            await message.answer("Сократите обращение до 12 000 символов.")
            return
        rid = store.add(message.from_user.id, message.chat.id, message.message_id, text)
        if not rid:
            return
        log.info("Intake id=%s type=%s forwarded=%s", rid, message.content_type, bool(message.forward_origin))
        await message.answer(f"Принял обращение {rid}. Обрабатываю.", reply_to_message_id=message.message_id)
        try:
            if not text:
                store.patch(rid, status="receiving")
                file = message.voice or message.audio or message.document
                log.info("Transcription started id=%s bytes=%s", rid, file.file_size)
                text = await transcribe(bot, file, settings, request_id=rid)
                if len(text) > 12000:
                    raise ValueError("Transcript exceeds limit")
                log.info("Transcription completed id=%s chars=%s", rid, len(text))
                store.patch(rid, transcript=text)
                await send_long(bot, message.chat.id, "Распознал:\n" + text)
            store.patch(rid, status="queued")
            wake.set()
        except Exception as exc:
            failure = api_failure(exc)
            log.warning(
                "Audio intake failed for %s (%s) code=%s",
                rid,
                type(exc).__name__,
                failure.code if failure else "audio_failed",
            )
            error = (
                "Не удалось обработать аудио. Отправьте поддерживаемый файл до 19 МБ или напишите текстом."
            )
            if failure:
                error = str(failure)
            store.patch(rid, status="failed", error=error)
            await message.answer(error)

    @router.callback_query(F.data.startswith("cancel:"))
    async def cancel(callback):
        if not callback.message or not authorized(
            callback.message.model_copy(update={"from_user": callback.from_user}), settings
        ):
            await callback.answer("Нет доступа", show_alert=True)
            return
        _, rid, token = callback.data.split(":")
        if store.claim(rid, callback.from_user.id, "proposed", "cancelled", token=token):
            await callback.message.edit_reply_markup(reply_markup=None)
            await callback.answer("Отменено")
        else:
            await callback.answer("Уже обработано")

    @router.callback_query(F.data.startswith("confirm:"))
    async def confirm(callback):
        if (
            not callback.message
            or callback.message.chat.type != "private"
            or callback.from_user.id not in settings.allowed_ids
        ):
            await callback.answer("Нет доступа", show_alert=True)
            return
        await callback.answer("Проверяю перед записью")
        try:
            _, rid, token, choice = callback.data.split(":")
            choice = int(choice)
        except (ValueError, TypeError):
            return
        # Plans and writes share a lock: never rewrite Codex config during a live planning session.
        async with busy:
            result = await service.confirm(rid, callback.from_user.id, choice, token)
        row = store.get(rid)
        if row and row["user_id"] == callback.from_user.id:
            with contextlib.suppress(Exception):
                await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(result)
        wake.set()

    async def worker():
        while True:
            wake.clear()
            for row in store.pending():
                async with busy:
                    if not store.claim(row["id"], row["user_id"], "queued", "planning"):
                        continue
                    try:
                        proposal, digest = await planner.plan(row["id"], row["transcript"])
                        if proposal.question:
                            store.patch(row["id"], status="needs_clarification", error=proposal.question)
                            await bot.send_message(
                                row["chat_id"], proposal.question + "\nПришлите уточнённое обращение целиком."
                            )
                        else:
                            store.save_proposal(row["id"], proposal.model_dump(), digest)
                            text, keyboard = preview(
                                proposal, row["id"], store.get(row["id"])["proposal_token"]
                            )
                            if proposal.candidates:
                                evidence = json.loads(store.get(row["id"])["evidence"])
                                keys = {
                                    t["id"]: t.get("task_key")
                                    for t in evidence["tasks"] + evidence["related"]
                                }
                                text += "\n" + "\n".join(
                                    service.task_url(c.task_id, keys.get(c.task_id))
                                    for c in proposal.candidates
                                )
                            if proposal.candidates:
                                await send_long(bot, row["chat_id"], text, reply_markup=keyboard)
                            else:
                                chunks = task_html_chunks(text)
                                for i, chunk in enumerate(chunks):
                                    await bot.send_message(
                                        row["chat_id"],
                                        chunk,
                                        parse_mode="HTML",
                                        reply_markup=keyboard if i == len(chunks) - 1 else None,
                                    )
                    except Exception as exc:
                        log.warning(
                            "Planning failed for %s (%s) code=%s exit=%s",
                            row["id"],
                            type(exc).__name__,
                            exc.code if isinstance(exc, OperationError) else "planning_failed",
                            exc.exit_code if isinstance(exc, OperationError) else None,
                        )
                        error = "Не удалось завершить проверку Inbox и правил. Ничего не записано. Проверьте /health и doctor."
                        if isinstance(exc, OperationError):
                            error = str(exc) + " Ничего не записано."
                        store.patch(row["id"], status="failed", error=error)
                        with contextlib.suppress(Exception):
                            await bot.send_message(row["chat_id"], error)
            await wake.wait()

    async def heartbeat():
        while True:
            (settings.data_dir / "heartbeat").write_text(str(time.time()))
            await asyncio.sleep(10)

    dp = Dispatcher()
    dp.include_router(router)
    work = beat = polling = None
    try:
        await bot.get_me()
        async with connection(settings) as api:
            # Validate bindings and Inbox scope before reporting successful startup.
            await api.inbox()
        work = asyncio.create_task(worker())
        beat = asyncio.create_task(heartbeat())
        await bot.send_message(
            settings.admin_telegram_id, "Бот постановки задач запущен / перезапущен. MCP подключён."
        )
        wake.set()
        polling = asyncio.create_task(
            dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(), handle_as_tasks=False)
        )
        completed, _ = await asyncio.wait([work, beat, polling], return_when=asyncio.FIRST_COMPLETED)
        for task in completed:
            task.result()
    finally:
        for task in (work, beat, polling):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        (settings.data_dir / "heartbeat").unlink(missing_ok=True)
        await bot.session.close()
