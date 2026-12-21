import base64
import io
import json

import pytest
from PIL import Image, UnidentifiedImageError

from yougile_bot.images import inline_image
from yougile_bot.planner import Planner
from yougile_bot.store import Store


def test_image_reencoded_without_metadata_within_mcp_limit():
    data = io.BytesIO()
    Image.new("RGB", (2000, 2000), "red").save(data, format="PNG")
    result = inline_image(data.getvalue())
    assert result.startswith("data:image/jpeg;name=")
    assert len(base64.b64decode(result.split(",")[1])) <= 35000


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


async def test_planner_receives_image_and_original_context(settings, store, fake_codex, monkeypatch):
    rid = store.add(1, 1, 1, "Original request")
    monkeypatch.setenv("TEST_PUBLIC", "1")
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
    monkeypatch.setenv("TEST_EXPECT_IMAGES", json.dumps([first.split(",", 1)[1], second.split(",", 1)[1]]))
    monkeypatch.setenv("TEST_EXPECT_REQUEST", "Original request")
    await Planner(settings, store).plan(rid, "Original request")
    assert store.get(rid)["evidence"] is None
