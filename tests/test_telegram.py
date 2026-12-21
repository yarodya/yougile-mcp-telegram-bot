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
    p = Proposal(
        stickers={"project": "npvpn", "parent": "Трафик", "source": "Родион"},
        title="Title",
        description="Exact visible description",
        candidates=[],
    )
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
        stickers={"project": "npvpn", "parent": "Трафик", "source": "Родион"},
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
    text = welcome(settings, internal=False)
    assert "сейчас не распознаю" in text
    assert "/status" in text and "До подтверждения" in text
    assert "новую задачу по вашему обращению" in text and "сначала" in text
    assert "похожие задачи" not in text
    settings.audio_transcription_enabled = True
    assert "я распознаю речь" in welcome(settings, internal=True)
    assert "похожие задачи" in welcome(settings, internal=True)


async def test_both_preview_paths_render_html_and_keep_buttons_only_on_last_chunk():
    from unittest.mock import AsyncMock

    from yougile_bot import bot as bot_module
    from yougile_bot.models import Candidate

    for candidates in (
        [],
        [Candidate(task_id="existing", title="Похожая", reason="Та же проблема", comment="Комментарий")],
    ):
        description = "<p><strong>Проблема</strong></p><p>" + "Исходный контекст. " * 250 + "</p>"
        proposal = Proposal(
            stickers={"project": "npvpn", "parent": "Трафик", "source": "Родион"},
            title="Новая задача",
            description=description,
            candidates=candidates,
        )
        text, keyboard = preview(proposal, "rid", "token")
        bot = SimpleNamespace(send_message=AsyncMock())
        await bot_module.send_preview(bot, 42, text, keyboard)
        calls = bot.send_message.call_args_list
        assert len(calls) > 1
        assert all(call.kwargs["parse_mode"] == "HTML" for call in calls)
        assert all(call.kwargs.get("reply_markup") is None for call in calls[:-1])
        assert calls[-1].kwargs["reply_markup"] == keyboard
        rendered = "".join(call.args[1] for call in calls)
        assert "<b>Проблема</b>" in rendered
        assert "&lt;p&gt;" not in rendered and "<p>" not in rendered
        assert proposal.description == description


def test_public_planning_error_has_an_available_next_step():
    from yougile_bot.bot import planning_error
    from yougile_bot.errors import OperationError

    for error in (RuntimeError(), OperationError("api_auth")):
        public = planning_error(error, is_admin=False)
        assert "позже" in public
        assert "/health" not in public and "doctor" not in public and "OPENAI_API_KEY" not in public
    assert "/health" in planning_error(RuntimeError(), is_admin=True)
    assert "OPENAI_API_KEY" in planning_error(OperationError("api_auth"), is_admin=True)


def test_preview_requires_sticker_question():
    """Неполные стикеры требуют отдельного шага подтверждения."""
    proposal = Proposal(
        stickers={"project": "npvpn", "parent": "Трафик", "source": None},
        title="Задача",
        description="Описание",
        candidates=[],
    )
    text, keyboard = preview(proposal, "rid", "token")
    assert "Project — npvpn" in text and "Parent — Трафик" in text
    assert "Источник — нужно уточнить" in text
    assert "Уточнить" in keyboard.inline_keyboard[0][0].text


def test_candidate_locations_follow_proposal_order(settings):
    """Колонка, статус и ссылка относятся к своему варианту, включая связанные задачи."""
    from yougile_bot.models import Candidate
    from yougile_bot.service import Service

    evidence = {
        "tasks": [{"id": "a", "task_key": "NPVPN-1", "column_id": "inbox", "raw": {"complete": False}}],
        "related": [
            {
                "id": "b",
                "task_key": "NPVPN-2",
                "column_id": "review",
                "raw": {"columnTitle": "Code review", "complete": True},
            },
            {"id": "c", "column_id": "other", "raw": {}},
        ],
    }
    proposal = Proposal(
        stickers={"project": "npvpn", "parent": "Трафик", "source": "Родион"},
        title="Новая задача",
        description="Описание",
        candidates=[Candidate(task_id=k, title=k, reason="совпадение", comment="текст") for k in "bac"],
    )
    details = Service(settings, None).candidate_details(evidence)
    text, _ = preview(proposal, "rid", "token", details)
    first, rest = text.split("2. a\n")
    second, third = rest.split("3. c\n")
    assert "Колонка: Code review" in first and "Статус: выполнена" in first and "#NPVPN-2" in first
    assert "Колонка: Inbox" in second and "Статус: не выполнена" in second and "#NPVPN-1" in second
    assert "Колонка: неизвестна" in third and "Статус: неизвестен" in third
