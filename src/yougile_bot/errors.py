"""Safe error summaries: raw subprocess output, credentials and prompts never leave this module."""

import json

from openai import APIConnectionError, APIStatusError, APITimeoutError, RateLimitError

MESSAGES = {
    "subscription_limit": "Достигнут лимит Codex по подписке ChatGPT. Дождитесь восстановления лимита; перехода на API нет.",
    "telegram_download_timeout": "Telegram не успел передать аудиофайл. Перешлите запись ещё раз.",
    "transcription_timeout": "OpenAI не успел распознать аудио. Перешлите запись ещё раз.",
    "audio_disabled": "Распознавание аудио отключено. Распознайте голосовое в Telegram и отправьте полученный текст.",
    "api_quota": "OpenAI API: нет доступной квоты или API-кредитов. Проверьте Billing и Limits организации ключа.",
    "api_rate_limit": "OpenAI API: временный лимит запросов. Подождите и отправьте обращение заново.",
    "api_auth": "OpenAI API: ключ не принят. Проверьте OPENAI_API_KEY и его права.",
    "model_access": "OpenAI: выбранная модель недоступна. Проверьте модель и доступ API-проекта.",
    "api_network": "Не удалось соединиться с OpenAI API. Проверьте сеть сервера.",
    "codex_auth": "Codex не авторизован. В режиме ChatGPT выполните codex-login на сервере, затем codex-status. В API-режиме проверьте ключ.",
    "codex_mcp": "Codex не смог запустить MCP-инструменты чтения. Проверьте конфигурацию и доступ к правилам.",
    "codex_schema": "Codex отклонил схему результата. Требуется исправление конфигурации постановщика.",
    "codex_timeout": "Codex не завершил обработку за отведённое время. Ничего не записано.",
    "codex_failed": "Codex завершился без предложения. Причина не распознана; код codex_failed доступен в журнале.",
}


class OperationError(RuntimeError):
    def __init__(self, code, exit_code=None):
        self.code = code
        self.exit_code = exit_code
        super().__init__(MESSAGES[code])


def codex_failure(stdout: bytes, stderr: bytes, exit_code: int, auth_mode="api_key") -> OperationError:
    errors = []
    for line in stdout.decode(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") in {"error", "turn.failed"}:
            # Classify only actual error events, not model messages or echoed user input.
            errors.append(json.dumps(event, ensure_ascii=False))
    if not errors:
        errors = [
            line
            for line in stderr.decode(errors="replace").splitlines()
            if line.startswith(("ERROR:", "Error:", "Error loading"))
        ]
    text = "\n".join(errors).lower()
    rules = [
        (
            "api_quota",
            (
                "insufficient_quota",
                "credit_balance_exhausted",
                "organization_usage_limit_exceeded",
                "exceeded your current quota",
            ),
        ),
        ("api_rate_limit", ("rate_limit_exceeded", "rate limit", "too many requests")),
        ("api_auth", ("invalid_api_key", "incorrect api key", "401 unauthorized")),
        ("model_access", ("model_not_found", "does not have access to model", "model is not supported")),
        ("codex_auth", ("not logged in", "authentication required", "missing api key")),
        ("codex_mcp", ("mcp startup", "mcp server", "mcp client", "mcp handshake")),
        ("codex_schema", ("invalid_json_schema", "invalid schema", "output schema")),
        (
            "api_network",
            ("connection refused", "connection timed out", "error sending request", "failed to connect"),
        ),
    ]
    for code, markers in rules:
        if any(marker in text for marker in markers):
            if auth_mode == "chatgpt":
                if code == "api_auth":
                    code = "codex_auth"
                elif code in {"api_quota", "api_rate_limit"}:
                    code = "subscription_limit"
            return OperationError(code, exit_code)
    return OperationError("codex_failed", exit_code)


def api_failure(error):
    if isinstance(error, OperationError):
        return error
    if not isinstance(error, (APIStatusError, APIConnectionError, APITimeoutError)):
        return None
    code = getattr(error, "code", None)
    if code in {"insufficient_quota", "credit_balance_exhausted", "organization_usage_limit_exceeded"}:
        return OperationError("api_quota")
    if isinstance(error, RateLimitError):
        return OperationError("api_rate_limit")
    if getattr(error, "status_code", None) in (401, 403):
        return OperationError("api_auth")
    if isinstance(error, APIConnectionError):
        return OperationError("api_network")
    return None


def error_leaves(error):
    if isinstance(error, BaseExceptionGroup):
        return [item for child in error.exceptions for item in error_leaves(child)]
    return [error]
