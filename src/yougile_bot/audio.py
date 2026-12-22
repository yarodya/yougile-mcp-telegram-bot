import asyncio
import logging
import tempfile
from pathlib import Path

from openai import APITimeoutError, AsyncOpenAI

from .errors import OperationError
from .usage import measure

log = logging.getLogger(__name__)


async def transcribe(bot, file, settings, request_id=None, *, store=None):
    if not settings.audio_transcription_enabled:
        raise OperationError("audio_disabled")
    if not settings.openai_api_key.get_secret_value():
        raise OperationError("api_auth")
    if not file.file_size or file.file_size > settings.max_audio_bytes:
        raise ValueError("Аудио слишком большое или размер неизвестен; отправьте файл до 19 МБ")
    suffix = Path(getattr(file, "file_name", "") or "voice.ogg").suffix.lower()
    if suffix not in {".ogg", ".oga", ".mp3", ".mp4", ".m4a", ".wav", ".webm", ".flac"}:
        raise ValueError("Поддерживаются OGG, MP3, MP4/M4A, WAV, WebM и FLAC")
    # TemporaryDirectory guarantees cleanup on download, API, timeout and cancellation failures.
    with tempfile.TemporaryDirectory(prefix="audio-", dir=settings.data_dir) as folder:
        path = Path(folder) / ("input" + suffix)
        try:
            async with asyncio.timeout(240):
                await bot.download(file, destination=path, timeout=240)
        except TimeoutError as exc:
            raise OperationError("telegram_download_timeout") from exc
        if path.stat().st_size > settings.max_audio_bytes:
            raise ValueError("Аудио превышает лимит")
        log.info(
            "Telegram download complete id=%s bytes=%s; requesting transcription",
            request_id,
            path.stat().st_size,
        )
        try:
            async with asyncio.timeout(600):
                async with AsyncOpenAI(
                    api_key=settings.openai_api_key.get_secret_value(),
                    project=settings.openai_project_id or None,
                    max_retries=0,
                ) as api:
                    with (
                        path.open("rb") as source,
                        measure(store, request_id, "audio", settings.transcription_model) as call,
                    ):
                        result = await api.audio.transcriptions.create(
                            model=settings.transcription_model,
                            file=source,
                        )
                        call.usage = getattr(result, "usage", None)
        except (TimeoutError, APITimeoutError) as exc:
            raise OperationError("transcription_timeout") from exc
        if not result.text.strip():
            raise ValueError("Не удалось распознать речь")
        return result.text.strip()
