import asyncio
import json
from contextlib import asynccontextmanager

from yougile_bot.models import Candidate, Proposal
from yougile_bot.service import Service

TASK = {
    "id": "existing",
    "title": "Подписка оплачена, доступа нет",
    "description": "Клиент оплатил VPN, подключение не работает",
    "column_id": "inbox",
    "project_id": "project",
    "raw": {},
}


class FakeMCP:
    def __init__(self):
        self.tasks = [TASK]
        self.comments = []
        self.creations = []
        self.fail_write = False

    async def inbox(self):
        return self.tasks

    async def task(self, _):
        return TASK

    async def comment(self, task_id, text):
        self.comments.append((task_id, text))
        if self.fail_write:
            raise TimeoutError()
        return {"id": "comment"}

    async def create(self, title, description):
        self.creations.append((title, description))
        return {"id": "new"}


def arrange(settings, store, candidates=True, *, user_id=10001):
    rid = store.add(user_id, user_id, 11, "Списали деньги, а VPN так и не заработал")
    proposal = Proposal(
        title="Выдавать доступ после оплаты",
        description="Проблема и ожидаемый результат",
        candidates=[
            Candidate(
                task_id="existing",
                title=TASK["title"],
                reason="Та же проблема оплаты без доступа",
                comment="Дополнение: после оплаты доступ не появился на телефоне.",
            )
        ]
        if candidates
        else [],
    )
    store.patch(rid, evidence=json.dumps({"complete": True, "tasks": [TASK], "related": []}))
    store.save_proposal(rid, proposal.model_dump(), "rules-hash")
    api = FakeMCP()

    @asynccontextmanager
    async def connect(_):
        yield api

    return rid, api, Service(settings, store, connect)


async def test_manual_card_voice_paraphrase_approved_one_comment(settings, store):
    # Semantic selection belongs to Codex. This test starts at its validated matching proposal.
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
    assert store.get(rid)["status"] == "queued"


async def test_ambiguous_write_is_never_retried(settings, store):
    rid, api, service = arrange(settings, store)
    api.fail_write = True
    await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    assert len(api.comments) == 1
    assert store.get(rid)["status"] == "uncertain"


async def test_incomplete_recheck_does_not_write(settings, store):
    rid, api, service = arrange(settings, store)

    async def unavailable():
        raise ConnectionError()

    api.inbox = unavailable
    await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    assert not api.comments
    assert store.get(rid)["status"] == "failed"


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


async def test_public_confirmation_creates_exact_draft_without_reading_inbox(settings, store):
    rid, api, service = arrange(settings, store, candidates=False, user_id=42)
    store.patch(rid, evidence=None)

    async def forbidden():
        raise AssertionError("Public intake must not read the Inbox")

    api.inbox = forbidden
    token = store.get(rid)["proposal_token"]
    assert "#new" in await service.confirm(rid, 42, -1, token)
    assert api.creations == [("Выдавать доступ после оплаты", "Проблема и ожидаемый результат")]
    assert service.can_attach(42, "new")
    assert not service.can_attach(43, "new")


async def test_public_confirmation_replans_old_draft_and_hides_internal_attachment(settings, store):
    rid, api, service = arrange(settings, store, user_id=42)
    token = store.get(rid)["proposal_token"]
    await service.confirm(rid, 42, 0, token)
    assert store.get(rid)["status"] == "queued"
    assert not api.creations and not api.comments

    store.save_proposal(rid, {}, "")
    store.patch(rid, target_task="existing", transcript="Фото")
    await service.confirm(rid, 42, -1, store.get(rid)["proposal_token"])
    assert store.get(rid)["status"] == "awaiting_context"
    assert not api.comments

    store.patch(
        rid, status="done", choice=-1, target_task="existing", result="https://example.test/#internal"
    )
    assert "#internal" not in service.user_status(store.get(rid))


def test_restart_preserves_confirmation_and_marks_interrupted_write(settings, store):
    rid, _, _ = arrange(settings, store)
    other = store.add(42, 42, 22, "request")
    store.patch(other, status="writing")
    store.recover()
    assert store.get(rid)["status"] == "proposed"
    assert store.get(other)["status"] == "uncertain"


def test_redelivered_telegram_update_is_ignored(store):
    assert store.add(1, 1, 1, "first")
    assert store.add(1, 1, 1, "redelivery") is None


async def test_old_button_cannot_confirm_replanned_payload(settings, store):
    rid, api, service = arrange(settings, store)
    old_token = store.get(rid)["proposal_token"]
    updated = json.loads(store.get(rid)["proposal"])
    updated["candidates"][0]["comment"] = "A different comment the user has not confirmed"
    store.save_proposal(rid, updated, "rules-hash")
    await service.confirm(rid, 10001, 0, old_token)
    assert not api.comments
    assert store.get(rid)["status"] == "proposed"
    await service.confirm(rid, 10001, 0, store.get(rid)["proposal_token"])
    assert api.comments[0][1] == updated["candidates"][0]["comment"]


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
    store.patch(rid, target_task="existing", transcript="Скриншот ошибки")
    store.add_image(rid, 55, "data:image/jpeg;name=x.jpg;base64,eA==")
    attachments = []

    async def comment(task_id, text, files):
        attachments.append((task_id, text, files))

    api.comment = comment
    token = store.get(rid)["proposal_token"]
    await service.confirm(rid, 42, -1, token)
    assert not attachments
    await service.confirm(rid, 10001, -1, token)
    await service.confirm(rid, 10001, -1, token)
    assert len(attachments) == 1
    assert attachments[0][2] == store.images(rid)


async def test_created_card_preserved_when_image_delivery_fails(settings, store):
    rid, api, service = arrange(settings, store, candidates=False)
    store.add_image(rid, 1, "image")

    async def failed_attachment(*args):
        raise TimeoutError()

    api.comment = failed_attachment
    result = await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert "#new" in result
    assert store.get(rid)["status"] == "uncertain"
    assert "#new" in Service.status(store.get(rid))
    await service.confirm(rid, 10001, -1, store.get(rid)["proposal_token"])
    assert len(api.creations) == 1


async def test_restart_during_attachment_check_preserves_target_and_confirmation(settings, store):
    rid, api, service = arrange(settings, store)
    store.patch(rid, target_task="existing", transcript="Фото", status="checking")
    store.add_image(rid, 9, "image")
    token = store.get(rid)["proposal_token"]
    store.recover()
    assert store.get(rid)["status"] == "proposed"
    attachments = []

    async def comment(task_id, text, files):
        attachments.append((task_id, files))

    api.comment = comment
    await service.confirm(rid, 10001, -1, token)
    assert attachments == [("existing", ["image"])]
    assert not api.creations
