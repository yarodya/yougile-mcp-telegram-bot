import json
import logging
from urllib.parse import quote

from .models import Proposal
from .yougile import connection


def fingerprint(tasks):
    return sorted((t["id"], t["title"], t["description"]) for t in tasks)


class Service:
    def __init__(self, settings, store, connect=connection):
        self.s, self.store, self.connect = settings, store, connect

    def task_url(self, task_id, task_key=None):
        return self.s.yougile_team_url + "#" + quote(task_key or task_id, safe="")

    def can_attach(self, user_id, task_id):
        return bool(task_id) and (
            user_id in self.s.allowed_ids or self.store.owns_created_task(user_id, task_id)
        )

    def user_status(self, row):
        if row.get("result") and not self.can_attach(row["user_id"], row.get("target_task")):
            return f"Статус обращения {row['id']}: {row['status']}"
        return self.status(row)

    async def confirm(self, rid, user_id, choice, token):
        internal = user_id in self.s.allowed_ids
        if not internal and not self.s.public_intake:
            return "Нет доступа."
        row = self.store.get(rid)
        if not row or row["user_id"] != user_id:
            return "Это обращение другого пользователя."
        if not self.store.claim(rid, user_id, "proposed", "checking", choice, token=token):
            row = self.store.get(rid)
            return self.user_status(row)
        try:
            if row.get("target_task"):
                if not self.can_attach(user_id, row["target_task"]):
                    self.store.patch(rid, status="awaiting_context", target_task=None, error=None)
                    return "Опишите проблему, чтобы добавить изображение к новой задаче."
                async with self.connect(self.s) as api:
                    actual = await api.task(row["target_task"])
                    self.store.patch(rid, status="writing")
                    await api.comment(
                        actual["id"], "Проявление проблемы: " + row["transcript"], self.store.images(rid)
                    )
                    url = self.task_url(actual["id"], actual.get("task_key"))
                    self.store.patch(rid, status="done", result=url)
                    return "Изображение добавлено как проявление проблемы в чат задачи: " + url
            saved_proposal = json.loads(row["proposal"])
            saved_proposal.pop("question", None)  # Drafts saved by earlier versions.
            proposal = Proposal.model_validate(saved_proposal)
            if choice < -1 or choice >= len(proposal.candidates):
                raise ValueError("Invalid choice")
            if not internal and (row["evidence"] is not None or proposal.candidates):
                # Replace drafts previously generated with team data before accepting a write.
                self.store.patch(rid, status="queued", proposal=None, evidence=None, error=None)
                return "Подготовлю новое предложение по вашему обращению."
            async with self.connect(self.s) as api:
                if internal:
                    # The user's access may have changed since the draft was generated.
                    if row["evidence"] is None:
                        self.store.patch(rid, status="queued", error=None)
                        return "Подготовлю новое предложение с проверкой похожих задач."
                    evidence = json.loads(row["evidence"])
                    current = await api.inbox()
                    if fingerprint(current) != fingerprint(evidence["tasks"]):
                        self.store.patch(rid, status="queued", error=None)
                        return "Inbox изменился. Проверяю дубли заново; появится новое предложение."
                if choice >= 0:
                    candidate = proposal.candidates[choice]
                    known = next(
                        t for t in evidence["tasks"] + evidence["related"] if t["id"] == candidate.task_id
                    )
                    actual = await api.task(candidate.task_id)
                    if fingerprint([known]) != fingerprint([actual]):
                        self.store.patch(rid, status="queued", error=None)
                        return "Карточка изменилась. Подготовлю новое предложение."
                self.store.patch(rid, status="writing")
                if choice >= 0:
                    await api.comment(candidate.task_id, candidate.comment)
                    task_id = candidate.task_id
                    task_key = actual.get("task_key")
                    text = "Добавлен комментарий"
                else:
                    created = await api.create(proposal.title, proposal.description)
                    task_id = created["id"]
                    task_key = created.get("task_key")
                    text = "Создана задача"
                url = self.task_url(task_id, task_key)
                self.store.patch(rid, target_task=task_id, result=url)
                images = self.store.images(rid)
                if images:
                    await api.comment(
                        task_id, "Проявление проблемы: изображения к исходному обращению", images
                    )
                self.store.patch(rid, status="done", result=url, error=None)
                return f"{text}: {url}"
        except Exception as exc:
            saved = self.store.get(rid)
            if saved["status"] == "done" and saved["result"]:
                logging.getLogger(__name__).warning(
                    "MCP cleanup failed after committed result (%s)", type(exc).__name__
                )
                return "Запись подтверждена: " + saved["result"]
            # Persist a conservative state before returning. Never blindly repeat external writes.
            writing = self.store.get(rid)["status"] == "writing"
            error = (
                "Результат записи не подтверждён. Проверьте YouGile вручную; автоматического повтора нет."
                if writing
                else "Не удалось проверить актуальные задачи. Запись не выполнялась."
            )
            self.store.patch(rid, status="uncertain" if writing else "failed", error=error)
            return error + (" " + saved["result"] if saved.get("result") else "")

    @staticmethod
    def status(row):
        if row["error"]:
            return row["error"] + (" " + row["result"] if row["result"] else "")
        if row["result"]:
            return row["result"]
        return f"Статус обращения {row['id']}: {row['status']}"
