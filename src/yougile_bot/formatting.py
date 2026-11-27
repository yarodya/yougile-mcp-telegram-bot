"""Render the task writer's headings, bold text and bullets for Telegram."""

import re
from html import escape


def task_html_chunks(source, *, limit=3500):
    source = source.replace("&nbsp;", " ").replace("\u00a0", " ")
    source = re.sub(r"\n(?:[ \t]*\n){2,}", "\n\n", source)
    source = re.sub(r"(?m)^#{1,6}\s+([^\n]+)$", r"**\1**", source)
    source = re.sub(r"(?m)^([ \t]*)[-*] ", r"\1• ", source)
    chunks = []
    parts = []
    length = 0
    for token in re.split(r"(\*\*[^\n]+?\*\*)", source):
        bold = token.startswith("**") and token.endswith("**") and len(token) > 4
        content = token[2:-2] if bold else token
        while content:
            piece = content[: limit - length]
            content = content[len(piece) :]
            value = escape(piece, quote=False)
            parts.append(f"<b>{value}</b>" if bold else value)
            length += len(piece)
            if length == limit:
                chunks.append("".join(parts))
                parts = []
                length = 0
    if parts:
        chunks.append("".join(parts))
    return chunks
