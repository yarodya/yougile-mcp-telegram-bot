"""Publish Telegram originals into YouGile's HTML description after confirmation."""

import asyncio
import base64
import re
from dataclasses import dataclass, field
from html import escape
from html.parser import HTMLParser

import httpx
from PIL import Image


class Description(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.headings = []
        self.images = []
        self.block = None
        self.text = []
        self.bold = False
        self.lines = [0, *(m.end() for m in re.finditer("\n", html))]
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            line, col = self.getpos()
            self.images.append((self.lines[line - 1] + col, dict(attrs).get("src") or ""))
        if tag in ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6"):
            line, col = self.getpos()
            self.block = self.lines[line - 1] + col
            self.text = []
            self.bold = tag not in ("p", "div")
        if tag in ("b", "strong"):
            self.bold = True

    def handle_data(self, data):
        if self.block is not None:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag in ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6") and self.block is not None:
            title = " ".join("".join(self.text).split()).casefold().rstrip(":.")
            if title and (self.bold or title in ("проявление проблемы", "цель")):
                self.headings.append((self.block, title))
            self.block = None


def manifestation(html):
    parsed = Description(html)
    start = None
    end = len(html)
    for offset, title in parsed.headings:
        if start is not None:
            end = offset
            break
        if title == "проявление проблемы":
            start = offset
    if start is None:
        return None, []
    return end, [url for pos, url in parsed.images if start <= pos < end]


def insert_images(html, urls, *, generated=False):
    blocks = "".join(f'<p><img src="{escape(url, quote=True)}"></p>' for url in urls)
    if generated:
        # Only model-generated drafts have a section reserved for originals.
        # A bold field label inside a paragraph is not the next task section.
        headings = Description(html).headings
        start = next((pos for pos, title in headings if title == "проявление проблемы"), None)
        if start is not None:
            end = next(
                (
                    pos
                    for pos, title in headings
                    if pos > start and title in {"цель", "предложение решения", "dofd", "проблема"}
                ),
                len(html),
            )
            section = "<p><strong>Проявление проблемы</strong></p>" + blocks if urls else ""
            return html[:start] + section + html[end:]
        if not urls:
            return html
    end, _ = manifestation(html)
    if end is None:
        end = next(
            (
                pos
                for pos, title in Description(html).headings
                if title in {"цель", "предложение решения", "dofd"}
            ),
            len(html),
        )
        blocks = "<p><strong>Проявление проблемы</strong></p>" + blocks
    return html[:end] + blocks + html[end:]


def original_file(path):
    # The intake decoder already validated the file. Only serve raster formats inline.
    with Image.open(path) as image:
        kind = image.format
    if kind not in {"PNG", "JPEG", "WEBP", "GIF"}:
        raise ValueError("Unsupported inline image")
    return (f"screen.{kind.lower()}", path.read_bytes(), Image.MIME[kind])


@dataclass
class Delivery:
    stage: str = "open"
    urls: list[str] = field(default_factory=list)


class DescriptionFailure(Exception):
    def __init__(self, delivery):
        super().__init__(delivery.stage)
        self.delivery = delivery


async def comment_batches(paths, urls):
    """Reuse verified downloads. MCP limits total inline data per message."""
    batches = []
    batch = list(urls)
    size = 0
    for path in paths[len(urls) :]:
        name, data, mime = await asyncio.to_thread(original_file, path)
        inline = f"data:{mime};name={name};base64," + base64.b64encode(data).decode()
        if len(inline) > 512_000:
            raise ValueError("Original exceeds MCP inline limit")
        if size + len(inline) > 512_000:
            batches.append(batch)
            batch = []
            size = 0
        batch.append(inline)
        size += len(inline)
    if batch:
        batches.append(batch)
    if not batches:
        raise ValueError("No images to send")
    return batches


async def verify_original(client, public_url, expected):
    # Build public requests from scratch so neither hop inherits REST credentials.
    response = await client.send(httpx.Request("GET", public_url), auth=None, follow_redirects=False)
    if response.next_request is not None:
        target = response.next_request.url
        if (target.scheme, target.host, target.port) != (
            "https",
            "user-data.yougile.com",
            None,
        ) or target.userinfo:
            raise ValueError("Unexpected file redirect")
        response = await client.send(httpx.Request("GET", target), auth=None, follow_redirects=False)
    if response.raise_for_status().content != expected:
        raise ValueError("Uploaded image differs from original")


async def upload_images(client, paths, delivery):
    if not paths:
        raise ValueError("Missing original")
    urls = delivery.urls
    for path in paths:
        delivery.stage = "original"
        file = await asyncio.to_thread(original_file, path)
        delivery.stage = "upload"
        result = (await client.post("upload-file", files={"file": file})).raise_for_status().json()
        url = result["url"]
        if result.get("result") != "ok" or not url.startswith("/user-data/"):
            raise ValueError("Upload not confirmed")
        public_url = "https://yougile.com" + url
        delivery.stage = "verify_bytes"
        await verify_original(client, public_url, file[1])
        urls.append(public_url)
    return urls


async def upload_originals(settings, paths):
    token = settings.yougile_rest_token.get_secret_value()
    if not token:
        raise ValueError("Missing YouGile REST key")
    async with httpx.AsyncClient(
        base_url="https://ru.yougile.com/api-v2/", headers={"Authorization": f"Bearer {token}"}, timeout=30
    ) as client:
        delivery = Delivery()
        try:
            return await upload_images(client, paths, delivery)
        except Exception as exc:
            raise DescriptionFailure(delivery) from exc
