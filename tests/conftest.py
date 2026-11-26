import pytest

from yougile_bot.settings import Settings
from yougile_bot.store import Store


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        admin_telegram_id=10001,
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
