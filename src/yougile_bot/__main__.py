import argparse
import asyncio
import json
import logging
import sys
import time

from jsonschema import validate

from .rules import load_rules
from .settings import Settings
from .yougile import connection


async def doctor(settings):
    settings.ensure_configured()
    _, digest = load_rules(settings.rules_root, settings.rules_entry, settings.rules_context_files)
    print("Rules SHA256:", digest)
    async with connection(settings) as api:
        names = [
            settings.mcp_search_tool,
            settings.mcp_get_tool,
            settings.mcp_create_tool,
            settings.mcp_comment_tool,
        ]
        for name in names:
            if name not in api.tools:
                print("Missing tool:", name)
                print("Available tools:", ", ".join(sorted(api.tools)))
                raise SystemExit(1)
            print(name, json.dumps(api.tools[name].inputSchema, ensure_ascii=False))
        # Only schema validation, never test writes.
        validate(api.search_args(), api.tools[settings.mcp_search_tool].inputSchema)
        validate(
            {**settings.mcp_get_extra, settings.mcp_get_id_field: "example-task-id"},
            api.tools[settings.mcp_get_tool].inputSchema,
        )
        validate(
            api.create_args("Example title", "Example description"),
            api.tools[settings.mcp_create_tool].inputSchema,
        )
        validate(
            api.comment_args("example-task-id", "Example comment"),
            api.tools[settings.mcp_comment_tool].inputSchema,
        )
        tasks = await api.inbox()
        print(f"MCP read OK: {len(tasks)} Inbox tasks. No writes performed.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", nargs="?", choices=["run", "doctor", "healthcheck"], default="run")
    args = parser.parse_args()
    settings = Settings()
    if args.command == "healthcheck":
        try:
            stamp = float((settings.data_dir / "heartbeat").read_text())
            if time.time() - stamp > 45:
                raise ValueError("Stale heartbeat")
        except (ValueError, OSError):
            sys.exit(1)
        return
    # Avoid third-party HTTP logs that may contain Telegram bot token URLs.
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for name in ("httpx", "httpcore", "openai", "aiogram"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    if args.command == "doctor":
        asyncio.run(doctor(settings))
    else:
        from .bot import run

        asyncio.run(run(settings))


if __name__ == "__main__":
    main()
