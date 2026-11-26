"""Only the official remote MCP protocol is used here; no REST API fallback."""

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
    if isinstance(payload, dict) and (payload.get("error") or payload.get("success") is False):
        raise ContractError("MCP reported an unsuccessful operation")
    return payload


def unpack(result):
    if result.isError:
        raise ContractError("MCP returned an error; operation was not confirmed")
    if result.structuredContent is not None:
        return checked_payload(result.structuredContent)
    parts = [p.text for p in result.content if p.type == "text"]
    for text in parts:
        try:
            return checked_payload(json.loads(text))
        except ValueError:
            pass
    raise ContractError("MCP response is not structured JSON; inspect with doctor and adapt the contract")


def task_record(raw):
    if not isinstance(raw, dict):
        raise ContractError("Invalid task record")
    return {
        "id": str(raw.get("id") or raw.get("taskId") or raw.get("task_id") or ""),
        "title": raw.get("title") or raw.get("name") or "",
        "description": raw.get("description") or "",
        "column_id": str(raw.get("columnId") or raw.get("column_id") or ""),
        "project_id": str(raw.get("projectId") or raw.get("project_id") or ""),
        "raw": raw,
    }


def page_data(raw):
    """Recognize explicit pagination only; ambiguous responses fail closed."""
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
    cursor = raw.get("nextCursor", raw.get("next_cursor"))
    if "nextCursor" in raw or "next_cursor" in raw:
        return records, cursor
    paging = raw.get("paging", raw.get("pagination", {}))
    if isinstance(paging, dict):
        if "nextCursor" in paging:
            return records, paging["nextCursor"]
        if "next" in paging and paging["next"] is False:
            return records, None
        if "hasMore" in paging and paging["hasMore"] is False:
            return records, None
    if raw.get("hasMore") is False or raw.get("has_more") is False:
        return records, None
    if isinstance(raw.get("total"), int) and raw["total"] <= len(records):
        return records, None
    raise ContractError("Search completeness cannot be verified: no supported pagination metadata")


class Yougile:
    def __init__(self, settings: Settings, session: ClientSession):
        self.s = settings
        self.session = session
        self.tools = {}

    async def discover(self):
        cursor = None
        while True:
            result = await self.session.list_tools(cursor=cursor)
            self.tools.update({t.name: t for t in result.tools})
            cursor = result.nextCursor
            if not cursor:
                break

    async def call(self, name, args):
        if name not in self.tools:
            raise ContractError(f"MCP tool {name!r} not found; run doctor and configure MCP_* bindings")
        validate(args, self.tools[name].inputSchema)
        return unpack(await self.session.call_tool(name, args, read_timeout_seconds=timedelta(seconds=90)))

    def search_args(self, cursor=None):
        s = self.s
        args = dict(s.mcp_search_extra)
        for field, value in [
            (s.mcp_search_column_field, s.yougile_inbox_id),
            (s.mcp_search_project_field, s.yougile_project_id),
            (s.mcp_search_company_field, s.yougile_company_id),
        ]:
            if field:
                schema = self.tools[s.mcp_search_tool].inputSchema.get("properties", {}).get(field, {})
                args[field] = [value] if schema.get("type") == "array" else value
        if any("assign" in k.lower() or "author" in k.lower() for k in args):
            raise ContractError("Inbox search must include all participants")
        properties = self.tools[s.mcp_search_tool].inputSchema.get("properties", {})
        if "cursor" in properties:
            args["cursor"] = cursor
        elif cursor:
            raise ContractError("Server pagination requires an unsupported cursor field")
        return args

    async def inbox(self):
        tasks, cursor, seen = [], None, set()
        for _ in range(100):
            raw = await self.call(self.s.mcp_search_tool, self.search_args(cursor))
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

    async def task(self, task_id):
        raw = await self.call(
            self.s.mcp_get_tool,
            {
                **self.s.mcp_get_extra,
                self.s.mcp_get_id_field: task_id,
            },
        )
        if isinstance(raw, dict):
            for key in ("task", "data", "result"):
                if isinstance(raw.get(key), dict):
                    raw = raw[key]
                    break
        task = task_record(raw)
        if not isinstance(raw.get("description"), str) or not task["title"]:
            raise ContractError("Full task description is missing")
        if task["id"] != task_id:
            raise ContractError("Requested task identity was not confirmed")
        return task

    def comment_args(self, task_id, text):
        return {
            **self.s.mcp_comment_extra,
            self.s.mcp_comment_id_field: task_id,
            self.s.mcp_comment_text_field: text,
        }

    def create_args(self, title, description):
        return {
            **self.s.mcp_create_extra,
            self.s.mcp_create_column_field: self.s.yougile_inbox_id,
            self.s.mcp_create_title_field: title,
            self.s.mcp_create_description_field: description,
        }

    async def comment(self, task_id, text):
        return await self.call(self.s.mcp_comment_tool, self.comment_args(task_id, text))

    async def create(self, title, description):
        raw = await self.call(self.s.mcp_create_tool, self.create_args(title, description))
        if isinstance(raw, dict) and isinstance(raw.get("task"), dict):
            raw = raw["task"]
        task = task_record(raw)
        if not task["id"]:
            raise ContractError("Task creation response has no ID; check YouGile before retrying")
        return task


@asynccontextmanager
async def connection(settings):
    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {settings.yougile_mcp_token.get_secret_value()}"},
        timeout=httpx.Timeout(90),
        follow_redirects=False,
    ) as client:
        async with streamable_http_client(settings.yougile_mcp_url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                api = Yougile(settings, session)
                await api.discover()
                yield api
