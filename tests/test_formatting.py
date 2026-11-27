from yougile_bot.formatting import task_html_chunks


def test_task_writer_sections_and_html_escaping():
    assert task_html_chunks("**Цель**\n\n&nbsp;\n\n- A < B & C") == ["<b>Цель</b>\n\n• A &lt; B &amp; C"]


def test_chunk_boundary_keeps_bold_tags_balanced():
    assert task_html_chunks("**123456**\nend", limit=4) == [
        "<b>1234</b>",
        "<b>56</b>\ne",
        "nd",
    ]
