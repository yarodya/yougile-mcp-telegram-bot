import httpx
import pytest
from PIL import Image

from yougile_bot.card import Delivery, insert_images, manifestation, upload_images

URL = "https://yougile.com/user-data/abc/screen.png"
HTML = "<p><strong>Проявление проблемы</strong></p><p>Ошибка</p><p><b>Цель</b></p>"


def test_insert_images_before_goal():
    """Сохраняем HTML и вставляем картинку внутри нужного раздела."""
    result = insert_images(HTML, [URL])
    assert result.index("Ошибка") < result.index(URL) < result.index("Цель")
    assert result.replace(f'<p><img src="{URL}"></p>', "") == HTML


@pytest.mark.parametrize("scenario", ["ok", "corrupt", "redirect", "unsafe"])
async def test_upload_original_and_check_result(tmp_path, scenario):
    """При загрузке оригинала описание не перезаписывается."""
    original = tmp_path / "1.original"
    Image.new("RGB", (300, 300)).save(original, format="PNG", compress_level=0)
    data = original.read_bytes()

    def handle(req):
        if req.url.host == "user-data.yougile.com":
            assert "authorization" not in req.headers
            return httpx.Response(200, content=data)
        if str(req.url) == URL:
            assert "authorization" not in req.headers
            if scenario in ("redirect", "unsafe"):
                host = "user-data.yougile.com" if scenario == "redirect" else "outside.example"
                return httpx.Response(302, headers={"Location": f"https://{host}/abc/screen.png"})
            return httpx.Response(200, content=b"corrupt" if scenario == "corrupt" else data)
        if req.method == "POST":
            assert data in req.content
            return httpx.Response(200, json={"result": "ok", "url": "/user-data/abc/screen.png"})
        raise AssertionError("Unexpected write")

    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer test"},
        transport=httpx.MockTransport(handle),
        base_url="https://yougile.com/api-v2/",
    ) as client:
        if scenario in ("corrupt", "unsafe"):
            with pytest.raises(ValueError):
                await upload_images(client, [original], Delivery())
        else:
            assert await upload_images(client, [original], Delivery()) == [URL]


def test_multiple_originals():
    urls = [URL, URL + "2"]
    assert manifestation(insert_images(HTML, urls))[1] == urls


def test_missing_manifestation_before_goal():
    """В существующей карточке создаём недостающий раздел перед целью."""
    result = insert_images("<div>Проблема</div><div>Цель</div>", [URL])
    assert result.index("Проявление проблемы") < result.index(URL) < result.index("Цель")


async def test_inline_originals_split_without_recompression(tmp_path):
    """Несколько комментариев укладываются в лимит и сохраняют порядок файлов."""
    import base64

    from yougile_bot.card import comment_batches

    paths = []
    for i in range(3):
        path = tmp_path / f"{i}.png"
        Image.new("RGB", (300, 300), (i, 0, 0)).save(path, compress_level=0)
        paths.append(path)
    batches = await comment_batches(paths, [URL])
    assert len(batches) == 2 and batches[0][0] == URL
    assert [base64.b64decode(batch[-1].split(",")[1]) for batch in batches] == [
        p.read_bytes() for p in paths[1:]
    ]


def test_new_card_replaces_repeated_screen_text_only_in_evidence():
    problem = "<p><strong>Проблема</strong></p><p>Не удаётся выбрать тариф.</p>"
    goal = "<p><strong>Цель</strong></p><p>Выбрать тариф.</p>"
    screen = "<p><strong>Проявление проблемы</strong></p><p><b>Тариф</b> — тест</p><ul><li>Цена</li></ul>"
    result = insert_images(problem + screen + goal, [URL], generated=True)
    assert (
        result == problem + '<p><strong>Проявление проблемы</strong></p><p><img src="' + URL + '"></p>' + goal
    )
    assert insert_images(problem + screen + goal, [], generated=True) == problem + goal
