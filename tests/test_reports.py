from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from yougile_bot.reports import MSK, deliver, due_day, report
from yougile_bot.usage import measure


def test_moscow_boundary():
    now = datetime(2027, 1, 1, 0, 4, tzinfo=MSK)
    assert due_day(now) == date(2026, 12, 30)
    assert due_day(now + timedelta(minutes=1)) == date(2026, 12, 31)


async def test_delivery_is_per_recipient_and_restart_safe(store, settings):
    settings.report_admin_ids = "2,10001"
    settings.allowed_telegram_ids = "99"
    assert settings.report_recipients == {2, 10001}
    day = date(2026, 12, 21)
    with store.connect() as db:
        db.execute("UPDATE reporting_since SET started=0")
    bot = AsyncMock()

    async def send(uid, text, **kwargs):
        if uid == 2:
            raise RuntimeError("blocked")
        assert "2026-12-21" in text and "Задач создано: 0" in text

    bot.send_message.side_effect = send
    await deliver(bot, store, settings, day)
    assert bot.send_message.await_count == 2
    bot.send_message.side_effect = None
    await deliver(bot, type(store)(store.path), settings, day)
    assert bot.send_message.await_count == 3 and bot.send_message.await_args.args[0] == 2


def test_only_this_moscow_day_and_no_private_content(store, monkeypatch):
    rid = store.add(5, 5, 1, "SECRET")
    start = datetime(2026, 12, 21, tzinfo=MSK)
    for offset in (-1, 0, 86399, 86400):
        monkeypatch.setattr("time.time", lambda offset=offset: start.timestamp() + offset)
        with measure(store, rid, "draft", "gpt-6.3-astra") as call:
            call.usage = NS(
                input_tokens=1000,
                output_tokens=100,
                input_tokens_details=NS(cached_tokens=500, cache_write_tokens=100),
            )
    store.patch(rid, card_created=start.timestamp())
    text = report(store, start.date())
    assert "SECRET" not in text and "Задач создано: 1" in text
    assert "$0.0168" in text and "50%" in text


async def test_scheduler_retries_only_failed_recipient(store, settings, monkeypatch):
    import asyncio

    import pytest

    from yougile_bot import reports

    now = datetime(2026, 12, 21, 0, 5, tzinfo=MSK)
    with store.connect() as db:
        db.execute("UPDATE reporting_since SET started=?", (now.timestamp() - 86400,))
    settings.report_admin_ids = "2"
    bot = AsyncMock()
    bot.send_message.side_effect = [ConnectionError(), None, None]
    delays = []

    async def sleep(seconds):
        delays.append(seconds)
        if len(delays) >= 2 or seconds >= 86400:
            raise asyncio.CancelledError

    monkeypatch.setattr(
        reports, "datetime", type("Clock", (datetime,), {"now": staticmethod(lambda tz: now)})
    )
    monkeypatch.setattr(reports.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await reports.daily(bot, store, settings)
    assert [call.args[0] for call in bot.send_message.await_args_list] == [2, 10001, 2]
    assert delays == [60, 86400]


async def test_long_breakdown_is_delivered_as_one_private_file(store, settings):
    day = date(2026, 12, 21)
    with store.connect() as db:
        for i in range(350):
            db.execute(
                """INSERT INTO requests(id,user_id,chat_id,message_id,status,created,updated,card_created)
                VALUES(?,?,?,1,'done',0,0,?)""",
                (str(i), i, i, datetime.combine(day, datetime.min.time(), MSK).timestamp()),
            )
    bot = AsyncMock()
    await deliver(bot, store, settings, day)
    bot.send_document.assert_awaited_once()
    assert "199 · " in bot.send_document.await_args.args[1].data.decode()


def test_unknown_charge_and_first_day_are_explicit(store):
    started = datetime(2026, 12, 20, 15, 2, tzinfo=MSK)
    rid = store.add(1, 1, 1)
    with store.connect() as db:
        db.execute("UPDATE reporting_since SET started=?", (started.timestamp(),))
        db.execute(
            "INSERT INTO usage_events(request_id,at,stage,model,outcome) VALUES(?,?,'draft','unknown','failed')",
            (rid, started.timestamp()),
        )
    text = report(store, started.date())
    assert "Учёт с 15:02" in text and "без оценки: 1" in text
    assert "На одну задачу" not in text


def test_day_before_tracking_has_no_estimated_zero(store):
    started = datetime(2026, 12, 22, 15, 16, tzinfo=MSK)
    with store.connect() as db:
        db.execute("UPDATE reporting_since SET started=?", (started.timestamp(),))
    text = report(store, date(2026, 12, 21), label="Вчера")
    assert "Нет данных" in text and "$0" not in text
