import json
import logging
import time
from urllib.parse import quote

from .card import DescriptionFailure, comment_batches, insert_images, manifestation, upload_originals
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
    def __init__(self, settings, store, connect=connection, attach=upload_originals):
        self.attach = attach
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

    async def upload(self, rid, paths):
        try:
            return await self.attach(self.s, paths)
        except Exception as exc:
            if isinstance(exc, DescriptionFailure):
                log_failure(rid, exc.delivery.stage, exc.__cause__ or exc)
                return exc.delivery.urls
            log_failure(rid, "upload", exc)
            return []

    async def deliver_images(self, api, rid, task, paths, urls=None):
        self.check_project(task)
        if urls is None:
            urls = await self.upload(rid, paths)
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
        internal = user_id in self.s.allowed_ids
        if not internal and not self.s.public_intake:
            return "Нет доступа."
        row = self.store.get(rid)
        if not row or row["user_id"] != user_id:
            return "Это обращение другого пользователя."
        if not self.store.claim(rid, user_id, "proposed", "checking", choice, token=token):
            row = self.store.get(rid)
            return self.user_status(row)
        stage = None
        try:
            paths = self.store.originals(rid)
            saved_proposal = json.loads(row["proposal"])
            if paths and not self.s.yougile_rest_token.get_secret_value().strip():
                self.store.patch(rid, status="awaiting_context")
                return "Отправка снимков не настроена (YOUGILE_REST_TOKEN). Записи не было. После настройки повторите подтверждение."
            if row.get("target_task"):
                if not self.can_attach(user_id, row["target_task"]):
                    self.store.patch(rid, status="awaiting_context", target_task=None)
                    return "Опишите проблему для создания новой задачи."
                if saved_proposal.get("destination") != "comment":
                    self.store.patch(rid, status="cancelled")
                    return "Способ отправки изменился. Пришлите снимок ещё раз и подтвердите отправку комментарием."
                async with self.connect(self.s) as api:
                    actual = await api.task(row["target_task"])
                    self.check_project(actual)
                    if actual["id"] != row["target_task"]:
                        raise ValueError("Unexpected attachment target")
                    url = self.task_url(actual["id"], actual.get("task_key"))
                    self.store.patch(rid, status="writing", result=url)
                    stage = "отправка изображений комментарием"
                    destination = await self.deliver_images(api, rid, actual, paths)
                    self.store.patch(rid, status="done", result=url, error=None)
                    return f"Изображения добавлены {destination} задачи: {url}"
            evidence = json.loads(row["evidence"])
            if evidence.get("internal", True) != internal or (choice >= 0 and not internal):
                self.store.patch(rid, status="awaiting_context", proposal=None, evidence=None)
                return "Права изменились. Проверьте обращение."
            if choice == -1:
                if "stickers" not in saved_proposal:
                    self.store.patch(rid, status="awaiting_context", proposal=None)
                    return "Не удалось определить стикеры. Уточните обращение."
                proposal = Proposal.model_validate(saved_proposal)
            elif not 0 <= choice < len(evidence["matches"]):
                raise ValueError("Invalid choice")
            async with self.connect(self.s) as api:
                # Recheck before writing: a colleague may have added a task after the proposal.
                current = await api.inbox() if internal else []
                if fingerprint(current) != fingerprint(evidence["tasks"]):
                    self.store.patch(rid, status="awaiting_context", error=None)
                    return "Inbox изменился. Запустите проверку ещё раз."
                if choice >= 0:
                    candidate_id = evidence["matches"][choice]["id"]
                    known = next(
                        t for t in evidence["tasks"] + evidence["related"] if t["id"] == candidate_id
                    )
                    actual = await api.task(candidate_id)
                    self.check_project(actual)
                    if (
                        actual["id"] != candidate_id
                        or fingerprint([known]) != fingerprint([actual])
                        or known["column_id"] != actual["column_id"]
                        or known["raw"].get("complete") != actual["raw"].get("complete")
                    ):
                        self.store.patch(rid, status="awaiting_context", error=None)
                        return "Карточка изменилась. Проверьте совпадения ещё раз."
                if choice == -1:
                    catalog = self.s.catalog_for_sender(await api.catalog(current), user_id)
                    if catalog != evidence.get("catalog"):
                        self.store.patch(rid, status="awaiting_context")
                        return "Стикеры изменились. Уточните обращение."
                    missing = [
                        name
                        for name, value in proposal.stickers.values().items()
                        if value not in catalog[name]["states"]
                    ]
                    if missing:
                        self.store.patch(rid, status="awaiting_context")
                        return "Уточните в следующем сообщении.\n" + "\n".join(
                            name + " — " + ", ".join(catalog[name]["states"]) for name in missing
                        )
                    selected = {catalog[name]["id"]: v for name, v in proposal.stickers.values().items()}
                urls = await self.upload(rid, paths) if paths and choice == -1 else []
                description = proposal.description if choice == -1 else ""
                if paths and choice == -1:
                    description = insert_images(
                        description, urls if len(urls) == len(paths) else [], generated=True
                    )
                if choice >= 0:

                    def mark_comment():
                        self.store.patch(
                            rid,
                            status="writing",
                            target_task=candidate_id,
                            result=self.task_url(candidate_id, actual.get("task_key")),
                        )

                    await api.comment(candidate_id, row["transcript"], before_send=mark_comment)
                    task_id = candidate_id
                    task_key = actual.get("task_key")
                    text = "Добавлен комментарий"
                else:

                    def remember(task_id):
                        nonlocal stage
                        stage = "чтение созданной задачи, стикеры не отправлены" + (
                            ", снимки не проверены" if paths else ""
                        )
                        self.store.patch(
                            rid, target_task=task_id, result=self.task_url(task_id), card_created=time.time()
                        )

                    created = await api.create(
                        proposal.title,
                        description,
                        on_created=remember,
                        before_send=lambda: self.store.patch(rid, status="writing"),
                    )
                    task_id = created["id"]
                    task_key = created.get("task_key")
                    if self.store.get(rid)["card_created"] is None:
                        remember(task_id)
                    text = "Создана задача"
                url = self.task_url(task_id, task_key)
                self.store.patch(rid, target_task=task_id, result=url)
                if choice == -1:
                    stage = "стикеры Project, Parent и «Источник»" + (" и изображения" if paths else "")
                    try:
                        actual = await api.set_stickers(task_id, selected)
                    except Exception:
                        # Recover independently confirmed fields without repeating any writes.
                        try:
                            snapshot = await api.task(task_id)
                            if snapshot["id"] == task_id:
                                self.check_project(snapshot)
                                saved_values = snapshot["raw"].get("stickers", {})
                                missing = [
                                    name
                                    for name, value in proposal.stickers.values().items()
                                    if saved_values.get(catalog[name]["id"]) != value
                                ]
                                stage = (
                                    "стикеры: " + ", ".join(missing)
                                    if missing
                                    else "ответ после сохранения стикеров"
                                )
                                if paths:
                                    stage += (
                                        ", проверьте снимки в описании"
                                        if len(urls) == len(paths)
                                        else ", снимки не отправлены"
                                    )
                        except Exception as read_error:
                            log_failure(rid, "sticker_readback", read_error)
                        raise
                    if (
                        paths
                        and len(urls) == len(paths)
                        and manifestation(actual["description"])[1] == manifestation(description)[1]
                    ):
                        text += ". Изображения добавлены в описание"
                        paths = []
                if paths:
                    stage = "отправка изображений комментарием"
                    destination = await self.deliver_images(
                        api, rid, actual, paths, urls if choice == -1 else None
                    )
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
            self.store.patch(rid, status="uncertain" if writing else "awaiting_context", error=error)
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
