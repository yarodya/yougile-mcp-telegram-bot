"""Moscow calendar reports, built from the local journal only."""

import asyncio
import logging
from collections import defaultdict
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from aiogram.types import BufferedInputFile

MSK = ZoneInfo("Europe/Moscow")
SEND_AT = time(0, 5)
log = logging.getLogger(__name__)


def due_day(now):
    local = now.astimezone(MSK)
    return local.date() - timedelta(days=1 if local.time() >= SEND_AT else 2)


def money(nano):
    return f"${nano / 1_000_000_000:.6f}".rstrip("0").rstrip(".")


def report(store, day, *, label="YouGile"):
    start = datetime.combine(day, time.min, MSK)
    bounds = (start.timestamp(), (start + timedelta(days=1)).timestamp())
    with store.connect() as db:
        since = datetime.fromtimestamp(db.execute("SELECT started FROM reporting_since").fetchone()[0], MSK)
        rows = db.execute(
            """SELECT r.user_id,u.username,e.model,e.stage,count(*) calls,
            sum(e.cost_nano) spent,count(*)-count(e.cost_nano) unknown,
            sum(e.inputs) inputs,sum(e.outputs) outputs,sum(e.cached) cached,sum(e.writes) writes
            FROM usage_events e JOIN requests r ON r.id=e.request_id LEFT JOIN users u ON u.id=r.user_id
            WHERE e.at>=? AND e.at<? GROUP BY r.user_id,e.model,e.stage""",
            bounds,
        ).fetchall()
        created = db.execute(
            """SELECT r.user_id,u.username,count(*) cards FROM requests r
            LEFT JOIN users u ON u.id=r.user_id WHERE card_created>=? AND card_created<? GROUP BY r.user_id""",
            bounds,
        ).fetchall()
    models = defaultdict(lambda: [0, 0])
    users = defaultdict(lambda: [0, 0])
    total = unknown = inputs = outputs = cached = writes = draft_inputs = cards = 0

    def name(row):
        return f"@{row['username']} ({row['user_id']})" if row["username"] else str(row["user_id"])

    for r in rows:
        spent = r["spent"] or 0
        total += spent
        unknown += r["unknown"]
        inputs += r["inputs"] or 0
        outputs += r["outputs"] or 0
        models[r["model"]][0] += spent
        models[r["model"]][1] += r["calls"]
        users[name(r)][0] += spent
        if r["model"].startswith("gpt-6.3-astra"):
            draft_inputs += r["inputs"] or 0
            cached += r["cached"] or 0
            writes += r["writes"] or 0
    for r in created:
        cards += r["cards"]
        users[name(r)][1] += r["cards"]
    heading = f"📊 {label} · {day} МСК"
    if day < since.date() and not rows and not created:
        return f"{heading}\nНет данных. Учёт начался {since:%d.%m.%Y в %H:%M} МСК."
    lines = [heading, f"Расход по тарифам: {money(total)}"]
    if since.date() == day:
        lines.append(f"Неполный день. Учёт с {since:%H:%M} МСК.")
    if unknown:
        lines.append(f"⚠️ Вызовов без оценки: {unknown}. Итог неполный.")
    lines.extend(f"{model} · {calls} выз. · {money(cost)}" for model, (cost, calls) in sorted(models.items()))
    lines.extend([f"Вход: {inputs} · Выход: {outputs}", f"Задач создано: {cards}"])
    if cards and not unknown:
        lines.append(f"На одну задачу: {money(total / cards)}")
    if draft_inputs:
        lines.append(f"Кэш Astra: прочитано {cached} ({cached / draft_inputs:.0%}), записано {writes}")
    if users:
        lines.append("По пользователям")
        ordered = sorted(users.items(), key=lambda item: -item[1][0])
        lines.extend(f"{user} · {money(cost)} · задач {count}" for user, (cost, count) in ordered)

    return "\n".join(lines)


def attachment(text, day):
    return BufferedInputFile(text.encode(), filename=f"yougile-cost-{day}.txt")


async def deliver(bot, store, settings, day):
    text = report(store, day)
    failed = False
    for uid in sorted(settings.report_recipients):
        key = (day.isoformat(), uid)
        with store.connect() as db:
            if not db.execute("INSERT OR IGNORE INTO reports VALUES(?,?,'sending')", key).rowcount:
                continue
        try:
            if len(text) > 4000:
                await bot.send_document(uid, attachment(text, day))
            else:
                await bot.send_message(uid, text)
        except Exception as exc:
            failed = True
            log.warning("Report delivery failed date=%s recipient=%s type=%s", day, uid, type(exc).__name__)
            with store.connect() as db:
                db.execute("DELETE FROM reports WHERE day=? AND recipient=?", key)
        else:
            with store.connect() as db:
                db.execute("UPDATE reports SET status='sent' WHERE day=? AND recipient=?", key)

    return not failed


async def daily(bot, store, settings):
    with store.connect() as db:
        db.execute("DELETE FROM reports WHERE status='sending'")
        since = db.execute("SELECT started FROM reporting_since").fetchone()[0]
    while True:
        now = datetime.now(MSK)
        day = due_day(now)
        if day >= datetime.fromtimestamp(since, MSK).date():
            for delay in (60, 300, 1800, None):
                if await deliver(bot, store, settings, day) or delay is None:
                    break
                await asyncio.sleep(delay)
        next_run = datetime.combine(day + timedelta(days=2), SEND_AT, MSK)
        await asyncio.sleep(max(0, (next_run - datetime.now(MSK)).total_seconds()))
