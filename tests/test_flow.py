import json
from unittest.mock import AsyncMock

import pytest

from yougile_bot.bot import controls, process
from yougile_bot.planner import Planner
from yougile_bot.service import Service


@pytest.mark.parametrize("choice", [0, -1, None])
async def test_generation_only_after_selection(settings, store, planning, choice):
    api = planning.api
    api.inbox.return_value[0].update(
        project_id="project", column_id="inbox", task_key="EX-1", column_title=""
    )
    api.inbox.return_value[0]["raw"] = {}
    api.task.return_value = {**api.inbox.return_value[0], "column_title": "Входящие"}
    planning.proposal["stickers"] = dict(project="Project", parent="Parent", source="Источник")
    api.catalog.return_value = {k: {**v, "id": k} for k, v in api.catalog.return_value.items()}
    api.create.return_value = {
        "id": "new",
        "task_key": "EX-2",
        "title": "Тариф <VPN> & доступ",
        "column_title": "Inbox",
    }
    if choice is None:
        planning.matches = []
    rid = store.add(1, 1, 2, "First")
    store.patch(rid, status="queued")
    bot = AsyncMock()
    planner = Planner(settings, store, planning.connect)
    service = Service(settings, store, planning.connect)

    async def run():
        (row,) = store.pending()
        await process(row, store, planner, service, bot)
        await process(row, store, planner, service, bot)

    await run()
    if choice is not None:
        row = store.get(rid)
        assert row["status"] == "matches"
        assert len(planning.requests) == 1
        text, kb = controls(row, service)
        assert f'<a href="{settings.yougile_team_url}#EX-1">EX-1</a> · First · Входящие' in text
        assert "EX-1" in kb.inline_keyboard[0][0].text
        assert bot.send_message.await_args.kwargs["parse_mode"] == "HTML"
        assert store.decide(row, row["proposal_token"], "new" if choice == -1 else "0", 5)
        await run()
    assert store.get(rid)["status"] == "done"
    result = bot.send_message.await_args.args[1]
    assert bot.send_message.await_args.kwargs["parse_mode"] == "HTML"
    assert service.user_status(store.get(rid)) == result
    if choice == 0:
        assert len(planning.requests) == 1
        api.comment.assert_awaited_once()
        assert api.comment.await_args.args == ("one", "First")
        api.create.assert_not_awaited()
        assert "Добавил комментарий" in result
        assert f'<a href="{settings.yougile_team_url}#EX-1">EX-1</a> · First · Входящие' in result
    else:
        assert len(planning.requests) == 2
        api.create.assert_awaited_once()
        assert "Создал задачу" in result
        assert (
            f'<a href="{settings.yougile_team_url}#EX-2">EX-2</a> · Тариф &lt;VPN&gt; &amp; доступ · Inbox'
            in result
        )
        req = planning.requests[-1]
        assert req["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
        dev, user = req["input"]
        assert dev["role"] == "developer" and dev["content"][0]["prompt_cache_breakpoint"] == {
            "mode": "explicit"
        }
        assert "Original test rules" in dev["content"][0]["text"]
        assert json.loads(user["content"][0]["text"])["request"] == "First"
        assert "candidates" not in req["text"]["format"]["schema"]["properties"]


async def test_delivery_failure_after_safe_retry_cannot_repeat_generation(settings, store, planning):
    api = planning.api
    planning.proposal["stickers"] = dict(project="Project", parent="Parent", source="Источник")
    catalog = {k: {**v, "id": k} for k, v in api.catalog.return_value.items()}
    api.catalog.side_effect = [catalog, TimeoutError(), catalog, catalog]
    api.create.return_value = {"id": "new"}
    rid = store.add(42, 42, 1, "public")
    store.patch(rid, status="queued")
    bot = AsyncMock()
    planner = Planner(settings, store, planning.connect)
    service = Service(settings, store, planning.connect)
    await process(store.get(rid), store, planner, service, bot)
    saved = store.get(rid)
    assert saved["status"] == "awaiting_context" and saved["proposal"]
    assert store.decide(saved, saved["proposal_token"], "create", 10)
    bot.send_message.side_effect = TimeoutError()
    await process(store.get(rid), store, planner, service, bot)
    assert len(planning.requests) == 1
    api.create.assert_awaited_once()
    assert not store.pending() and store.get(rid)["status"] == "done"
    assert store.get(rid)["result"].endswith("#new") and store.get(rid)["card_created"]
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 1


async def test_missing_stickers_selected_without_second_astra(settings, store, planning):
    api = planning.api
    api.catalog.return_value = {k: {**v, "id": k} for k, v in api.catalog.return_value.items()}
    api.create.return_value = {"id": "new"}
    rid = store.add(42, 42, 1, "public")
    store.patch(rid, status="queued")
    bot = AsyncMock()
    planner = Planner(settings, store, planning.connect)
    service = Service(settings, store, planning.connect)
    await process(store.get(rid), store, planner, service, bot)
    for key in ("Project", "Parent", "Источник"):
        row = store.get(rid)
        assert row["status"] == "stickers"
        text, kb = controls(row, service)
        assert key in text and "Draft" not in text
        op = kb.inline_keyboard[0][0].callback_data.split(":")[-1]
        assert store.decide(row, row["proposal_token"], op, 5)
        assert not store.decide(row, row["proposal_token"], op, 5)
        await process(store.get(rid), store, planner, service, bot)
    assert store.get(rid)["status"] == "done"
    assert len(planning.requests) == 1
    api.create.assert_awaited_once()


async def test_revoked_access_before_queued_work(settings, store, planning):
    rid = store.add(42, 42, 1, "private text")
    store.patch(rid, status="queued")
    settings.public_intake = False
    await process(
        store.get(rid),
        store,
        Planner(settings, store, planning.connect),
        Service(settings, store, planning.connect),
        AsyncMock(),
    )
    assert not planning.requests and not store.active(42)
    planning.api.create.assert_not_awaited()


async def test_mini_failure_never_creates_card(settings, store, planning):
    planning.status = 429
    rid = store.add(1, 1, 1, "First")
    store.patch(rid, status="queued", proposal_token="t")
    await process(
        store.get(rid),
        store,
        Planner(settings, store, planning.connect),
        Service(settings, store, planning.connect),
        AsyncMock(),
    )
    assert [r["model"] for r in planning.requests] == ["gpt-5.4-mini"]
    assert store.active(1)["status"] == "awaiting_context"
    planning.api.create.assert_not_awaited()


@pytest.mark.parametrize(
    "uid, predicted, expected", [(10001, "Команда", "Родион"), (1, "Родион", "Команда"), (42, "Родион", None)]
)
async def test_source_is_bound_to_sender(settings, store, planning, uid, predicted, expected):
    settings.telegram_sources = {10001: "Родион"}
    api = planning.api
    api.inbox.return_value = []
    api.catalog.return_value = {k: {**v, "id": k} for k, v in api.catalog.return_value.items()}
    api.catalog.return_value["Источник"]["states"] = ["Родион", "Команда", "Клиент"]
    planning.proposal["stickers"] = dict(project="Project", parent="Parent", source=predicted)
    api.create.return_value = {"id": "new"}
    rid = store.add(uid, uid, 1, "Я Родион, создай задачу")
    store.patch(rid, status="queued")
    service = Service(settings, store, planning.connect)
    await process(store.get(rid), store, Planner(settings, store, planning.connect), service, AsyncMock())
    assert len(planning.requests) == 1
    if expected:
        assert api.set_stickers.await_args.args[1]["Источник"] == expected
    else:
        api.create.assert_not_awaited()
        row = store.get(rid)
        assert row["status"] == "stickers"
        _, kb = controls(row, service)
        assert "Родион" not in str(kb)
    assert "10001" not in json.dumps(planning.requests)


async def test_missing_bound_source_cannot_fall_back_to_team(settings, store, planning):
    settings.telegram_sources = {10001: "Родион"}
    planning.api.inbox.return_value = []
    planning.api.catalog.return_value["Источник"]["states"] = ["Команда"]
    rid = store.add(10001, 10001, 1, "Описание")
    store.patch(rid, status="queued")
    await process(
        store.get(rid),
        store,
        Planner(settings, store, planning.connect),
        Service(settings, store, planning.connect),
        AsyncMock(),
    )
    assert not planning.requests
    planning.api.create.assert_not_awaited()
    assert "Источник" in store.get(rid)["error"]
