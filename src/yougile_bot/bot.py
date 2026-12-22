import asyncio
import contextlib
import io
import json
import logging
import time
import traceback
from datetime import datetime, timedelta
from html import escape

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .audio import transcribe
from .errors import OperationError, api_failure
from .images import inline_image
from .models import Proposal
from .planner import Planner
from .reports import MSK, attachment, daily, report
from .service import Service
from .store import EDITABLE, Store
from .yougile import connection

log = logging.getLogger(__name__)


def authorized(message, settings):
    return (
        message.chat.type == "private"
        and message.from_user is not None
        and (settings.public_intake or message.from_user.id in settings.allowed_ids)
    )


def planning_error(error, *, is_admin):
    if not is_admin:
        return "Не удалось обработать обращение. В YouGile ничего не записано. Повторите позже."
    if isinstance(error, OperationError):
        return str(error) + " Ничего не записано."
    return "Не удалось завершить проверку Inbox и правил. Ничего не записано. Проверьте /health и doctor."


def welcome(settings, *, internal, reports=False):
    audio = (
        "Можно прислать голосовое или аудиофайл — я распознаю речь."
        if settings.audio_transcription_enabled
        else "Голосовые сейчас не распознаю: пришлите текстовую расшифровку из Telegram."
    )
    paragraphs = [
        "Помогу создать задачу в YouGile. Опишите проблему и желаемый результат. "
        "Текст, пересылки и скриншоты можно присылать по частям. " + audio,
        "Если обращение уже открыто, выберите «Дополнить текущее» или «Начать новое». "
        "Во втором случае прежнее обращение отменится.",
        "Когда всё готово, нажмите «Да, создать задачу». До подтверждения ничего не записываю в YouGile.",
    ]
    if internal:
        paragraphs[-1] += " Если найду похожие задачи, предложу дополнить одну из них или создать отдельную."
    paragraphs[-1] += " После создания пришлю номер со ссылкой, название и колонку."
    paragraphs.append("Сообщения и снимки сохраняются для обработки.")
    if reports:
        paragraphs.append(
            "Вам доступны расходы OpenAI за вчера и сегодня. В 00:05 МСК пришлю отчёт за предыдущие сутки."
        )
    return "\n\n".join(paragraphs)


def controls(row, service):
    buttons = []

    def button(label, action):
        buttons.append(
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"intake:{row['id']}:{row['proposal_token']}:{action}"
                )
            ]
        )

    if row.get("split_mid") is not None and row["status"] == "awaiting_context":
        text = (
            "Есть открытое обращение. Куда добавить новые материалы?\n"
            "«Начать новое» отменит прежнее обращение и оставит только новые материалы."
        )
        button("➕ Дополнить текущее", "combine")
        button("🆕 Начать новое", "restart")
        button("❌ Отменить всё", "cancel")
        if row.get("error"):
            text = escape(row["error"]) + "\n" + text
        return text, InlineKeyboardMarkup(inline_keyboard=buttons)
    if row["status"] == "legacy":
        text = "Осталось незавершённое обращение. Продолжить последнее или отменить? Новые материалы пришлите после выбора."
        button("➕ Продолжить последнее", "more")
    elif row["status"] in EDITABLE:
        text = "Всё собрали?"
        if row["status"] == "stickers":
            _, name, values = Proposal.model_validate_json(row["proposal"]).stickers.missing(
                json.loads(row["evidence"])["catalog"]
            )
            text = f"Выберите «{name}». Когда все стикеры выбраны, создам задачу."
            for i, value in enumerate(values):
                button("🏷 " + value, f"pick-{i}")
        elif row["status"] == "matches" and row["user_id"] in service.s.allowed_ids:
            text = "Нашёл похожие задачи. Куда добавить материалы?"
            evidence = json.loads(row["evidence"])
            index = {t["id"]: t for t in evidence.get("tasks", []) + evidence.get("related", [])}
            for i, match in enumerate(evidence["matches"]):
                task = index.get(match["id"], match)
                text += f"\n\n{i + 1}. " + service.task_line(task)
                key = task.get("task_key") or f"№{i + 1}"
                button(f"📝 Добавить комментарий к {key}", str(i))
            button("🆕 Создать отдельную задачу", "new")
        elif row["status"] == "matches":
            text = "Права изменились. Вернитесь к сбору материалов."
        elif row["transcript"]:
            button("✅ Да, создать задачу", "create")
        else:
            text = "Пришлите описание проблемы или ещё снимки."
            if service.can_attach(row["user_id"], row["target_task"]):
                previous = service.store.previous_result(row["user_id"], row["chat_id"], row["target_task"])
                task = service.result_task(previous) if previous else {"id": row["target_task"]}
                text += "\nМожно добавить снимки комментарием к задаче\n" + service.task_line(task)
                button("📎 Добавить к этой задаче", "attach")
        if row.get("expect_more"):
            text = "Пришлите детали, снимки или голосовое сообщение."
        else:
            button(
                "➕ Нет, дополнить"
                if row["status"] == "awaiting_context" and row["transcript"]
                else "➕ Дополнить обращение",
                "more",
            )
    else:
        return (
            "Уже обрабатываю обращение. Дождитесь результата и отправьте новые материалы ещё раз. /status",
            None,
        )
    if row.get("error"):
        text = escape(row["error"]) + "\n" + text
    button("❌ Отменить", "cancel")
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


async def prompt(message, row, service):
    text, buttons = controls(row, service)
    try:
        if row.get("controls_id") and buttons:
            try:
                await message.bot.edit_message_text(
                    text,
                    chat_id=row["chat_id"],
                    message_id=row["controls_id"],
                    reply_markup=buttons,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                return
            except Exception as exc:
                log.info("Refresh controls failed id=%s type=%s", row["id"], type(exc).__name__)
        sent = await message.answer(
            text, reply_markup=buttons, parse_mode="HTML", disable_web_page_preview=True
        )
        if buttons and isinstance(sent.message_id, int):
            service.store.patch(row["id"], controls_id=sent.message_id)
    except Exception as exc:
        log.warning("Intake acknowledgement failed id=%s type=%s", row["id"], type(exc).__name__)


async def process(row, store, planner, service, bot):
    rid, uid = row["id"], row["user_id"]
    if not store.claim(rid, uid, "queued", "planning", row["choice"], token=row["proposal_token"]):
        return
    if not service.s.public_intake and uid not in service.s.allowed_ids:
        store.patch(rid, status="cancelled", error="Доступ отозван.")
        return
    try:
        result = await planner.submit(row, service)
    except Exception as exc:
        log.warning("Submission failed id=%s type=%s", rid, type(exc).__name__)
        saved = store.get(rid)
        if saved["status"] in ("writing", "uncertain", "done"):
            if saved["status"] == "writing":
                store.patch(rid, status="uncertain", error="Проверьте запись в YouGile.")
            result = service.user_status(store.get(rid))
        else:
            result = planning_error(exc, is_admin=uid == service.s.admin_telegram_id)
            store.patch(rid, status="awaiting_context", error=result)
    saved = store.get(rid)
    buttons = None
    if saved["status"] in EDITABLE:
        if result and not saved["error"]:
            store.patch(rid, error=result)
        question, buttons = controls(saved, service)
        result = (escape(result) + "\n" if result and result != saved["error"] else "") + question
    elif saved["status"] in ("done", "uncertain", "writing"):
        result = service.user_status(saved)
    else:
        result = escape(result or "Проверьте состояние обращения через /status.")
    try:
        sent = await bot.send_message(
            row["chat_id"], result, reply_markup=buttons, parse_mode="HTML", disable_web_page_preview=True
        )
        if buttons and isinstance(sent.message_id, int):
            service.store.patch(rid, controls_id=sent.message_id)
    except Exception as exc:
        log.warning("Result delivery failed id=%s type=%s", rid, type(exc).__name__)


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

    @router.message(CommandStart())
    async def start(message):
        if not authorized(message, settings):
            await message.answer("Доступ не разрешён. Обратитесь к администратору.")
            return
        store.save_user(message.from_user)
        uid = message.from_user.id
        await message.answer(
            welcome(settings, internal=uid in settings.allowed_ids, reports=uid in settings.report_recipients)
        )

    @router.message(Command("cost"))
    async def cost(message):
        if message.chat.type == "private" and message.from_user.id in settings.report_recipients:
            today = datetime.now(MSK).date()
            yesterday = today - timedelta(days=1)
            text = "\n\n".join(
                (
                    report(store, yesterday, label="Вчера"),
                    report(store, today, label="Сегодня"),
                )
            )
            if len(text) > 4000:
                await message.answer_document(attachment(text, f"{yesterday}_{today}"))
            else:
                await message.answer(text)

    @router.message(Command("status"))
    async def status(message):
        if not authorized(message, settings):
            return
        store.save_user(message.from_user)
        row = store.active(message.from_user.id)
        with store.connect() as db:
            rows = db.execute(
                "SELECT * FROM requests WHERE user_id=? AND (result IS NOT NULL OR status='uncertain') ORDER BY updated DESC LIMIT 5",
                (message.from_user.id,),
            ).fetchall()
        if rows or not row:
            await message.answer(
                "\n\n".join(service.user_status(dict(r)) for r in rows) or "Обращений пока нет.",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        if row:
            if row.get("controls_id"):
                try:
                    await bot.edit_message_reply_markup(
                        chat_id=row["chat_id"], message_id=row["controls_id"], reply_markup=None
                    )
                except Exception as exc:
                    log.info("Previous controls unavailable type=%s", type(exc).__name__)
            current = store.active(message.from_user.id)
            if current:
                await prompt(message, {**current, "controls_id": None}, service)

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
        auth = f"OpenAI API · поиск {settings.openai_search_model} · черновик {settings.openai_model} (квота не проверялась)"
        audio = settings.transcription_model if settings.audio_transcription_enabled else "отключено"
        await message.answer(
            f"Бот работает. MCP подключён, доступно инструментов: {count}.\n{auth}\nРаспознавание аудио: {audio}."
        )

    @router.message(F.photo | (F.document.mime_type.startswith("image/")))
    async def image_intake(message):
        if not authorized(message, settings):
            return
        store.save_user(message.from_user)
        file = message.photo[-1] if message.photo else message.document
        if file.file_size is None or file.file_size > 10_000_000:
            await message.answer("Пришлите изображение до 10 МБ.")
            return
        waiting = store.active(message.from_user.id)
        if waiting and waiting["status"] not in EDITABLE:
            return await prompt(message, waiting, service)
        context = waiting["transcript"] if waiting else ""
        transcript = "\n".join(part for part in (context, (message.caption or "").strip()) if part)
        if len(transcript) > 12000:
            await message.answer("Сократите описание до 12 000 символов.")
            return
        if waiting and len(store.images(waiting["id"])) >= 10:
            await message.answer("До 10 изображений на обращение. Пришлите контекст текстом.")
            return
        rid = store.accept_message(
            message,
            message.caption or "",
            existing_id=waiting["id"] if waiting else None,
            status="receiving_image",
        )
        if not rid:
            return
        target = store.last_destination(message.from_user.id, message.chat.id) if not transcript else None
        if not service.can_attach(message.from_user.id, target):
            target = None
        stage = "download"
        try:
            data = io.BytesIO()
            await bot.download(file, destination=data)
            stage = "decode"
            encoded = await asyncio.to_thread(inline_image, data.getvalue())
            stage = "save_original"
            folder = settings.data_dir / "images" / rid
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{message.message_id}.original").write_bytes(data.getvalue())
            stage = "save_attachment"
            store.finish_image(
                rid,
                message.message_id,
                encoded,
                transcript=transcript,
                status="awaiting_context",
                target_task=target,
                album=getattr(message, "media_group_id", None),
            )
        except Exception as exc:
            # Keep stage/type/frames, but not exception text: Telegram URLs can contain credentials.
            log.warning(
                "Image intake failed id=%s user=%s message=%s stage=%s error_type=%s errno=%s frames=%s",
                rid,
                message.from_user.id,
                message.message_id,
                stage,
                type(exc).__name__,
                getattr(exc, "errno", None),
                " > ".join(
                    f"{frame.name}:{frame.lineno}" for frame in traceback.extract_tb(exc.__traceback__)
                ),
            )
            store.fail_image(message.chat.id, message.message_id)

            await message.answer(
                "Не удалось принять изображение. Пришлите фото или файл PNG, JPEG, WebP или GIF."
            )
            return
        await prompt(message, store.get(rid), service)

    @router.message(F.text | F.voice | F.audio | F.document)
    async def intake(message):
        if not authorized(message, settings):
            await message.answer("Доступ не разрешён. Обратитесь к администратору.")
            return
        store.save_user(message.from_user)
        if message.text and message.text.startswith("/"):
            return
        waiting = store.active(message.from_user.id)
        if waiting and waiting["status"] not in EDITABLE:
            return await prompt(message, waiting, service)
        text = (message.text or "").strip()
        context = waiting["transcript"] if waiting else ""
        combined = "\n".join(part for part in (context, text) if part)
        if len(combined) > 12000:
            await message.answer("Сократите обращение до 12 000 символов.")
            return
        rid = store.accept_message(
            message,
            combined,
            existing_id=waiting["id"] if waiting else None,
            status="awaiting_context" if text else "receiving_context" if waiting else "receiving",
        )
        if not rid:
            return
        if text:
            return await prompt(message, store.get(rid), service)
        try:
            file = message.voice or message.audio or message.document
            log.info("Transcription started id=%s bytes=%s", rid, file.file_size)
            text = await transcribe(bot, file, settings, request_id=rid, store=store)
            text = "\n".join(part for part in (context, message.caption, text.strip()) if part)
            if len(text) > 12000:
                raise ValueError("Transcript exceeds limit")
            log.info("Transcription completed id=%s chars=%s", rid, len(text))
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
            store.patch(rid, status=waiting["status"] if waiting else "failed", error=error)
            await message.answer(error)
            return
        store.finish_voice(rid, message.message_id, text, getattr(message, "media_group_id", None))
        await prompt(message, store.get(rid), service)

    @router.callback_query(F.data.startswith("intake:"))
    async def action(callback):
        msg = callback.message
        uid = callback.from_user.id
        parts = callback.data.split(":")
        if (
            not msg
            or msg.chat.type != "private"
            or len(parts) != 4
            or (not settings.public_intake and uid not in settings.allowed_ids)
        ):
            await callback.answer("Нет доступа")
            return
        _, rid, token, op = parts
        row = store.get(rid)
        if (
            not row
            or row["user_id"] != uid
            or row["chat_id"] != msg.chat.id
            or (
                row["status"] == "matches"
                and op not in ("more", "cancel")
                and uid not in settings.allowed_ids
            )
            or not store.decide(row, token, op, settings.max_pending_requests)
        ):
            await callback.answer("Кнопка устарела или очередь заполнена. Проверьте /status.")
            return
        # decide() invalidated the token. Remove only the accepted keyboard,
        # never the one a stale callback may now share with a newer prompt.
        next_prompt = {"combine": "Добавлено", "restart": "Начато новое обращение", "more": "Пришлите детали"}
        if op not in next_prompt:
            store.patch(rid, controls_id=None)
        try:
            async with asyncio.timeout(3):
                await msg.edit_reply_markup(reply_markup=None)
        except Exception as exc:
            log.warning("Cannot remove old buttons id=%s type=%s", rid, type(exc).__name__)

        if op not in next_prompt and op != "cancel":
            wake.set()
        try:
            await callback.answer(next_prompt.get(op, "Отменено" if op == "cancel" else "Обрабатываю"))
        except Exception as exc:
            log.warning("Cannot acknowledge button id=%s type=%s", rid, type(exc).__name__)
        if op in next_prompt:
            await prompt(msg, store.active(uid), service)

    @router.callback_query()
    async def obsolete(callback):
        await callback.answer("Кнопка устарела. Откройте /status.")

    async def worker():
        while True:
            wake.clear()
            for row in store.pending():
                await process(row, store, planner, service, bot)
            await wake.wait()

    async def heartbeat():
        while True:
            (settings.data_dir / "heartbeat").write_text(str(time.time()))
            await asyncio.sleep(10)

    dp = Dispatcher()
    dp.include_router(router)
    work = beat = polling = reports = None
    try:
        await bot.get_me()
        async with connection(settings) as api:
            # Validate bindings and Inbox scope before reporting successful startup.
            await api.inbox()
        work = asyncio.create_task(worker())
        beat = asyncio.create_task(heartbeat())
        reports = asyncio.create_task(daily(bot, store, settings))
        await bot.send_message(
            settings.admin_telegram_id, "Бот постановки задач запущен / перезапущен. MCP подключён."
        )
        wake.set()
        polling = asyncio.create_task(
            dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(), handle_as_tasks=False)
        )
        completed, _ = await asyncio.wait([work, beat, polling, reports], return_when=asyncio.FIRST_COMPLETED)
        for task in completed:
            task.result()
    finally:
        for task in (polling, work, beat, reports):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        (settings.data_dir / "heartbeat").unlink(missing_ok=True)
        await bot.session.close()
