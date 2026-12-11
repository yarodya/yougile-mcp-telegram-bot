from types import SimpleNamespace

from yougile_bot.bot import authorized, preview
from yougile_bot.models import Proposal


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


def test_confirmation_contains_version_and_fits_telegram_limit():
    p = Proposal(title="Title", description="Exact visible description", candidates=[])
    text, keyboard = preview(p, "a" * 20, "b" * 10)
    assert p.description in text
    button = keyboard.inline_keyboard[0][0]
    assert button.callback_data == "confirm:" + "a" * 20 + ":" + "b" * 10 + ":-1"
    assert len(button.callback_data.encode()) <= 64


def test_public_intake_allows_unknown_private_user(settings):
    assert authorized(
        SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=99)), settings
    )


def test_duplicate_preview_also_shows_independent_new_task():
    from yougile_bot.models import Candidate

    p = Proposal(
        title="Original request draft",
        description="Original facts",
        candidates=[Candidate(task_id="a", title="Similar", reason="same", comment="Generated comment")],
    )
    text, keyboard = preview(p, "rid", "token")
    assert p.description in text
    assert any(b.callback_data.endswith(":-1") for row in keyboard.inline_keyboard for b in row)


def test_welcome_matches_audio_mode_and_explains_confirmation(settings):
    from yougile_bot.bot import welcome

    settings.audio_transcription_enabled = False
    text = welcome(settings)
    assert "сейчас не распознаю" in text
    assert "/status" in text and "До подтверждения" in text
    assert "из исходного обращения" in text and "сначала" in text
    settings.audio_transcription_enabled = True
    assert "я распознаю речь" in welcome(settings)
