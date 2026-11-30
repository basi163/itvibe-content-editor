from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx

from app.models import GeneratedPost
from app.renderer import SOURCE_MARKER_RE, normalize_body_spacing

if TYPE_CHECKING:
    from app.vk_browser import VkBrowserPublisher
    from app.vk_media import TeletypeCoverService

VK_API_URL = "https://api.vk.com/method"
VK_SCREEN_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,64}$")
VK_WALL_INVITE = "https://t.me/+N-T1IdJLA0s3MTli"
VK_CHANNEL_INVITE = "https://t.me/+ztxPhdv1Ot9lNTli"
VK_SERVICE_HOST = "itvibe.ru"


def vk_signature(*, channel: bool) -> str:
    invite = VK_CHANNEL_INVITE if channel else VK_WALL_INVITE
    return f"IT Vibe в Телеграм → {invite}\nЗаказать внедрении ИИ → {VK_SERVICE_HOST}"


def previous_vk_messages(message: str, article_url: str, *, channel: bool) -> tuple[str, ...]:
    # Reconcile jobs prepared before the signature change with the text VK actually received.
    suffix = vk_signature(channel=channel)
    if not message.endswith(suffix):
        return ()
    prefix = message.removesuffix(suffix)
    if channel:
        return (prefix + article_url,)
    return (prefix + "IT Vibe News → https://t.me/itvibenews", prefix + article_url)


class VkApiError(RuntimeError):
    pass


class VkRetryableError(VkApiError):
    def __init__(self, message: str, *, retry_after: timedelta = timedelta()):
        super().__init__(message)
        self.retry_after = retry_after


def http_retry_after(error: httpx.HTTPStatusError) -> timedelta:
    value = error.response.headers.get('Retry-After', '')
    try:
        return timedelta(seconds=max(0, int(value)))
    except (ValueError, OverflowError):
        try:
            date = parsedate_to_datetime(value)
            return max(timedelta(), date - datetime.now(UTC))
        except (ValueError, TypeError, OverflowError):
            return timedelta()


@dataclass(frozen=True)
class VkGroup:
    group_id: int
    title: str
    screen_name: str

    @property
    def url(self) -> str:
        return f"https://vk.ru/{self.screen_name}"


def parse_vk_group_name(value: str) -> str:
    cleaned = value.strip().removeprefix("@")
    if "://" in cleaned:
        parsed = urlparse(cleaned)
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        if host not in {"vk.com", "vk.ru", "m.vk.com", "m.vk.ru"}:
            raise ValueError("Нужна ссылка на сообщество VK")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) != 1:
            raise ValueError("Нужна ссылка на главную страницу сообщества VK")
        cleaned = parts[0]
    cleaned = cleaned.strip().strip("/")
    if not VK_SCREEN_NAME_RE.fullmatch(cleaned):
        raise ValueError("Не удалось распознать короткое имя сообщества VK")
    return cleaned


def render_vk_crosspost(post: GeneratedPost, *, channel: bool = False) -> str:
    body = SOURCE_MARKER_RE.sub(lambda match: match.group(2).strip(), post.body)
    body = normalize_body_spacing(body)
    hashtags = " ".join(tag.strip() for tag in post.hashtags[:3] if tag.strip())
    blocks = [post.title.strip(), body]
    if hashtags:
        blocks.append(hashtags)
    blocks.append(vk_signature(channel=channel))
    return "\n\n".join(block for block in blocks if block)


class VkPublisher:
    def __init__(
        self,
        community_access_token: str,
        community_group_id: int,
        *,
        api_version: str = "5.199",
        timeout: float = 25.0,
        client: httpx.AsyncClient | None = None,
        cover_service: TeletypeCoverService | None = None,
        browser_publisher: VkBrowserPublisher | None = None,
    ) -> None:
        self.access_token = community_access_token.strip()
        self.community_group_id = int(community_group_id)
        if not self.access_token:
            raise ValueError("VK community access token is required")
        if self.community_group_id <= 0:
            raise ValueError("VK community group ID must be positive")
        self.api_version = api_version.strip() or "5.199"
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
        )
        self.cover_service = cover_service
        self.browser_publisher = browser_publisher

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    async def _call(self, method: str, **parameters: Any) -> Any:
        response = await self.client.post(
            f"{VK_API_URL}/{method}",
            data={
                **parameters,
                "access_token": self.access_token,
                "v": self.api_version,
            },
        )
        response.raise_for_status()
        payload = response.json()
        if error := payload.get("error"):
            code = error.get("error_code", "unknown")
            message = error.get("error_msg", "VK API rejected the request")
            raise VkApiError(f"VK API error {code}: {message}")
        if "response" not in payload:
            raise VkApiError("VK API returned an invalid response")
        return payload["response"]

    async def resolve_group(self, value: str) -> VkGroup:
        screen_name = parse_vk_group_name(value)
        permissions = await self._call("groups.getTokenPermissions")
        permission_names = {
            str(item.get("name") or "")
            for item in (
                permissions.get("permissions", [])
                if isinstance(permissions, dict)
                else []
            )
            if isinstance(item, dict)
        }
        if permission_names and "wall" not in permission_names:
            raise ValueError("У ключа сообщества VK нет права «Стена»")

        response = await self._call(
            "groups.getById",
            group_ids=str(self.community_group_id),
        )
        groups = response.get("groups", []) if isinstance(response, dict) else response
        if not isinstance(groups, list) or not groups:
            raise ValueError("VK не вернул данные сообщества")
        group = groups[0]
        resolved_group_id = int(group.get("id") or 0)
        if resolved_group_id != self.community_group_id:
            raise ValueError("Этот ключ VK принадлежит другому сообществу")
        resolved_name = str(group.get("screen_name") or "")
        allowed_names = {
            resolved_name.casefold(),
            str(resolved_group_id),
            f"club{resolved_group_id}",
            f"public{resolved_group_id}",
            f"event{resolved_group_id}",
        }
        if screen_name.casefold() not in allowed_names:
            raise ValueError("Ссылка ведёт не на сообщество этого ключа VK")
        return VkGroup(
            group_id=resolved_group_id,
            title=str(group.get("name") or screen_name),
            screen_name=resolved_name or screen_name,
        )

    async def publish_article(
        self,
        *,
        group_id: int,
        message: str,
        article_url: str,
        guid: str,
        fallback_title: str | None = None,
    ) -> int:
        from app.vk_browser import VkBrowserRetryableError

        if int(group_id) != self.community_group_id:
            raise ValueError("VK group does not match the configured community token")
        if not article_url.startswith(("http://", "https://")):
            raise ValueError("Teletype article URL is invalid")
        if not self.cover_service or not self.browser_publisher:
            raise VkApiError("Публикация VK отложена: не настроен браузер с проверкой обложки")
        try:
            image_bytes = await self.cover_service.prepare(article_url)
            return await self.browser_publisher.publish(
                group_id=group_id, message=message, article_url=article_url,
                guid=guid, image=image_bytes,
            )
        except Exception as error:
            # The queue retries the complete operation; the browser's journal
            # reconciles uncertain submissions without another Publish click.
            message = f"Публикация VK не подтверждена: {error}"
            if isinstance(error, (VkBrowserRetryableError, httpx.TransportError)):
                raise VkRetryableError(message) from error
            if isinstance(error, httpx.HTTPStatusError) and (
                error.response.status_code in {408, 425, 429}
                or error.response.status_code >= 500
            ):
                raise VkRetryableError(message, retry_after=http_retry_after(error)) from error
            raise VkApiError(message) from error

    def post_url(self, post_id: int) -> str:
        return f"https://vk.ru/wall-{self.community_group_id}_{int(post_id)}"
