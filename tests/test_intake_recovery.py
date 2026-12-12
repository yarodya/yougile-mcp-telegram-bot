from types import SimpleNamespace

import pytest

from yougile_bot.store import Store


def message(text="Контекст проблемы", mid=22):
    return SimpleNamespace(
        chat=SimpleNamespace(id=42), from_user=SimpleNamespace(id=42), message_id=mid, text=text, caption=None
    )


def test_context_and_receipt_survive_restart_as_one_queued_request(store):
    rid = store.add(42, 42, 11)
    store.patch(rid, status="awaiting_context", target_task="previous")
    assert store.accept_message(message(), "Контекст проблемы", existing_id=rid, status="queued") == rid
    restarted = Store(store.path)
    restarted.recover()
    row = restarted.get(rid)
    assert row["status"] == "queued"
    assert row["transcript"] == "Контекст проблемы"
    assert row["target_task"] is None
    assert restarted.accept_message(message(), "Контекст проблемы", status="queued") is None
    assert [r["id"] for r in restarted.pending()] == [rid]


def test_new_request_failure_rolls_back_receipt_and_allows_redelivery(store):
    import sqlite3

    with store.connect() as db:
        db.execute(
            "CREATE TRIGGER fail_request BEFORE INSERT ON requests BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        store.accept_message(message(), "Контекст проблемы", status="queued")
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
        db.execute("DROP TRIGGER fail_request")
    rid = store.accept_message(message(), "Контекст проблемы", status="queued")
    assert rid
    assert store.get(rid)["status"] == "queued"


@pytest.mark.parametrize("previous_status", ["awaiting_context", "proposed", None])
def test_interrupted_image_can_be_redelivered_without_losing_original_context(store, previous_status):
    image = message(text=None, mid=33)
    image.caption = None
    rid = None
    if previous_status:
        rid = store.add(42, 42, 10, "Original context")
        store.patch(rid, status=previous_status, proposal_token="old-token")
    accepted = store.accept_message(image, existing_id=rid, status="receiving_image")
    assert store.get(accepted)["status"] == "receiving_image"
    assert not store.claim(accepted, 42, "proposed", "checking", token="old-token")
    restarted = Store(store.path)
    restarted.recover()
    assert restarted.get(accepted)["status"] == (previous_status or "failed")
    assert "ещё раз" in restarted.get(accepted)["error"]
    if previous_status:
        assert restarted.get(accepted)["transcript"] == "Original context"
    retried = restarted.accept_message(image, existing_id=rid, status="receiving_image")
    assert retried == accepted
    restarted.finish_image(retried, 33, "image", transcript="Original context", status="queued")
    assert restarted.images(retried) == ["image"]
    assert restarted.get(retried)["error"] is None
    assert restarted.accept_message(image, status="receiving_image") is None


def test_failed_image_commit_is_atomic_and_recoverable(store):
    import sqlite3

    image = message(text=None, mid=33)
    rid = store.accept_message(image, status="receiving_image")
    with store.connect() as db:
        db.execute(
            "CREATE TRIGGER fail_image BEFORE INSERT ON images BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        store.finish_image(rid, 33, "image", transcript="Context", status="queued")
    assert store.get(rid)["status"] == "receiving_image"
    assert not store.images(rid)
    with store.connect() as db:
        db.execute("DROP TRIGGER fail_image")
    store.recover()
    assert store.accept_message(image, status="receiving_image") == rid
