from types import SimpleNamespace as NS

import pytest

from yougile_bot.usage import measure, price


@pytest.mark.parametrize(
    "model,counts,expected",
    [
        ("gpt-6.3-astra", (1000, 100, 500, 100, 0), 8400000),
        ("gpt-6.3-astra", (300000, 0, 0, 0, 0), 4800000000),
        ("gpt-5.4-mini", (1000, 100, 500, 0, 0), 862500),
        ("gpt-4o-mini-transcribe", (1000, 100, 0, 0, 800), 3150000),
        ("unknown", (10, 1, 0, 0, 0), None),
        ("gpt-6.3-astra", (10, 1, 6, 8, 0), None),
    ],
)
def test_nanodollars(model, counts, expected):
    assert price(model, *counts) == expected


def test_failures_and_cancelled_are_not_free(store):
    rid = store.add(1, 1, 1, "private")
    with measure(store, rid, "draft", "gpt-6.3-astra") as call:
        call.usage = NS(
            input_tokens=1000,
            output_tokens=100,
            input_tokens_details=NS(cached_tokens=500, cache_write_tokens=100),
        )
    with pytest.raises(TimeoutError), measure(store, rid, "search", "gpt-5.4-mini"):
        raise TimeoutError
    store.patch(rid, status="cancelled")
    with store.connect() as db:
        rows = db.execute("select * from usage_events order by id").fetchall()
    assert [r["cost_nano"] for r in rows] == [8400000, None]
    assert rows[1]["outcome"] == "failed"
    assert "private" not in str([dict(r) for r in rows])
