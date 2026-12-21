import json

import pytest

from yougile_bot.errors import OperationError
from yougile_bot.planner import Planner


async def test_direct_api_contract(settings, store, planning):
    """Запрос содержит только данные для черновика, без полномочий на запись."""
    rid = store.add(1, 1, 1, "request")
    result, digest = await Planner(settings, store, planning.connect).plan(rid, "request")
    search, request = planning.requests
    assert search["model"] == "gpt-5.4-mini" and request["model"] == "gpt-6.3-astra"
    assert search["store"] is False and "tools" not in search
    assert "Original test rules" not in search["instructions"]
    assert "private" not in json.dumps(search)

    def tasks(body):
        return json.loads(body["input"][0]["content"][0]["text"])["tasks"]

    assert [t["number"] for t in tasks(search)] == [1, 2]
    assert [t["id"] for t in tasks(request)] == ["one"]
    assert request["store"] is False and "tools" not in request
    assert request["text"]["format"]["strict"] is True
    schema = request["text"]["format"]["schema"]
    fields = schema["$defs"]["AllowedCandidate"]["properties"]
    assert fields["task_id"]["enum"] == ["one"]
    assert "Original test rules" in request["instructions"]
    assert "private" not in json.dumps(request)
    assert result.stickers.project is None
    row = store.get(rid)
    assert row["rules_read_hash"] == row["rules_hash"] == digest
    assert json.loads(row["evidence"])["related"][0]["id"] == "two"
    planning.api.task.assert_awaited_once_with("two")


@pytest.mark.parametrize("ids", [["bad"], ["one", "one"], ["two"]])
async def test_rejects_invalid_candidates(settings, store, planning, ids):
    """Задачи из другого проекта и выдуманные или повторяющиеся совпадения не проходят."""
    rid = store.add(1, 1, 1, "request")
    planning.api.task.return_value["project_id"] = "other"
    planning.proposal["candidates"] = [dict(task_id=k, title="x", comment="x", reason="x") for k in ids]
    with pytest.raises(OperationError):
        await Planner(settings, store, planning.connect).plan(rid, "request")


async def test_api_quota(settings, store, planning):
    rid = store.add(1, 1, 1, "request")
    planning.status = 429
    with pytest.raises(OperationError) as caught:
        await Planner(settings, store, planning.connect).plan(rid, "request")
    assert caught.value.code == "api_quota"
    assert "private" not in str(caught.value)


async def test_rules_change_rejected(settings, store, planning):
    rid = store.add(1, 1, 1, "request")

    async def changed():
        (settings.rules_root / settings.rules_entry).write_text("Changed")
        return []

    planning.api.inbox.side_effect = changed
    with pytest.raises(ValueError, match="Rules changed"):
        await Planner(settings, store, planning.connect).plan(rid, "request")


def test_sticker_defaults_are_valid_catalog_states():
    """Учитываем регистр, не подставляем имя коллеги вместо доступного «Команда»."""
    from yougile_bot.models import Stickers

    stickers = Stickers(project="PANEL", parent="invalid", source=None)
    stickers.normalize(
        {
            "Project": {"states": ["npvpn", "panel"]},
            "Parent": {"states": ["Трафик", "Улучшения UX"]},
            "Источник": {"states": ["Родион", "Команда"]},
        }
    )
    assert stickers.values() == {"Project": "panel", "Parent": None, "Источник": None}


async def test_timeout_does_not_leave_a_proposal(settings, store, planning):
    """Таймаут не приводит к отправке в YouGile."""
    rid = store.add(1, 1, 1, "request")
    planning.api.inbox.side_effect = TimeoutError()
    with pytest.raises(OperationError) as caught:
        await Planner(settings, store, planning.connect).plan(rid, "request")
    assert caught.value.code == "planning_timeout"
    assert not store.get(rid)["proposal"]
    assert not planning.requests


def test_explicit_links_only():
    from yougile_bot.planner import related_ids

    task = {
        "id": "one",
        "task_key": "EX-1",
        "description": "EX-3 https://yougile.com/team/x/#EX-2",
        "raw": {"parentTaskIds": ["one", "EX-2", "third"]},
    }
    assert list(related_ids([task])) == ["EX-2", "third"]


@pytest.mark.parametrize("matches", [[0], [3], [1, 1]])
async def test_bad_search_stops_before_draft(settings, store, planning, matches):
    """Не передаём в Astra карточки вне списка или повторно."""
    planning.matches = matches
    rid = store.add(1, 1, 1, "request")
    with pytest.raises(OperationError):
        await Planner(settings, store, planning.connect).plan(rid, "request")
    assert len(planning.requests) == 1


async def test_empty_inbox_skips_search(settings, store, planning):
    planning.api.inbox.return_value = []
    rid = store.add(1, 1, 1, "request")
    await Planner(settings, store, planning.connect).plan(rid, "request")
    assert [r["model"] for r in planning.requests] == ["gpt-6.3-astra"]


async def test_no_matches_does_not_forward_inbox(settings, store, planning):
    planning.matches = []
    rid = store.add(1, 1, 1, "request")
    await Planner(settings, store, planning.connect).plan(rid, "request")
    assert json.loads(planning.requests[1]["input"][0]["content"][0]["text"])["tasks"] == []


async def test_public_planning_skips_internal_tasks(settings, store, planning):
    rid = store.add(42, 42, 1, "public")
    result, _ = await Planner(settings, store, planning.connect).plan(rid, "public")
    planning.api.inbox.assert_not_awaited()
    planning.api.task.assert_not_awaited()
    assert not result.candidates
    assert json.loads(planning.requests[0]["input"][0]["content"][0]["text"])["tasks"] == []
