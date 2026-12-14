import argparse
import asyncio
import logging
import sys
import time

import httpx
from jsonschema.exceptions import ValidationError as SchemaError

from . import codex_auth
from .errors import OperationError
from .rules import load_rules
from .settings import Settings
from .yougile import ContractError, connection


def progress(message):
    print(message, flush=True)


async def doctor(settings):
    settings.ensure_configured(require_target=False)
    _, digest = load_rules(settings.rules_root, settings.rules_entry, settings.rules_context_files)
    progress(f"Rules SHA256: {digest}")
    async with connection(settings, progress=progress) as api:
        names = {operation: api.tool_name(operation) for operation in ("search", "get", "create", "comment")}
        for operation, name in names.items():
            progress(f"MCP {operation}: {name}")
        if not settings.yougile_project_id or not settings.yougile_inbox_id:
            progress("Project/Inbox IDs are missing. Reading project tree (no writes)…")
            cursor, seen = None, set()
            for _ in range(100):
                tree = await api.call(
                    "get_project_tree",
                    {"id": settings.yougile_project_id or None, "cursor": cursor, "projectState": "active"},
                )
                for project in tree.get("projects", []):
                    progress(f"Project: {project['title']}  YOUGILE_PROJECT_ID={project['id']}")
                    for board in project.get("boards", []):
                        for column in board.get("columns", []):
                            progress(
                                f"  {board['title']} / {column['title']}  YOUGILE_INBOX_ID={column['id']}"
                            )
                if "nextCursor" not in tree:
                    raise ContractError("Project tree pagination metadata is missing")
                cursor = tree["nextCursor"]
                if not cursor:
                    progress("Set project/Inbox IDs in .env and rerun doctor. No writes performed.")
                    return
                if cursor in seen:
                    raise ContractError("Repeated project tree cursor")
                seen.add(cursor)
            raise ContractError("Project tree exceeded 100 pages")
        for operation, arguments in (
            ("search", api.search_args()),
            ("get", api.get_args("example-task-id")),
            ("create", api.create_args("Example title", "Example description")),
            ("comment", api.comment_args("example-task-id", "Example comment")),
        ):
            api.arguments(names[operation], arguments)
        progress("MCP: schemas validated; reading all Inbox pages…")
        tasks = await api.inbox()
        catalog = await api.catalog(tasks)
        for sticker in catalog.values():
            api.arguments(
                "set_sticker",
                {"id": "example-task-id", "stickerId": sticker["id"], "value": sticker["states"][0]},
            )
        if not settings.yougile_rest_token.get_secret_value().strip():
            progress("YOUGILE_REST_TOKEN is missing. Image publication is disabled.")
        if tasks:
            progress("MCP: checking get_task_data on one Inbox task…")
            await api.task(tasks[0]["id"])
        progress(f"MCP read OK: {len(tasks)} Inbox tasks. No writes performed.")
        progress("Write payloads passed schema validation; live writes were NOT tested.")
        try:
            progress(await codex_auth.status(settings))
        except OperationError as error:
            progress(str(error))


def error_leaves(error):
    if isinstance(error, BaseExceptionGroup):
        return [item for child in error.exceptions for item in error_leaves(child)]
    return [error]


def diagnosis(error):
    parts = []
    for item in error_leaves(error):
        if isinstance(item, (TimeoutError, httpx.TimeoutException)):
            parts.append("MCP timeout: check VPS/Docker connectivity, endpoint and proxy settings.")
        elif isinstance(item, httpx.HTTPStatusError):
            status = item.response.status_code
            suffix = " Check YOUGILE_MCP_TOKEN and connection permissions." if status in (401, 403) else ""
            parts.append(f"MCP HTTP {status}.{suffix}")
        elif isinstance(item, httpx.RequestError):
            parts.append("MCP network error: " + type(item).__name__)
        elif isinstance(item, (ContractError, OperationError)):
            parts.append(str(item))
        elif isinstance(item, SchemaError):
            path = ".".join(str(x) for x in item.absolute_path) or "<root>"
            parts.append(f"MCP schema mismatch at {path}; review MCP_* settings (no secret values printed).")
        elif type(item) is ValueError:
            parts.append(str(item))
        elif isinstance(item, OSError):
            parts.append(
                "Local files unavailable: " + type(item).__name__ + "; check rules mount permissions."
            )
        else:
            parts.append(type(item).__name__ + ": check .env and rule paths.")
    return "\n".join(dict.fromkeys(parts))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        nargs="?",
        choices=["run", "doctor", "healthcheck", "codex-login", "codex-status"],
        default="run",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("yougile_bot").setLevel(logging.INFO)
    for name in ("httpx", "httpcore", "openai", "aiogram"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    try:
        settings = Settings()
        if args.command == "codex-login":
            codex_auth.login(settings)
        elif args.command == "codex-status":
            progress(asyncio.run(codex_auth.status(settings)))
        elif args.command == "healthcheck":
            stamp = float((settings.data_dir / "heartbeat").read_text())
            if time.time() - stamp > 45:
                raise ValueError("Stale heartbeat")
        elif args.command == "doctor":
            asyncio.run(doctor(settings))
        else:
            from .bot import run

            asyncio.run(run(settings))
    except Exception as error:
        print(diagnosis(error), file=sys.stderr, flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
