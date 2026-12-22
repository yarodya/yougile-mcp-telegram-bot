"""Persist costs when incurred. All rates are integer billionths of USD per token."""

import re
import time
from contextlib import contextmanager
from dataclasses import dataclass


def price(model, inputs, outputs, cached, writes, audio):
    """Standard API rates, 2026-12-21. Missing data is not a zero charge."""
    if any(type(v) is not int or v < 0 for v in (inputs, outputs, cached, writes, audio)):
        return None
    normal = inputs - cached - writes - audio
    if normal < 0:
        return None
    family = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model)
    if family == "gpt-6.3-astra" and not audio:
        if inputs > 272000:
            return normal * 16000 + cached * 800 + writes * 20000 + outputs * 60000
        return normal * 8000 + cached * 400 + writes * 10000 + outputs * 40000
    if family == "gpt-5.4-mini" and not (writes or audio):
        return normal * 750 + cached * 75 + outputs * 4500
    if family == "gpt-4o-mini-transcribe" and not (writes or cached):
        return normal * 1250 + audio * 3000 + outputs * 5000
    return None


@dataclass
class Call:
    usage: object | None = None


@contextmanager
def measure(store, rid, stage, model):
    call = Call()
    if store is None:
        yield call
        return
    with store.connect() as db:
        event = db.execute(
            """INSERT INTO usage_events(request_id,at,stage,model,outcome)
            VALUES(?,?,?,?,'pending')""",
            (rid, time.time(), stage, model),
        ).lastrowid
    outcome = "failed"
    try:
        yield call
        outcome = "ok"
    finally:
        usage = call.usage
        details = getattr(usage, "input_tokens_details", None)
        speech = stage == "audio"
        audio_details = getattr(usage, "input_token_details", None)
        counts = (
            getattr(usage, "input_tokens", None),
            getattr(usage, "output_tokens", None),
            0 if speech else getattr(details, "cached_tokens", None),
            getattr(details, "cache_write_tokens", None if model.startswith("gpt-6.3-astra") else 0),
            getattr(audio_details, "audio_tokens", None) if speech else 0,
        )
        with store.connect() as db:
            db.execute(
                """UPDATE usage_events SET outcome=?,inputs=?,outputs=?,cached=?,writes=?,audio=?,
                cost_nano=?,seconds=? WHERE id=?""",
                (outcome, *counts, price(model, *counts), getattr(usage, "seconds", None), event),
            )
