import pytest

from yougile_bot.settings import Settings
from yougile_bot.store import Store


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        admin_telegram_id=10001,
        audio_transcription_enabled=True,
        telegram_bot_token="12345:test-token",
        openai_api_key="test",
        yougile_mcp_token="test",
        yougile_company_id="company",
        yougile_project_id="project",
        yougile_inbox_id="inbox",
        yougile_team_url="https://yougile.com/team/example/",
        data_dir=tmp_path,
        rules_root=tmp_path / "rules",
    )


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "journal.sqlite3")


@pytest.fixture
def planning(settings, monkeypatch):
    import json
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx
    from openai import AsyncOpenAI

    from yougile_bot import planner

    settings.allowed_telegram_ids = "1"
    settings.rules_root.mkdir()
    (settings.rules_root / settings.rules_entry).write_text("Original test rules")
    settings.openai_project_id = "proj_test"
    task = {
        "id": "one",
        "title": "First",
        "column_title": "Inbox",
        "description": "Text",
        "raw": {"secret": "private", "subtasks": ["two"]},
    }
    api = AsyncMock()
    api.inbox.return_value = [task]
    api.catalog.return_value = {k: {"states": [k]} for k in ("Project", "Parent", "Источник")}
    api.task.return_value = {**task, "id": "two", "project_id": "project"}

    @asynccontextmanager
    async def connect(_):
        yield api

    state = SimpleNamespace(
        api=api,
        connect=connect,
        requests=[],
        status=200,
        matches=[1],
        proposal={
            "title": "Draft",
            "description": "Facts",
            "stickers": {"project": None, "parent": None, "source": None},
        },
    )

    def respond(req):
        assert req.url.path == "/v1/responses"
        assert req.headers["OpenAI-Project"] == "proj_test"
        state.requests.append(json.loads(req.content))
        if state.status != 200:
            return httpx.Response(
                state.status, json={"error": {"code": "insufficient_quota", "message": "private"}}
            )
        return httpx.Response(
            200,
            json={
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "id": "msg_1",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {"matches": state.matches}
                                    if "matches"
                                    in state.requests[-1]["text"]["format"]["schema"]["properties"]
                                    else state.proposal
                                ),
                                "annotations": [],
                            }
                        ],
                    }
                ],
            },
        )

    def client(**kwargs):
        return AsyncOpenAI(
            **{**kwargs, "max_retries": 0},
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        )

    monkeypatch.setattr(planner, "AsyncOpenAI", client)
    return state
