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


@pytest.mark.parametrize(
    "scenario", ["changed", "ok", "corrupt", "stripped", "misplaced", "redirect", "unsafe"]
)
async def test_upload_original_and_check_result(tmp_path, scenario):
    """При конкурентной правке запись запрещена, оригинал уходит без сжатия."""
    original = tmp_path / "1.original"
    Image.new("RGB", (300, 300)).save(original, format="PNG", compress_level=0)
    data = original.read_bytes()
    writes = []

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
        if scenario not in ("ok", "redirect"):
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


@pytest.mark.parametrize("scenario", ["ok", "lost_response", "conflict"])
async def test_empty_rest_description_is_omitted(tmp_path, scenario):
    """У пустой задачи REST пропускает description, MCP возвращает пустую строку."""
    path = tmp_path / "screen.png"
    Image.new("RGB", (10, 10)).save(path)
    task = {"id": "task", "columnId": "inbox"}

    def handle(req):
        if req.method == "POST":
            return httpx.Response(200, json={"result": "ok", "url": "/user-data/abc/screen.png"})
        if str(req.url) == URL:
            return httpx.Response(200, content=path.read_bytes())
        if req.method == "PUT":
            task.update(json.loads(req.content))
            if scenario == "lost_response":
                raise httpx.ReadTimeout("timeout")
        return httpx.Response(200, json=task)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="https://ru.yougile.com/api-v2/"
    ) as client:
        if scenario == "conflict":
            with pytest.raises(ValueError, match="Description changed"):
                await publish_images(client, "task", HTML, [path], "inbox")
            assert "description" not in task
            return
        await publish_images(client, "task", "", [path], "inbox")
    assert task["description"] == insert_images("", [URL])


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
