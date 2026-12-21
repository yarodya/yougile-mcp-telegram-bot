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


@pytest.mark.parametrize("previous_status", ["awaiting_context", "matches", None])
def test_interrupted_image_can_be_redelivered_without_losing_original_context(store, previous_status):
    image = message(text=None, mid=33)
    image.caption = None
    rid = None
    if previous_status:
        rid = store.add(42, 42, 10, "Original context")
        store.patch(rid, status=previous_status, proposal_token="old-token")
    accepted = store.accept_message(image, existing_id=rid, status="receiving_image")
    assert store.get(accepted)["status"] == "receiving_image"
    assert not store.claim(accepted, 42, "matches", "checking", token="old-token")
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


def test_upgrade_archives_older_drafts_without_merging_or_writing(store):
    # Simulate the previous journal, including several active drafts for one user.
    with store.connect() as db:
        db.execute("DROP INDEX one_active")
        db.execute("ALTER TABLE requests DROP COLUMN card_created")
        for i, status in enumerate(("proposed", "queued", "writing")):
            db.execute(
                """INSERT INTO requests(id,user_id,chat_id,message_id,status,transcript,
            created,updated,proposal_token) VALUES(?,42,42,?,?,?,?,?,'old')""",
                (str(i), i, status, f"topic {i}", i, i),
            )
    migrated = Store(store.path)
    migrated.recover()
    assert not migrated.pending()
    assert migrated.get("0")["status"] == "archived"
    assert migrated.get("2")["status"] == "uncertain"
    row = migrated.active(42)
    assert row["status"] == "legacy" and row["transcript"] == "topic 1"
    assert not migrated.decide(row, "old", "more", 5)
    assert not migrated.decide(row, row["proposal_token"], "create", 5)
    assert migrated.decide(row, row["proposal_token"], "more", 5)
    assert Store(store.path).active(42)["status"] == "awaiting_context"


def test_active_request_is_unique_across_connections(store):
    rid = store.accept_message(message(), "One", status="awaiting_context")
    with pytest.raises(ValueError):
        Store(store.path).accept_message(message(mid=23), "Two", status="awaiting_context")
    assert (
        store.accept_message(message(mid=23), "One\nTwo", existing_id=rid, status="awaiting_context") == rid
    )
