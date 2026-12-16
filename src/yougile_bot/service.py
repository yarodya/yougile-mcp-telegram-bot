import json
import logging
from urllib.parse import quote

from .card import DescriptionFailure, attach_originals, comment_batches
from .errors import error_leaves
from .models import Proposal
from .yougile import connection


def log_failure(rid, stage, exc):
    for leaf in error_leaves(exc):
        logging.getLogger(__name__).warning(
            "Confirmation failed rid=%s stage=%s type=%s http=%s",
            rid,
            stage,
            type(leaf).__name__,
            getattr(getattr(leaf, "response", None), "status_code", None),
        )


def fingerprint(tasks):
    return sorted((t["id"], t["title"], t["description"]) for t in tasks)


class Service:
    def __init__(self, settings, store, connect=connection, attach=attach_originals):
        self.attach = attach
        self.s, self.store, self.connect = settings, store, connect

    def task_url(self, task_id, task_key=None):
        return self.s.yougile_team_url + "#" + quote(task_key or task_id, safe="")

    def candidate_details(self, evidence):
        details = {}
        for task in evidence["tasks"] + evidence["related"]:
            raw = task["raw"]
            column = raw.get("columnTitle")
            if not column and task["column_id"] == self.s.yougile_inbox_id:
                column = "Inbox"
            complete = raw.get("complete")
            status = "неизвестен"
            if isinstance(complete, bool):
                status = "выполнена" if complete else "не выполнена"
            url = self.task_url(task["id"], task.get("task_key"))
            details[task["id"]] = f"Колонка: {column or 'неизвестна'}\nСтатус: {status}\n{url}"
        return details

    async def deliver_images(self, api, rid, task, paths):
        self.check_project(task)
        try:
            await self.attach(self.s, task, paths)
            return "в описание"
        except Exception as exc:
            urls = []
            stage = "description"
            if isinstance(exc, DescriptionFailure):
                stage = exc.delivery.stage
                urls = exc.delivery.urls
                exc = exc.__cause__ or exc
            log_failure(rid, f"{stage} verified={len(urls)}/{len(paths)}", exc)
        # A move to another project while uploading must not expose the files.
        current = await api.task(task["id"])
        self.check_project(current)
        if current["id"] != task["id"]:
            raise ValueError("Unexpected fallback task")
        batches = await comment_batches(paths, urls)
        for i, files in enumerate(batches, 1):
            logging.getLogger(__name__).info(
                "Image fallback rid=%s batch=%d/%d files=%d", rid, i, len(batches), len(files)
            )
            await api.image_comment(task["id"], files)
        return "в комментарий" if len(batches) == 1 else "в комментарии"

    async def confirm(self, rid, user_id, choice, token):
        row = self.store.get(rid)
        if not row or row["user_id"] != user_id:
            return "Это обращение другого пользователя."
        if not self.store.claim(rid, user_id, "proposed", "checking", choice, token=token):
            row = self.store.get(rid)
            return self.status(row)
        stage = None
        try:
            paths = self.store.originals(rid)
            saved_proposal = json.loads(row["proposal"])
            if paths and not self.s.yougile_rest_token.get_secret_value().strip():
                self.store.patch(rid, status="proposed")
                return "Отправка снимков не настроена (YOUGILE_REST_TOKEN). Записи не было. После настройки повторите подтверждение."
            if row.get("target_task"):
                if saved_proposal.get("destination") != "description":
                    self.store.patch(rid, status="cancelled")
                    return "Способ отправки изменился. Пришлите снимок ещё раз и подтвердите добавление в описание."
                async with self.connect(self.s) as api:
                    actual = await api.task(row["target_task"])
                    self.check_project(actual)
                    url = self.task_url(actual["id"], actual.get("task_key"))
                    self.store.patch(rid, status="writing", result=url)
                    stage = "изображения в описании и комментариях"
                    destination = await self.deliver_images(api, rid, actual, paths)
                    self.store.patch(rid, status="done", result=url, error=None)
                    return f"Изображения добавлены {destination} задачи: {url}"
            saved_proposal.pop("question", None)  # Drafts saved by earlier versions.
            if "stickers" not in saved_proposal:
                self.store.patch(rid, status="queued")
                return "В черновике нет стикеров. Подготовлю новый для подтверждения."
            proposal = Proposal.model_validate(saved_proposal)
            if choice < -1 or choice >= len(proposal.candidates):
                raise ValueError("Invalid choice")
            evidence = json.loads(row["evidence"])
            async with self.connect(self.s) as api:
                # Recheck before writing: a colleague may have added a task after the proposal.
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
                    self.check_project(actual)
                    if (
                        fingerprint([known]) != fingerprint([actual])
                        or known["column_id"] != actual["column_id"]
                        or known["raw"].get("complete") != actual["raw"].get("complete")
                    ):
                        self.store.patch(rid, status="queued", error=None)
                        return "Карточка изменилась. Подготовлю новое предложение."
                if choice == -1:
                    catalog = await api.catalog(current)
                    if catalog != evidence.get("catalog"):
                        self.store.patch(rid, status="queued")
                        return "Стикеры изменились. Обновлю предложение."
                    proposal.stickers.infer_missing(catalog)
                    selected = {catalog[name]["id"]: v for name, v in proposal.stickers.values().items()}
                self.store.patch(rid, status="writing")
                if choice >= 0:
                    await api.comment(candidate.task_id, candidate.comment)
                    task_id = candidate.task_id
                    task_key = actual.get("task_key")
                    text = "Добавлен комментарий"
                else:

                    def remember(task_id):
                        self.store.patch(rid, target_task=task_id, result=self.task_url(task_id))

                    created = await api.create(proposal.title, proposal.description, on_created=remember)
                    task_id = created["id"]
                    task_key = created.get("task_key")
                    text = "Создана задача"
                url = self.task_url(task_id, task_key)
                self.store.patch(rid, target_task=task_id, result=url)
                if choice == -1:
                    stage = "стикеры Project, Parent и «Источник»" + (" и изображения" if paths else "")
                    actual = await api.set_stickers(task_id, selected)
                if paths:
                    stage = "изображения в описании и комментариях"
                    destination = await self.deliver_images(api, rid, actual, paths)
                    text += f". Изображения добавлены {destination}"
                self.store.patch(rid, status="done", result=url, error=None)
                return f"{text}: {url}"
        except Exception as exc:
            saved = self.store.get(rid)
            if saved["status"] == "done" and saved["result"]:
                logging.getLogger(__name__).warning(
                    "MCP cleanup failed after committed result (%s)", type(exc).__name__
                )
                return "Запись подтверждена: " + saved["result"]
            log_failure(rid, stage or saved["status"], exc)
            # Persist a conservative state before returning. Never blindly repeat external writes.
            writing = self.store.get(rid)["status"] == "writing"
            error = (
                "Результат записи не подтверждён. Проверьте YouGile вручную; автоматического повтора нет."
                if writing
                else "Не удалось проверить актуальные задачи. Запись не выполнялась."
            )
            if stage:
                error = (
                    f"Не удалось подтвердить запись ({stage}). Проверьте карточку. Повторно задачу не создаю."
                )
            self.store.patch(rid, status="uncertain" if writing else "failed", error=error)
            return error + (" " + saved["result"] if saved.get("result") else "")

    def check_project(self, task):
        if task["project_id"] != self.s.yougile_project_id:
            raise ValueError("Task outside configured project")

    @staticmethod
    def status(row):
        if row["error"]:
            return row["error"] + (" " + row["result"] if row["result"] else "")
        if row["result"]:
            return row["result"]
        return f"Статус обращения {row['id']}: {row['status']}"
