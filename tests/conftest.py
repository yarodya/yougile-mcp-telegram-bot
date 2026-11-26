import pytest

from yougile_bot.settings import Settings
from yougile_bot.store import Store


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        admin_telegram_id=10001,
        codex_auth_mode="api_key",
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
def fake_codex(settings, tmp_path, monkeypatch):
    import asyncio
    import sys

    from test_planner import FAKE_CODEX

    settings.rules_root.mkdir()
    (settings.rules_root / settings.rules_entry).write_text("Original test rules")
    script = tmp_path / "fake_codex_shared.py"
    script.write_text(FAKE_CODEX)
    original = asyncio.create_subprocess_exec

    async def launch(command, *args, **kwargs):
        assert command == "codex"
        return await original(sys.executable, str(script), *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
