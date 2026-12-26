import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from jsonschema import validate
from mcp.types import CallToolResult, TextContent

from yougile_bot.__main__ import diagnosis, doctor
from yougile_bot.service import Service
from yougile_bot.yougile import ContractError, Yougile

SCHEMAS = json.loads((Path(__file__).parent / "fixtures/yougile_tools.json").read_text())
TASK = {
    "id": "technical-id",
    "taskId": "DEMO-17",
    "title": "Example problem",
    "description": "Expected outcome",
    "columnId": "inbox",
    "projectId": "project",
}


def response(payload):
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))])


@pytest.fixture
def api(settings):
    client = Yougile(settings, SimpleNamespace(call_tool=AsyncMock()))
    client.tools = {name: SimpleNamespace(inputSchema=schema) for name, schema in SCHEMAS.items()}
    return client


@pytest.mark.parametrize("legacy", [False, True])
def test_arguments_match_actual_official_schemas(api, legacy):
    if legacy:
        api.s.mcp_get_tool = "get_task"
        api.s.mcp_create_tool = "create_task"
        api.s.mcp_comment_tool = "send_task_message"
        api.s.mcp_comment_id_field = "taskId"
        api.s.mcp_search_company_field = "companyId"
    args = {
        "search": api.search_args(),
        "get": api.get_args("technical-id"),
        "create": api.create_args("Title", "Description"),
        "comment": api.comment_args("technical-id", "Exact comment"),
    }
    for operation, payload in args.items():
        validate(payload, SCHEMAS[api.tool_name(operation)])
    assert args["search"]["assignedUserIds"] is None
    assert args["search"]["titleContains"] is None
    assert "companyId" not in args["search"]
    assert args["create"]["tasks"][0]["id"] is None
    assert args["comment"] == {
        "chatId": "technical-id",
        "text": "Exact comment",
        "textHtml": None,
        "attachmentUrls": None,
    }


@pytest.mark.parametrize(
    "filter_name,value",
    [
        ("assignedUserIds", ["me"]),
        ("titleContains", "specific"),
        ("stickerId", "some-sticker"),
        ("complete", False),
        ("boardId", "another-board"),
        ("archived", True),
    ],
)
def test_filters_cannot_hide_duplicates(api, filter_name, value):
    api.s.mcp_search_extra = {filter_name: value}
    with pytest.raises(ContractError):
        api.search_args()


async def test_full_card_uses_real_envelope_and_canonical_identity(api):
    api.session.call_tool.return_value = response(
        {"taskFullInfo": {**TASK, "columnTitle": "Code review"}, "nextCursor": None, "totalMessages": 0}
    )
    task = await api.task("DEMO-17")
    assert task["id"] == "technical-id"
    assert task["task_key"] == "DEMO-17"
    assert task["column_title"] == "Code review"
    assert api.session.call_tool.call_args.args == ("get_task_data", {"id": "DEMO-17", "cursor": None})


async def test_live_search_shape_is_fully_read(api):
    api.session.call_tool.return_value = response({"items": [TASK], "nextCursor": None, "totalItems": 1})
    tasks = await api.inbox()
    assert tasks[0]["id"] == "technical-id"
    assert api.session.call_tool.await_count == 1


async def test_creation_is_exactly_one_new_task_followed_by_read(api):
    api.session.call_tool.side_effect = [
        response({"createdTasks": ["technical-id"], "updatedTasks": [], "errors": []}),
        response({"taskFullInfo": TASK, "nextCursor": None, "totalMessages": 0}),
    ]
    created = await api.create("Title", "Exact preview description")
    calls = api.session.call_tool.call_args_list
    assert [call.args[0] for call in calls] == ["manage_tasks", "get_task_data"]
    assert calls[0].args[1]["tasks"] == [
        {
            "id": None,
            "title": "Title",
            "columnId": "inbox",
            "description": "Exact preview description",
            "color": "primary",
            "complete": None,
            "archived": None,
        }
    ]
    assert created["task_key"] == "DEMO-17"


async def test_per_task_errors_are_not_success(api):
    api.session.call_tool.return_value = response(
        {"createdTasks": [], "updatedTasks": [], "errors": ["Denied"]}
    )
    with pytest.raises(ContractError, match="unsuccessful"):
        await api.create("Title", "Description")
    assert api.session.call_tool.await_count == 1


@pytest.mark.parametrize("payload,success", [({"messageId": "message-id"}, True), ({"success": True}, False)])
async def test_comment_requires_authoritative_message_id(api, payload, success):
    api.session.call_tool.return_value = response(payload)
    if success:
        assert (await api.comment("technical-id", "Exact preview text"))["messageId"] == "message-id"
    else:
        with pytest.raises(ContractError, match="messageId"):
            await api.comment("technical-id", "Exact preview text")
    assert api.session.call_tool.await_count == 1


def test_company_id_is_not_required(settings):
    settings.yougile_company_id = ""
    settings.ensure_configured()


def test_public_task_key_is_used_in_link(settings, store):
    assert Service(settings, store).task_url("technical-id", "DEMO-17").endswith("#DEMO-17")


def test_network_failure_is_unwrapped_without_credentials():
    error = ExceptionGroup(
        "transport", [ExceptionGroup("session", [httpx.ConnectTimeout("sensitive-url-and-token")])]
    )
    text = diagnosis(error)
    assert "timeout" in text.lower()
    assert "sensitive" not in text


async def test_doctor_can_discover_ids_before_they_are_configured(settings, api, monkeypatch, capsys):
    from contextlib import asynccontextmanager

    import yougile_bot.__main__ as cli

    settings.rules_root.mkdir()
    (settings.rules_root / settings.rules_entry).write_text("Public rules")
    settings.yougile_project_id = ""
    settings.yougile_inbox_id = ""
    api.call = AsyncMock(
        return_value={
            "projects": [
                {
                    "id": "project",
                    "title": "Example",
                    "boards": [{"title": "Development", "columns": [{"id": "inbox", "title": "Inbox"}]}],
                }
            ],
            "nextCursor": None,
        }
    )

    @asynccontextmanager
    async def connect(_, progress=None):
        yield api

    monkeypatch.setattr(cli, "connection", connect)
    await doctor(settings)
    text = capsys.readouterr().out
    assert "YOUGILE_PROJECT_ID=project" in text
    assert "YOUGILE_INBOX_ID=inbox" in text
    assert api.call.call_args.args[0] == "get_project_tree"


async def test_missing_tool_raises_contract_error_not_system_exit(api, settings, monkeypatch):
    from contextlib import asynccontextmanager

    import yougile_bot.__main__ as cli

    settings.rules_root.mkdir()
    (settings.rules_root / settings.rules_entry).write_text("Public rules")
    del api.tools["get_task_data"]

    @asynccontextmanager
    async def connect(_, progress=None):
        yield api

    monkeypatch.setattr(cli, "connection", connect)
    with pytest.raises(ContractError, match="get_task_data"):
        await doctor(settings)


async def test_initialization_has_a_finite_timeout(settings, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    import yougile_bot.yougile as transport

    settings.mcp_timeout_seconds = 0.01
    initialized = asyncio.Event()

    @asynccontextmanager
    async def stream(*args, **kwargs):
        yield None, None, None

    class Session:
        def __init__(self, *args, **kwargs):
            assert kwargs["read_timeout_seconds"].total_seconds() == 0.01

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def initialize(self):
            await initialized.wait()

    monkeypatch.setattr(transport, "streamable_http_client", stream)
    monkeypatch.setattr(transport, "ClientSession", Session)
    stages = []
    with pytest.raises(TimeoutError):
        async with transport.connection(settings, progress=stages.append):
            pytest.fail("Connection must not be yielded before initialization")
    assert stages == ["MCP: connecting and initializing…"]


@pytest.mark.parametrize(
    "created,updated",
    [([], []), (["one", "two"], []), (["one"], ["modified"]), ([123], []), ("x", []), (None, [])],
)
async def test_ambiguous_batch_result_is_not_accepted_or_retried(api, created, updated):
    api.session.call_tool.return_value = response(
        {"createdTasks": created, "updatedTasks": updated, "errors": []}
    )
    with pytest.raises(ContractError, match="exactly one"):
        await api.create("Title", "Description")
    assert api.session.call_tool.await_count == 1


@pytest.mark.parametrize("missing", [True, False])
async def test_board_stickers_checked_after_write(api, missing):
    """Проверяем каталог пустого Inbox и фактические значения после подтверждения."""
    labels = {"Project": "npvpn", "Parent": "Трафик", "Источник": "Родион"}
    stickers = [{"title": k, "id": str(i), "availableStates": [v]} for i, (k, v) in enumerate(labels.items())]
    selected = {str(i): v for i, v in enumerate(labels.values())}
    tree = {"projects": [{"id": "project", "boards": [{"id": "board", "columns": [{"id": "inbox"}]}]}]}
    api.session.call_tool.side_effect = [
        response(tree),
        response({"availableStickers": stickers[:1], "nextCursor": "next"}),
        response({"availableStickers": stickers[1:], "nextCursor": None}),
        *[response({"result": "ok"}) for _ in selected],
        response({"taskFullInfo": {**TASK, "stickers": {} if missing else selected}}),
    ]
    catalog = await api.catalog([])
    assert {catalog[k]["id"]: v for k, v in labels.items()} == selected
    if missing:
        with pytest.raises(ContractError, match="readback"):
            await api.set_stickers("technical-id", selected)
    else:
        assert (await api.set_stickers("technical-id", selected))["id"] == "technical-id"
    assert [c.args[1] for c in api.session.call_tool.call_args_list if c.args[0] == "set_sticker"] == [
        {"id": "technical-id", "stickerId": k, "value": v} for k, v in selected.items()
    ]


async def test_image_comment_requires_message_id(api):
    """Резервное сообщение передаёт файлы по схеме MCP и требует подтверждения."""
    urls = ["https://yougile.com/user-data/one.png", "https://yougile.com/user-data/two.jpg"]
    api.session.call_tool.side_effect = [response({"messageId": "ok"}), response({})]
    await api.image_comment("technical-id", urls)
    name, args = api.session.call_tool.await_args.args
    assert name == "send_chat_message"
    assert args["chatId"] == "technical-id" and args["attachmentUrls"] == urls
    with pytest.raises(ContractError):
        await api.image_comment("technical-id", urls)


@pytest.mark.parametrize("key", ["demo-17", "123456789abc", "abcdef123456"])
async def test_link_identity(api, key):
    from yougile_bot.planner import related_ids

    task = {**TASK, "id": "10000000-0000-0000-0000-123456789abc"}
    api.session.call_tool.return_value = response({"taskFullInfo": task})
    fragment = key if "-" in key else "chat:" + key
    (link,) = related_ids([dict(id="other", raw={}, description="https://yougile.com/team/x/#" + fragment)])
    if key == "abcdef123456":
        with pytest.raises(ContractError):
            await api.task(link)
    else:
        assert (await api.task(link))["id"] == task["id"]


async def test_preflight_does_not_enter_writing_on_invalid_arguments(api):
    from unittest.mock import Mock

    from jsonschema.exceptions import ValidationError

    marker = Mock()
    with pytest.raises(ValidationError):
        await api.create(42, "Description", before_send=marker)
    marker.assert_not_called()
    api.session.call_tool.assert_not_awaited()
