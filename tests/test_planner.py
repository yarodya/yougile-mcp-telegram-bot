import json

import pytest

from yougile_bot.errors import OperationError
from yougile_bot.planner import Planner


async def test_search_limits_fields_and_checks_related(settings, store, planning):
    rid = store.add(1, 1, 1, "First")
    evidence = await Planner(settings, store, planning.connect).search(store.get(rid))
    (request,) = planning.requests
    assert request["store"] is False and "tools" not in request
    assert "Original test rules" not in json.dumps(request) and "private" not in json.dumps(request)
    assert len(json.loads(request["input"][0]["content"][0]["text"])["tasks"]) == 2
    assert evidence["matches"] == [{"id": "one", "task_key": None}]
    planning.api.task.assert_awaited_once_with("two")


async def test_other_project_candidate_rejected(settings, store, planning):
    rid = store.add(1, 1, 1, "First")
    planning.api.task.return_value["project_id"] = "other"
    planning.matches = [2]
    with pytest.raises(OperationError):
        await Planner(settings, store, planning.connect).search(store.get(rid))


async def test_api_quota(settings, store, planning):
    rid = store.add(1, 1, 1, "request")
    planning.status = 429
    with pytest.raises(OperationError) as caught:
        await Planner(settings, store, planning.connect).submit(store.get(rid), None)
    assert caught.value.code == "api_quota"
    assert "private" not in str(caught.value)


async def test_rules_change_rejected(settings, store, planning, monkeypatch):
    from yougile_bot import planner

    original = planner.generate

    async def changed(*args):
        result = await original(*args)
        (settings.rules_root / settings.rules_entry).write_text("Changed")
        return result

    monkeypatch.setattr(planner, "generate", changed)
    rid = store.add(1, 1, 1, "request")
    with pytest.raises(ValueError, match="Rules changed"):
        await Planner(settings, store, planning.connect).prepare(store.get(rid))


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
        await Planner(settings, store, planning.connect).submit(store.get(rid), None)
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
    rid = store.add(1, 1, 1, "First")
    with pytest.raises(OperationError):
        await Planner(settings, store, planning.connect).submit(store.get(rid), None)
    assert len(planning.requests) == 1


@pytest.mark.parametrize(
    "public,empty,query,count",
    [
        (False, True, "First", 1),
        (True, False, "First", 1),
        (False, False, "First", 2),
        (False, False, "irrelevant", 1),
    ],
)
async def test_draft_without_internal_data(settings, store, planning, public, empty, query, count):
    if empty:
        planning.api.inbox.return_value = []
    planning.matches = []
    rid = store.add(42 if public else 1, 1, 1, query)
    await Planner(settings, store, planning.connect).prepare(store.get(rid))
    if public:
        planning.api.inbox.assert_not_awaited()
        planning.api.task.assert_not_awaited()
    assert len(planning.requests) == count
    req = planning.requests[-1]
    assert req["model"] == "gpt-6.3-astra" and req["store"] is False
    assert req["text"]["format"]["strict"] and "tools" not in req
    assert "tasks" not in json.loads(req["input"][-1]["content"][0]["text"])
    assert "private" not in json.dumps(req)


@pytest.mark.parametrize("word", ["XHTTP", "мониторинг", "алерты"])
def test_bounded_search(word):
    from yougile_bot.search import candidates

    tasks = [dict(id=str(i), title="Обычная задача", description="x " * 2000 + word) for i in range(67)]
    tasks[60]["title"] = word
    found = candidates(word, tasks)
    assert len(found) == 8 and found[0]["id"] == "60"
    assert all(word in x["description"] and len(x["description"]) <= 1200 for x in found)
    assert not candidates("Платежи", tasks)


async def test_screenshot_text_in_existing_draft_call(settings, store, planning):
    rid = store.add(42, 42, 1, "Проверить форму")
    store.add_image(rid, 1, "data:image/jpeg;base64,YWJj")
    await Planner(settings, store, planning.connect).prepare(store.get(rid))
    (request,) = planning.requests
    rules, user = request["input"]
    assert "Read legible text" in rules["content"][0]["text"]
    assert "leave Проявление проблемы empty" in rules["content"][0]["text"]
    assert user["content"][1] == {
        "type": "input_image",
        "detail": "high",
        "image_url": "data:image/jpeg;base64,YWJj",
    }


async def test_personal_source_from_env_overrides_saved_draft_without_api(
    settings, store, planning, tmp_path
):
    from yougile_bot.rules import load_rules

    env = tmp_path / "personal.env"
    env.write_text('TELEGRAM_SOURCES={"10001":"Родион","75":"Автор"}\n')
    configured = type(settings)(_env_file=env, **settings.model_dump(exclude={"telegram_sources"}))
    assert configured.telegram_sources == {10001: "Родион", 75: "Автор"}
    assert 75 not in configured.allowed_ids | configured.report_recipients
    rid = store.add(10001, 10001, 1, "Обращение")
    _, digest = load_rules(settings.rules_root, settings.rules_entry, settings.rules_context_files)
    planning.proposal["stickers"]["source"] = "Команда"
    store.save_proposal(rid, planning.proposal, digest)
    catalog = planning.api.catalog.return_value
    catalog["Источник"]["states"] = ["Родион", "Команда"]
    proposal, _ = await Planner(configured, store, planning.connect).draft(
        store.get(rid), {"catalog": catalog}
    )
    assert proposal.stickers.source == "Родион"
    assert not planning.requests
