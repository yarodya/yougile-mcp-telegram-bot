from types import SimpleNamespace

from yougile_bot.store import Store


def test_profile_survives_restart_and_updates(store):
    user = SimpleNamespace(id=99, username="first", first_name="Name", last_name=None, language_code="ru")
    store.save_user(user)
    user.username = "updated"
    Store(store.path).save_user(user)
    with store.connect() as db:
        rows = db.execute("SELECT * FROM users").fetchall()
    assert len(rows) == 1
    assert rows[0]["username"] == "updated"
