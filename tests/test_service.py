import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from yougile_bot.models import Proposal
from yougile_bot.service import Service

TASK = {
    "id": "existing",
    "title": "Подписка оплачена, доступа нет",
    "description": "Клиент оплатил VPN, подключение не работает",
    "column_id": "inbox",
    "project_id": "project",
    "raw": {},
}


CATALOG = {
    name: {"id": str(i), "states": [v]}
    for i, (name, v) in enumerate([("Project", "npvpn"), ("Parent", "Приём оплаты"), ("Источник", "Родион")])
}


class FakeMCP:
    def __init__(self):
        self.tasks = [TASK]
        self.comments = []
        self.creations = []
        self.fail_write = False

    async def catalog(self, tasks):
        return CATALOG

    async def set_stickers(self, task_id, values):
        self.selected = values
        return {**TASK, "id": task_id}

    async def inbox(self):
        return self.tasks

    async def task(self, _):
        return TASK

    async def comment(self, task_id, text, *, before_send):
        before_send()
        self.comments.append((task_id, text))
        if self.fail_write:
            raise TimeoutError()
        return {"id": "comment"}

    async def create(self, title, description, *, on_created, before_send):
        before_send()
        on_created("new")
        self.creations.append((title, description))
        return {"id": "new"}


def arrange(settings, store, candidates=True):
    settings.yougile_rest_token = type(settings.yougile_mcp_token)("test")
    rid = store.add(10001, 10001, 11, "Списали деньги, а VPN так и не заработал")
    proposal = Proposal(
        stickers={"project": "npvpn", "parent": "Приём оплаты", "source": "Родион"},
        title="Выдавать доступ после оплаты",
        description="Проблема и ожидаемый результат",
    )
    store.patch(
        rid,
        evidence=json.dumps(
            {
                "complete": True,
                "matches": [{"id": "existing"}] if candidates else [],
                "tasks": [TASK],
                "related": [],
                "catalog": CATALOG,
            }
        ),
    )
    store.save_proposal(rid, proposal.model_dump(), "rules-hash")
    api = FakeMCP()

    @asynccontextmanager
    async def connect(_):
        yield api

    return rid, api, Service(settings, store, connect)


async def test_manual_card_voice_paraphrase_approved_one_comment(settings, store):
    # Semantic selection belongs to the planner. This test starts at its validated matching proposal.
    rid, api, service = arrange(settings, store)
    result = await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    assert len(api.comments) == 1
    assert api.comments[0][0] == "existing"
    assert not api.creations
    assert "#existing" in result
    assert store.get(rid)["status"] == "done"


async def test_concurrent_double_press(settings, store):
    rid, api, service = arrange(settings, store)
    await asyncio.gather(
        *(service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"]) for _ in range(5))
    )
    assert len(api.comments) == 1


async def test_other_user_cannot_confirm(settings, store):
    rid, api, service = arrange(settings, store)
    await service.confirm(rid, 42, 0, store.get(rid)["proposal_token"])
    assert not api.comments
    assert store.get(rid)["status"] == "proposed"


async def test_manual_task_added_after_preview_replans_instead_of_creating(settings, store):
    rid, api, service = arrange(settings, store, candidates=False)
    api.tasks = [TASK, {**TASK, "id": "colleague-new"}]
    await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert not api.creations
    assert store.get(rid)["status"] == "awaiting_context"


async def test_ambiguous_write_is_never_retried(settings, store):
    rid, api, service = arrange(settings, store)
    api.fail_write = True
    await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    assert len(api.comments) == 1
    assert store.get(rid)["result"].endswith("#existing")
    assert store.get(rid)["status"] == "uncertain"


async def test_incomplete_recheck_does_not_write(settings, store):
    rid, api, service = arrange(settings, store)

    async def unavailable():
        raise ConnectionError()

    api.inbox = unavailable
    await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    assert not api.comments
    assert store.get(rid)["status"] == "awaiting_context"


async def test_can_choose_new_task_from_original_draft_with_existing_match(settings, store):
    rid, api, service = arrange(settings, store)
    await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert api.creations == [("Выдавать доступ после оплаты", "Проблема и ожидаемый результат")]
    assert not api.comments


async def test_no_duplicate_creates_exact_preview(settings, store):
    rid, api, service = arrange(settings, store, candidates=False)
    result = await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert api.creations == [("Выдавать доступ после оплаты", "Проблема и ожидаемый результат")]
    assert "#new" in result
    assert api.selected == {"0": "npvpn", "1": "Приём оплаты", "2": "Родион"}


def test_restart_preserves_confirmation_and_marks_interrupted_write(settings, store):
    rid, _, _ = arrange(settings, store)
    other = store.add(42, 42, 22, "request")
    store.patch(other, status="writing")
    store.recover()
    assert store.get(rid)["status"] == "awaiting_context"
    assert store.get(other)["status"] == "uncertain"


def test_redelivered_telegram_update_is_ignored(store):
    assert store.add(1, 1, 1, "first")
    assert store.add(1, 1, 1, "redelivery") is None


async def test_old_button_cannot_confirm_replanned_payload(settings, store):
    rid, api, service = arrange(settings, store)
    old_token = store.get(rid)["proposal_token"]
    updated = json.loads(store.get(rid)["proposal"])
    store.patch(rid, transcript="Новое уточнение")
    store.save_proposal(rid, updated, "rules-hash")
    await service.confirm(rid, 10001, 0, old_token)
    assert not api.comments
    assert store.get(rid)["status"] == "proposed"
    await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    assert api.comments[0][1] == "Новое уточнение"


async def test_mcp_cleanup_failure_does_not_undo_confirmed_success(settings, store):
    rid, api, _ = arrange(settings, store)

    @asynccontextmanager
    async def connection_with_failed_close(_):
        yield api
        raise ConnectionError("MCP close failure")

    service = Service(settings, store, connection_with_failed_close)
    result = await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    assert "#existing" in result
    assert store.get(rid)["status"] == "done"
    assert len(api.comments) == 1


async def test_image_after_task_requires_owner_and_writes_once(settings, store):
    rid, api, service = arrange(settings, store)
    store.patch(
        rid,
        proposal=json.dumps({"destination": "comment"}),
        target_task="existing",
        transcript="Скриншот ошибки",
    )
    store.add_image(rid, 55, "data:image/jpeg;name=x.jpg;base64,eA==")
    attachments = []

    async def attach(settings, files):
        return ["https://yougile.com/user-data/test"]

    async def comment(task_id, urls):
        attachments.append((task_id, store.originals(rid)))

    api.image_comment = comment

    service.attach = attach
    token = store.get(rid)["proposal_token"]
    await service.confirm(rid, 42, -1, token)
    assert not attachments
    await service.confirm(rid, 10001, -1, token)
    await service.confirm(rid, 10001, -1, token)
    assert len(attachments) == 1
    assert attachments[0] == ("existing", [settings.data_dir / "images" / rid / "55.original"])
    assert not api.comments


async def test_created_card_preserved_when_image_delivery_fails(settings, store):
    rid, api, service = arrange(settings, store, candidates=False)
    store.add_image(rid, 1, "image")

    async def failed_attachment(*args):
        raise TimeoutError()

    service.attach = failed_attachment
    result = await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert "#new" in result
    assert store.get(rid)["status"] == "uncertain"
    assert "#new" in Service.status(store.get(rid))
    await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert len(api.creations) == 1


async def test_restart_during_attachment_check_preserves_target_and_confirmation(settings, store):
    rid, api, service = arrange(settings, store)
    store.patch(
        rid,
        proposal=json.dumps({"destination": "comment"}),
        target_task="existing",
        transcript="Фото",
        status="checking",
    )
    store.add_image(rid, 9, "image")
    token = store.get(rid)["proposal_token"]
    store.recover()
    assert store.get(rid)["status"] == "awaiting_context"
    attachments = []

    async def attach(settings, files):
        return ["https://yougile.com/user-data/test"]

    async def comment(task_id, urls):
        attachments.append((task_id, store.originals(rid)))

    api.image_comment = comment

    service.attach = attach
    await service.confirm(rid, 10001, -1, token)
    assert not attachments
    assert store.get(rid)["target_task"] == "existing"
    store.save_proposal(rid, {"destination": "comment"}, "")
    await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert attachments == [("existing", store.originals(rid))]
    assert not api.creations


async def test_missing_sticker_blocks_creation(settings, store):
    """Старое предложение без классификации требует нового подтверждения."""
    rid, api, service = arrange(settings, store, False)
    payload = json.loads(store.get(rid)["proposal"])
    payload.pop("stickers", None)
    store.save_proposal(rid, payload, "rules")
    await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert not api.creations
    assert store.get(rid)["status"] == "awaiting_context"


async def test_failed_sticker_readback_does_not_recreate(settings, store):
    """Ошибку верификации видно вместе со ссылкой, повтор не создаёт дубль."""
    rid, api, service = arrange(settings, store, False)

    async def missing(*args):
        raise ValueError("missing")

    api.set_stickers = missing
    token = store.get(rid)["proposal_token"]
    for _ in range(2):
        result = await service.confirm(rid, 10001, -1, token)
        assert "#new" in result and "стикеры" in result
    assert len(api.creations) == 1
    assert store.get(rid)["status"] == "uncertain"


async def test_unknown_source_requires_clarification(settings, store):
    """Старый черновик с пустым источником требует уточнения."""
    rid, api, service = arrange(settings, store, False)
    proposal = json.loads(store.get(rid)["proposal"])
    proposal["stickers"]["source"] = None
    store.save_proposal(rid, proposal, "rules")
    result = await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert "Источник" in result
    assert not api.creations
    assert store.get(rid)["status"] == "awaiting_context"


async def test_no_key_blocks_before_any_write(settings, store):
    """Недостающий REST-ключ не оставляет недооформленную карточку."""
    rid, api, service = arrange(settings, store, False)
    settings.yougile_rest_token = type(settings.yougile_rest_token)("")
    store.add_image(rid, 22, "preview")
    result = await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert "YOUGILE_REST_TOKEN" in result
    assert not api.creations and not api.comments
    assert store.get(rid)["status"] == "awaiting_context"


async def test_legacy_photo_confirmation_never_edits_description(settings, store):
    """Старая кнопка разрешала только чат."""
    from unittest.mock import AsyncMock

    rid, api, service = arrange(settings, store)
    store.patch(rid, target_task="existing", proposal="{}")
    store.add_image(rid, 1, "preview")
    service.attach = AsyncMock()
    await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    service.attach.assert_not_awaited()
    assert store.get(rid)["status"] == "cancelled"


async def test_moved_task_does_not_receive_original(settings, store):
    """Перенос в другой проект запрещает публикацию."""
    from unittest.mock import AsyncMock

    rid, api, service = arrange(settings, store)
    store.patch(rid, target_task="existing", proposal=json.dumps({"destination": "comment"}))
    store.add_image(rid, 2, "preview")
    api.task = AsyncMock(return_value={**TASK, "project_id": "another"})
    service.attach = AsyncMock()
    await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    service.attach.assert_not_awaited()
    assert store.get(rid)["status"] == "awaiting_context"


async def test_create_readback_timeout_keeps_technical_link(settings, store):
    """Если после создания чтение упало, пользователь всё равно получает ссылку."""
    rid, api, service = arrange(settings, store, False)

    async def timeout(title, description, *, on_created, before_send):
        before_send()
        on_created("technical-id")
        raise TimeoutError()

    api.create = timeout
    result = await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert "#technical-id" in result and "стикеры не отправлены" in result
    assert store.get(rid)["status"] == "uncertain"


@pytest.mark.parametrize(("column", "complete"), [("inbox", True), ("review", False)])
async def test_candidate_changed_before_confirmation(settings, store, column, complete):
    """Если задачу успели выполнить или переместить, запрашиваем повторный выбор."""
    from unittest.mock import AsyncMock

    rid, api, service = arrange(settings, store)
    evidence = json.loads(store.get(rid)["evidence"])
    evidence["tasks"][0]["raw"]["complete"] = False
    store.patch(rid, evidence=json.dumps(evidence))
    api.tasks = evidence["tasks"]
    api.task = AsyncMock(return_value={**TASK, "column_id": column, "raw": {"complete": complete}})
    await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    assert not api.comments
    assert store.get(rid)["status"] == "awaiting_context"


async def test_fallback_after_description_failure(settings, store, caplog):
    """Оригиналы попадают в комментарий при сбое записи, повторного создания нет."""
    import base64
    from unittest.mock import AsyncMock

    from PIL import Image

    rid, api, service = arrange(settings, store, False)
    store.add_image(rid, 1, "preview")
    path = store.originals(rid)[0]
    path.parent.mkdir(parents=True)
    Image.new("RGB", (12, 12)).save(path, "PNG")
    service.attach = AsyncMock(side_effect=ExceptionGroup("secret", [TimeoutError("private-url")]))
    api.task = AsyncMock(return_value={**TASK, "id": "new"})
    api.image_comment = AsyncMock()
    token = store.get(rid)["proposal_token"]
    result = await service.confirm(rid, 10001, -1, token)
    await service.confirm(rid, 10001, -1, token)
    assert "комментар" in result and store.get(rid)["status"] == "done"
    api.image_comment.assert_awaited_once()
    task_id, files = api.image_comment.await_args.args
    assert task_id == "new" and base64.b64decode(files[0].split(",")[1]) == path.read_bytes()
    assert len(api.creations) == 1
    assert "TimeoutError" in caplog.text and "private-url" not in caplog.text


@pytest.mark.parametrize("moved", [True, False])
async def test_verified_images_fallback_checks_project(settings, store, moved, caplog):
    """Пять проверенных ссылок передаются один раз, только в том же проекте."""
    from unittest.mock import AsyncMock

    import httpx

    from yougile_bot.card import Delivery, DescriptionFailure

    rid, api, service = arrange(settings, store)
    urls = [f"https://yougile.com/user-data/private-{i}" for i in range(5)]
    for i in range(5):
        store.add_image(rid, i, "preview")

    async def fail(*args):
        try:
            httpx.Response(403, request=httpx.Request("PUT", urls[0])).raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise DescriptionFailure(Delivery("write_description", urls)) from exc

    service.attach = fail
    api.task = AsyncMock(side_effect=[TASK, {**TASK, "project_id": "other" if moved else "project"}])
    api.image_comment = AsyncMock()
    result = await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    assert "http=403" in caplog.text and "write_description" in caplog.text and "private-" not in caplog.text
    if moved:
        api.image_comment.assert_not_awaited()
        assert store.get(rid)["status"] == "uncertain"
    else:
        api.image_comment.assert_awaited_once_with("existing", urls)
        assert len(api.comments) == 1 and not api.creations
        assert "в комментарий" in result


@pytest.mark.parametrize("saved", ["ok", "lost", "reversed"])
async def test_originals_in_initial_create(settings, store, saved):
    from unittest.mock import AsyncMock

    from yougile_bot.card import insert_images, manifestation

    rid, api, service = arrange(settings, store, False)
    draft = json.loads(store.get(rid)["proposal"])
    draft["description"] = (
        "<p><strong>Проблема</strong></p><p>Нет доступа после оплаты.</p>"
        "<p><strong>Проявление проблемы</strong></p><p>Пересказ снимка</p>"
        "<p><strong>Цель</strong></p><p>Получить доступ.</p>"
    )
    store.patch(rid, proposal=json.dumps(draft))
    urls = ["https://yougile.com/user-data/1", "https://yougile.com/user-data/2"]
    for i in range(2):
        store.add_image(rid, i, "preview")
    service.attach = AsyncMock(return_value=urls)
    api.image_comment = AsyncMock()
    api.task = AsyncMock(return_value={**TASK, "id": "new"})

    async def stickers(task_id, values):
        html = api.creations[0][1]
        assert manifestation(html)[1] == urls
        return {
            **TASK,
            "id": "new",
            "description": html
            if saved == "ok"
            else insert_images("", urls[::-1] if saved == "reversed" else []),
        }

    api.set_stickers = stickers
    token = store.get(rid)["proposal_token"]
    result = await service.confirm(rid, 10001, -1, token)
    await service.confirm(rid, 10001, -1, token)
    assert len(api.creations) == 1
    sent = api.creations[0][1]
    assert "Пересказ снимка" not in sent
    assert sent.index("Нет доступа после оплаты.") < sent.index(urls[0]) < sent.index("Получить доступ.")
    expected = "в описание" if saved == "ok" else "в комментарий"
    assert expected in service.user_status(store.get(rid))
    if saved == "ok":
        assert "в описание" in result
        api.image_comment.assert_not_awaited()
    else:
        api.image_comment.assert_awaited_once_with("new", urls)


@pytest.mark.parametrize("old", [True, False])
async def test_public_confirmation(settings, store, old):
    from unittest.mock import AsyncMock

    rid, api, service = arrange(settings, store, old)
    settings.admin_telegram_id = 2
    api.inbox = AsyncMock(side_effect=AssertionError())
    if not old:
        store.patch(rid, evidence=json.dumps(dict(internal=False, tasks=[], related=[], catalog=CATALOG)))
    await service.confirm(rid, 10001, 0 if old else -1, store.get(rid)["proposal_token"])
    api.inbox.assert_not_awaited()
    assert not api.comments
    assert len(api.creations) == int(not old)
    assert not service.can_attach(10001, "existing")
    assert service.can_attach(10001, "new") == (not old)


async def test_partial_destination_and_status(settings, store):
    from unittest.mock import AsyncMock

    prior = store.add(10001, 10001, 1)
    store.patch(prior, status="done", target_task="A", result="#A")
    rid, api, service = arrange(settings, store, False)
    api.set_stickers = AsyncMock(side_effect=TimeoutError())
    api.task = AsyncMock(
        return_value={**TASK, "id": "new", "raw": {"stickers": {"0": "npvpn", "1": "Приём оплаты"}}}
    )
    result = await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert "Источник" in result and "Parent" not in result
    assert store.last_destination(10001, 10001) == "new"
