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
