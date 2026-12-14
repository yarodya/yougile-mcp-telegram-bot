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


@pytest.mark.parametrize("scenario", ["changed", "ok", "corrupt", "stripped"])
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
                if writes and scenario != "stripped"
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
            assert len(writes) == int(scenario == "stripped")
        else:
            await publish_images(client, "task", HTML, [original], "inbox")
            assert writes == [{"description": insert_images(HTML, [URL])}]
