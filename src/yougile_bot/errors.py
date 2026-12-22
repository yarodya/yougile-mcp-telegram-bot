"""Safe error summaries: raw API responses, credentials and prompts never leave this module."""

from openai import APIConnectionError, APIStatusError, APITimeoutError, RateLimitError

MESSAGES = {
    "source_unavailable": "Проверьте TELEGRAM_SOURCES и значения стикера «Источник» на доске.",
    "telegram_download_timeout": "Telegram не успел передать аудиофайл. Перешлите запись ещё раз.",
    "transcription_timeout": "OpenAI не успел распознать аудио. Перешлите запись ещё раз.",
    "audio_disabled": "Распознавание аудио отключено. Распознайте голосовое в Telegram и отправьте полученный текст.",
    "api_quota": "OpenAI API: нет доступной квоты или API-кредитов. Проверьте Billing и Limits организации ключа.",
    "api_rate_limit": "OpenAI API: временный лимит запросов. Подождите и отправьте обращение заново.",
    "api_auth": "OpenAI API: ключ не принят. Проверьте OPENAI_API_KEY и его права.",
    "model_access": "OpenAI: выбранная модель недоступна. Проверьте модель и доступ API-проекта.",
    "api_network": "Не удалось соединиться с OpenAI API. Проверьте сеть сервера.",
    "planning_timeout": "OpenAI API не успел подготовить черновик. Повторите позже.",
    "planning_incomplete": "OpenAI API не завершил подготовку черновика. Повторите позже.",
    "unknown_candidate": "В ответе встретилась задача вне проверенного списка. Повторите подготовку.",
    "duplicate_candidate": "Одна задача предложена несколько раз. Повторите подготовку.",
    "planning_failed": "OpenAI API не вернул корректный черновик. Повторите позже.",
}


class OperationError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(MESSAGES[code])


def api_failure(error):
    if isinstance(error, OperationError):
        return error
    if not isinstance(error, (APIStatusError, APIConnectionError, APITimeoutError)):
        return None
    code = getattr(error, "code", None)
    if code in {"insufficient_quota", "credit_balance_exhausted", "organization_usage_limit_exceeded"}:
        return OperationError("api_quota")
    if code == "model_not_found":
        return OperationError("model_access")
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
