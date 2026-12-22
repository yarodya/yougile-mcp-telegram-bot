from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from yougile_bot import bot as bot_module


@pytest.fixture
async def handlers(settings, store, monkeypatch):
    class SetupComplete(Exception):
        pass

    bot = SimpleNamespace(
        get_me=AsyncMock(side_effect=SetupComplete),
        session=SimpleNamespace(close=AsyncMock()),
        download=AsyncMock(),
    )
    routers = []
    monkeypatch.setattr(bot_module, "Bot", lambda *_: bot)
    monkeypatch.setattr(bot_module, "Store", lambda *_: store)
    monkeypatch.setattr(bot_module, "Dispatcher", lambda: SimpleNamespace(include_router=routers.append))
    with pytest.raises(SetupComplete):
        await bot_module.run(settings)
    return {
        h.callback.__name__: h.callback
        for h in routers[0].message.handlers + routers[0].callback_query.handlers
    }, bot


def incoming(mid=1, *, photo=False):
    user = SimpleNamespace(id=42, username="test", first_name="Test", last_name=None, language_code="ru")
    return SimpleNamespace(
        from_user=user,
        chat=SimpleNamespace(id=42, type="private"),
        message_id=mid,
        text=None if photo else "Контекст проблемы",
        caption=None,
        photo=[SimpleNamespace(file_size=100)] if photo else [],
        document=None,
        content_type="photo" if photo else "text",
        forward_origin=None,
        answer=AsyncMock(),
        edit_reply_markup=AsyncMock(),
    )


async def test_telegram_ack_failure_cannot_strand_context_after_image(handlers, store):
    callbacks, _ = handlers
    rid = store.add(42, 42, 10)
    store.patch(rid, status="awaiting_context")
    message = incoming(11)
    message.answer.side_effect = ConnectionError("Telegram unavailable")
    await callbacks["intake"](message)
    assert store.get(rid)["status"] == "awaiting_context"
    assert store.get(rid)["transcript"] == message.text


async def test_image_download_failure_has_safe_stage_diagnostics(handlers, store, caplog):
    callbacks, bot = handlers
    bot.download.side_effect = TimeoutError("sensitive-download-url")
    await callbacks["image_intake"](incoming(photo=True))
    assert "download" in caplog.text and "TimeoutError" in caplog.text
    assert "id=" in caplog.text
    assert "sensitive-download-url" not in caplog.text


async def test_image_storage_failure_has_safe_stage_diagnostics(handlers, store, caplog, monkeypatch):
    import io

    from PIL import Image

    callbacks, bot = handlers
    data = io.BytesIO()
    Image.new("RGB", (20, 20), "red").save(data, format="PNG")

    async def download(_file, *, destination):
        destination.write(data.getvalue())

    def broken_save(*_, **_kwargs):
        raise OSError(28, "private-path")

    bot.download.side_effect = download
    monkeypatch.setattr(store, "finish_image", broken_save)
    await callbacks["image_intake"](incoming(photo=True))
    assert "save_attachment" in caplog.text and "OSError" in caplog.text
    assert "errno=28" in caplog.text and "private-path" not in caplog.text


async def test_photo_after_matches_keeps_original_context_and_invalidates_old_button(handlers, store):
    import io

    from PIL import Image

    callbacks, bot = handlers
    rid = store.add(42, 42, 10, "Original context")
    store.patch(rid, status="matches", proposal_token="old", evidence="{}")
    token = store.get(rid)["proposal_token"]
    data = io.BytesIO()
    Image.new("RGB", (20, 20), "red").save(data, format="PNG")

    async def download(_file, *, destination):
        assert store.get(rid)["status"] == "receiving_image"
        assert not store.claim(rid, 42, "matches", "checking", token=token)
        destination.write(data.getvalue())

    bot.download.side_effect = download
    await callbacks["image_intake"](incoming(11, photo=True))
    row = store.get(rid)
    assert row["status"] == "awaiting_context" and row["transcript"] == "Original context"
    assert len(store.images(rid)) == 1
    assert not store.claim(rid, 42, "matches", "checking", token=token)


async def test_clarification_keeps_original_text_and_images(handlers, store):
    """При уточнении стикеров запрос и снимки остаются вместе."""
    callbacks, _ = handlers
    rid = store.add(42, 42, 10, "Не работает VPN")
    store.add_image(rid, 10, "preview")
    store.patch(rid, status="awaiting_context")
    message = incoming(11)
    message.text = "Источник — Родион"
    await callbacks["intake"](message)
    row = store.get(rid)
    assert row["status"] == "awaiting_context"
    assert row["transcript"] == "Не работает VPN\nИсточник — Родион"
    assert store.images(rid) == ["preview"]


async def test_forward_batch(handlers, store, monkeypatch):
    """Текст, подписи и оригиналы попадают в одну очередь после паузы."""
    import asyncio
    import io

    from PIL import Image

    callbacks, bot = handlers
    originals = []

    async def download(_file, *, destination):
        data = io.BytesIO()
        Image.new("RGB", (1800, 10), (len(originals), 0, 0)).save(data, "PNG")
        originals.append(data.getvalue())
        destination.write(originals[-1])

    bot.download.side_effect = download
    for mid in (1, 2, 3, 4, 4):
        photo = mid in (2, 3)
        msg = incoming(mid, photo=photo)
        msg.forward_origin = object()
        if photo:
            msg.caption = str(mid)
        else:
            msg.text = str(mid)
        await callbacks["image_intake" if photo else "intake"](msg)
        assert not store.pending()
    await asyncio.sleep(0.08)
    assert not store.pending()
    row = store.active(42)
    assert row["transcript"] == "1\n2\n3\n4"
    assert [p.read_bytes() for p in store.originals(row["id"])] == originals
    assert len(originals) == 2


async def test_owner_only_and_once(handlers, store):
    callbacks, _ = handlers
    msg = incoming()
    await callbacks["intake"](msg)
    cb = click(msg)
    cb.from_user = SimpleNamespace(id=43)
    await callbacks["action"](cb)
    assert not store.pending()
    cb.from_user = msg.from_user
    await callbacks["action"](cb)
    await callbacks["action"](cb)
    (row,) = store.pending()
    store.patch(row["id"], status="uncertain")
    await callbacks["action"](cb)
    assert not store.pending()


async def test_failed_voice_preserves_batch(handlers, store, settings):
    settings.audio_transcription_enabled = False
    callbacks, _ = handlers
    first = incoming(1)
    first.forward_origin = object()
    await callbacks["intake"](first)
    rid = store.active(42)["id"]
    store.add_image(rid, 10, "preview")
    msg = incoming(2)
    msg.forward_origin = object()
    msg.text = None
    msg.voice = SimpleNamespace(file_size=10)
    await callbacks["intake"](msg)
    assert store.get(rid)["status"] == "awaiting_context"
    last = incoming(3)
    last.text = "Речь"
    await callbacks["intake"](last)
    assert not store.pending()
    row = store.active(42)
    assert row["transcript"] == first.text + "\nРечь"
    assert store.images(row["id"]) == ["preview"]


async def test_late_image_names_partial_card_before_confirmation(handlers, store, settings):
    callbacks, _ = handlers
    rid = store.add(42, 42, 1)
    settings.allowed_telegram_ids = "42"
    store.patch(rid, status="awaiting_context", target_task="B", proposal_token="t")
    msg = incoming(1)
    await callbacks["status"](msg)
    assert "#B" in msg.answer.await_args.args[0] and "комментарием" in msg.answer.await_args.args[0]
    assert not store.pending()
    await callbacks["action"](click(msg))
    assert store.pending()[0]["target_task"] == "B"


def click(msg, index=0):
    keyboard = msg.answer.await_args.kwargs["reply_markup"]
    return SimpleNamespace(
        message=msg,
        from_user=msg.from_user,
        answer=AsyncMock(),
        data=keyboard.inline_keyboard[index][0].callback_data,
    )


async def test_single_open_intake_stale_click_cancel_and_two_owners(handlers, store):
    callbacks, _ = handlers
    first = incoming()
    await callbacks["intake"](first)
    stale = click(first)
    second = incoming(2)
    second.text = "ещё детали"
    await callbacks["intake"](second)
    await callbacks["intake"](second)
    other = incoming()
    other.from_user.id = other.chat.id = 43
    await callbacks["intake"](other)
    await callbacks["action"](stale)
    assert not store.pending()
    assert store.active(42)["transcript"] == first.text + "\n" + second.text
    assert store.active(43)["transcript"] == first.text
    await callbacks["action"](click(second, -1))
    assert store.active(42) is None
    third = incoming(3)
    await callbacks["intake"](third)
    confirm = click(third)
    await callbacks["action"](confirm)
    await callbacks["action"](confirm)
    await callbacks["intake"](incoming(4))
    (row,) = store.pending()
    assert row["transcript"] == first.text
    assert row["id"] != store.active(43)["id"]


async def test_cost_command_is_for_report_admins_only_in_private(handlers, settings):
    callbacks, _ = handlers
    settings.allowed_telegram_ids = "42"
    msg = incoming()
    await callbacks["cost"](msg)
    msg.answer.assert_not_awaited()
    settings.report_admin_ids = "42"
    msg.chat.type = "group"
    await callbacks["cost"](msg)
    msg.answer.assert_not_awaited()
    msg.chat.type = "private"
    await callbacks["cost"](msg)
    assert "МСК" in msg.answer.await_args.args[0]


async def test_voice_no_echo_or_generation(handlers, store, monkeypatch):
    callbacks, _ = handlers
    monkeypatch.setattr(bot_module, "transcribe", AsyncMock(return_value="voice secret"))
    await callbacks["intake"](incoming(1))
    voice = incoming(2)
    voice.text = None
    voice.voice = SimpleNamespace(file_size=20)
    voice.caption = "caption"
    await callbacks["intake"](voice)
    assert store.active(42)["transcript"] == "Контекст проблемы\ncaption\nvoice secret"
    assert "secret" not in str(voice.answer.await_args_list)
    assert not store.pending()


@pytest.mark.parametrize("photo", [True, False])
async def test_status_warns_about_interrupted_input(handlers, store, photo):
    callbacks, _ = handlers
    await callbacks["intake"](incoming())
    rid = store.active(42)["id"]
    store.accept_message(
        incoming(2, photo=photo), existing_id=rid, status="receiving_image" if photo else "receiving_context"
    )
    store.recover()
    status = incoming(3)
    await callbacks["status"](status)
    assert "ещё раз" in status.answer.await_args.args[0]
    assert store.active(42)["transcript"] == "Контекст проблемы"


async def test_status_preserves_links_while_collecting(handlers, store):
    callbacks, _ = handlers
    old = store.add(42, 42, 1)
    store.patch(
        old,
        status="done",
        choice=-1,
        proposal='{"title":"Title"}',
        result="https://yougile.com/team/x/#EX-1",
        target_task="a",
    )
    await callbacks["intake"](incoming(2))
    msg = incoming(3)
    await callbacks["status"](msg)
    assert ">EX-1</a> · Title" in msg.answer.await_args_list[0].args[0]
    assert msg.answer.await_args_list[0].kwargs["parse_mode"] == "HTML"
    assert click(msg).data.endswith(":create")


async def test_refresh_keyboard_on_same_message(handlers):
    callbacks, bot = handlers
    first = incoming(1)
    first.answer.return_value.message_id = 51
    await callbacks["intake"](first)
    second = incoming(2)
    second.bot = bot
    bot.edit_message_text = AsyncMock()
    await callbacks["intake"](second)
    second.answer.assert_not_awaited()
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 51


@pytest.mark.parametrize("restart", [False, True])
async def test_late_clarification_requires_owner_choice(handlers, store, restart):
    from PIL import Image

    from yougile_bot.store import Store

    callbacks, bot = handlers

    async def download(_file, *, destination):
        Image.new("RGB", (16, 16), "red").save(destination, "PNG")

    bot.download.side_effect = download
    first = incoming(1, photo=True)
    first.caption = "Модули и опросник"
    await callbacks["image_intake"](first)
    original = store.active(42)
    stale = click(first)
    msg = incoming(2)
    msg.text = "Платёжки партнёра"
    await callbacks["intake"](msg)
    assert click(msg).data.endswith(":combine")
    assert click(msg, 1).data.endswith(":restart")
    await callbacks["action"](stale)
    assert not store.pending()
    extra = incoming(3, photo=True)
    extra.caption = "Кассы"
    await callbacks["image_intake"](extra)
    await callbacks["action"](click(msg, 1))
    assert store.active(42)["id"] == original["id"]
    Store(store.path).recover()
    status = incoming(4)
    await callbacks["status"](status)
    decision = click(status, int(restart))
    decision.from_user = SimpleNamespace(id=43)
    await callbacks["action"](decision)
    assert store.active(42)["id"] == original["id"]
    decision.from_user = status.from_user
    await callbacks["action"](decision)
    await callbacks["action"](decision)
    row = store.active(42)
    assert (row["id"] != original["id"]) is restart
    assert row["transcript"] == ("" if restart else first.caption + "\n") + msg.text + "\n" + extra.caption
    assert [p.name for p in store.originals(row["id"])] == (
        ["3.original"] if restart else ["1.original", "3.original"]
    )
    assert all(p.exists() for p in store.originals(row["id"]))
    assert not store.pending()
    if restart:
        assert store.get(original["id"])["status"] == "cancelled"
    assert click(status).data.endswith(":create")
    await callbacks["action"](click(status))
    assert [r["id"] for r in store.pending()] == [row["id"]]


async def test_explicit_more_and_same_album_do_not_prompt_again(handlers, store):
    from PIL import Image

    callbacks, bot = handlers

    async def download(_file, *, destination):
        Image.new("RGB", (16, 16), "red").save(destination, "PNG")

    bot.download.side_effect = download
    for mid in (1, 2):
        msg = incoming(mid, photo=True)
        msg.media_group_id = "album"
        msg.caption = "Описание" if mid == 1 else None
        await callbacks["image_intake"](msg)
        assert click(msg).data.endswith(":create")
    await callbacks["action"](click(msg, 1))
    extra = incoming(3)
    await callbacks["intake"](extra)
    assert click(extra).data.endswith(":create")
    assert len(store.images(store.active(42)["id"])) == 2


async def test_restart_from_voice_discards_old_text_and_postpones_creation(handlers, store, monkeypatch):
    callbacks, _ = handlers
    monkeypatch.setattr(bot_module, "transcribe", AsyncMock(return_value="Новый голос"))
    first = incoming()
    await callbacks["intake"](first)
    voice = incoming(2)
    voice.text = None
    voice.voice = SimpleNamespace(file_size=200)
    voice.caption = "Дополнение"
    await callbacks["intake"](voice)
    selection = click(voice, 1)
    await callbacks["action"](selection)
    await callbacks["intake"](voice)
    assert store.active(42)["transcript"] == "Дополнение\nНовый голос"
    assert not store.pending()
    bot_module.transcribe.assert_awaited_once()


@pytest.mark.parametrize("photo", [False, True])
async def test_restart_after_voice_caption_with_leading_spaces(handlers, store, monkeypatch, photo):
    """Граница обращения сохраняется при добавлении текста или снимка с подписью."""
    from PIL import Image

    callbacks, bot = handlers
    monkeypatch.setattr(bot_module, "transcribe", AsyncMock(return_value="Голос"))

    async def download(_file, *, destination):
        Image.new("RGB", (16, 16), "red").save(destination, "PNG")

    bot.download.side_effect = download
    voice = incoming(1)
    voice.text = None
    voice.voice = SimpleNamespace(file_size=200)
    voice.caption = "  Старое"
    await callbacks["intake"](voice)
    original = store.active(42)

    message = incoming(2, photo=photo)
    if photo:
        message.caption = "Новый"
        await callbacks["image_intake"](message)
    else:
        message.text = "Новый"
        await callbacks["intake"](message)
    await callbacks["action"](click(message, 1))

    assert store.get(original["id"])["transcript"] == original["transcript"]
    assert store.active(42)["transcript"] == "Новый"
    assert len(store.images(store.active(42)["id"])) == int(photo)


async def test_restart_from_photo_alone_does_not_inherit_old_description(handlers, store):
    from PIL import Image

    callbacks, bot = handlers

    async def download(_file, *, destination):
        Image.new("RGB", (16, 16), "red").save(destination, "PNG")

    bot.download.side_effect = download
    await callbacks["intake"](incoming())
    photo = incoming(2, photo=True)
    await callbacks["image_intake"](photo)
    await callbacks["action"](click(photo, 1))
    row = store.active(42)
    assert not row["transcript"] and row["target_task"] is None
    assert len(store.images(row["id"])) == 1
    assert click(photo).data.endswith(":more")
    assert not store.pending()


@pytest.mark.parametrize("index", [0, 1, -1])
async def test_accepted_click_removes_keyboard_before_answer(handlers, store, index):
    callbacks, _ = handlers
    msg = incoming()
    await callbacks["intake"](msg)
    cb = click(msg, index)
    events = []

    async def remove(*, reply_markup):
        assert reply_markup is None
        events.append("remove")

    async def answer(*args):
        events.append("answer")

    msg.edit_reply_markup.side_effect = remove
    cb.answer.side_effect = answer
    await callbacks["action"](cb)
    assert events == ["remove", "answer"]
    await callbacks["action"](cb)
    assert events == ["remove", "answer", "answer"]
    assert len(store.pending()) == int(index == 0)
    if index == 1:
        keyboard = msg.answer.await_args.kwargs["reply_markup"]
        assert all(not b.callback_data.endswith(":more") for line in keyboard.inline_keyboard for b in line)


async def test_keyboard_failure_does_not_repeat_action(handlers, store):
    callbacks, _ = handlers
    msg = incoming()
    await callbacks["intake"](msg)
    cb = click(msg)
    msg.edit_reply_markup.side_effect = TimeoutError()
    await callbacks["action"](cb)
    await callbacks["action"](cb)
    msg.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    assert len(store.pending()) == 1


@pytest.mark.parametrize("index", [0, 1])
async def test_context_choice_replaces_keyboard_even_if_ack_expires(handlers, index):
    callbacks, _ = handlers
    await callbacks["intake"](incoming())
    msg = incoming(2)
    await callbacks["intake"](msg)
    cb = click(msg, index)
    cb.answer.side_effect = TimeoutError()
    await callbacks["action"](cb)
    msg.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    assert click(msg).data.endswith(":create")


@pytest.mark.parametrize("recipient", [False, True])
async def test_start_mentions_reports_only_for_recipients(handlers, settings, recipient):
    callbacks, _ = handlers
    settings.report_admin_ids = "42" if recipient else ""
    msg = incoming()
    await callbacks["start"](msg)
    text = msg.answer.await_args.args[0]
    assert "/" not in text
    assert ("расходы OpenAI" in text) is recipient
    assert ("00:05 МСК" in text) is recipient
    assert "похожие задачи" not in text


@pytest.mark.parametrize("long_report", [False, True])
async def test_cost_two_moscow_days_before_daily_delivery(
    handlers, store, settings, monkeypatch, long_report
):
    from datetime import datetime

    from yougile_bot.reports import MSK

    now = datetime(2027, 1, 1, 0, 1, tzinfo=MSK)
    midnight = now.replace(minute=0).timestamp()
    monkeypatch.setattr(
        bot_module,
        "datetime",
        type("Clock", (datetime,), {"now": staticmethod(lambda tz: now.astimezone(tz))}),
    )
    with store.connect() as db:
        db.execute("UPDATE reporting_since SET started=?", (midnight - 172800,))
        for i in range(250 if long_report else 1):
            db.execute(
                """INSERT INTO requests(id,user_id,chat_id,message_id,status,created,updated,card_created)
                VALUES(?,?,?,1,'done',0,0,?)""",
                (str(i), i, i, midnight - 1),
            )
        for offset, amount in [(-86401, 9), (-1, 1), (0, 2)]:
            db.execute(
                """INSERT INTO usage_events(request_id,at,stage,model,outcome,cost_nano)
                VALUES('0',?,'draft','test','ok',?)""",
                (midnight + offset, amount * 10**9),
            )
    settings.report_admin_ids = "42"
    msg = incoming()
    msg.answer_document = AsyncMock()
    await handlers[0]["cost"](msg)
    if long_report:
        msg.answer.assert_not_awaited()
        msg.answer_document.assert_awaited_once()
        file = msg.answer_document.await_args.args[0]
        assert file.filename == "yougile-cost-2026-12-31_2027-01-01.txt"
        text = file.data.decode()
    else:
        msg.answer.assert_awaited_once()
        text = msg.answer.await_args.args[0]
    yesterday, today = text.split("Сегодня")
    assert "Вчера" in yesterday and "2026-12-31" in yesterday and "Расход по тарифам: $1" in yesterday
    assert "2027-01-01" in today and "Расход по тарифам: $2" in today
    assert "Задач создано: 0" in today and "$9" not in text


async def test_status_and_late_photo_respect_task_access(handlers, store, settings):
    callbacks, _ = handlers
    settings.allowed_telegram_ids = "42"
    service = bot_module.Service(settings, store)
    task = dict(id="A", task_key="EX-77", title="Сбой <VPN>", column_title="Code review")
    old = store.add(42, 42, 1)
    store.patch(
        old,
        status="done",
        choice=0,
        target_task="A",
        **service.task_fields(task, "Добавил комментарий к задаче"),
    )
    rid = store.add(42, 42, 2)
    store.patch(rid, status="awaiting_context", target_task="A", proposal_token="token")
    msg = incoming(3)
    await callbacks["status"](msg)
    assert msg.answer.await_count == 2
    for call in msg.answer.await_args_list:
        assert ">EX-77</a> · Сбой &lt;VPN&gt; · Code review" in call.args[0]
        assert call.kwargs["parse_mode"] == "HTML"
    settings.allowed_telegram_ids = ""
    msg = incoming(4)
    await callbacks["status"](msg)
    assert msg.answer.await_count == 2
    for call in msg.answer.await_args_list:
        assert "EX-77" not in call.args[0]
        assert "Сбой" not in call.args[0]
