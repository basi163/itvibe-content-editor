from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx

from app.db import Repository
from app.models import GeneratedPost
from app.vk import VkApiError, VkGroup, VkPublisher, VkRetryableError, render_vk_crosspost
from app.vk_channel import VkChannelPublisher

logger = logging.getLogger(__name__)

CROSSPOST_VK_ENABLED_SETTING = "crosspost_vk_enabled"
CROSSPOST_VK_GROUP_SETTING = "crosspost_vk_group"
MAX_CROSSPOST_ATTEMPTS = 4
RETRY_DELAYS = (
    timedelta(minutes=1),
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(minutes=30),
    timedelta(hours=1),
)

FailureNotifier = Callable[[dict[str, Any], str], Awaitable[None]]


class CrosspostingService:
    def __init__(
        self,
        repository: Repository,
        vk_publisher: VkPublisher | None = None,
        channel_publisher: VkChannelPublisher | None = None,
    ) -> None:
        self.repository = repository
        self.vk_publisher = vk_publisher
        self.channel_publisher = channel_publisher
        self.wakeup = asyncio.Event()
        self._failure_notifier: FailureNotifier | None = None

    def set_failure_notifier(self, notifier: FailureNotifier) -> None:
        self._failure_notifier = notifier

    async def close(self) -> None:
        if self.vk_publisher:
            await self.vk_publisher.close()

    async def vk_target(self) -> dict[str, Any] | None:
        raw = await self.repository.get_setting(CROSSPOST_VK_GROUP_SETTING)
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(value, dict) or not value.get("group_id"):
            return None
        return value

    async def set_vk_target(self, group: VkGroup) -> None:
        await self.repository.set_setting(
            CROSSPOST_VK_GROUP_SETTING,
            json.dumps(
                {
                    "group_id": group.group_id,
                    "title": group.title,
                    "screen_name": group.screen_name,
                    "url": group.url,
                },
                ensure_ascii=False,
            ),
        )

    async def vk_enabled(self) -> bool:
        return (
            await self.repository.get_setting(CROSSPOST_VK_ENABLED_SETTING)
        ) == "1"

    async def set_vk_enabled(self, enabled: bool) -> None:
        await self.repository.set_setting(
            CROSSPOST_VK_ENABLED_SETTING,
            "1" if enabled else "0",
        )
        if enabled:
            self.wakeup.set()

    async def channel_enabled(self) -> bool:
        if not self.channel_publisher:
            return False
        key = f"crosspost_vk_channel_enabled:{self.channel_publisher.channel_id}"
        return (await self.repository.get_setting(key)) != "0"

    async def set_channel_enabled(self, enabled: bool) -> None:
        if self.channel_publisher:
            key = f"crosspost_vk_channel_enabled:{self.channel_publisher.channel_id}"
            await self.repository.set_setting(key, "1" if enabled else "0")
            self.wakeup.set()

    async def enqueue_teletype_article(
        self,
        *,
        draft_id: int | None,
        article_id: int,
        article_url: str,
        post: GeneratedPost | None = None,
    ) -> int | None:
        targets = []
        if self.vk_publisher and await self.vk_enabled():
            target = await self.vk_target()
            if target:
                targets.append(("vk", f"vk:{int(target['group_id'])}"))
        if self.channel_publisher and await self.channel_enabled():
            targets.append(("vk_channel", f"vk_channel:{self.channel_publisher.channel_id}"))
        crosspost_id = await self.repository.record_teletype_event(
            draft_id=draft_id, article_id=article_id, source_url=article_url, post=post,
            targets=targets,
        )
        if crosspost_id is not None:
            self.wakeup.set()
        return crosspost_id

    async def retry_failed(self, kind: str = "vk") -> int:
        count = await self.repository.retry_failed_crossposts(kind)
        if count:
            self.wakeup.set()
        return count

    async def stats(self, kind: str = "vk") -> dict[str, int]:
        return await self.repository.crosspost_stats(kind)

    async def process_due(self) -> int:
        processed = 0
        if self.channel_publisher and await self.channel_enabled():
            processed += await self._process_target("vk_channel", self.channel_publisher.channel_id)
        if self.vk_publisher and await self.vk_enabled():
            target = await self.vk_target()
            if target:
                processed += await self._process_target("vk", int(target["group_id"]))
        return processed

    async def _process_target(self, kind: str, group_id: int) -> int:
        target_key = f"{kind}:{group_id}"
        processed = 0
        for item in await self.repository.claim_due_crossposts(target_kind=kind, limit=1):
            processed += 1
            if item.get("target_kind") != kind or item.get("target_key") != target_key:
                await self.repository.mark_crosspost_failed(
                    int(item["id"]),
                    "Место публикации VK было изменено",
                    retry_in=None,
                )
                continue
            draft = await self.repository.get_draft(int(item["draft_id"]))
            if not draft:
                await self.repository.mark_crosspost_failed(
                    int(item["id"]),
                    "Исходный материал больше недоступен",
                    retry_in=None,
                )
                continue
            post = GeneratedPost(
                str(draft["title"]),
                str(draft["body"]),
                list(draft["hashtags"]),
            )
            try:
                article_url = str(item["source_url"])
                guid = f"itvibe-teletype-{item['source_external_id']}-{kind}-{group_id}"
                if kind == "vk_channel":
                    post_id = await self.channel_publisher.publish_article(
                        post=post, article_url=article_url, guid=guid,
                    )
                else:
                    post_id = await self.vk_publisher.publish_article(
                        group_id=group_id, message=render_vk_crosspost(post),
                        article_url=article_url, guid=guid, fallback_title=post.title,
                    )
            except (VkApiError, httpx.HTTPError, KeyError, TypeError, ValueError) as error:
                attempts = int(item.get("attempts") or 0) + 1
                transient = isinstance(error, (VkRetryableError, httpx.TransportError))
                retry_in = (
                    RETRY_DELAYS[min(attempts - 1, len(RETRY_DELAYS) - 1)]
                    if transient or attempts < MAX_CROSSPOST_ATTEMPTS
                    else None
                )
                if isinstance(error, VkRetryableError) and retry_in is not None:
                    retry_in = max(retry_in, error.retry_after)
                message = str(error) or type(error).__name__
                await self.repository.mark_crosspost_failed(
                    int(item["id"]),
                    message,
                    retry_in=retry_in,
                )
                logger.warning(
                    "VK crosspost failed for Teletype article %s (attempt %s): %s",
                    item.get("source_external_id"),
                    attempts,
                    type(error).__name__,
                )
                notify = retry_in is None or attempts == MAX_CROSSPOST_ATTEMPTS
                if notify and self._failure_notifier:
                    try:
                        await self._failure_notifier(
                            {**item, "retry_scheduled": retry_in is not None}, message)
                    except Exception:
                        logger.exception("Could not send final crosspost failure notification")
                continue
            await self.repository.mark_crosspost_published(
                int(item["id"]),
                str(post_id),
            )
            logger.info(
                "Teletype article %s crossposted to %s post %s",
                item.get("source_external_id"),
                kind, post_id,
            )
        return processed

    async def worker(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            self.wakeup.clear()
            try:
                if await self.process_due():
                    continue
            except Exception:
                logger.exception("Crossposting queue processing failed")
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=60)
            except TimeoutError:
                pass
