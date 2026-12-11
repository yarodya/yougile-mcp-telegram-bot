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


def arrange(settings, store, candidates=True):
    rid = store.add(10001, 10001, 11, "Списали деньги, а VPN так и не заработал")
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
