"""Render the task writer's headings, bold text and bullets for Telegram."""

import re
from html import escape
from html.parser import HTMLParser

HTML_MARKUP = re.compile(r"</?(?:p|div|strong|b|ul|ol|li|br|a|h[1-6]|script|style)(?:\s|/?>)", re.I)


class TaskHTMLReader(HTMLParser):
    """Convert YouGile blocks to readable text before Telegram escaping/chunking."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0
        self.bold = 0
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if self.hidden:
            return
        if tag in {"p", "div"}:
            self.parts.append("\n\n")
        elif tag in {"strong", "b"} or re.fullmatch(r"h[1-6]", tag):
            if not self.bold:
                self.parts.append("**")
            self.bold += 1
        elif tag == "li":
            self.parts.append("\n• ")
        elif tag in {"ul", "ol", "br"}:
            self.parts.append("\n")
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            self.links.append(href if re.match(r"https?://", href, re.I) else "")
        else:
            self.parts.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
            return
        if self.hidden:
            return
        if tag in {"p", "div"}:
            self.parts.append("\n\n")
        elif tag in {"strong", "b"} or re.fullmatch(r"h[1-6]", tag):
            if self.bold:
                self.bold -= 1
                if not self.bold:
                    self.parts.append("**")
        elif tag in {"li", "br"}:
            pass
        elif tag in {"ul", "ol"}:
            self.parts.append("\n")
        elif tag == "a":
            href = self.links.pop() if self.links else ""
            if href:
                self.parts.append(" (" + href + ")")
        else:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def task_html_chunks(source, *, limit=3500):
    if limit < 2:
        raise ValueError("Chunk limit must fit a UTF-16 surrogate pair")
    if HTML_MARKUP.search(source):
        reader = TaskHTMLReader()
        reader.feed(source)
        reader.close()
        if reader.bold:
            reader.parts.append("**")
        source = "".join(reader.parts).strip()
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
        piece = []
        for character in content:
            width = 2 if ord(character) > 0xFFFF else 1
            if length + width > limit:
                if piece:
                    value = escape("".join(piece), quote=False)
                    parts.append(f"<b>{value}</b>" if bold else value)
                    piece = []
                chunks.append("".join(parts))
                parts = []
                length = 0
            piece.append(character)
            length += width
        if piece:
            value = escape("".join(piece), quote=False)
            parts.append(f"<b>{value}</b>" if bold else value)
    if parts:
        chunks.append("".join(parts))
    return chunks
