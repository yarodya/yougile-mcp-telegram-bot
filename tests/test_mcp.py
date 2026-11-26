from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from yougile_bot.yougile import ContractError, Yougile, page_data


def api_for(settings, responses):
    api = Yougile(settings, None)
    api.tools[settings.mcp_search_tool] = SimpleNamespace(inputSchema={"properties": {"cursor": {}}})
    api.call = AsyncMock(side_effect=responses)
    return api


async def test_read_all_pages_all_authors_only_inbox(settings):
    api = api_for(
        settings,
        [
            {
                "tasks": [
                    {
                        "id": "a",
                        "columnId": "inbox",
                        "title": "A",
                        "description": "Full description",
                        "assigned": ["colleague"],
                    }
                ],
                "nextCursor": "page2",
            },
            {
                "tasks": [{"id": "b", "title": "B", "columnId": "inbox", "description": "Expected result"}],
                "nextCursor": None,
            },
        ],
    )
    tasks = await api.inbox()
    assert [t["id"] for t in tasks] == ["a", "b"]
    for args in api.call.call_args_list:
        payload = args.args[1]
        assert payload["columnId"] == "inbox"
        assert payload["projectId"] == "project"
        assert not any("assign" in key for key in payload)
    assert api.call.call_args_list[1].args[1]["cursor"] == "page2"


async def test_other_column_fails_closed(settings):
    api = api_for(settings, [{"tasks": [{"id": "x", "columnId": "backlog"}], "nextCursor": None}])
    with pytest.raises(ContractError, match="Inbox"):
        await api.inbox()


def test_missing_pagination_is_not_treated_as_empty_backlog():
    with pytest.raises(ContractError, match="completeness"):
        page_data({"tasks": []})


async def test_cursor_loop_fails_closed(settings):
    api = api_for(settings, [{"tasks": [], "nextCursor": "same"}] * 2)
    with pytest.raises(ContractError, match="Repeated"):
        await api.inbox()


def test_no_author_filter(settings):
    settings.mcp_search_extra = {"assigned": "me"}
    api = api_for(settings, [])
    with pytest.raises(ContractError, match="participants"):
        api.search_args()


async def test_search_summary_without_description_fetches_full_task(settings):
    api = api_for(settings, [{"tasks": [{"id": "x", "columnId": "inbox"}], "nextCursor": None}])
    api.task = AsyncMock(
        return_value={
            "id": "x",
            "title": "Summary",
            "description": "Only here is the duplicate problem",
            "column_id": "inbox",
            "project_id": "project",
            "raw": {},
        }
    )
    tasks = await api.inbox()
    api.task.assert_awaited_once_with("x")
    assert "duplicate problem" in tasks[0]["description"]


@pytest.mark.parametrize("structured", [True, False])
def test_mcp_error_envelope_cannot_be_reported_as_success(structured):
    from mcp.types import CallToolResult, TextContent

    from yougile_bot.yougile import unpack

    payload = {"success": False, "error": "Permission denied"}
    result = CallToolResult(
        content=[] if structured else [TextContent(type="text", text='{"success":false,"error":"Denied"}')],
        structuredContent=payload if structured else None,
    )
    with pytest.raises(ContractError, match="unsuccessful"):
        unpack(result)
