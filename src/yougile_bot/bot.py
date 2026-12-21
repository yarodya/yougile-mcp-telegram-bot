import asyncio
import contextlib
import io
import json
import logging
import time
import traceback

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .audio import transcribe
from .errors import OperationError, api_failure
from .formatting import task_html_chunks
from .images import inline_image
from .planner import Planner
from .service import Service
from .store import Store
from .yougile import connection

FORWARD_DELAY = 3.0

log = logging.getLogger(__name__)


def authorized(message, settings):
    return (
        message.chat.type == "private"
        and message.from_user is not None
        and (settings.public_intake or message.from_user.id in settings.allowed_ids)
    )


def preview(proposal, rid, token, details=None):
    if proposal.candidates:
        text = "Нашёл похожие задачи. Выберите дополнение:\n\n"
        buttons = []
        for i, c in enumerate(proposal.candidates):
            text += f"{i + 1}. {c.title}\n"
            if details is not None:
                text += details[c.task_id] + "\n"
            text += f"Почему: {c.reason}\nКомментарий:\n{c.comment}\n\n"
            buttons.append(
                [InlineKeyboardButton(text=f"Дополнить №{i + 1}", callback_data=f"confirm:{rid}:{token}:{i}")]
            )
        text += (
            f"Отдельная новая задача по исходному обращению:\n{proposal.title}\n\n{proposal.description}\n"
        )
        buttons.append(
            [InlineKeyboardButton(text="Создать новую задачу", callback_data=f"confirm:{rid}:{token}:-1")]
        )
    else:
        text = f"Предлагаю создать задачу:\n\n{proposal.title}\n\n{proposal.description}"
        buttons = [[InlineKeyboardButton(text="Создать задачу", callback_data=f"confirm:{rid}:{token}:-1")]]
    values = proposal.stickers.values()
    text += "\n\nСтикеры новой задачи\n" + "\n".join(
        f"{name} — {value or 'нужно уточнить'}" for name, value in values.items()
    )
    if not all(values.values()):
        buttons[-1][0].text = "Уточнить стикеры новой задачи"
    buttons.append([InlineKeyboardButton(text="Отмена", callback_data=f"cancel:{rid}:{token}")])
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


def planning_error(error, *, is_admin):
    if not is_admin:
        return "Не удалось подготовить предложение. В YouGile ничего не записано. Попробуйте отправить обращение позже."
    if isinstance(error, OperationError):
        return str(error) + " Ничего не записано."
    return "Не удалось завершить проверку Inbox и правил. Ничего не записано. Проверьте /health и doctor."


def welcome(settings, *, internal):
    audio = (
        "Можно прислать голосовое или аудиофайл — я распознаю речь."
        if settings.audio_transcription_enabled
        else "Голосовые сейчас не распознаю: пришлите текстовую расшифровку из Telegram."
    )
    proposal = (
        "Я проверю похожие задачи и покажу предложение. Вы сможете дополнить существующую "
        "комментарием или создать отдельную задачу."
        if internal
        else "Подготовлю новую задачу по вашему обращению."
    )
    return (
        "Помогаю оформить проблему или идею в задачу YouGile.\n\n"
        "1. Опишите, кто столкнулся с проблемой, что произошло и какого результата ждёте. "
        "Например: «После оплаты VPN не заработал, приходится писать в поддержку».\n"
        f"2. {proposal}\n"
        "3. Проверьте текст и нажмите кнопку. До подтверждения ничего не записываю. "
        "Кнопка «Отмена» отменяет предложение.\n\n"
        "Скриншот: отправьте фото с описанием или сначала одно или несколько изображений, "
        "затем текст проблемы. Без текста сохраню фото и попрошу контекст. "
        "После создания задачи отправьте фото без подписи и выберите добавление к последней задаче; "
        "покажу ссылку и попрошу подтвердить. В новой задаче снимки появятся в описании, в существующей — в комментарии. Перешлите несколько сообщений подряд — через 3 секунды тишины соберу их в одно обращение. Для сохранения качества отправляйте файл.\n\n"
        + audio
        + "\n\nОдна проблема — одно обращение. /status — ваши последние обращения и ссылки на задачи. "
        "/start — эта инструкция. Исходные сообщения и изображения сохраняются для обработки обращения."
    )


async def send_long(bot, chat_id, text, **last_kwargs):
    for start in range(0, len(text), 3500):
        kwargs = last_kwargs if start + 3500 >= len(text) else {}
        await bot.send_message(chat_id, text[start : start + 3500], **kwargs)


async def send_preview(bot, chat_id, text, keyboard):
    chunks = task_html_chunks(text)
    for i, chunk in enumerate(chunks):
        await bot.send_message(
            chat_id,
            chunk,
            parse_mode="HTML",
            reply_markup=keyboard if i == len(chunks) - 1 else None,
        )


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
        store.save_user(message.from_user)
        await message.answer(welcome(settings, internal=message.from_user.id in settings.allowed_ids))

    @router.message(Command("status"))
    async def status(message):
        if not authorized(message, settings):
            return
        store.save_user(message.from_user)
        with store.connect() as db:
            rows = db.execute(
                "SELECT * FROM requests WHERE user_id=? ORDER BY created DESC LIMIT 5",
                (message.from_user.id,),
            ).fetchall()
        await message.answer("\n\n".join(service.user_status(dict(r)) for r in rows) or "Обращений пока нет.")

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

    timers = {}

    def collecting(message):
        return store.latest(message.from_user.id, message.chat.id, "collecting")

    def defer(message, rid):
        async def finish():
            await asyncio.sleep(FORWARD_DELAY)
            timers.pop(rid, None)
            row = store.get(rid)
            if not row or row["status"] != "collecting":
                return
            queued = bool(row["transcript"]) and not row["error"]
            status = "queued" if queued else "awaiting_context"
            if not store.claim(rid, row["user_id"], "collecting", status):
                return
            if queued:
                wake.set()
            try:
                if queued:
                    await message.answer(
                        f"Принял пересылку как одно обращение {rid}. Изображений — {len(store.originals(rid))}."
                    )
                elif not row["error"]:
                    await ask_context(message, rid, row["target_task"])
            except Exception as exc:
                log.warning("Batch acknowledgement failed id=%s error_type=%s", rid, type(exc).__name__)

        cancel_timer(rid)
        timers[rid] = asyncio.create_task(finish())

    def cancel_timer(rid):
        if task := timers.pop(rid, None):
            task.cancel()

    @router.message(F.photo | (F.document.mime_type.startswith("image/")))
    async def image_intake(message):
        if not authorized(message, settings):
            return
        store.save_user(message.from_user)
        file = message.photo[-1] if message.photo else message.document
        if file.file_size is None or file.file_size > 10_000_000:
            await message.answer("Пришлите изображение до 10 МБ.")
            return
        batch = collecting(message)
        waiting = batch or store.latest(message.from_user.id, message.chat.id, "awaiting_context")
        current = (
            None
            if waiting or message.forward_origin
            else store.latest(message.from_user.id, message.chat.id, "proposed")
        )
        if current and current.get("target_task"):
            current = None
        if current:
            waiting = current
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
        cancel_timer(rid)
        original = waiting["transcript"] if waiting else ""
        transcript = (original + "\n" + (message.caption or "")).strip()
        queued = bool(transcript)
        target = store.last_destination(message.from_user.id, message.chat.id) if not queued else None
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
                status="collecting" if message.forward_origin else "queued" if queued else "awaiting_context",
                target_task=target,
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
            if batch:
                store.patch(rid, status="awaiting_context")
            await message.answer(
                "Не удалось принять изображение. Пришлите фото или файл PNG, JPEG, WebP или GIF."
            )
            return
        if message.forward_origin:
            defer(message, rid)
            return
        if queued:
            wake.set()
            await message.answer("Изображение и контекст приняты. Подготовлю предложение.")
            return
        await ask_context(message, rid, target)

    async def ask_context(message, rid, target):
        buttons = None
        if target:
            buttons = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Добавить к последней задаче", callback_data=f"attach:{rid}")]
                ]
            )
        await message.answer(
            "Изображение сохранено. Опишите проблему следующим сообщением — подготовлю задачу. Можно прислать ещё изображения."
            + (
                " Или добавьте его как проявление проблемы к последней задаче кнопкой ниже."
                if buttons
                else ""
            ),
            reply_markup=buttons,
        )

    @router.callback_query(F.data.startswith("attach:"))
    async def attach(callback):
        rid = callback.data.split(":", 1)[1]
        row = store.get(rid)
        if (
            not callback.message
            or not row
            or row["user_id"] != callback.from_user.id
            or not authorized(callback.message.model_copy(update={"from_user": callback.from_user}), settings)
        ):
            await callback.answer("Нет доступа")
            return
        if row["status"] != "awaiting_context" or not service.can_attach(
            row["user_id"], row.get("target_task")
        ):
            await callback.answer("Уже обработано или задача недоступна")
            return
        await callback.answer()
        try:
            async with connection(settings) as api:
                task = await api.task(row["target_task"])
                service.check_project(task)
        except Exception as exc:
            log.warning("Attachment target unavailable id=%s type=%s", rid, type(exc).__name__)
            await callback.message.answer("Не удалось проверить карточку. Повторите выбор задачи позже.")
            return
        store.save_proposal(rid, {"destination": "comment"}, "")
        token = store.get(rid)["proposal_token"]
        await callback.message.answer(
            "Добавить оригиналы комментарием к этой задаче?\n"
            + task["title"]
            + "\n"
            + service.task_url(task["id"], task["task_key"]),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Подтвердить", callback_data=f"confirm:{rid}:{token}:-1")],
                    [InlineKeyboardButton(text="Отмена", callback_data=f"cancel:{rid}:{token}")],
                ]
            ),
        )

    @router.message(F.text | F.voice | F.audio | F.document)
    async def intake(message):
        if not authorized(message, settings):
            await message.answer("Доступ не разрешён. Обратитесь к администратору.")
            return
        store.save_user(message.from_user)
        if message.text and message.text.startswith("/"):
            return
        batch = collecting(message)
        if not batch and len(store.pending()) >= settings.max_pending_requests:
            await message.answer("Очередь заполнена. Попробуйте позже.")
            return
        text = (message.text or "").strip()
        waiting = batch or store.latest(message.from_user.id, message.chat.id, "awaiting_context")
        context = waiting["transcript"] if waiting else ""
        if context and text:
            text = context + ("\n" if message.forward_origin else "\nУточнение: ") + text
        if len(text) > 12000:
            await message.answer("Сократите обращение до 12 000 символов.")
            return
        rid = store.accept_message(
            message,
            text,
            existing_id=waiting["id"] if waiting else None,
            status="collecting"
            if text and message.forward_origin
            else "queued"
            if text
            else "receiving_context"
            if waiting
            else "receiving",
        )
        if not rid:
            return
        cancel_timer(rid)
        if message.forward_origin and text:
            defer(message, rid)
            return
        log.info("Intake id=%s type=%s forwarded=%s", rid, message.content_type, bool(message.forward_origin))
        if text:
            wake.set()
        try:
            await message.answer(
                f"Принял обращение {rid}. Обрабатываю.", reply_to_message_id=message.message_id
            )
        except Exception as exc:
            log.warning("Intake acknowledgement failed id=%s error_type=%s", rid, type(exc).__name__)
        if text:
            return
        try:
            file = message.voice or message.audio or message.document
            log.info("Transcription started id=%s bytes=%s", rid, file.file_size)
            text = await transcribe(bot, file, settings, request_id=rid)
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
            store.patch(rid, status="awaiting_context" if waiting else "failed", error=error)
            await message.answer(error)
            return
        store.patch(
            rid,
            status="collecting" if message.forward_origin else "queued",
            transcript=(context + "\n" + text).strip(),
            target_task=None,
        )
        if message.forward_origin:
            defer(message, rid)
            return
        wake.set()
        await send_long(bot, message.chat.id, "Распознал:\n" + text)

    @router.callback_query(F.data.startswith("retry:"))
    async def retry(callback):
        if (
            not callback.message
            or callback.message.chat.type != "private"
            or (not settings.public_intake and callback.from_user.id not in settings.allowed_ids)
        ):
            await callback.answer("Нет доступа", show_alert=True)
            return
        rid = callback.data.split(":", 1)[1]
        if not store.retry_planning(
            rid, callback.from_user.id, callback.message.chat.id, settings.max_pending_requests
        ):
            await callback.answer("Повтор недоступен или очередь заполнена.")
            return
        wake.set()
        await callback.answer("Повторно подготовлю предложение.")
        await callback.message.edit_reply_markup(reply_markup=None)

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
            or (not settings.public_intake and callback.from_user.id not in settings.allowed_ids)
        ):
            await callback.answer("Нет доступа", show_alert=True)
            return
        await callback.answer("Проверяю перед записью")
        try:
            _, rid, token, choice = callback.data.split(":")
            choice = int(choice)
        except (ValueError, TypeError):
            return
        # Serialize planning and confirmation against the same Inbox.
        async with busy:
            result = await service.confirm(rid, callback.from_user.id, choice, token)
        row = store.get(rid)
        if row and row["user_id"] == callback.from_user.id and row["status"] != "proposed":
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
                        store.save_proposal(row["id"], proposal.model_dump(), digest)
                        saved = store.get(row["id"])
                        details = None
                        if proposal.candidates:
                            details = service.candidate_details(json.loads(saved["evidence"]))
                        text, keyboard = preview(proposal, row["id"], saved["proposal_token"], details)
                        if store.originals(row["id"]):
                            text += "\nОригиналы добавлю в описание новой задачи. Для существующей задачи или при сбое отправлю их комментарием."
                        await send_preview(bot, row["chat_id"], text, keyboard)
                    except Exception as exc:
                        log.warning(
                            "Planning failed for %s (%s) code=%s",
                            row["id"],
                            type(exc).__name__,
                            exc.code if isinstance(exc, OperationError) else "planning_failed",
                        )
                        error = planning_error(exc, is_admin=row["user_id"] == settings.admin_telegram_id)
                        retryable = isinstance(exc, OperationError) and exc.code in {
                            "api_quota",
                            "api_rate_limit",
                            "planning_timeout",
                            "api_network",
                            "planning_incomplete",
                            "planning_failed",
                            "unknown_candidate",
                            "duplicate_candidate",
                        }
                        status = "planning_retryable" if retryable else "failed"
                        store.patch(row["id"], status=status, error=error)
                        keyboard = None
                        if retryable:
                            keyboard = InlineKeyboardMarkup(
                                inline_keyboard=[
                                    [
                                        InlineKeyboardButton(
                                            text="🔄 Повторить подготовку", callback_data=f"retry:{row['id']}"
                                        )
                                    ]
                                ]
                            )
                        with contextlib.suppress(Exception):
                            await bot.send_message(row["chat_id"], error, reply_markup=keyboard)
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
        for task in (polling, work, beat, *timers.values()):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        (settings.data_dir / "heartbeat").unlink(missing_ok=True)
        await bot.session.close()
