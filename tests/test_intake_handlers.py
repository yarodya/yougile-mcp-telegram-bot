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
    )


async def test_telegram_ack_failure_cannot_strand_context_after_image(handlers, store):
    callbacks, _ = handlers
    rid = store.add(42, 42, 10)
    store.patch(rid, status="awaiting_context")
    message = incoming(11)
    message.answer.side_effect = ConnectionError("Telegram unavailable")
    await callbacks["intake"](message)
    assert store.get(rid)["status"] == "queued"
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


async def test_photo_after_preview_requeues_original_context_and_invalidates_old_button(handlers, store):
    import io

    from PIL import Image

    callbacks, bot = handlers
    rid = store.add(42, 42, 10, "Original context")
    store.save_proposal(rid, {"title": "Old"}, "rules")
    token = store.get(rid)["proposal_token"]
    data = io.BytesIO()
    Image.new("RGB", (20, 20), "red").save(data, format="PNG")

    async def download(_file, *, destination):
        assert store.get(rid)["status"] == "receiving_image"
        assert not store.claim(rid, 42, "proposed", "checking", token=token)
        destination.write(data.getvalue())

    bot.download.side_effect = download
    await callbacks["image_intake"](incoming(11, photo=True))
    row = store.get(rid)
    assert row["status"] == "queued" and row["transcript"] == "Original context"
    assert len(store.images(rid)) == 1
    assert not store.claim(rid, 42, "proposed", "checking", token=token)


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
    assert row["status"] == "queued"
    assert row["transcript"] == "Не работает VPN\nУточнение: Источник — Родион"
    assert store.images(rid) == ["preview"]


async def test_forward_batch(handlers, store, monkeypatch):
    """Текст, подписи и оригиналы попадают в одну очередь после паузы."""
    import asyncio
    import io

    from PIL import Image

    monkeypatch.setattr(bot_module, "FORWARD_DELAY", 0.04)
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
    (row,) = store.pending()
    assert row["transcript"] == "1\n2\n3\n4"
    assert [p.read_bytes() for p in store.originals(row["id"])] == originals
    assert len(originals) == 2


async def test_retry_after_quota_is_owner_only_and_once(handlers, store):
    """Повтор не теряет фото и не затрагивает обращения в неопределённом состоянии."""
    callbacks, _ = handlers
    rid = store.add(42, 42, 1, "Текст")
    store.add_image(rid, 1, "photo")
    store.patch(rid, status="planning_retryable", error="лимит")
    message = incoming()
    message.edit_reply_markup = AsyncMock()
    callback = SimpleNamespace(
        data=f"retry:{rid}", message=message, from_user=SimpleNamespace(id=43), answer=AsyncMock()
    )
    await callbacks["retry"](callback)
    assert not store.pending()
    callback.from_user = message.from_user
    await callbacks["retry"](callback)
    await callbacks["retry"](callback)
    (queued,) = store.pending()
    assert queued["error"] is None and queued["transcript"] == "Текст" and store.images(rid) == ["photo"]
    message.edit_reply_markup.assert_awaited_once()
    store.patch(rid, status="uncertain")
    await callbacks["retry"](callback)
    assert not store.pending()


async def test_failed_voice_preserves_batch(handlers, store, settings):
    settings.audio_transcription_enabled = False
    callbacks, _ = handlers
    first = incoming(1)
    first.forward_origin = object()
    await callbacks["intake"](first)
    rid = store.latest(42, 42, "collecting")["id"]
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
    (row,) = store.pending()
    assert row["transcript"] == first.text + "\nУточнение: Речь"
    assert store.images(row["id"]) == ["preview"]


async def test_late_image_names_partial_card_before_confirmation(handlers, store, settings, monkeypatch):
    from contextlib import asynccontextmanager

    callbacks, _ = handlers
    rid = store.add(42, 42, 1)
    settings.allowed_telegram_ids = "42"
    store.patch(rid, status="awaiting_context", target_task="B")
    msg = incoming(1)
    msg.model_copy = lambda **kwargs: msg
    cb = SimpleNamespace(data=f"attach:{rid}", from_user=msg.from_user, message=msg, answer=AsyncMock())
    api = AsyncMock()
    api.task.return_value = dict(id="B", project_id="project", title="Вторая карточка", task_key="EX-2")

    @asynccontextmanager
    async def connect(_):
        yield api

    monkeypatch.setattr(bot_module, "connection", connect)
    await callbacks["attach"](cb)
    text = msg.answer.await_args.args[0]
    assert "Вторая карточка" in text and "#EX-2" in text and "комментарием" in text
    assert store.get(rid)["status"] == "proposed"
    api.image_comment.assert_not_awaited()
