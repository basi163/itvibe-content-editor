"""Follow the public articles of the configured Teletype blog."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup

from app.crossposting import CrosspostingService
from app.models import GeneratedPost
from app.teletype import TELETYPE_API_URL, parse_teletype_blog_name

logger = logging.getLogger(__name__)
PAGE_SIZE = 25


def article_post(article: dict) -> GeneratedPost:
    body = BeautifulSoup(article.get("text") or "", "html.parser")
    for br in body.find_all("br"):
        br.replace_with("\n")
    # Separate document blocks while preserving inline punctuation and spacing.
    paragraphs = [block.get_text().strip() for block in
                  body.select("p,h1,h2,h3,h4,li,pre,blockquote") if not block.select_one("p,li")]
    text = "\n\n".join(p for p in paragraphs if p) or body.get_text(" ", strip=True)
    if not text:
        text = article.get("cut_text") or article.get("sharing_text") or ""
    if len(text) > 2800:
        text = text[:2799].rsplit(" ", 1)[0].rstrip() + "…"
    title = (article.get("title") or article.get("sharing_title") or "").strip()
    return GeneratedPost(title, text, [])


class TeletypeBlogReader:
    def __init__(self, blog: str, service: CrosspostingService, client: httpx.AsyncClient):
        self.blog = parse_teletype_blog_name(blog)
        self.service = service
        self.client = client
        self.path = f"{TELETYPE_API_URL}/blogs/uri/{quote(self.blog, safe='')}/articles"
        self.cursor_key = f"teletype_crosspost_cursor:{self.blog}"

    async def poll(self) -> int:
        repository = self.service.repository
        saved = await repository.get_setting(self.cursor_key)
        if saved is None:
            # Start at activation so an unavailable first request cannot lose new posts.
            saved = json.dumps([datetime.now(UTC).isoformat(), 0])
            await repository.set_setting(self.cursor_key, saved)
        stamp, number = json.loads(saved)
        checkpoint = (datetime.fromisoformat(stamp), int(number))
        pending = {}
        after = 0
        page_cursors = {0}
        now = datetime.now(UTC)
        while True:
            page = await self.client.get(self.path, params={"limit": PAGE_SIZE, "last_article": after})
            page.raise_for_status()
            entries = page.json()["articles"]
            if not entries:
                break
            for entry in entries:
                if entry.get("visibility") != "all" or not entry.get("published_at"):
                    continue
                key = (datetime.fromisoformat(entry["published_at"]), int(entry["id"]))
                if key > checkpoint and key[0] <= now:
                    pending[key] = entry["uri"]
            last = entries[-1]
            if len(entries) < PAGE_SIZE or (
                last.get("published_at") and datetime.fromisoformat(last["published_at"]) < checkpoint[0]
            ):
                break
            cursor = int(last["id"])
            if cursor in page_cursors:
                raise ValueError("Teletype repeated the same page")
            page_cursors.add(cursor)
            after = cursor

        for (at, article_id), uri in sorted(pending.items()):
            if not await repository.has_teletype_event(article_id):
                detail = await self.client.get(f"{self.path}/{quote(uri, safe='')}")
                if detail.status_code not in {403, 404, 410}:
                    detail.raise_for_status()
                    article = detail.json()
                    if article.get("visibility") == "all" and int(article["id"]) == article_id:
                        url = f"https://teletype.in/@{self.blog}/{quote(uri, safe='')}"
                        await self.service.enqueue_teletype_article(
                            draft_id=None, article_id=article_id, article_url=url,
                            post=article_post(article),
                        )
            await repository.set_setting(self.cursor_key, json.dumps([at.isoformat(), article_id]))
        return len(pending)

    async def worker(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.poll()
            except Exception:
                logger.exception("Could not check public Teletype blog %s", self.blog)
            try:
                await asyncio.wait_for(stop.wait(), timeout=60)
            except TimeoutError:
                pass
