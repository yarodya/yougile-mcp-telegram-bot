"""Official remote MCP contracts; no REST API fallback."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
from jsonschema import validate
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .settings import Settings


class ContractError(RuntimeError):
    pass


def checked_payload(payload):
    if isinstance(payload, dict) and (
        payload.get("error") or payload.get("errors") or payload.get("success") is False
    ):
        raise ContractError("MCP reported an unsuccessful operation")
    return payload


def unpack(result):
    if result.isError:
        raise ContractError("MCP returned an error; operation was not confirmed")
    if result.structuredContent is not None:
        return checked_payload(result.structuredContent)
    for part in result.content:
        if part.type == "text":
            try:
                return checked_payload(json.loads(part.text))
            except ValueError:
                continue
    raise ContractError("MCP response is not structured JSON")


def task_record(raw):
    if not isinstance(raw, dict):
        raise ContractError("Invalid task record")
    return {
        "id": str(raw.get("id") or raw.get("task_id") or ""),
        "task_key": raw.get("taskId") or "",
        "title": raw.get("title") or raw.get("name") or "",
        "description": raw.get("description") or "",
        "column_title": raw.get("columnTitle") or "",
        "column_id": str(raw.get("columnId") or raw.get("column_id") or ""),
        "project_id": str(raw.get("projectId") or raw.get("project_id") or ""),
        "raw": raw,
    }


def page_data(raw):
    if not isinstance(raw, dict):
        raise ContractError("Expected an object with task list and pagination metadata")
    if isinstance(raw.get("result"), dict):
        return page_data(raw["result"])
    records = next(
        (raw[k] for k in ("tasks", "items", "content", "data") if isinstance(raw.get(k), list)), None
    )
    if records is None and isinstance(raw.get("data"), dict):
        return page_data(raw["data"])
    if records is None:
        raise ContractError("Cannot identify task list in MCP search result")
    for name in ("nextCursor", "next_cursor"):
        if name in raw:
            return records, raw[name]
    paging = raw.get("paging", raw.get("pagination", {}))
    if isinstance(paging, dict):
        if "nextCursor" in paging:
            return records, paging["nextCursor"]
        if paging.get("next") is False or paging.get("hasMore") is False:
            return records, None
    if raw.get("hasMore") is False or raw.get("has_more") is False:
        return records, None
    if isinstance(raw.get("total"), int) and raw["total"] <= len(records):
        return records, None
    raise ContractError("Search completeness cannot be verified: no supported pagination metadata")


def fill_nullable(schema, arguments):
    """Official strict tools require unused nullable fields to be explicitly null."""
    args = dict(arguments)
    for key in schema.get("required", []):
        prop = schema.get("properties", {}).get(key, {})
        types = prop.get("type", [])
        if key not in args and (types == "null" or isinstance(types, list) and "null" in types):
            # Some upstream schemas list null in type but omit it from enum.
            if "enum" not in prop or None in prop["enum"]:
                args[key] = None
    return args


class Yougile:
    def __init__(self, settings: Settings, session: ClientSession):
        self.s = settings
        self.session = session
        self.tools = {}

    async def discover(self):
        cursor, seen = None, set()
        for _ in range(100):
            result = await asyncio.wait_for(
                self.session.list_tools(cursor=cursor), self.s.mcp_timeout_seconds
            )
            self.tools.update({t.name: t for t in result.tools})
            cursor = result.nextCursor
            if not cursor:
                return
            if cursor in seen:
                raise ContractError("Repeated tools/list cursor")
            seen.add(cursor)
        raise ContractError("MCP tool discovery exceeded 100 pages")

    def tool_name(self, operation):
        requested = getattr(self.s, f"mcp_{operation}_tool")
        aliases = {
            "get_task": "get_task_data",
            "create_task": "manage_tasks",
            "send_task_message": "send_chat_message",
        }
        if requested not in self.tools and requested in aliases and aliases[requested] in self.tools:
            return aliases[requested]
        if requested not in self.tools:
            raise ContractError(
                f"MCP tool {requested!r} not found; available: {', '.join(sorted(self.tools))}"
            )
        return requested

    def arguments(self, name, args):
        if name not in self.tools:
            raise ContractError(f"MCP tool {name!r} not found")
        args = fill_nullable(self.tools[name].inputSchema, args)
        validate(args, self.tools[name].inputSchema)
        return args

    async def call(self, name, args, *, before_send=None):
        args = self.arguments(name, args)
        if before_send:
            before_send()
        result = await asyncio.wait_for(
            self.session.call_tool(
                name, args, read_timeout_seconds=timedelta(seconds=self.s.mcp_timeout_seconds)
            ),
            self.s.mcp_timeout_seconds,
        )
        return unpack(result)

    def search_args(self, cursor=None):
        name = self.tool_name("search")
        args = dict(self.s.mcp_search_extra)
        # A null assignedUserIds field is required by the official schema, not an author filter.
        for key, value in args.items():
            if value is not None and ("assign" in key.lower() or "author" in key.lower()):
                raise ContractError("Inbox search must include all participants")
        if name == "search_tasks":
            for key in (
                "titleContains",
                "stickerId",
                "stickerState",
                "deadlineFrom",
                "deadlineTo",
                "createdFrom",
                "createdTo",
                "complete",
            ):
                if args.get(key) is not None:
                    raise ContractError(
                        "Inbox search must not omit potential duplicates through extra filters"
                    )
            if args.get("boardId") is not None or args.get("archived") not in (None, False):
                raise ContractError("Inbox search must not be narrowed to another board or archived tasks")
            args.update(projectId=self.s.yougile_project_id, columnId=self.s.yougile_inbox_id, cursor=cursor)
            args["archived"] = False
        else:
            args.update(
                {
                    self.s.mcp_search_project_field: self.s.yougile_project_id,
                    self.s.mcp_search_column_field: self.s.yougile_inbox_id,
                    "cursor": cursor,
                }
            )
        return fill_nullable(self.tools[name].inputSchema, args)

    async def inbox(self):
        tasks, cursor, seen = [], None, set()
        for _ in range(100):
            raw = await self.call(self.tool_name("search"), self.search_args(cursor))
            records, cursor = page_data(raw)
            for record in records:
                task = task_record(record)
                if not task["id"] or task["column_id"] != self.s.yougile_inbox_id:
                    raise ContractError("MCP search returned a task without the configured Inbox ID")
                if task["project_id"] and task["project_id"] != self.s.yougile_project_id:
                    raise ContractError("MCP search returned a different project")
                if not isinstance(record.get("description"), str) or not task["title"]:
                    task = await self.task(task["id"])
                    if task["column_id"] != self.s.yougile_inbox_id:
                        raise ContractError("Task moved out of Inbox during search; retry")
                tasks.append(task)
            if not cursor:
                return list({t["id"]: t for t in tasks}.values())
            token = json.dumps(cursor, sort_keys=True)
            if token in seen:
                raise ContractError("Repeated search cursor; search is incomplete")
            seen.add(token)
        raise ContractError("Inbox exceeds 100 pages; refusing an incomplete duplicate search")

    async def pages(self, name, args, key):
        cursor = None
        for _ in range(100):
            page = await self.call(name, {**args, "cursor": cursor})
            for item in page[key]:
                yield item
            cursor = page.get("nextCursor")
            if not cursor:
                return
        raise ContractError("Incomplete board metadata")

    async def catalog(self, tasks):
        board = tasks[0]["raw"].get("boardId") if tasks else None
        if not board:
            async for project in self.pages(
                "get_project_tree", {"id": self.s.yougile_project_id, "projectState": "active"}, "projects"
            ):
                if project["id"] == self.s.yougile_project_id:
                    for item in project["boards"]:
                        if any(c["id"] == self.s.yougile_inbox_id for c in item["columns"]):
                            board = item["id"]
        if not board:
            raise ContractError("Inbox board missing")
        required = {"Project", "Parent", "Источник"}
        result = {}
        async for sticker in self.pages("list_stickers", {"id": board}, "availableStickers"):
            title = sticker["title"]
            if title in required:
                states = sticker["availableStates"]
                if title in result or not isinstance(states, list) or not states:
                    raise ContractError("Invalid sticker catalog")
                result[title] = {"id": sticker["id"], "states": states}
        if result.keys() != required or "set_sticker" not in self.tools:
            raise ContractError("Required board stickers unavailable")
        return result

    async def set_stickers(self, task_id, stickers):
        for sticker_id, value in stickers.items():
            result = await self.call("set_sticker", {"id": task_id, "stickerId": sticker_id, "value": value})
            if result.get("result") != "ok":
                raise ContractError("Sticker write not acknowledged")
        task = await self.task(task_id)
        if any(task["raw"]["stickers"].get(k) != v for k, v in stickers.items()):
            raise ContractError("Sticker readback mismatch")
        return task

    def get_args(self, task_id):
        name = self.tool_name("get")
        args = {**self.s.mcp_get_extra, "id" if name == "get_task_data" else self.s.mcp_get_id_field: task_id}
        return fill_nullable(self.tools[name].inputSchema, args)

    async def task(self, task_id):
        raw = await self.call(self.tool_name("get"), self.get_args(task_id))
        if isinstance(raw, dict):
            for key in ("taskFullInfo", "task", "data", "result"):
                if isinstance(raw.get(key), dict):
                    raw = raw[key]
                    break
        task = task_record(raw)
        if not isinstance(raw.get("description"), str) or not task["title"]:
            raise ContractError("Full task description is missing")
        key = task_id.strip().casefold()
        short = (
            len(key) == 12
            and all(c in "0123456789abcdef" for c in key)
            and task["id"].lower().endswith("-" + key)
        )
        if not short and key not in (task["id"].casefold(), task["task_key"].casefold()):
            raise ContractError("Requested task identity was not confirmed")
        return task

    def comment_args(self, task_id, text):
        name = self.tool_name("comment")
        if name == "send_chat_message":
            # Never attach files, mention users or inject alternative HTML during confirmation.
            return {"chatId": task_id, "text": text, "textHtml": None, "attachmentUrls": None}
        return {
            **self.s.mcp_comment_extra,
            self.s.mcp_comment_id_field: task_id,
            self.s.mcp_comment_text_field: text,
        }

    def create_args(self, title, description):
        if self.tool_name("create") == "manage_tasks":
            task = {
                **self.s.mcp_create_extra,
                "id": None,
                "title": title,
                "columnId": self.s.yougile_inbox_id,
                "description": description,
                "color": "primary",
                "complete": None,
                "archived": None,
            }
            return {"tasks": [task]}
        return {
            **self.s.mcp_create_extra,
            self.s.mcp_create_column_field: self.s.yougile_inbox_id,
            self.s.mcp_create_title_field: title,
            self.s.mcp_create_description_field: description,
        }

    async def image_comment(self, task_id, files):
        if self.tool_name("comment") != "send_chat_message" or not 1 <= len(files) <= 10:
            raise ContractError("Image comments unavailable")
        args = self.comment_args(task_id, "Проявление проблемы")
        args["attachmentUrls"] = files
        result = await self.call("send_chat_message", args)
        if not isinstance(result, dict) or not result.get("messageId"):
            raise ContractError("Image comment not confirmed")

    async def comment(self, task_id, text, *, before_send=None):
        args = self.comment_args(task_id, text)
        raw = await self.call(self.tool_name("comment"), args, before_send=before_send)
        if not isinstance(raw, dict) or not raw.get("messageId"):
            raise ContractError("MCP did not confirm the created comment messageId")
        return raw

    async def create(self, title, description, *, on_created=None, before_send=None):
        name = self.tool_name("create")
        raw = await self.call(name, self.create_args(title, description), before_send=before_send)
        if name == "manage_tasks":
            ids = raw.get("createdTasks", []) if isinstance(raw, dict) else []
            if (
                not isinstance(ids, list)
                or len(ids) != 1
                or not isinstance(ids[0], str)
                or not ids[0]
                or raw.get("updatedTasks")
            ):
                raise ContractError("MCP did not confirm exactly one newly created task")
            if on_created:
                on_created(ids[0])
            created = await self.task(ids[0])
            if (
                created["column_id"] != self.s.yougile_inbox_id
                or created["project_id"] != self.s.yougile_project_id
            ):
                raise ContractError("Created task is outside the configured Inbox")
            return created
        if isinstance(raw, dict) and isinstance(raw.get("task"), dict):
            raw = raw["task"]
        task = task_record(raw)
        if not task["id"]:
            raise ContractError("Task creation response has no ID; check YouGile before retrying")
        return task


@asynccontextmanager
async def connection(settings, progress=None):
    report = progress or (lambda _: None)
    report("MCP: connecting and initializing…")
    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {settings.yougile_mcp_token.get_secret_value()}"},
        timeout=httpx.Timeout(settings.mcp_timeout_seconds, connect=10),
        follow_redirects=False,
    ) as client:
        async with streamable_http_client(settings.yougile_mcp_url, http_client=client) as (read, write, _):
            async with ClientSession(
                read, write, read_timeout_seconds=timedelta(seconds=settings.mcp_timeout_seconds)
            ) as session:
                await asyncio.wait_for(session.initialize(), settings.mcp_timeout_seconds)
                report("MCP: initialized; reading tools/list…")
                api = Yougile(settings, session)
                await api.discover()
                report(f"MCP: connected; {len(api.tools)} tools available")
                yield api
