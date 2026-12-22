"""Rank local YouGile records before sending a bounded selection to Mini."""

import html
import math
import re
from collections import Counter

STOP = set(
    "или это как что при для нет мне после когда чтобы если нужно хочу надо который они нас так все уже его есть the and for".split()
)


def words(text):
    for word in re.findall(r"[^\W_]+", text.casefold().replace("ё", "е")):
        if len(word) >= 3 and word not in STOP:
            # Share stems across common Russian inflections without merging short product names.
            yield word[:6] if len(word) > 6 and re.fullmatch("[а-я]+", word) else word


def candidates(text, tasks):
    query = set(words(text))
    documents = []
    counts = Counter()
    for task in tasks:
        body = html.unescape(re.sub(r"<[^>]*>", " ", task["description"]))
        title = set(words(task["title"] + " " + (task.get("task_key") or "")))
        terms = set(words(body))
        counts.update(title | terms)
        documents.append((task, body, title, terms))
    ranked = []
    for task, body, title, terms in documents:
        hits = query & (title | terms)
        if not hits:
            continue
        score = sum((3 if w in title else 1) * math.log1p(len(tasks) / counts[w]) for w in sorted(hits))
        start = 0
        if hits & terms:
            rare = min(hits & terms, key=lambda w: (counts[w], w))
            start = max(0, body.lower().replace("ё", "е").find(rare) - 350)
        ranked.append(
            (
                score,
                {"id": task["id"], "title": task["title"][:300], "description": body[start : start + 1200]},
            )
        )
    return [record for _, record in sorted(ranked, key=lambda pair: (-pair[0], pair[1]["id"]))[:8]]
