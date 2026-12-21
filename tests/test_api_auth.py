from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import RateLimitError
from pydantic import SecretStr

from yougile_bot.audio import transcribe
from yougile_bot.errors import OperationError, api_failure


def test_planning_always_needs_api_key(settings):
    settings.openai_api_key = SecretStr("")
    settings.audio_transcription_enabled = False
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        settings.ensure_configured()


async def test_disabled_audio_does_not_download_or_call_api(settings):
    settings.audio_transcription_enabled = False
    bot = SimpleNamespace(download=AsyncMock())
    with pytest.raises(OperationError, match="Распознавание аудио отключено"):
        await transcribe(bot, SimpleNamespace(), settings)
    bot.download.assert_not_awaited()


def test_audio_quota_error_is_distinguished_from_rate_limit():
    response = httpx.Response(
        429, request=httpx.Request("POST", "https://api.openai.com/v1/audio/transcriptions")
    )
    error = RateLimitError("private-details", response=response, body={"code": "insufficient_quota"})
    assert api_failure(error).code == "api_quota"
