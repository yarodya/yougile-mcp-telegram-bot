import json

import httpx
import pytest
from PIL import Image

from yougile_bot.card import insert_images, publish_images

URL = "https://yougile.com/user-data/abc/screen.png"
HTML = "<p><strong>Проявление проблемы</strong></p><p>Ошибка</p><p><b>Цель</b></p>"


def test_insert_images_before_goal():
    """Сохраняем HTML и вставляем картинку внутри нужного раздела."""
    result = insert_images(HTML, [URL])
    assert result.index("Ошибка") < result.index(URL) < result.index("Цель")
    assert result.replace(f'<p><img src="{URL}"></p>', "") == HTML


@pytest.mark.parametrize("scenario", ["changed", "ok", "corrupt", "stripped", "misplaced"])
async def test_upload_original_and_check_result(tmp_path, scenario):
    """При конкурентной правке запись запрещена, оригинал уходит без сжатия."""
    original = tmp_path / "1.original"
    Image.new("RGB", (300, 300)).save(original, format="PNG", compress_level=0)
    data = original.read_bytes()
    writes = []

    def handle(req):
        if str(req.url) == URL:
            assert "authorization" not in req.headers
            return httpx.Response(200, content=b"corrupt" if scenario == "corrupt" else data)
        if req.method == "POST":
            assert data in req.content
            return httpx.Response(200, json={"result": "ok", "url": "/user-data/abc/screen.png"})
        if req.method == "PUT":
            writes.append(json.loads(req.content))
            return httpx.Response(200, json={"id": "task"})
        return httpx.Response(
            200,
            json={
                "id": "task",
                "columnId": "inbox",
                "description": writes[0]["description"]
                if writes and scenario not in ("stripped", "misplaced")
                else HTML + f'<img src="{URL}">'
                if writes and scenario == "misplaced"
                else HTML + ("edit" if scenario == "changed" else ""),
            },
        )

    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer test"},
        transport=httpx.MockTransport(handle),
        base_url="https://yougile.com/api-v2/",
    ) as client:
        if scenario != "ok":
            with pytest.raises(ValueError):
                await publish_images(client, "task", HTML, [original], "inbox")
            assert len(writes) == int(scenario in ("stripped", "misplaced"))
        else:
            await publish_images(client, "task", HTML, [original], "inbox")
            assert writes == [{"description": insert_images(HTML, [URL])}]


@pytest.mark.parametrize("scenario", ["ok", "lost", "reversed"])
async def test_multiple_originals(tmp_path, scenario):
    """Проверяем каждый файл и порядок двух снимков перед целью."""
    paths = []
    urls = []
    saved = []
    for i in range(2):
        path = tmp_path / f"{i}.png"
        Image.new("RGB", (2000, 10), (i, 0, 0)).save(path)
        paths.append(path)

    def handle(req):
        if req.method == "POST":
            i = len(urls)
            assert paths[i].read_bytes() in req.content
            url = f"/user-data/{i}.png"
            urls.append("https://yougile.com" + url)
            return httpx.Response(200, json={"result": "ok", "url": url})
        if str(req.url) in urls:
            return httpx.Response(200, content=paths[urls.index(str(req.url))].read_bytes())
        if req.method == "PUT":
            description = json.loads(req.content)["description"]
            assert (
                description.index("Ошибка")
                < description.index(urls[0])
                < description.index(urls[1])
                < description.index("Цель")
            )
            stored = {"lost": urls[:1], "reversed": urls[::-1], "ok": urls}[scenario]
            saved.append(insert_images(HTML, stored))
            return httpx.Response(200)
        return httpx.Response(
            200, json={"id": "task", "columnId": "inbox", "description": saved[0] if saved else HTML}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="https://ru.yougile.com/api-v2/"
    ) as client:
        if scenario == "ok":
            await publish_images(client, "task", HTML, paths, "inbox")
        else:
            with pytest.raises(ValueError, match="Image missing"):
                await publish_images(client, "task", HTML, paths, "inbox")
    assert len(saved) == 1


def test_missing_manifestation_before_goal():
    """В существующей карточке создаём недостающий раздел перед целью."""
    result = insert_images("<div>Проблема</div><div>Цель</div>", [URL])
    assert result.index("Проявление проблемы") < result.index(URL) < result.index("Цель")
