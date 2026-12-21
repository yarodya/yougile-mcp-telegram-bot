from yougile_bot.formatting import task_html_chunks


def test_task_writer_sections_and_html_escaping():
    assert task_html_chunks("**Цель**\n\n&nbsp;\n\n- A < B & C") == ["<b>Цель</b>\n\n• A &lt; B &amp; C"]


def test_chunk_boundary_keeps_bold_tags_balanced():
    assert task_html_chunks("**123456**\nend", limit=4) == [
        "<b>1234</b>",
        "<b>56</b>\ne",
        "nd",
    ]


def test_yougile_html_sections_lists_and_entities_render_without_literal_tags():
    source = (
        "<p><strong>Проблема</strong></p><p>Доступ &lt; ожидаемого &amp; нужен результат.</p>"
        "<p>&nbsp;</p><p><strong>DofD</strong></p><ul><li>Проверить ноду</li><li>Видна история</li></ul>"
    )
    result = "".join(task_html_chunks(source))
    assert "<b>Проблема</b>\n\nДоступ &lt; ожидаемого &amp; нужен результат." in result
    assert "<b>DofD</b>" in result
    assert "• Проверить ноду\n• Видна история" in result
    assert "&lt;p&gt;" not in result
    assert "&lt;strong&gt;" not in result


def test_html_links_keep_destination_and_unsafe_markup_is_not_executable():
    result = "".join(
        task_html_chunks(
            '<p><a href="https://yougile.com/team/example/#NPVPN-2503">Задача</a></p><script>alert(1)</script>'
        )
    )
    assert "https://yougile.com/team/example/#NPVPN-2503" in result
    assert "alert(1)" not in result
    assert "<script>" not in result


def test_html_heading_can_span_chunks_without_broken_tags():
    assert task_html_chunks("<p><strong>123456</strong></p>", limit=4) == ["<b>1234</b>", "<b>56</b>"]


def test_emoji_chunks_respect_telegram_utf16_length():
    from html import unescape

    chunks = task_html_chunks("🙂" * 3000)
    assert len(chunks) == 2
    assert all(len(unescape(chunk).encode("utf-16-le")) // 2 <= 3500 for chunk in chunks)


def test_self_closing_html_line_break_does_not_leak_a_closing_tag():
    assert task_html_chunks("<p>Первая<br/>Вторая</p>") == ["Первая\nВторая"]
