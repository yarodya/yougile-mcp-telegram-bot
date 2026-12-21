from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from yougile_bot.audio import transcribe
from yougile_bot.rules import load_rules


def test_original_skill_reads_relative_docs_and_tracks_changes(tmp_path):
    (tmp_path / "skills").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "skills/entry.md").write_text("[Original](../docs/procedure.md)")
    path = tmp_path / "docs/procedure.md"
    path.write_text("Actual private procedure")
    bundle, before = load_rules(tmp_path, "skills/entry.md")
    assert "Actual private procedure" in bundle
    path.write_text("Updated procedure")
    assert load_rules(tmp_path, "skills/entry.md")[1] != before


def test_no_fallback_when_private_rules_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_rules(tmp_path, "missing.md")


def test_rule_links_cannot_escape_readonly_mount(tmp_path):
    root = tmp_path / "rules"
    root.mkdir()
    (tmp_path / "secret.md").write_text("private")
    (root / "entry.md").write_text("[escape](../secret.md)")
    with pytest.raises(ValueError, match="escapes"):
        load_rules(root, "entry.md")


@pytest.mark.parametrize("fail", [False, True])
async def test_temp_audio_removed_on_success_and_api_failure(settings, fail):
    file = SimpleNamespace(file_size=4, file_name="voice.ogg")

    async def download(_, destination, **kwargs):
        destination.write_bytes(b"test")

    create = AsyncMock(
        side_effect=RuntimeError("API failure") if fail else None,
        return_value=SimpleNamespace(text="Суть обращения"),
    )
    client = AsyncMock()
    client.__aenter__.return_value.audio.transcriptions.create = create
    with patch("yougile_bot.audio.AsyncOpenAI", return_value=client):
        if fail:
            with pytest.raises(RuntimeError):
                await transcribe(SimpleNamespace(download=download), file, settings)
        else:
            assert await transcribe(SimpleNamespace(download=download), file, settings) == "Суть обращения"
    assert list(settings.data_dir.glob("audio-*")) == []


async def test_temp_audio_removed_after_download_failure(settings):
    async def download(_, destination, **kwargs):
        destination.write_bytes(b"partial")
        raise ConnectionError()

    with pytest.raises(ConnectionError):
        await transcribe(SimpleNamespace(download=download), SimpleNamespace(file_size=4), settings)
    assert not list(settings.data_dir.glob("audio-*"))


async def test_real_transcription_usage_saved(settings, store):
    from openai.types.audio.transcription import Transcription

    rid = store.add(1, 1, 1)

    async def download(_, destination, **kwargs):
        destination.write_bytes(b"test")

    result = Transcription.model_validate(
        {
            "text": "распознано",
            "usage": {
                "type": "tokens",
                "input_tokens": 1000,
                "output_tokens": 100,
                "total_tokens": 1100,
                "input_token_details": {"audio_tokens": 800, "text_tokens": 200},
            },
        }
    )
    client = AsyncMock()
    client.__aenter__.return_value.audio.transcriptions.create.return_value = result
    with patch("yougile_bot.audio.AsyncOpenAI", return_value=client):
        await transcribe(
            SimpleNamespace(download=download),
            SimpleNamespace(file_size=4, file_name="test.ogg"),
            settings,
            rid,
            store=store,
        )
    with store.connect() as db:
        event = db.execute("SELECT * FROM usage_events").fetchone()
    assert (event["request_id"], event["model"], event["audio"], event["cost_nano"]) == (
        rid,
        "gpt-4o-mini-transcribe",
        800,
        3150000,
    )
