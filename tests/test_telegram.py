from types import SimpleNamespace

from yougile_bot.bot import authorized, controls
from yougile_bot.service import Service


def test_allowlist_and_private_chat(settings):
    settings.public_intake = False
    settings.allowed_telegram_ids = "42,43"
    assert authorized(
        SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=42)), settings
    )
    assert authorized(
        SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=10001)), settings
    )
    assert not authorized(
        SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=99)), settings
    )
    assert not authorized(
        SimpleNamespace(chat=SimpleNamespace(type="group"), from_user=SimpleNamespace(id=10001)), settings
    )


def test_controls_are_versioned_without_preview(settings):
    row = dict(
        user_id=10001, id="a" * 20, proposal_token="b" * 10, transcript="секрет", status="awaiting_context"
    )
    text, kb = controls(row, Service(settings, None))
    assert "секрет" not in text
    assert [b[0].callback_data.split(":")[-1] for b in kb.inline_keyboard] == ["create", "more", "cancel"]
    assert all(
        len(b[0].callback_data.encode()) <= 64 and row["proposal_token"] in b[0].callback_data
        for b in kb.inline_keyboard
    )


def test_public_intake_allows_unknown_private_user(settings):
    assert authorized(
        SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=99)), settings
    )


def test_welcome_matches_audio_mode_and_explains_confirmation(settings):
    from yougile_bot.bot import welcome

    settings.audio_transcription_enabled = False
    text = welcome(settings, internal=False)
    assert "сейчас не распознаю" in text
    assert "/" not in text and "До подтверждения" in text
    assert "расходы OpenAI" not in text
    assert "создать задачу" in text and "номер со ссылкой, название и колонку" in text
    assert "похожие задачи" not in text
    settings.audio_transcription_enabled = True
    assert "я распознаю речь" in welcome(settings, internal=True)
    assert "похожие задачи" in welcome(settings, internal=True)


def test_public_planning_error_has_an_available_next_step():
    from yougile_bot.bot import planning_error
    from yougile_bot.errors import OperationError

    for error in (RuntimeError(), OperationError("api_auth")):
        public = planning_error(error, is_admin=False)
        assert "позже" in public
        assert "/health" not in public and "doctor" not in public and "OPENAI_API_KEY" not in public
    assert "/health" in planning_error(RuntimeError(), is_admin=True)
    assert "OPENAI_API_KEY" in planning_error(OperationError("api_auth"), is_admin=True)
