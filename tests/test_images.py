import base64
import io
import json

import pytest
from PIL import Image, UnidentifiedImageError

from yougile_bot.images import inline_image
from yougile_bot.planner import Planner
from yougile_bot.store import Store


def test_planner_preview_preserves_legibility():
    data = io.BytesIO()
    Image.effect_noise((2000, 2000), 100).save(data, format="PNG")
    result = inline_image(data.getvalue())
    assert result.startswith("data:image/jpeg;name=")
    assert Image.open(io.BytesIO(base64.b64decode(result.split(",")[1]))).size == (1600, 1600)


def test_invalid_image_rejected():
    with pytest.raises(UnidentifiedImageError):
        inline_image(b"not an image")


def test_waiting_images_survive_restart_and_are_scoped(store):
    rid = store.add(1, 1, 1)
    store.patch(rid, status="awaiting_context")
    store.add_image(rid, 1, "image")
    store.add_image(rid, 1, "image")
    restarted = Store(store.path)
    assert restarted.latest(2, 2, "awaiting_context") is None
    assert restarted.latest(1, 1, "awaiting_context")["id"] == rid
    assert restarted.images(rid) == ["image"]


async def test_planner_receives_image_and_original_context(settings, store, planning):
    rid = store.add(1, 1, 1, "Original request")
    data = io.BytesIO()
    Image.new("RGB", (40, 40), "red").save(data, format="PNG")
    first = inline_image(data.getvalue())
    store.add_image(rid, 1, first)
    second_data = io.BytesIO()
    Image.new("RGB", (40, 40), "blue").save(second_data, format="PNG")
    second = inline_image(second_data.getvalue())
    store.add_image(rid, 2, second)
    other = store.add(2, 2, 2, "Other user's context")
    store.add_image(other, 3, "data:image/jpeg;name=other.jpg;base64,eA==")
    await Planner(settings, store, planning.connect).prepare(store.get(rid))
    assert len(planning.requests) == 1
    content = planning.requests[0]["input"][-1]["content"]
    assert json.loads(content[0]["text"])["request"] == "Original request"
    assert [x["image_url"] for x in content[1:]] == [
        "data:image/jpeg;base64," + v.split(",", 1)[1] for v in (first, second)
    ]
    assert json.loads(store.get(rid)["evidence"])["complete"]


async def test_mini_sees_preview_of_relevant_request_only(settings, store, planning):
    rid = store.add(1, 1, 3, "First")
    store.add_image(rid, 3, "data:image/jpeg;base64,YWJj")
    evidence = await Planner(settings, store, planning.connect).search(store.get(rid))
    assert evidence["matches"]
    (request,) = planning.requests
    assert request["input"][0]["content"][1]["image_url"].endswith("YWJj")
