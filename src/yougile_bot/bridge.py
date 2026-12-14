"""Read-only local MCP adapter for Codex. All data comes from the official server."""

import json
import re
import sys

from mcp.server.fastmcp import FastMCP

from .rules import load_rules
from .settings import Settings
from .store import Store
from .yougile import connection


def run(request_id):
    s = Settings()
    store = Store(s.data_dir / "journal.sqlite3")
    server = FastMCP("yougile-intake-readonly")

    @server.tool()
    def read_task_writing_skill() -> str:
        """Read the configured original skill and its linked Markdown documents."""
        bundle, digest = load_rules(s.rules_root, s.rules_entry, s.rules_context_files)
        row = store.get(request_id)
        if not row or row["rules_hash"] != digest:
            raise ValueError("Rules changed while planning; retry with a consistent rule snapshot")
        store.patch(request_id, rules_read_hash=digest)
        return bundle

    @server.tool()
    async def read_entire_inbox() -> str:
        """Read every page of Inbox, every author's titles and descriptions. No other column scan."""
        async with connection(s) as api:
            tasks = await api.inbox()
            catalog = await api.catalog(tasks)
        evidence = {"complete": True, "tasks": tasks, "related": [], "catalog": catalog}
        store.patch(request_id, evidence=json.dumps(evidence, ensure_ascii=False))
        return json.dumps(evidence, ensure_ascii=False)

    @server.tool()
    async def read_related_task(task_id: str) -> str:
        """Read a task explicitly linked by an already read task; no arbitrary board exploration."""
        evidence = json.loads(store.get(request_id)["evidence"] or "{}")
        known = evidence.get("tasks", []) + evidence.get("related", [])
        # Accept only IDs actually present in explicit links/relationship fields, not prose IDs.
        linked = set()
        for task in known:
            raw = task["raw"]
            for value in re.findall(r'https://(?:ru\.)?yougile\.com/[^\s<>"\)]+', task["description"]):
                linked.update(re.findall(r"[A-Za-z0-9_-]+", value.split("#")[-1]))
            for key in (
                "relatedTaskIds",
                "linkedTaskIds",
                "parentId",
                "subtaskIds",
                "parentTaskIds",
                "subtasks",
            ):
                value = raw.get(key, [])
                values = value if isinstance(value, list) else [value]
                linked.update(item.get("id") if isinstance(item, dict) else item for item in values)
        if task_id not in linked:
            raise ValueError("Task is not explicitly related to a task already read")
        async with connection(s) as api:
            task = await api.task(task_id)
        evidence.setdefault("related", []).append(task)
        store.patch(request_id, evidence=json.dumps(evidence, ensure_ascii=False))
        return json.dumps(task, ensure_ascii=False)

    server.run(transport="stdio")


if __name__ == "__main__":
    run(sys.argv[1])
