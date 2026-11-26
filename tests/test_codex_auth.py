import json
import os
import tomllib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import RateLimitError
from pydantic import SecretStr

from yougile_bot import codex_auth
from yougile_bot.audio import transcribe
from yougile_bot.errors import OperationError, api_failure, codex_failure
from yougile_bot.planner import Planner


def chatgpt(settings):
    settings.codex_auth_mode = "chatgpt"
    settings.audio_transcription_enabled = False
    settings.openai_api_key = SecretStr("")
    return settings


def test_text_mode_needs_no_api_key(settings):
    chatgpt(settings).ensure_configured()


def test_api_mode_and_enabled_audio_require_key(settings):
    settings.openai_api_key = SecretStr("")
    with pytest.raises(ValueError):
        settings.ensure_configured()
    chatgpt(settings).audio_transcription_enabled = True
    with pytest.raises(ValueError):
        settings.ensure_configured()


def test_subscription_environment_cannot_fall_back_to_api(settings):
    chatgpt(settings)
    env = codex_auth.environment(
        settings,
        {
            "OPENAI_API_KEY": "old",
            "CODEX_API_KEY": "old",
            "CODEX_ACCESS_TOKEN": "old",
            "OPENAI_BASE_URL": "other",
            "YOUGILE_MCP_TOKEN": "preserve",
        },
    )
    assert not {"OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL"} & env.keys()
    assert env["YOUGILE_MCP_TOKEN"] == "preserve"
    assert env["CODEX_HOME"] == str(settings.data_dir / "codex")


def test_device_login_uses_persistent_home_without_touching_cached_credentials(settings, monkeypatch):
    chatgpt(settings)
    auth = codex_auth.home(settings) / "auth.json"
    auth.write_text("existing-cache")
    called = []
    monkeypatch.setattr(os, "execvpe", lambda *args: called.append(args))
    monkeypatch.setattr(os, "umask", lambda _: 0)
    codex_auth.login(settings)
    _, argv, env = called[0]
    assert argv == ["codex", "login", "--device-auth"]
    assert env["CODEX_HOME"] == str(auth.parent)
    assert "CODEX_API_KEY" not in env
    config = tomllib.loads((auth.parent / "config.toml").read_text())
    assert config["forced_login_method"] == "chatgpt"
    assert config["cli_auth_credentials_store"] == "file"
    assert auth.read_text() == "existing-cache"


@pytest.mark.parametrize(
    "output,returncode,ok",
    [
        (b"Logged in using ChatGPT", 0, True),
        (b"Not logged in", 1, False),
        (b"Logged in using an API key", 0, False),
    ],
)
async def test_status_checks_auth_method_without_leaking_output(
    settings, monkeypatch, output, returncode, ok
):
    chatgpt(settings)
    process = SimpleNamespace(communicate=AsyncMock(return_value=(output, b"")), returncode=returncode)
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr("asyncio.create_subprocess_exec", launch)
    if ok:
        assert "ChatGPT" in await codex_auth.status(settings)
    else:
        with pytest.raises(OperationError, match="не авторизован"):
            await codex_auth.status(settings)
    assert "CODEX_API_KEY" not in launch.call_args.kwargs["env"]


async def test_disabled_audio_does_not_download_or_call_api(settings):
    chatgpt(settings)
    bot = SimpleNamespace(download=AsyncMock())
    with pytest.raises(OperationError, match="Распознавание аудио отключено"):
        await transcribe(bot, SimpleNamespace(), settings)
    bot.download.assert_not_awaited()


@pytest.mark.parametrize(
    "code,expected",
    [
        ("insufficient_quota", "api_quota"),
        ("rate_limit_exceeded", "api_rate_limit"),
        ("invalid_api_key", "api_auth"),
        ("model_not_found", "model_access"),
        ("unknown_code", "codex_failed"),
    ],
)
def test_codex_failures_are_classified_without_exposing_secrets_or_prompt(code, expected):
    output = json.dumps(
        {"type": "turn.failed", "error": {"message": code + " private-transcript secret-key"}}
    ).encode()
    failure = codex_failure(output, b"", 1)
    assert failure.code == expected
    assert "private-transcript" not in str(failure)
    assert "secret-key" not in str(failure)


def test_user_input_in_output_cannot_impersonate_api_failure():
    output = json.dumps({"type": "item.completed", "item": {"text": "insufficient_quota"}}).encode()
    assert codex_failure(output, b"", 1).code == "codex_failed"


def test_audio_quota_error_is_distinguished_from_rate_limit():
    response = httpx.Response(
        429, request=httpx.Request("POST", "https://api.openai.com/v1/audio/transcriptions")
    )
    error = RateLimitError("private-details", response=response, body={"code": "insufficient_quota"})
    assert api_failure(error).code == "api_quota"


async def test_planner_chatgpt_mode_uses_same_persistent_home_without_key(
    settings, store, fake_codex, monkeypatch
):
    chatgpt(settings)
    monkeypatch.setenv("OPENAI_API_KEY", "stale-key")
    monkeypatch.setenv("CODEX_API_KEY", "stale-key")
    cache = codex_auth.home(settings) / "auth.json"
    cache.write_text("persistent-session")
    rid = store.add(10001, 10001, 20, "request")
    await Planner(settings, store).plan(rid, "request")
    assert cache.read_text() == "persistent-session"


@pytest.mark.parametrize(
    "code,expected", [("rate_limit_exceeded", "subscription_limit"), ("invalid_api_key", "codex_auth")]
)
def test_subscription_errors_do_not_ask_user_to_pay_for_api(code, expected):
    output = json.dumps({"type": "error", "message": code}).encode()
    failure = codex_failure(output, b"", 1, "chatgpt")
    assert failure.code == expected
