from pathlib import Path

from pydantic import Field, PositiveInt, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)
    telegram_bot_token: SecretStr
    admin_telegram_id: int = Field(gt=0)
    report_admin_ids: str = ""
    telegram_sources: dict[PositiveInt, str] = Field(default_factory=dict, repr=False)
    public_intake: bool = True
    allowed_telegram_ids: str = ""
    openai_api_key: SecretStr = SecretStr("")
    transcription_model: str = "gpt-4o-mini-transcribe"
    openai_project_id: str = ""
    audio_transcription_enabled: bool = False
    openai_search_model: str = Field(default="gpt-5.4-mini", min_length=1)
    openai_model: str = Field(default="gpt-6.3-astra", min_length=1)
    yougile_mcp_url: str = "https://ru.yougile.com/data/ai/mcp"
    yougile_rest_token: SecretStr = SecretStr("")
    yougile_mcp_token: SecretStr
    yougile_company_id: str = ""
    yougile_project_id: str = ""
    yougile_inbox_id: str = ""
    yougile_team_url: str
    mcp_search_tool: str = "search_tasks"
    mcp_get_tool: str = "get_task_data"
    mcp_create_tool: str = "manage_tasks"
    mcp_comment_tool: str = "send_chat_message"
    mcp_search_column_field: str = "columnId"
    mcp_search_project_field: str = "projectId"
    mcp_search_company_field: str = ""
    mcp_get_id_field: str = "id"
    mcp_create_column_field: str = "columnId"
    mcp_create_title_field: str = "title"
    mcp_create_description_field: str = "description"
    mcp_comment_id_field: str = "chatId"
    mcp_comment_text_field: str = "text"
    mcp_search_extra: dict = {}
    mcp_get_extra: dict = {}
    mcp_create_extra: dict = {}
    mcp_comment_extra: dict = {}
    rules_root: Path = Path("rules")
    rules_entry: str = "task-writing.md"
    rules_context_files: str = ""
    data_dir: Path = Path("data")
    mcp_timeout_seconds: float = Field(default=30, gt=0, le=300)
    openai_timeout_seconds: int = Field(default=300, gt=0)
    max_audio_bytes: int = 19_000_000
    max_pending_requests: int = 50

    @field_validator("yougile_team_url")
    @classmethod
    def valid_team_url(cls, value):
        from urllib.parse import urlsplit

        url = urlsplit(value)
        if url.scheme != "https" or url.netloc != "yougile.com" or not url.path.startswith("/team/"):
            raise ValueError("YOUGILE_TEAM_URL must be https://yougile.com/team/<team>/")
        if url.query or url.fragment or "REPLACE_ME" in value:
            raise ValueError("Provide your company team URL without query/fragment")
        return value.rstrip("/") + "/"

    @field_validator("telegram_sources")
    @classmethod
    def source_names(cls, value):
        if any(not name.strip() for name in value.values()):
            raise ValueError("Telegram source names cannot be empty")
        return {uid: name.strip() for uid, name in value.items()}

    def catalog_for_sender(self, catalog, uid):
        """Only the sender bound to a personal source may select it."""
        if not self.telegram_sources:
            return catalog
        source = catalog["Источник"]
        bound = self.telegram_sources.get(uid)
        reserved = {name.casefold() for name in self.telegram_sources.values()}
        states = [
            name
            for name in source["states"]
            if (name.casefold() == bound.casefold() if bound else name.casefold() not in reserved)
        ]
        return {**catalog, "Источник": {**source, "states": states}}

    @property
    def report_recipients(self) -> set[int]:
        return {
            self.admin_telegram_id,
            *(int(x.strip()) for x in self.report_admin_ids.split(",") if x.strip()),
        }

    @field_validator("report_admin_ids")
    @classmethod
    def personal_chats(cls, value):
        if any(int(x.strip()) <= 0 for x in value.split(",") if x.strip()):
            raise ValueError("Use positive Telegram user IDs")
        return value

    @property
    def allowed_ids(self) -> set[int]:
        return {
            self.admin_telegram_id,
            *(int(x.strip()) for x in self.allowed_telegram_ids.split(",") if x.strip()),
        }

    def ensure_configured(self, *, require_target=True):
        required = [self.telegram_bot_token, self.yougile_mcp_token, self.openai_api_key]
        if any(not x.get_secret_value().strip() for x in required):
            raise ValueError("Fill TELEGRAM_BOT_TOKEN, YOUGILE_MCP_TOKEN and OPENAI_API_KEY")
        if require_target and not all([self.yougile_project_id, self.yougile_inbox_id]):
            raise ValueError("Fill YOUGILE_PROJECT_ID and YOUGILE_INBOX_ID")
        if not self.allowed_ids:
            raise ValueError("At least one Telegram ID is required")
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
