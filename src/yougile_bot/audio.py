import asyncio
import tempfile
from pathlib import Path

from openai import AsyncOpenAI

from .errors import OperationError


async def transcribe(bot, file, settings):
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
        async with asyncio.timeout(180):
            await bot.download(file, destination=path, timeout=60)
            if path.stat().st_size > settings.max_audio_bytes:
                raise ValueError("Аудио превышает лимит")
            async with AsyncOpenAI(api_key=settings.openai_api_key.get_secret_value(), max_retries=1) as api:
                with path.open("rb") as source:
                    result = await api.audio.transcriptions.create(
                        model=settings.transcription_model,
                        file=source,
                    )
        if not result.text.strip():
            raise ValueError("Не удалось распознать речь")
        return result.text.strip()
