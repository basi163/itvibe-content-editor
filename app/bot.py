from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    ChatShared,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    InputRichMessage,
    InputRichMessageMedia,
    KeyboardButton,
    KeyboardButtonRequestChat,
    LinkPreviewOptions,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from app.config import Settings
from app.crossposting import CrosspostingService
from app.db import Repository
from app.media_cache import cache_media
from app.models import GeneratedPost, SourceDocument, StoryCandidate
from app.pipeline import ContentPipeline
from app.renderer import (
    EMOJI_RE,
    SIGNATURE_TEXT,
    SOURCE_MARKER_RE,
    render_post,
    validate_post,
)
from app.rss import normalize_rss_url
from app.rss_sources import RssSourceManager
from app.telegram_sources import (
    TelegramPublicFeed,
    TelegramSourceManager,
    parse_public_channel_username,
)
from app.teletype import (
    TeletypeApiError,
    TeletypeImage,
    TeletypePublisher,
    build_teletype_sharing_image,
    parse_teletype_blog_name,
    teletype_target_id,
)
from app.vk import VkApiError, parse_vk_group_name

logger = logging.getLogger(__name__)
URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
EDITOR_REQUEST_ID = 101
TARGET_REQUEST_ID = 102
SCHEDULE_RETRY_DELAY = timedelta(minutes=5)
MAX_SCHEDULE_ATTEMPTS = 3
PUBLICATION_CHANNELS_SETTING = "publication_channels"
SELECTED_PUBLICATION_CHANNELS_SETTING = "selected_publication_channels"
PUBLICATION_SCHEDULES_SETTING = "publication_schedules"
PUBLICATION_SCHEDULE_DAYS_SETTING = "publication_schedule_days"
EDITORIAL_REWRITE_RULES_SETTING = "editorial_rewrite_rules"
EDITORIAL_REWRITE_RULES_REQUEST = "editorial_rewrite_rules"
TELETYPE_PUBLICATION_REQUEST = "teletype_publication"
VK_CROSSPOST_REQUEST = "vk_crosspost"
MAX_EDITORIAL_REWRITE_RULES_CHARS = 3000
WEEKDAY_NAMES = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)
WEEKDAY_SHORT_NAMES = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
MONTH_NAMES_GENITIVE = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
UNPUBLISHED_PAGE_SIZE = 8


def _publish_timezone(utc_offset_hours: int) -> timezone:
    return timezone(timedelta(hours=utc_offset_hours))


def format_publish_time(value: datetime, utc_offset_hours: int) -> str:
    local = value.astimezone(_publish_timezone(utc_offset_hours))
    sign = "+" if utc_offset_hours >= 0 else ""
    return f"{local:%d.%m.%Y %H:%M} (UTC{sign}{utc_offset_hours})"


def parse_publish_time(
    value: str,
    *,
    utc_offset_hours: int,
    now: datetime | None = None,
) -> datetime:
    current = (now or datetime.now(UTC)).astimezone(UTC)
    local_tz = _publish_timezone(utc_offset_hours)
    local_now = current.astimezone(local_tz)
    cleaned = re.sub(r"\s+", " ", value.strip().casefold())
    day_shift: int | None = None
    if cleaned.startswith("сегодня "):
        day_shift = 0
        cleaned = cleaned.removeprefix("сегодня ").strip()
    elif cleaned.startswith("завтра "):
        day_shift = 1
        cleaned = cleaned.removeprefix("завтра ").strip()

    candidate: datetime | None = None
    if day_shift is not None:
        try:
            parsed_time = datetime.strptime(cleaned, "%H:%M").time()
        except ValueError as error:
            raise ValueError("Время нужно указать в формате ЧЧ:ММ") from error
        target_date = local_now.date() + timedelta(days=day_shift)
        candidate = datetime.combine(target_date, parsed_time, tzinfo=local_tz)
    else:
        for pattern in ("%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M"):
            try:
                candidate = datetime.strptime(cleaned, pattern).replace(tzinfo=local_tz)
                break
            except ValueError:
                pass
        if candidate is None:
            try:
                parsed = datetime.strptime(cleaned, "%d.%m %H:%M")
            except ValueError:
                parsed = None
            if parsed is not None:
                candidate = parsed.replace(year=local_now.year, tzinfo=local_tz)
                if candidate <= local_now:
                    candidate = candidate.replace(year=local_now.year + 1)
        if candidate is None:
            try:
                parsed_time = datetime.strptime(cleaned, "%H:%M").time()
            except ValueError as error:
                raise ValueError(
                    "Используй ЧЧ:ММ, сегодня ЧЧ:ММ, завтра ЧЧ:ММ "
                    "или ДД.ММ.ГГГГ ЧЧ:ММ"
                ) from error
            candidate = datetime.combine(local_now.date(), parsed_time, tzinfo=local_tz)
            if candidate <= local_now:
                candidate += timedelta(days=1)

    if candidate <= local_now:
        raise ValueError("Время публикации должно быть в будущем")
    return candidate.astimezone(UTC)


def next_publish_slot(
    slots: tuple[int, ...],
    occupied: list[datetime],
    *,
    utc_offset_hours: int,
    now: datetime | None = None,
) -> datetime:
    current = (now or datetime.now(UTC)).astimezone(UTC)
    local_tz = _publish_timezone(utc_offset_hours)
    local_now = current.astimezone(local_tz)
    occupied_minutes = {
        int(value.astimezone(UTC).timestamp() // 60)
        for value in occupied
    }
    for day_shift in range(367):
        target_date = local_now.date() + timedelta(days=day_shift)
        for minute_of_day in slots:
            candidate = datetime(
                target_date.year,
                target_date.month,
                target_date.day,
                minute_of_day // 60,
                minute_of_day % 60,
                tzinfo=local_tz,
            ).astimezone(UTC)
            if candidate <= current:
                continue
            if int(candidate.timestamp() // 60) not in occupied_minutes:
                return candidate
    raise RuntimeError("Не удалось найти свободное окно публикации")


def format_clock_minutes(value: int) -> str:
    return f"{value // 60:02d}:{value % 60:02d}"


def parse_editor_post_text(value: str, original_body: str) -> GeneratedPost:
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    paragraphs = [
        paragraph.strip()
        for paragraph in re.split(r"\n\s*\n", normalized)
        if paragraph.strip()
    ]
    if paragraphs and paragraphs[-1] == SIGNATURE_TEXT:
        paragraphs.pop()

    hashtag_indices: set[int] = set()
    hashtags: list[str] = []
    for index in range(1, len(paragraphs)):
        candidate = re.findall(r"#[\wА-Яа-яЁё]+", paragraphs[index], re.UNICODE)
        remainder = re.sub(r"#[\wА-Яа-яЁё]+", "", paragraphs[index]).strip()
        if candidate and not remainder:
            hashtag_indices.add(index)
            hashtags = candidate

    title = paragraphs[0] if paragraphs else ""
    body = "\n\n".join(
        paragraph
        for index, paragraph in enumerate(paragraphs[1:], start=1)
        if index not in hashtag_indices
    ).strip()
    markers_by_anchor: dict[str, list[str]] = {}
    for match in SOURCE_MARKER_RE.finditer(original_body):
        anchor = match.group(2).strip()
        if anchor:
            markers_by_anchor.setdefault(anchor, []).append(match.group(0))
    if markers_by_anchor:
        # Telegram exposes only the visible anchor text after a native edit. Restore
        # the internal markers in one pass over that plain text. Replacing anchors
        # one after another would search inside markers inserted earlier and corrupt
        # repeated labels such as "Подробнее" by nesting their markers.
        anchor_pattern = re.compile(
            "|".join(
                re.escape(anchor)
                for anchor in sorted(markers_by_anchor, key=len, reverse=True)
            )
        )
        anchor_positions = {anchor: 0 for anchor in markers_by_anchor}

        def restore_marker(match: re.Match[str]) -> str:
            anchor = match.group(0)
            position = anchor_positions[anchor]
            markers = markers_by_anchor[anchor]
            if position >= len(markers):
                return anchor
            anchor_positions[anchor] = position + 1
            return markers[position]

        body = anchor_pattern.sub(restore_marker, body)
    return GeneratedPost(title=title, body=body, hashtags=hashtags)


def next_weekly_publish_slot(
    weekly_slots: dict[int, tuple[int, ...]],
    occupied: list[datetime],
    *,
    utc_offset_hours: int,
    now: datetime | None = None,
) -> datetime:
    current = (now or datetime.now(UTC)).astimezone(UTC)
    local_tz = _publish_timezone(utc_offset_hours)
    local_now = current.astimezone(local_tz)
    occupied_minutes = {
        int(value.astimezone(UTC).timestamp() // 60)
        for value in occupied
    }
    for day_shift in range(367):
        target_date = local_now.date() + timedelta(days=day_shift)
        for minute_of_day in weekly_slots.get(target_date.weekday(), ()):
            candidate = datetime(
                target_date.year,
                target_date.month,
                target_date.day,
                minute_of_day // 60,
                minute_of_day % 60,
                tzinfo=local_tz,
            ).astimezone(UTC)
            if candidate <= current:
                continue
            if int(candidate.timestamp() // 60) not in occupied_minutes:
                return candidate
    raise RuntimeError("В расписании канала нет свободных окон")


def upcoming_weekly_publish_slots(
    weekly_slots: dict[int, tuple[int, ...]],
    occupied: list[datetime],
    *,
    utc_offset_hours: int,
    count: int = 6,
    now: datetime | None = None,
) -> list[datetime]:
    if not any(weekly_slots.values()):
        return []
    upcoming: list[datetime] = []
    reserved = list(occupied)
    for _ in range(count):
        candidate = next_weekly_publish_slot(
            weekly_slots,
            reserved,
            utc_offset_hours=utc_offset_hours,
            now=now,
        )
        upcoming.append(candidate)
        reserved.append(candidate)
    return upcoming


def upcoming_publish_slots(
    slots: tuple[int, ...],
    occupied: list[datetime],
    *,
    utc_offset_hours: int,
    count: int = 6,
    now: datetime | None = None,
) -> list[datetime]:
    upcoming: list[datetime] = []
    reserved = list(occupied)
    for _ in range(count):
        candidate = next_publish_slot(
            slots,
            reserved,
            utc_offset_hours=utc_offset_hours,
            now=now,
        )
        upcoming.append(candidate)
        reserved.append(candidate)
    return upcoming


def publish_slot_label(
    value: datetime,
    *,
    utc_offset_hours: int,
    now: datetime | None = None,
) -> str:
    local_tz = _publish_timezone(utc_offset_hours)
    current_date = (now or datetime.now(UTC)).astimezone(local_tz).date()
    local = value.astimezone(local_tz)
    if local.date() == current_date:
        prefix = "Сегодня"
    elif local.date() == current_date + timedelta(days=1):
        prefix = "Завтра"
    else:
        prefix = f"{local:%d.%m}"
    return f"{prefix} {local:%H:%M}"


def _draft_source_link_limit(draft: dict[str, Any]) -> int:
    triage = draft.get("triage")
    if isinstance(triage, dict) and triage.get("category") == "digest":
        return 10
    return 3


class EditorBot:
    def __init__(
        self,
        settings: Settings,
        repository: Repository,
        pipeline: ContentPipeline,
        telegram_sources: TelegramSourceManager | None = None,
        rss_sources: RssSourceManager | None = None,
        teletype_publisher: TeletypePublisher | None = None,
        crossposting: CrosspostingService | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.pipeline = pipeline
        self.telegram_sources = telegram_sources
        self.rss_sources = rss_sources
        self.teletype_publisher = teletype_publisher
        self.crossposting = crossposting
        self.bot = Bot(
            token=settings.telegram_bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        self.dispatcher = Dispatcher()
        self.router = Router()
        self.schedule_wakeup = asyncio.Event()
        self._publication_locks: dict[int, asyncio.Lock] = {}
        self.dispatcher.include_router(self.router)
        self._register_handlers()
        if self.crossposting:
            self.crossposting.set_failure_notifier(
                self._notify_crosspost_failure
            )

    async def initialize(self) -> None:
        await self.repository.clear_pending_actions()
        await self._migrate_legacy_vk_publication_targets()
        await self.bot.set_my_commands(
            [
                BotCommand(command="start", description="Запустить редактор"),
                BotCommand(command="setup", description="Привязать каналы"),
                BotCommand(command="plan", description="Контент-план"),
                BotCommand(command="schedule", description="Расписание публикаций"),
                BotCommand(command="status", description="Показать состояние системы"),
                BotCommand(command="sources", description="Показать источники"),
                BotCommand(command="settings", description="Настройки генерации"),
                BotCommand(command="help", description="Помощь"),
            ]
        )
        if self.settings.editor_chat_id and not await self.repository.get_setting(
            "editor_chat_id"
        ):
            await self.repository.set_setting("editor_chat_id", str(self.settings.editor_chat_id))
        if self.settings.target_chat_id and not await self.repository.get_setting(
            "target_chat_id"
        ):
            await self.repository.set_setting("target_chat_id", str(self.settings.target_chat_id))
        target_chat_id = await self.repository.get_setting("target_chat_id")
        known_channels = await self._publication_channels()
        if target_chat_id and not any(
            str(channel["chat_id"]) == target_chat_id for channel in known_channels
        ):
            try:
                target_chat = await self.bot.get_chat(int(target_chat_id))
            except TelegramBadRequest:
                logger.warning("Could not load current publication channel metadata")
            else:
                await self._remember_publication_channel(
                    int(target_chat_id),
                    str(target_chat.title or target_chat_id),
                    target_chat.username,
                )
    async def start_polling(self) -> None:
        await self.dispatcher.start_polling(self.bot, allowed_updates=self.dispatcher.resolve_used_update_types())

    async def close(self) -> None:
        await self.bot.session.close()

    async def _notify_crosspost_failure(
        self,
        item: dict[str, Any],
        error: str,
    ) -> None:
        editor_chat_id = await self.repository.get_setting("editor_chat_id")
        if not editor_chat_id:
            return
        retrying = bool(item.get("retry_scheduled"))
        target = "канал VK Мессенджера" if item.get("target_kind") == "vk_channel" else "сообщество VK"
        title = f"Кросспостинг в {target} " + ("задерживается" if retrying else "не выполнен")
        continuation = (
            "\n\nБот продолжит попытки автоматически. Пост будет отправлен только с обложкой."
            if retrying else ""
        )
        await self.bot.send_message(
            int(editor_chat_id),
            f"<b>{title}</b>\n\n"
            f"Статья Teletype: "
            f"<a href=\"{html.escape(str(item.get('source_url') or ''), quote=True)}\">"
            "открыть</a>\n"
            f"Ошибка: <code>{html.escape(error[:500])}</code>{continuation}",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="⚙️ Кросспостинг",
                            callback_data="crossposting:0",
                        )
                    ]
                ]
            ),
        )

    def _register_handlers(self) -> None:
        self.router.message.register(self._start, Command("start"))
        self.router.message.register(self._setup, Command("setup"))
        self.router.message.register(self._plan, Command("plan"))
        self.router.message.register(self._schedule, Command("schedule"))
        self.router.message.register(self._status, Command("status"))
        self.router.message.register(self._sources, Command("sources"))
        self.router.message.register(self._settings, Command("settings"))
        self.router.message.register(self._help, Command("help"))
        self.router.message.register(self._chat_shared, F.chat_shared)
        self.router.callback_query.register(self._callback, F.data)
        self.router.channel_post.register(self._editor_channel_post)
        self.router.edited_channel_post.register(self._edited_editor_post)
        self.router.message.register(self._private_message, F.chat.type == ChatType.PRIVATE)
        self.router.message.register(self._editor_channel_post)

    async def _is_owner(self, user_id: int) -> bool:
        return await self.repository.is_owner(user_id)

    @staticmethod
    def _editor_message_url(draft: dict[str, Any]) -> str | None:
        chat_id = str(draft.get("editor_chat_id") or "")
        message_id = draft.get("editor_message_id")
        if not chat_id.startswith("-100") or not message_id:
            return None
        return f"https://t.me/c/{chat_id[4:]}/{int(message_id)}"

    async def _remember_navigation_from_callback(
        self,
        callback: CallbackQuery,
    ) -> dict[str, Any] | None:
        if not callback.message:
            return None
        repository = getattr(self, "repository", None)
        get_draft = getattr(repository, "get_draft_by_editor_message", None)
        set_context = getattr(repository, "set_navigation_context", None)
        if get_draft is None or set_context is None:
            return None
        draft = await get_draft(
            callback.message.chat.id,
            callback.message.message_id,
        )
        if draft:
            await set_context(
                callback.from_user.id,
                callback.message.chat.id,
                int(draft["id"]),
            )
        return draft

    async def _navigation_rows(
        self,
        user_id: int | None,
        chat_id: int,
        *,
        include_unpublished: bool = True,
        back_callback: str | None = None,
        back_label: str = "« Назад",
        include_home: bool = True,
    ) -> list[list[InlineKeyboardButton]]:
        rows: list[list[InlineKeyboardButton]] = []
        if include_unpublished:
            count = await self.repository.unpublished_draft_count()
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🗂 Неопубликованные — {count}",
                        callback_data="unpublished:0",
                    )
                ]
            )
        if user_id is not None:
            draft = await self.repository.get_navigation_context(user_id, chat_id)
            if draft and (url := self._editor_message_url(draft)):
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"↩️ Вернуться к посту #{draft['id']}",
                            url=url,
                        )
                    ]
                )
        if back_callback == "home:0":
            rows.append(
                [
                    InlineKeyboardButton(
                        text=back_label,
                        callback_data="home:0",
                    )
                ]
            )
        elif back_callback or include_home:
            menu_row: list[InlineKeyboardButton] = []
            if back_callback:
                menu_row.append(
                    InlineKeyboardButton(
                        text=back_label,
                        callback_data=back_callback,
                    )
                )
            if include_home:
                menu_row.append(
                    InlineKeyboardButton(
                        text="🏠 Главное меню",
                        callback_data="home:0",
                    )
                )
            rows.append(menu_row)
        return rows

    async def _with_navigation(
        self,
        keyboard: InlineKeyboardMarkup,
        user_id: int | None,
        chat_id: int,
        *,
        include_unpublished: bool = True,
        back_callback: str | None = None,
        back_label: str = "« Назад",
        include_home: bool = True,
    ) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                *keyboard.inline_keyboard,
                *await self._navigation_rows(
                    user_id,
                    chat_id,
                    include_unpublished=include_unpublished,
                    back_callback=back_callback,
                    back_label=back_label,
                    include_home=include_home,
                ),
            ]
        )

    @staticmethod
    def _home_keyboard(unpublished_count: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=f"🗂 Неопубликованные — {unpublished_count}",
                        callback_data="unpublished:0",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📅 Контент-план",
                        callback_data="plan:0",
                    ),
                    InlineKeyboardButton(
                        text="🕓 Расписание",
                        callback_data="schedule:0",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="📣 Каналы публикации",
                        callback_data="targetmenu:0",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🔁 Кросспостинг из Teletype",
                        callback_data="crossposting:0",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📰 Источники контента",
                        callback_data="sources:0",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="✍️ Правила переписывания",
                        callback_data="writerules:0",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🔄 Обновить статус",
                        callback_data="home:0",
                    )
                ],
            ]
        )

    async def _show_home_menu(
        self,
        chat_id: int,
        *,
        message_id: int | None = None,
    ) -> None:
        unpublished_count = await self.repository.unpublished_draft_count()
        stats = await self.repository.stats()
        scheduled = await self.repository.scheduled_publications_by_channel()
        channels = await self._publication_channels()
        selected = set(await self._selected_publication_channel_ids())
        base_channel_titles = {
            int(channel["chat_id"]): str(
                channel.get("title")
                or channel.get("username")
                or channel["chat_id"]
            )
            for channel in channels
        }
        duplicate_titles = {
            title.casefold()
            for title in base_channel_titles.values()
            if sum(
                other.casefold() == title.casefold()
                for other in base_channel_titles.values()
            )
            > 1
        }
        channel_titles: dict[int, str] = {}
        for channel in channels:
            channel_id = int(channel["chat_id"])
            title = base_channel_titles[channel_id]
            kind = str(channel.get("kind") or "telegram")
            if title.casefold() in duplicate_titles:
                platform = "Teletype" if kind == "teletype" else "Telegram"
                title = f"{platform} · {title}"
            elif kind == "teletype":
                title = f"Teletype · {title}"
            channel_titles[channel_id] = title
        channel_ids = list(channel_titles)
        channel_ids.extend(
            channel_id
            for channel_id in sorted(scheduled)
            if channel_id not in channel_titles
        )
        for channel_id in channel_ids:
            if channel_id not in channel_titles:
                channel_titles[channel_id] = await self._channel_label(channel_id)

        scheduled_total = sum(len(values) for values in scheduled.values())
        scheduled_channel_count = sum(bool(values) for values in scheduled.values())
        lines = [
            "<b>🏠 Главное меню</b>",
            (
                "<b>Текущий статус</b>\n"
                f"Неопубликовано: <b>{unpublished_count}</b>\n"
                "Опубликовано постов всего: "
                f"<b>{stats.get('drafts_published', 0)}</b>\n"
                f"Запланировано публикаций: <b>{scheduled_total}</b>\n"
                f"Каналов с планом: <b>{scheduled_channel_count}</b>"
            ),
        ]
        if scheduled_total:
            next_at = min(values[0] for values in scheduled.values() if values)
            next_channels = [
                channel_titles[channel_id]
                for channel_id, values in scheduled.items()
                if values and values[0] == next_at
            ]
            lines.append(
                "<b>Ближайшая публикация</b>\n"
                f"{format_publish_time(next_at, self.settings.publish_schedule_utc_offset_hours)}\n"
                f"Канал: <b>{html.escape(', '.join(next_channels))}</b>"
            )
        else:
            lines.append("<b>Ближайшая публикация</b>\nНет запланированных постов.")

        channel_lines = ["<b>По каналам</b>"]
        for channel_id in channel_ids:
            values = scheduled.get(channel_id, [])
            next_text = (
                format_publish_time(
                    values[0],
                    self.settings.publish_schedule_utc_offset_hours,
                )
                if values
                else "нет"
            )
            marker = "🟢" if channel_id in selected else "⚪️"
            channel_lines.append(
                f"{marker} <b>{html.escape(channel_titles[channel_id])}</b>\n"
                f"Запланировано: <b>{len(values)}</b> · "
                f"следующая: <b>{next_text}</b>"
            )
        if len(channel_lines) == 1:
            channel_lines.append("Каналы публикации ещё не добавлены.")
        lines.append("\n\n".join(channel_lines))
        lines.append("Выбери раздел:")
        text = "\n\n".join(lines)
        keyboard = self._home_keyboard(unpublished_count)
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not open home menu in place; sending a new one")
        await self.bot.send_message(chat_id, text, reply_markup=keyboard)

    async def _show_editorial_rules_menu(
        self,
        chat_id: int,
        *,
        message_id: int | None = None,
    ) -> None:
        rules = (
            await self.repository.get_setting(EDITORIAL_REWRITE_RULES_SETTING)
            or ""
        ).strip()
        if rules:
            status = (
                "<b>Дополнительные правила включены</b>\n\n"
                f"{html.escape(rules)}"
            )
        else:
            status = (
                "<b>Дополнительные правила не заданы.</b>\n"
                "Qwen использует базовые правила редакции."
            )
        text = (
            "<b>✍️ Правила переписывания Qwen</b>\n\n"
            f"{status}\n\n"
            "Они применяются ко всем новым обычным постам и дайджестам. "
            "Базовые ограничения по фактам, ссылкам, хэштегам и формату "
            "остаются обязательными. Уже созданные черновики не изменятся."
        )
        rows = [
            [
                InlineKeyboardButton(
                    text="✏️ Изменить правила",
                    callback_data="writerulesedit:0",
                )
            ]
        ]
        if rules:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="↩️ Вернуть базовые",
                        callback_data="writerulesreset:0",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text="« Назад в главное меню",
                    callback_data="home:0",
                )
            ]
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not update editorial rules menu in place")
        await self.bot.send_message(chat_id, text, reply_markup=keyboard)

    async def _editor_keyboard_for(
        self,
        draft: dict[str, Any],
    ) -> InlineKeyboardMarkup:
        return self._editor_keyboard(
            draft,
            unpublished_count=await self.repository.unpublished_draft_count(),
        )

    async def _show_unpublished(
        self,
        chat_id: int,
        user_id: int,
        *,
        page: int = 0,
        message_id: int | None = None,
    ) -> None:
        total = await self.repository.unpublished_draft_count()
        page_count = max(1, (total + UNPUBLISHED_PAGE_SIZE - 1) // UNPUBLISHED_PAGE_SIZE)
        page = min(max(0, page), page_count - 1)
        drafts = await self.repository.unpublished_drafts(
            limit=UNPUBLISHED_PAGE_SIZE,
            offset=page * UNPUBLISHED_PAGE_SIZE,
        )
        text = (
            f"<b>Неопубликованные посты · {total}</b>\n\n"
            "🆕 новый  ·  ✏️ изменён  ·  ⏳ запланирован  ·  "
            "⚠️ не доставлен\n\n"
            "Нажми на заголовок, чтобы вернуться к посту."
        )
        rows: list[list[InlineKeyboardButton]] = []
        for draft in drafts:
            if not draft.get("editor_message_id"):
                marker = "⚠️"
            elif draft.get("status") == "scheduled":
                marker = "⏳"
            elif draft.get("editor_touched_at"):
                marker = "✏️"
            else:
                marker = "🆕"
            label = f"{marker} #{draft['id']}  {str(draft['title'])[:42]}"
            url = self._editor_message_url(draft)
            button = (
                InlineKeyboardButton(text=label, url=url)
                if url
                else InlineKeyboardButton(
                    text=label,
                    callback_data=f"undelivered:{draft['id']}",
                )
            )
            rows.append([button])
        if total == 0:
            text += "\n\nВсе посты обработаны."
        pagination: list[InlineKeyboardButton] = []
        if page > 0:
            pagination.append(
                InlineKeyboardButton(
                    text="‹ Предыдущая страница",
                    callback_data=f"unpublished:{page - 1}",
                )
            )
        if page + 1 < page_count:
            pagination.append(
                InlineKeyboardButton(
                    text="Следующая страница ›",
                    callback_data=f"unpublished:{page + 1}",
                )
            )
        if pagination:
            rows.append(pagination)
        rows.extend(
            await self._navigation_rows(
                user_id,
                chat_id,
                include_unpublished=False,
                back_callback="home:0",
                back_label="« Назад в главное меню",
            )
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not refresh unpublished list; sending a new one")
        await self.bot.send_message(chat_id, text, reply_markup=keyboard)

    async def _publication_channels(self) -> list[dict[str, Any]]:
        raw = await self.repository.get_setting(PUBLICATION_CHANNELS_SETTING)
        if not raw:
            return []
        try:
            values = json.loads(raw)
        except (TypeError, ValueError):
            return []
        channels: list[dict[str, Any]] = []
        for value in values:
            if not isinstance(value, dict) or not value.get("chat_id"):
                continue
            if value.get("kind") == "vk":
                continue
            channel = dict(value)
            channel.setdefault("kind", "telegram")
            channels.append(channel)
        return channels

    async def _migrate_legacy_vk_publication_targets(self) -> None:
        raw = await self.repository.get_setting(PUBLICATION_CHANNELS_SETTING)
        if not raw:
            return
        try:
            channels = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(channels, list):
            return
        legacy_ids = {
            int(item["chat_id"])
            for item in channels
            if isinstance(item, dict)
            and item.get("kind") == "vk"
            and str(item.get("chat_id", "")).isdigit()
        }
        if not legacy_ids:
            return
        remaining_channels = [
            item
            for item in channels
            if not isinstance(item, dict) or item.get("kind") != "vk"
        ]
        await self.repository.set_setting(
            PUBLICATION_CHANNELS_SETTING,
            json.dumps(remaining_channels, ensure_ascii=False),
        )
        selected_raw = await self.repository.get_setting(
            SELECTED_PUBLICATION_CHANNELS_SETTING
        )
        if selected_raw:
            try:
                selected = json.loads(selected_raw)
            except (TypeError, ValueError):
                selected = []
            if isinstance(selected, list):
                await self._set_selected_publication_channel_ids(
                    [
                        int(value)
                        for value in selected
                        if str(value).lstrip("-").isdigit()
                        and int(value) not in legacy_ids
                    ]
                )
        legacy_target = await self.repository.get_setting("target_chat_id")
        if (
            legacy_target
            and legacy_target.lstrip("-").isdigit()
            and int(legacy_target) in legacy_ids
        ):
            await self.repository.set_setting("target_chat_id", "")
        schedules_raw = await self.repository.get_setting(
            PUBLICATION_SCHEDULES_SETTING
        )
        if schedules_raw:
            try:
                schedules = json.loads(schedules_raw)
            except (TypeError, ValueError):
                schedules = {}
            if isinstance(schedules, dict):
                for target_id in legacy_ids:
                    schedules.pop(str(target_id), None)
                await self.repository.set_setting(
                    PUBLICATION_SCHEDULES_SETTING,
                    json.dumps(schedules, ensure_ascii=False, sort_keys=True),
                )
        changed = await self.repository.remove_publication_targets(legacy_ids)
        logger.info(
            "Removed %s legacy VK publication target(s) and updated %s draft(s)",
            len(legacy_ids),
            changed,
        )

    async def _remember_publication_channel(
        self,
        chat_id: int,
        title: str,
        username: str | None,
    ) -> None:
        channels = await self._publication_channels()
        channel = {
            "chat_id": chat_id,
            "kind": "telegram",
            "title": title or str(chat_id),
            "username": username,
        }
        channels = [item for item in channels if int(item["chat_id"]) != chat_id]
        channels.append(channel)
        await self.repository.set_setting(
            PUBLICATION_CHANNELS_SETTING,
            json.dumps(channels, ensure_ascii=False),
        )

    async def _remember_teletype_publication_channel(
        self,
        blog_id: int,
        title: str,
        uri: str,
    ) -> int:
        target_id = teletype_target_id(blog_id)
        channels = await self._publication_channels()
        channel = {
            "chat_id": target_id,
            "kind": "teletype",
            "blog_id": blog_id,
            "title": title or uri,
            "username": uri,
            "url": f"https://teletype.in/@{uri}",
        }
        channels = [
            item for item in channels if int(item["chat_id"]) != target_id
        ]
        channels.append(channel)
        await self.repository.set_setting(
            PUBLICATION_CHANNELS_SETTING,
            json.dumps(channels, ensure_ascii=False),
        )
        return target_id

    async def _publication_channel(
        self,
        channel_id: int,
    ) -> dict[str, Any] | None:
        return next(
            (
                channel
                for channel in await self._publication_channels()
                if int(channel["chat_id"]) == int(channel_id)
            ),
            None,
        )

    async def _selected_publication_channel_ids(self) -> list[int]:
        raw = await self.repository.get_setting(
            SELECTED_PUBLICATION_CHANNELS_SETTING
        )
        selected: list[int] = []
        if raw is not None:
            try:
                values = json.loads(raw)
            except (TypeError, ValueError):
                values = []
            if isinstance(values, list):
                selected = [
                    int(value)
                    for value in values
                    if str(value).lstrip("-").isdigit()
                ]
        else:
            legacy = await self.repository.get_setting("target_chat_id")
            if legacy and legacy.lstrip("-").isdigit():
                selected = [int(legacy)]
        known = {
            int(channel["chat_id"])
            for channel in await self._publication_channels()
        }
        return list(dict.fromkeys(value for value in selected if value in known))

    async def _set_selected_publication_channel_ids(
        self,
        channel_ids: list[int] | tuple[int, ...] | set[int],
    ) -> None:
        normalized = list(dict.fromkeys(int(value) for value in channel_ids))
        await self.repository.set_setting(
            SELECTED_PUBLICATION_CHANNELS_SETTING,
            json.dumps(normalized),
        )
        if normalized:
            await self.repository.set_setting("target_chat_id", str(normalized[0]))

    async def _select_publication_channel(self, channel_id: int) -> None:
        selected = await self._selected_publication_channel_ids()
        if channel_id not in selected:
            selected.append(channel_id)
        await self._set_selected_publication_channel_ids(selected)

    async def _toggle_publication_channel(self, channel_id: int) -> bool:
        selected = await self._selected_publication_channel_ids()
        if channel_id in selected:
            selected.remove(channel_id)
            enabled = False
        else:
            selected.append(channel_id)
            enabled = True
        await self._set_selected_publication_channel_ids(selected)
        return enabled

    async def _publication_schedules(self) -> dict[str, dict[str, list[int]]]:
        raw = await self.repository.get_setting(PUBLICATION_SCHEDULES_SETTING)
        if not raw:
            return {}
        try:
            values = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        if not isinstance(values, dict):
            return {}
        schedules: dict[str, dict[str, list[int]]] = {}
        for channel_id, days in values.items():
            if not isinstance(days, dict):
                continue
            normalized_days: dict[str, list[int]] = {}
            for day in range(7):
                raw_slots = days.get(str(day), [])
                if not isinstance(raw_slots, list):
                    raw_slots = []
                normalized_days[str(day)] = sorted(
                    {
                        int(slot)
                        for slot in raw_slots
                        if isinstance(slot, int) and 0 <= slot < 24 * 60
                    }
                )
            schedules[str(channel_id)] = normalized_days
        return schedules

    async def _publication_schedule_days(self) -> dict[str, list[int]]:
        raw = await self.repository.get_setting(PUBLICATION_SCHEDULE_DAYS_SETTING)
        if not raw:
            return {}
        try:
            values = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        if not isinstance(values, dict):
            return {}
        result: dict[str, list[int]] = {}
        for channel_id, days in values.items():
            if not isinstance(days, list):
                continue
            result[str(channel_id)] = sorted(
                {
                    int(day)
                    for day in days
                    if isinstance(day, int) and 0 <= day <= 6
                }
            )
        return result

    def _default_weekly_schedule(self) -> dict[int, tuple[int, ...]]:
        return {
            day: tuple(self.settings.publish_schedule_slots)
            for day in range(7)
        }

    async def _channel_stored_weekly_schedule(
        self,
        channel_id: int,
    ) -> dict[int, tuple[int, ...]]:
        stored = (await self._publication_schedules()).get(str(channel_id))
        if stored is None:
            return self._default_weekly_schedule()
        return {
            day: tuple(int(slot) for slot in stored.get(str(day), []))
            for day in range(7)
        }

    async def _channel_enabled_days(
        self,
        channel_id: int,
        weekly: dict[int, tuple[int, ...]] | None = None,
    ) -> tuple[int, ...]:
        stored = await self._publication_schedule_days()
        channel_key = str(channel_id)
        if channel_key in stored:
            return tuple(stored[channel_key])
        current = weekly or await self._channel_stored_weekly_schedule(channel_id)
        return tuple(day for day in range(7) if current[day])

    async def _set_channel_enabled_days(
        self,
        channel_id: int,
        days: list[int] | tuple[int, ...] | set[int],
    ) -> None:
        schedules = await self._publication_schedule_days()
        schedules[str(channel_id)] = sorted(
            {int(day) for day in days if 0 <= int(day) <= 6}
        )
        await self.repository.set_setting(
            PUBLICATION_SCHEDULE_DAYS_SETTING,
            json.dumps(schedules, ensure_ascii=False, sort_keys=True),
        )

    async def _channel_weekly_schedule(
        self,
        channel_id: int,
    ) -> dict[int, tuple[int, ...]]:
        weekly = await self._channel_stored_weekly_schedule(channel_id)
        enabled = set(await self._channel_enabled_days(channel_id, weekly))
        return {
            day: weekly[day] if day in enabled else ()
            for day in range(7)
        }

    async def _set_channel_day_schedule(
        self,
        channel_id: int,
        day: int,
        slots: list[int],
    ) -> None:
        await self._set_channel_days_schedule(channel_id, [day], slots)

    async def _set_channel_days_schedule(
        self,
        channel_id: int,
        days: list[int] | tuple[int, ...] | set[int],
        slots: list[int],
    ) -> None:
        schedules = await self._publication_schedules()
        channel_schedule = await self._channel_stored_weekly_schedule(channel_id)
        normalized_slots = tuple(
            sorted({int(slot) for slot in slots if 0 <= int(slot) < 24 * 60})
        )
        for day in days:
            if 0 <= int(day) <= 6:
                channel_schedule[int(day)] = normalized_slots
        schedules[str(channel_id)] = {
            str(day_index): list(channel_schedule[day_index])
            for day_index in range(7)
        }
        await self.repository.set_setting(
            PUBLICATION_SCHEDULES_SETTING,
            json.dumps(schedules, ensure_ascii=False, sort_keys=True),
        )

    async def _channel_label(self, channel_id: int | str | None) -> str:
        if channel_id is None:
            return "не выбран"
        for channel in await self._publication_channels():
            if str(channel["chat_id"]) == str(channel_id):
                label = str(
                    channel.get("title")
                    or channel.get("username")
                    or channel_id
                )
                return (
                    f"Teletype · {label}"
                    if channel.get("kind") == "teletype"
                    else label
                )
        return str(channel_id)

    async def _target_channel_label(self) -> str:
        selected = await self._selected_publication_channel_ids()
        if not selected:
            return "не выбраны"
        return ", ".join(
            [await self._channel_label(channel_id) for channel_id in selected]
        )

    async def _start(self, message: Message) -> None:
        if not message.from_user:
            return
        claimed = await self.repository.claim_owner(message.from_user.id)
        if not claimed and not await self._is_owner(message.from_user.id):
            await message.answer("Бот уже привязан к владельцу.")
            return
        text = (
            "IT Vibe Content Editor запущен.\n\n"
            "Бот получает новости из RSS/Atom, публичных Telegram-каналов "
            "и пересланных сообщений, проверяет источники и готовит черновики. "
            "Для привязки каналов используй /setup."
        )
        await message.answer(
            text,
            reply_markup=self._home_keyboard(
                await self.repository.unpublished_draft_count()
            ),
        )

    async def _setup(self, message: Message) -> None:
        if not message.from_user or not await self._is_owner(message.from_user.id):
            return
        await message.answer(
            "Сначала добавь бота администратором нужного канала, затем выбери канал.",
            reply_markup=self._channel_request_keyboard(),
        )

    @staticmethod
    def _channel_request_keyboard(*, target_only: bool = False) -> ReplyKeyboardMarkup:
        rows: list[list[KeyboardButton]] = []
        if not target_only:
            rows.append(
                [
                    KeyboardButton(
                        text="Выбрать редакторский канал",
                        request_chat=KeyboardButtonRequestChat(
                            request_id=EDITOR_REQUEST_ID,
                            chat_is_channel=True,
                            bot_is_member=True,
                        ),
                    )
                ]
            )
        rows.append(
            [
                KeyboardButton(
                    text="Выбрать канал публикации",
                    request_chat=KeyboardButtonRequestChat(
                        request_id=TARGET_REQUEST_ID,
                        chat_is_channel=True,
                        bot_is_member=True,
                        request_title=True,
                        request_username=True,
                    ),
                )
            ]
        )
        return ReplyKeyboardMarkup(
            keyboard=rows,
            resize_keyboard=True,
            one_time_keyboard=True,
        )

    async def _plan(self, message: Message) -> None:
        if not message.from_user or not await self._is_owner(message.from_user.id):
            return
        await self._show_content_plan(message.chat.id, user_id=message.from_user.id)

    async def _schedule(self, message: Message) -> None:
        if not message.from_user or not await self._is_owner(message.from_user.id):
            return
        await self._show_schedule_menu(message.chat.id, user_id=message.from_user.id)

    async def _chat_shared(self, message: Message) -> None:
        if not message.from_user or not await self._is_owner(message.from_user.id):
            return
        shared: ChatShared = message.chat_shared
        try:
            me = await self.bot.get_me()
            member = await self.bot.get_chat_member(shared.chat_id, me.id)
            selected_chat = await self.bot.get_chat(shared.chat_id)
        except TelegramBadRequest:
            await message.answer("Не удалось проверить канал. Добавь бота в него администратором.")
            return
        if member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
            await message.answer("Бот должен быть администратором выбранного канала.")
            return

        if shared.request_id == EDITOR_REQUEST_ID:
            await self.repository.set_setting("editor_chat_id", str(shared.chat_id))
            await message.answer(
                "Редакторский канал привязан.",
                reply_markup=ReplyKeyboardRemove(),
            )
            for draft in reversed(await self.repository.recent_drafts(10)):
                if draft["status"] == "draft" and not draft["editor_message_id"]:
                    await self.deliver_draft(int(draft["id"]))
        elif shared.request_id == TARGET_REQUEST_ID:
            await self._remember_publication_channel(
                shared.chat_id,
                str(selected_chat.title or shared.title or shared.chat_id),
                selected_chat.username or shared.username,
            )
            await self._select_publication_channel(shared.chat_id)
            await message.answer(
                f"Канал публикации добавлен и включён: "
                f"<b>{html.escape(str(selected_chat.title or shared.chat_id))}</b>.",
                reply_markup=ReplyKeyboardRemove(),
            )

    async def _status(self, message: Message) -> None:
        if not message.from_user or not await self._is_owner(message.from_user.id):
            return
        stats = await self.repository.stats()
        editor = await self.repository.get_setting("editor_chat_id") or "не привязан"
        target = await self._target_channel_label()
        next_at = await self.repository.next_scheduled_publication()
        next_text = (
            format_publish_time(
                next_at,
                self.settings.publish_schedule_utc_offset_hours,
            )
            if next_at
            else "нет"
        )
        await message.answer(
            "Сервис работает.\n\n"
            f"Получено материалов  {stats.get('feed_items', 0)}\n"
            f"Создано черновиков  {stats.get('drafts', 0)}\n"
            f"Опубликовано  {stats.get('drafts_published', 0)}\n"
            f"Запланировано  {stats.get('drafts_scheduled', 0)}\n"
            f"Ближайшая публикация  {next_text}\n"
            f"Редакторский канал  <code>{html.escape(editor)}</code>\n"
            f"Каналы публикации  <code>{html.escape(target)}</code>"
        )

    async def _sources(self, message: Message) -> None:
        if not message.from_user or not await self._is_owner(message.from_user.id):
            return
        await self._show_sources_menu(message.chat.id, user_id=message.from_user.id)

    async def _show_sources_menu(
        self,
        chat_id: int,
        *,
        user_id: int,
        message_id: int | None = None,
    ) -> None:
        rss_sources = await self.repository.content_sources(kind="rss")
        telegram_sources = await self.repository.content_sources(kind="telegram_web")
        rss_enabled = sum(bool(source["enabled"]) for source in rss_sources)
        telegram_enabled = sum(bool(source["enabled"]) for source in telegram_sources)
        lines = [
            "<b>📰 Источники контента</b>",
            f"<b>Подключено по RSS: {len(rss_sources)}</b> · включено: {rss_enabled}",
        ]
        if rss_sources:
            lines.extend(
                f"{'🟢' if source['enabled'] else '⚪️'} "
                f"{html.escape(str(source['title']))}\n"
                f"<code>{html.escape(str(source['url']))}</code>"
                for source in rss_sources
            )
        else:
            lines.append("— RSS-лент пока нет")
        lines.append(
            f"<b>Подключено по Telegram: {len(telegram_sources)}</b> · "
            f"включено: {telegram_enabled}"
        )
        if telegram_sources:
            lines.extend(
                f"{'🟢' if source['enabled'] else '⚪️'} "
                f"{html.escape(str(source['title']))} "
                f"(@{html.escape(str(source['source_key']).split(':', 1)[1])})"
                for source in telegram_sources
            )
        else:
            lines.append("— Telegram-каналов пока нет")
        lines.append(
            "RSS/Atom загружается по публичной ссылке. Telegram читается "
            "только через открытую веб-ленту <code>t.me/s/...</code>."
        )
        rows: list[list[InlineKeyboardButton]] = []
        for source in [*rss_sources, *telegram_sources]:
            marker = "🟢" if source["enabled"] else "⚪️"
            kind_label = "RSS" if source["kind"] == "rss" else "TG"
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{marker} {kind_label} · {source['title']}"[:64],
                        callback_data=f"sourceitem:{source['id']}",
                    )
                ]
            )
        rows.extend(
            [
                [
                    InlineKeyboardButton(
                        text="➕ Добавить RSS",
                        callback_data="sourceaddrss:0",
                    ),
                    InlineKeyboardButton(
                        text="➕ Добавить Telegram",
                        callback_data="sourceaddtelegram:0",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🔄 Проверить все сейчас",
                        callback_data="sourcecheckall:0",
                    )
                ],
            ]
        )
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                *rows,
                *await self._navigation_rows(
                    user_id,
                    chat_id,
                    include_unpublished=False,
                    back_callback="home:0",
                    back_label="« Назад в главное меню",
                    include_home=False,
                ),
            ]
        )
        text = "\n\n".join(lines)
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not refresh source menu in place")
        await self.bot.send_message(chat_id, text, reply_markup=keyboard)

    async def _show_source_item(
        self,
        chat_id: int,
        message_id: int,
        source: dict[str, Any],
    ) -> None:
        is_rss = source["kind"] == "rss"
        if is_rss:
            source_type = "RSS/Atom"
            address = f"<code>{html.escape(str(source['url']))}</code>"
        else:
            source_type = "Telegram"
            username = str(source["source_key"]).split(":", 1)[1]
            address = f"@{html.escape(username)}"
        status = "🟢 включён" if source["enabled"] else "⚪️ выключен"
        error = (
            f"\nОшибка: <code>{html.escape(str(source['last_error']))}</code>"
            if source.get("last_error")
            else ""
        )
        text = (
            f"<b>{html.escape(str(source['title']))}</b>\n\n"
            f"Тип: {source_type}\n"
            f"{address}\n"
            f"Статус: {status}\n"
            f"Последний ID: <code>{html.escape(str(source.get('last_external_id') or '—'))}</code>\n"
            f"Проверено: {html.escape(str(source.get('last_checked_at') or 'ещё нет'))}"
            f"{error}"
        )
        toggle_label = "⚪️ Выключить" if source["enabled"] else "🟢 Включить"
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=toggle_label,
                        callback_data=f"sourcetoggle:{source['id']}",
                    ),
                    InlineKeyboardButton(
                        text="🔄 Проверить",
                        callback_data=f"sourcecheck:{source['id']}",
                    ),
                ],
                *(
                    []
                    if source["source_key"] == RssSourceManager.builtin_source_key
                    else [
                        [
                            InlineKeyboardButton(
                                text="🗑 Удалить источник",
                                callback_data=f"sourcedelask:{source['id']}",
                            )
                        ]
                    ]
                ),
                [
                    InlineKeyboardButton(
                        text="« Назад к источникам",
                        callback_data="sources:0",
                    ),
                    InlineKeyboardButton(text="🏠 Меню", callback_data="home:0"),
                ],
            ]
        )
        await self.bot.edit_message_text(
            text=text,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=keyboard,
        )

    async def _run_source_check(
        self,
        chat_id: int,
        source_id: int | None,
    ) -> None:
        if not self.telegram_sources and not self.rss_sources:
            await self.bot.send_message(chat_id, "Источники сейчас недоступны.")
            return
        try:
            if source_id is None:
                empty = {
                    "sources": 0,
                    "found": 0,
                    "processed": 0,
                    "drafts": 0,
                    "errors": 0,
                }
                rss_result, telegram_result = await asyncio.gather(
                    self.rss_sources.poll_all() if self.rss_sources else asyncio.sleep(0, result=empty),
                    (
                        self.telegram_sources.poll_all()
                        if self.telegram_sources
                        else asyncio.sleep(0, result=empty)
                    ),
                )
                rss_sources = await self.repository.content_sources(kind="rss")
                telegram_sources = await self.repository.content_sources(
                    kind="telegram_web"
                )
                rss_names = ", ".join(str(source["title"]) for source in rss_sources) or "нет"
                telegram_names = (
                    ", ".join(str(source["title"]) for source in telegram_sources)
                    or "нет"
                )
                text = (
                    "Проверка источников завершена.\n\n"
                    f"<b>Подключено по RSS:</b> {html.escape(rss_names)}\n"
                    f"Лент: <b>{rss_result['sources']}</b> · "
                    f"новых материалов: <b>{rss_result['found']}</b> · "
                    f"черновиков: <b>{rss_result['drafts']}</b> · "
                    f"ошибок: <b>{rss_result['errors']}</b>\n\n"
                    f"<b>Подключено по Telegram:</b> {html.escape(telegram_names)}\n"
                    f"Каналов: <b>{telegram_result['sources']}</b> · "
                    f"новых постов: <b>{telegram_result['found']}</b> · "
                    f"черновиков: <b>{telegram_result['drafts']}</b> · "
                    f"ошибок: <b>{telegram_result['errors']}</b>\n\n"
                    "Всего проверено конвейером: "
                    f"<b>{rss_result['processed'] + telegram_result['processed']}</b>"
                )
            else:
                source = await self.repository.get_content_source(source_id)
                if not source:
                    await self.bot.send_message(chat_id, "Источник не найден.")
                    return
                manager = (
                    self.rss_sources
                    if source["kind"] == RssSourceManager.kind
                    else self.telegram_sources
                )
                if not manager:
                    await self.bot.send_message(chat_id, "Этот тип источника недоступен.")
                    return
                result = await manager.poll_source(source)
                source_type = "RSS" if source["kind"] == "rss" else "Telegram"
                text = (
                    f"{source_type}-источник "
                    f"<b>{html.escape(str(source['title']))}</b> проверен.\n\n"
                    f"Новых постов: <b>{result['found']}</b>\n"
                    f"Проверено: <b>{result['processed']}</b>\n"
                    f"Создано черновиков: <b>{result['drafts']}</b>"
                )
        except Exception as error:  # noqa: BLE001 - report background source failures in UI
            logger.warning("Manual source check failed: %s", type(error).__name__)
            text = (
                "Проверка источника завершилась ошибкой.\n\n"
                f"<code>{html.escape(str(error))}</code>"
            )
        await self.bot.send_message(chat_id, text)

    async def _settings(self, message: Message) -> None:
        if not message.from_user or not await self._is_owner(message.from_user.id):
            return
        publish_slots = ", ".join(
            f"{slot // 60:02d}:{slot % 60:02d}"
            for slot in self.settings.publish_schedule_slots
        )
        offset = self.settings.publish_schedule_utc_offset_hours
        offset_text = f"UTC{'+' if offset >= 0 else ''}{offset}"
        await message.answer(
            f"Лимит поста  {self.settings.max_post_chars}\n"
            f"Порог релевантности  {self.settings.relevance_threshold:.2f}\n"
            "Проверка RSS и Telegram  адаптивно\n"
            f"В активные часы  каждые {self.settings.rss_poll_interval_seconds} секунд\n"
            "Вне активных часов  каждые "
            f"{self.settings.rss_offpeak_poll_interval_seconds} секунд\n"
            f"Окна публикации по умолчанию  {publish_slots} ({offset_text})\n"
            f"Модель отбора  <code>{html.escape(self.settings.triage_model)}</code>\n"
            f"Модель текста  <code>{html.escape(self.settings.writer_model)}</code>"
        )

    async def _show_content_plan(
        self,
        chat_id: int,
        message_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        drafts = await self.repository.scheduled_drafts()
        target_label = await self._target_channel_label()
        text = await self._content_plan_text(drafts)
        keyboard = await self._with_navigation(
            self._content_plan_keyboard(drafts, target_label),
            user_id,
            chat_id,
            back_callback="home:0",
            back_label="« Назад в главное меню",
        )
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not refresh content plan message; sending a new one")
        await self.bot.send_message(chat_id, text, reply_markup=keyboard)

    async def _content_plan_text(self, drafts: list[dict[str, Any]]) -> str:
        offset = self.settings.publish_schedule_utc_offset_hours
        local_tz = _publish_timezone(offset)
        events: list[dict[str, Any]] = []
        draft_ids: set[int] = set()
        channel_keys: set[str] = set()

        for draft in drafts:
            for publication in draft.get("publications", []):
                if publication.get("status") != "scheduled":
                    continue
                target_id = publication.get("target_chat_id")
                scheduled_at = self._publication_scheduled_at(publication)
                draft_id = int(draft["id"])
                draft_ids.add(draft_id)
                channel_keys.add(str(target_id))
                events.append(
                    {
                        "id": draft_id,
                        "title": str(draft["title"]),
                        "scheduled_at": scheduled_at,
                        "channel": await self._channel_label(target_id),
                    }
                )

        sign = "+" if offset >= 0 else ""
        lines = [
            "🗓 <b>Контент-план</b>",
            (
                f"Постов: <b>{len(draft_ids)}</b> · "
                f"публикаций: <b>{len(events)}</b> · "
                f"каналов: <b>{len(channel_keys)}</b> · UTC{sign}{offset}"
            ),
        ]
        if not events:
            lines.extend(("", "Запланированных постов пока нет."))
            return "\n".join(lines)

        events.sort(
            key=lambda event: (
                event["scheduled_at"] is None,
                event["scheduled_at"] or datetime.max.replace(tzinfo=UTC),
                event["id"],
                event["channel"].casefold(),
            )
        )
        grouped: dict[Any, dict[str, list[dict[str, Any]]]] = {}
        for event in events:
            scheduled_at = event["scheduled_at"]
            day = scheduled_at.astimezone(local_tz).date() if scheduled_at else None
            day_channels = grouped.setdefault(day, {})
            day_channels.setdefault(event["channel"], []).append(event)

        for day, day_channels in grouped.items():
            day_publication_count = sum(len(values) for values in day_channels.values())
            lines.append("")
            if day is None:
                lines.append(
                    "📅 <b>Без указанного времени</b> · "
                    f"публикаций: {day_publication_count}"
                )
            else:
                weekday = WEEKDAY_NAMES[day.weekday()]
                month = MONTH_NAMES_GENITIVE[day.month - 1]
                lines.append(
                    f"📅 <b>{day.day} {month} {day.year}, {weekday}</b> · "
                    f"публикаций: {day_publication_count}"
                )

            for channel_label, channel_events in day_channels.items():
                lines.append("")
                lines.append(
                    f"📡 <b>{html.escape(channel_label)}</b> · "
                    f"{len(channel_events)}"
                )
                for event in channel_events:
                    title = html.escape(event["title"])
                    scheduled_at = event["scheduled_at"]
                    if scheduled_at:
                        local_value = scheduled_at.astimezone(local_tz)
                        lines.append(
                            f"<b>{local_value:%H:%M} · #{event['id']}</b> — {title}"
                        )
                    else:
                        lines.append(f"<b>#{event['id']}</b> — {title}")

        return "\n".join(lines)

    async def _show_plan_item(
        self,
        chat_id: int,
        message_id: int,
        draft: dict[str, Any],
        user_id: int | None = None,
    ) -> None:
        publication_lines: list[str] = []
        for publication in draft.get("publications", []):
            if publication.get("status") != "scheduled":
                continue
            scheduled_at = self._publication_scheduled_at(publication)
            when = (
                format_publish_time(
                    scheduled_at,
                    self.settings.publish_schedule_utc_offset_hours,
                )
                if scheduled_at
                else "время не указано"
            )
            target_label = await self._channel_label(
                publication.get("target_chat_id")
            )
            publication_lines.append(
                f"<b>{html.escape(target_label)}</b>  {when}"
            )
        if not publication_lines:
            publication_lines.append("Публикации не запланированы")
        text = (
            f"<b>Контент-план · пост #{draft['id']}</b>\n\n"
            f"<b>{html.escape(str(draft['title']))}</b>\n\n"
            + "\n".join(publication_lines)
        )
        keyboard = await self._with_navigation(
            self._content_plan_item_keyboard(int(draft["id"])),
            user_id,
            chat_id,
        )
        await self.bot.edit_message_text(
            text=text,
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=keyboard,
        )

    async def _show_target_channel_menu(
        self,
        chat_id: int,
        message_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        channels = await self._publication_channels()
        selected = set(await self._selected_publication_channel_ids())
        rows: list[list[InlineKeyboardButton]] = []
        for channel in channels:
            channel_id = int(channel["chat_id"])
            title = str(channel.get("title") or channel.get("username") or channel_id)
            if channel.get("kind") == "teletype":
                title = f"Teletype · {title}"
            marker = "🟢 " if channel_id in selected else "⚪️ "
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{marker}{title}"[:60],
                        callback_data=f"target:{channel_id}",
                    )
                ]
            )
        rows.extend(
            [
                [
                    InlineKeyboardButton(
                        text="➕ Добавить канал",
                        callback_data="targetadd:0",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="Как добавить Telegram-канал",
                        callback_data="targethelp:0",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="Контент-план",
                        callback_data="plan:0",
                    )
                ],
            ]
        )
        text = (
            "<b>Каналы итоговой публикации</b>\n\n"
            "Можно включить несколько каналов. 🟢 означает, что канал "
            "получит итоговый пост. У каждого канала своё расписание."
        )
        keyboard = await self._with_navigation(
            InlineKeyboardMarkup(inline_keyboard=rows),
            user_id,
            chat_id,
            back_callback="home:0",
            back_label="« Назад в главное меню",
        )
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not edit channel selection; sending a new message")
        await self.bot.send_message(chat_id, text, reply_markup=keyboard)

    async def _show_crossposting_menu(
        self,
        chat_id: int,
        *,
        user_id: int,
        message_id: int | None = None,
    ) -> None:
        service = self.crossposting
        target = await service.vk_target() if service else None
        enabled = await service.vk_enabled() if service else False
        stats = await service.stats() if service else {
            "pending": 0,
            "processing": 0,
            "published": 0,
            "failed": 0,
        }
        authorized = bool(service and service.vk_publisher)
        if target:
            target_text = (
                f"<a href=\"{html.escape(str(target.get('url') or ''), quote=True)}\">"
                f"{html.escape(str(target.get('title') or target.get('screen_name')))}"
                "</a>"
            )
        else:
            target_text = "не подключено"
        status = "🟢 включён" if enabled else "⚪️ выключен"
        authorization = "настроена" if authorized else "не настроена"
        text = (
            "<b>🔁 Кросспостинг из Teletype</b>\n\n"
            "После публикации в Teletype статья поступает в очередь каждого "
            "включённого направления.\n\n"
            f"<b>Стена сообщества VK:</b> {status}\n"
            f"Авторизация: <b>{authorization}</b>\n"
            f"Сообщество: {target_text}\n\n"
            f"В очереди: <b>{stats['pending'] + stats['processing']}</b>\n"
            f"Успешно: <b>{stats['published']}</b>\n"
            f"Ошибки: <b>{stats['failed']}</b>"
        )
        rows: list[list[InlineKeyboardButton]] = []
        if target and authorized:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=(
                            "⚪️ Выключить стену VK"
                            if enabled
                            else "🟢 Включить стену VK"
                        ),
                        callback_data=f"crosspostwall:{int(not enabled)}",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text="⚙️ Настроить сообщество VK",
                    callback_data="crosspostvksetup:0",
                )
            ]
        )
        if stats["failed"]:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🔄 Повторить для стены VK",
                        callback_data="crosspostvkretry:0",
                    )
                ]
            )
        if service and service.channel_publisher:
            channel = service.channel_publisher
            channel_on = await service.channel_enabled()
            channel_stats = await service.stats("vk_channel")
            text += (
                f'\n\n<b><a href="{channel.url}">Канал VK Мессенджера</a></b> · '
                + ("🟢 включён" if channel_on else "⚪️ выключен")
                + f"\nВ очереди: <b>{channel_stats['pending'] + channel_stats['processing']}</b>"
                + f" · Успешно: <b>{channel_stats['published']}</b>"
                + f" · Ошибки: <b>{channel_stats['failed']}</b>"
            )
            label = "⚪️ Выключить" if channel_on else "🟢 Включить"
            rows.append([InlineKeyboardButton(
                text=f"{label} канал VK Мессенджера",
                callback_data=f"crosspostchannel:{int(not channel_on)}",
            )])
            if channel_stats["failed"]:
                rows.append([InlineKeyboardButton(
                    text="🔄 Повторить для канала VK", callback_data="crosspostchannelretry:0",
                )])
        else:
            text += "\n\n<b>Канал VK Мессенджера:</b> не настроен"
        keyboard = await self._with_navigation(
            InlineKeyboardMarkup(inline_keyboard=rows),
            user_id,
            chat_id,
            back_callback="home:0",
            back_label="« Назад в главное меню",
        )
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not edit crossposting menu; sending a new one")
        await self.bot.send_message(chat_id, text, reply_markup=keyboard)

    async def _show_vk_crosspost_setup(
        self,
        chat_id: int,
        *,
        user_id: int,
        message_id: int | None = None,
    ) -> None:
        if not self.crossposting or not self.crossposting.vk_publisher:
            text = (
                "<b>Подключение VK</b>\n\n"
                "Ключ сообщества ещё не задан на сервере. Нужно добавить в "
                "<code>.env</code> переменные "
                "<code>VK_COMMUNITY_ACCESS_TOKEN</code> и "
                "<code>VK_COMMUNITY_GROUP_ID</code>, затем перезапустить сервис.\n\n"
                "Не отправляй ключ в Telegram."
            )
            keyboard = await self._with_navigation(
                InlineKeyboardMarkup(inline_keyboard=[]),
                user_id,
                chat_id,
                back_callback="crossposting:0",
                back_label="« Назад",
            )
            if message_id is not None:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
            else:
                await self.bot.send_message(chat_id, text, reply_markup=keyboard)
            return

        text = (
            "<b>Подключение VK</b>\n\n"
            "Отправь следующим сообщением ссылку на сообщество, например:\n"
            "<code>https://vk.ru/it_vibe</code>\n\n"
            "Бот проверит, что ссылка совпадает с ключом на сервере. "
            "Сам ключ сюда отправлять не нужно."
        )
        prompt = message_id
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Отмена",
                        callback_data="crosspostvkcancel:0",
                    )
                ]
            ]
        )
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=markup,
                )
            except TelegramBadRequest:
                prompt = None
        if prompt is None:
            sent = await self.bot.send_message(chat_id, text, reply_markup=markup)
            prompt = sent.message_id
        await self.repository.set_source_input_request(
            chat_id,
            user_id,
            prompt,
            VK_CROSSPOST_REQUEST,
        )

    async def _show_schedule_channel_picker(
        self,
        chat_id: int,
        message_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        channels = await self._publication_channels()
        selected = set(await self._selected_publication_channel_ids())
        rows: list[list[InlineKeyboardButton]] = []
        for channel in channels:
            channel_id = int(channel["chat_id"])
            title = str(channel.get("title") or channel.get("username") or channel_id)
            if channel.get("kind") == "teletype":
                title = f"Teletype · {title}"
            marker = "🟢 " if channel_id in selected else ""
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{marker}{title}"[:60],
                        callback_data=f"schedulechannel:{channel_id}",
                    )
                ]
            )
        rows.extend(
            [
                [
                    InlineKeyboardButton(
                        text="Добавить канал",
                        callback_data="targetadd:0",
                    )
                ],
            ]
        )
        text = (
            "<b>Расписание публикаций</b>\n\n"
            "Выбери канал, для которого нужно настроить время."
        )
        keyboard = await self._with_navigation(
            InlineKeyboardMarkup(inline_keyboard=rows),
            user_id,
            chat_id,
            back_callback="home:0",
            back_label="« Назад в главное меню",
        )
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not edit schedule channel picker; sending a new one")
        await self.bot.send_message(chat_id, text, reply_markup=keyboard)

    async def _show_schedule_menu(
        self,
        chat_id: int,
        channel_id: int | None = None,
        message_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        if channel_id is None:
            selected = await self._selected_publication_channel_ids()
            if len(await self._publication_channels()) > 1:
                await self._show_schedule_channel_picker(
                    chat_id,
                    message_id,
                    user_id,
                )
                return
            channel_id = selected[0] if selected else None
        if channel_id is None:
            await self._show_schedule_channel_picker(chat_id, message_id, user_id)
            return
        weekly = await self._channel_stored_weekly_schedule(channel_id)
        enabled_days = await self._channel_enabled_days(channel_id, weekly)
        slots = list(weekly[enabled_days[0]]) if enabled_days else []
        selected_label = (
            ", ".join(WEEKDAY_SHORT_NAMES[day] for day in enabled_days)
            if enabled_days
            else "не выбраны"
        )
        schedules_are_equal = not enabled_days or all(
            weekly[day] == tuple(slots) for day in enabled_days
        )
        channel_label = await self._channel_label(channel_id)
        offset = self.settings.publish_schedule_utc_offset_hours
        offset_label = f"UTC{'+' if offset >= 0 else ''}{offset}"
        text = (
            "<b>Расписание публикаций</b>\n\n"
            f"Канал: <b>{html.escape(channel_label)}</b>\n"
            f"Часовой пояс: <b>{offset_label}</b>\n"
            f"Дни публикации: <b>{selected_label}</b>\n"
            f"Публикаций в день: <b>{len(slots)}</b>\n\n"
            "Зелёный день включён, серый выключен. Для публикаций "
            "каждый день включи все семь дней.\n"
            "Все настройки выполняются кнопками прямо в этом чате.\n"
            "Время и интервал применяются ко всем зелёным дням.\n"
            "Нажатие на кнопку с временем удаляет это окно."
        )
        if not schedules_are_equal:
            text += (
                "\n\nСейчас время по дням различается. Следующая настройка "
                "времени синхронизирует все зелёные дни."
            )
        keyboard = await self._with_navigation(
            self._schedule_keyboard(
                channel_id,
                enabled_days,
                slots,
                channel_label,
            ),
            user_id,
            chat_id,
            back_callback="schedulechannels:0",
            back_label="« Назад",
        )
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not refresh schedule message; sending a new one")
        await self.bot.send_message(chat_id, text, reply_markup=keyboard)

    async def _replace_schedule_view(
        self,
        chat_id: int,
        message_id: int | None,
        text: str,
        keyboard: InlineKeyboardMarkup,
    ) -> None:
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not edit schedule picker; sending a new one")
        await self.bot.send_message(chat_id, text, reply_markup=keyboard)

    async def _show_schedule_hour_picker(
        self,
        chat_id: int,
        message_id: int | None,
        channel_id: int,
        day: int,
        mode: str,
    ) -> None:
        purpose = "нового времени" if mode == "a" else "первой публикации"
        await self._replace_schedule_view(
            chat_id,
            message_id,
            (
                "<b>Выбранные дни публикации</b>\n\n"
                f"Выбери час для {purpose}."
            ),
            self._schedule_hour_keyboard(mode, channel_id, day),
        )

    async def _show_schedule_minute_tens_picker(
        self,
        chat_id: int,
        message_id: int | None,
        channel_id: int,
        day: int,
        mode: str,
        hour: int,
    ) -> None:
        await self._replace_schedule_view(
            chat_id,
            message_id,
            (
                "<b>Выбранные дни публикации</b>\n\n"
                f"Выбран час <b>{hour:02d}</b>. Теперь выбери диапазон минут."
            ),
            self._schedule_minute_tens_keyboard(mode, channel_id, day, hour),
        )

    async def _show_schedule_minute_picker(
        self,
        chat_id: int,
        message_id: int | None,
        channel_id: int,
        day: int,
        mode: str,
        hour: int,
        tens: int,
    ) -> None:
        await self._replace_schedule_view(
            chat_id,
            message_id,
            (
                "<b>Выбранные дни публикации</b>\n\n"
                f"Выбери точное время в диапазоне "
                f"<b>{hour:02d}:{tens}0–{hour:02d}:{tens}9</b>."
            ),
            self._schedule_minute_keyboard(mode, channel_id, day, hour, tens),
        )

    async def _show_schedule_count_picker(
        self,
        chat_id: int,
        message_id: int | None,
        channel_id: int,
        day: int,
        start: int,
    ) -> None:
        await self._replace_schedule_view(
            chat_id,
            message_id,
            (
                f"Первый пост: <b>{format_clock_minutes(start)}</b>\n\n"
                "Сколько постов должно выходить в каждый выбранный день?"
            ),
            self._schedule_count_keyboard(channel_id, day, start),
        )

    async def _show_schedule_gap_picker(
        self,
        chat_id: int,
        message_id: int | None,
        channel_id: int,
        day: int,
        start: int,
        count: int,
    ) -> None:
        await self._replace_schedule_view(
            chat_id,
            message_id,
            (
                f"Первый пост: <b>{format_clock_minutes(start)}</b>\n"
                f"Публикаций: <b>{count}</b>\n\n"
                "Выбери равный интервал между постами."
            ),
            self._schedule_gap_keyboard(channel_id, day, start, count),
        )

    async def _show_schedule_gap_hour_picker(
        self,
        chat_id: int,
        message_id: int | None,
        channel_id: int,
        day: int,
        start: int,
        count: int,
    ) -> None:
        await self._replace_schedule_view(
            chat_id,
            message_id,
            "<b>Другой интервал</b>\n\nВыбери количество часов.",
            self._schedule_gap_hour_keyboard(channel_id, day, start, count),
        )

    async def _show_schedule_gap_minute_picker(
        self,
        chat_id: int,
        message_id: int | None,
        channel_id: int,
        day: int,
        start: int,
        count: int,
        hours: int,
    ) -> None:
        await self._replace_schedule_view(
            chat_id,
            message_id,
            (
                "<b>Другой интервал</b>\n\n"
                f"Часы: <b>{hours}</b>. Выбери минуты."
            ),
            self._schedule_gap_minute_keyboard(
                channel_id,
                day,
                start,
                count,
                hours,
            ),
        )

    async def _save_equal_schedule(
        self,
        channel_id: int,
        day: int,
        start: int,
        count: int,
        gap: int,
    ) -> str | None:
        if not 15 <= gap <= 12 * 60:
            return "Интервал должен быть от 15 минут до 12 часов"
        slots = [start + index * gap for index in range(count)]
        if slots[-1] >= 24 * 60:
            return "Последний пост выходит на следующий день. Выбери меньший интервал"
        enabled_days = await self._channel_enabled_days(channel_id)
        if not enabled_days:
            return "Сначала выбери хотя бы один день публикации"
        await self._set_channel_days_schedule(channel_id, enabled_days, slots)
        return None

    async def _send_target_channel_picker(self, user_id: int) -> None:
        await self.bot.send_message(
            user_id,
            self._target_channel_instructions(),
            reply_markup=self._channel_request_keyboard(target_only=True),
        )

    async def _show_target_channel_add_flow(
        self,
        chat_id: int,
        current_channel_id: int | None = None,
        user_id: int | None = None,
        message_id: int | None = None,
    ) -> None:
        keyboard = await self._with_navigation(
            self._target_channel_add_keyboard(current_channel_id),
            user_id,
            chat_id,
            back_callback="targetmenu:0",
            back_label="« Назад к каналам",
        )
        text = self._target_channel_instructions(include_picker_note=True)
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not edit channel instructions; sending a new one")
        await self.bot.send_message(
            chat_id,
            text,
            reply_markup=keyboard,
        )

    async def _show_target_type_picker(
        self,
        chat_id: int,
        message_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        keyboard = await self._with_navigation(
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="Telegram-канал",
                            callback_data="targetaddtelegram:0",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="Teletype-блог",
                            callback_data="targetaddteletype:0",
                        )
                    ],
                ]
            ),
            user_id,
            chat_id,
            back_callback="targetmenu:0",
            back_label="« Назад к каналам",
        )
        text = (
            "<b>Добавление канала публикации</b>\n\n"
            "Выбери площадку. Для каждого канала сохраняются отдельное "
            "расписание и очередь публикаций."
        )
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=keyboard,
                )
                return
            except TelegramBadRequest:
                logger.info("Could not edit target type picker; sending a new one")
        await self.bot.send_message(chat_id, text, reply_markup=keyboard)

    async def _show_teletype_target_add_flow(
        self,
        chat_id: int,
        *,
        user_id: int,
        message_id: int | None = None,
    ) -> None:
        if not self.teletype_publisher:
            text = (
                "<b>Подключение Teletype</b>\n\n"
                "Публикация в Teletype ещё не авторизована. Сначала нужно добавить "
                "токен аккаунта в Terminal. Токен нельзя "
                "отправлять в этот канал или в личный чат бота — он вводится "
                "только в Terminal на сервере."
            )
            keyboard = await self._with_navigation(
                InlineKeyboardMarkup(inline_keyboard=[]),
                user_id,
                chat_id,
                back_callback="targetadd:0",
                back_label="« Назад",
            )
            if message_id is not None:
                try:
                    await self.bot.edit_message_text(
                        text=text,
                        chat_id=chat_id,
                        message_id=message_id,
                        reply_markup=keyboard,
                    )
                    return
                except TelegramBadRequest:
                    pass
            await self.bot.send_message(chat_id, text, reply_markup=keyboard)
            return

        text = (
            "<b>Добавление Teletype-блога</b>\n\n"
            "Отправь следующим сообщением ссылку на блог, например:\n"
            "<code>https://teletype.in/@itvibe</code>\n\n"
            "Бот проверит, что подключённый аккаунт может публиковать в этом блоге. "
            "Токен и пароль сюда отправлять не нужно."
        )
        prompt = None
        if message_id is not None:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="Отмена",
                                    callback_data="targetteletypecancel:0",
                                )
                            ]
                        ]
                    ),
                )
                prompt = message_id
            except TelegramBadRequest:
                pass
        if prompt is None:
            sent = await self.bot.send_message(
                chat_id,
                text,
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="Отмена",
                                callback_data="targetteletypecancel:0",
                            )
                        ]
                    ]
                ),
            )
            prompt = sent.message_id
        await self.repository.set_source_input_request(
            chat_id,
            user_id,
            prompt,
            TELETYPE_PUBLICATION_REQUEST,
        )

    async def _show_target_channel_help(
        self,
        chat_id: int,
        current_channel_id: int | None = None,
        user_id: int | None = None,
        message_id: int | None = None,
    ) -> None:
        await self._show_target_channel_add_flow(
            chat_id,
            current_channel_id,
            user_id,
            message_id,
        )

    @staticmethod
    def _target_channel_add_keyboard(
        current_channel_id: int | None,
    ) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        if current_channel_id is not None:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="Добавить этот канал",
                        callback_data=f"targetcurrent:{current_channel_id}",
                    )
                ]
            )
        rows.extend(
            [
                [
                    InlineKeyboardButton(
                        text="Выбрать другой канал",
                        callback_data="targetpicker:0",
                    )
                ],
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @staticmethod
    def _target_channel_instructions(*, include_picker_note: bool = False) -> str:
        picker_note = (
            "\n\nВажно: системный выбор Telegram откроется в личном чате с ботом."
            if include_picker_note
            else ""
        )
        return (
            "<b>Как добавить Telegram-канал публикации</b>\n\n"
            "1. Открой нужный Telegram-канал.\n"
            "2. Открой <b>Управление каналом → Администраторы</b>.\n"
            "3. Нажми <b>Добавить администратора</b> и найди "
            "<code>@itvibe_editor_bot</code>.\n"
            "4. Включи для бота право <b>Публикация сообщений</b> и сохрани изменения.\n"
            "5. Если инструкция открыта в нужном канале, нажми "
            "<b>Добавить этот канал</b>.\n"
            "6. Для другого канала нажми <b>Выбрать другой канал</b> "
            "и выбери его в системном окне Telegram.\n"
            "7. После добавления канал появится в меню и будет включён. "
            "Можно одновременно включить несколько каналов."
            f"{picker_note}"
        )

    @staticmethod
    def _draft_scheduled_at(draft: dict[str, Any]) -> datetime | None:
        values: list[datetime] = []
        for publication in draft.get("publications", []):
            if publication.get("status") != "scheduled":
                continue
            try:
                scheduled_at = datetime.fromisoformat(
                    str(publication.get("scheduled_at") or "")
                )
            except ValueError:
                continue
            if scheduled_at.tzinfo is None:
                scheduled_at = scheduled_at.replace(tzinfo=UTC)
            values.append(scheduled_at.astimezone(UTC))
        if values:
            return min(values)
        value = draft.get("scheduled_at")
        if value:
            try:
                scheduled_at = datetime.fromisoformat(str(value))
            except ValueError:
                return None
            if scheduled_at.tzinfo is None:
                scheduled_at = scheduled_at.replace(tzinfo=UTC)
            return scheduled_at.astimezone(UTC)
        return None

    async def _draft_publication_channel_ids(
        self,
        draft: dict[str, Any],
    ) -> list[int]:
        scheduled = [
            int(publication["target_chat_id"])
            for publication in draft.get("publications", [])
            if publication.get("status") == "scheduled"
        ]
        if scheduled:
            return list(dict.fromkeys(scheduled))
        return await self._selected_publication_channel_ids()

    @staticmethod
    def _publication_scheduled_at(
        publication: dict[str, Any],
    ) -> datetime | None:
        try:
            value = datetime.fromisoformat(
                str(publication.get("scheduled_at") or "")
            )
        except ValueError:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    async def _upcoming_slots_for_channel(
        self,
        draft: dict[str, Any],
        channel_id: int,
        *,
        exclude_current: bool = False,
    ) -> list[datetime]:
        occupied = await self.repository.scheduled_publication_times(
            target_chat_id=channel_id,
        )
        if exclude_current:
            current_times = {
                int(value.timestamp() // 60)
                for publication in draft.get("publications", [])
                if int(publication.get("target_chat_id") or 0) == channel_id
                and (value := self._publication_scheduled_at(publication))
            }
            occupied = [
                value
                for value in occupied
                if int(value.timestamp() // 60) not in current_times
            ]
        weekly = await self._channel_weekly_schedule(channel_id)
        return upcoming_weekly_publish_slots(
            weekly,
            occupied,
            utc_offset_hours=self.settings.publish_schedule_utc_offset_hours,
        )

    async def _upcoming_slots_for_draft(
        self,
        draft: dict[str, Any],
        *,
        exclude_current: bool = False,
    ) -> list[datetime]:
        channel_ids = await self._draft_publication_channel_ids(draft)
        if len(channel_ids) != 1:
            return []
        return await self._upcoming_slots_for_channel(
            draft,
            channel_ids[0],
            exclude_current=exclude_current,
        )

    @staticmethod
    def _content_plan_keyboard(
        drafts: list[dict[str, Any]],
        target_label: str,
    ) -> InlineKeyboardMarkup:
        rows = [
            [
                InlineKeyboardButton(
                    text=f"#{draft['id']}  {str(draft['title'])[:42]}",
                    callback_data=f"planitem:{draft['id']}",
                )
            ]
            for draft in drafts[:40]
        ]
        rows.extend(
            [
                [
                    InlineKeyboardButton(text="Обновить", callback_data="planrefresh:0"),
                    InlineKeyboardButton(
                        text="Расписание",
                        callback_data="schedule:0",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=f"Каналы: {target_label}"[:45],
                        callback_data="targetmenu:0",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Добавить/сменить канал",
                        callback_data="targetadd:0",
                    )
                ],
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @staticmethod
    def _schedule_keyboard(
        channel_id: int,
        enabled_days: tuple[int, ...],
        slots: list[int],
        channel_label: str,
    ) -> InlineKeyboardMarkup:
        anchor_day = enabled_days[0] if enabled_days else 0
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text=("🟢 " if day in enabled_days else "") + WEEKDAY_SHORT_NAMES[day],
                    callback_data=f"scheduleday:{channel_id}:{day}",
                )
                for day in range(7)
            ]
        ]
        time_buttons = [
            InlineKeyboardButton(
                text=f"✕ {format_clock_minutes(slot)}",
                callback_data=f"scheduledel:{channel_id}:{anchor_day}:{slot}",
            )
            for slot in slots
        ]
        rows.extend(
            time_buttons[index : index + 2]
            for index in range(0, len(time_buttons), 2)
        )
        rows.extend(
            [
                [
                    InlineKeyboardButton(
                        text="➕ Добавить время",
                        callback_data=f"scheduleadd:{channel_id}:{anchor_day}",
                    ),
                    InlineKeyboardButton(
                        text="Настроить интервал",
                        callback_data=f"scheduleinterval:{channel_id}:{anchor_day}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Сбросить время",
                        callback_data=f"schedulereset:{channel_id}:{anchor_day}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=f"Канал: {channel_label}"[:60],
                        callback_data="schedulechannels:0",
                    )
                ],
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @staticmethod
    def _schedule_hour_keyboard(
        mode: str,
        channel_id: int,
        day: int,
    ) -> InlineKeyboardMarkup:
        buttons = [
            InlineKeyboardButton(
                text=f"{hour:02d}",
                callback_data=f"schedulehour:{mode}:{channel_id}:{day}:{hour}",
            )
            for hour in range(24)
        ]
        rows = [buttons[index : index + 6] for index in range(0, len(buttons), 6)]
        rows.append(
            [
                InlineKeyboardButton(
                    text="« Назад",
                    callback_data=f"schedulechannel:{channel_id}",
                ),
                InlineKeyboardButton(
                    text="🏠 Главное меню",
                    callback_data="home:0",
                ),
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @staticmethod
    def _schedule_minute_tens_keyboard(
        mode: str,
        channel_id: int,
        day: int,
        hour: int,
    ) -> InlineKeyboardMarkup:
        rows = [
            [
                InlineKeyboardButton(
                    text=f"{tens}0–{tens}9",
                    callback_data=(
                        f"scheduletens:{mode}:{channel_id}:{day}:{hour}:{tens}"
                    ),
                )
                for tens in range(start, start + 3)
            ]
            for start in (0, 3)
        ]
        rows.append(
            [
                InlineKeyboardButton(
                    text="« Назад к часам",
                    callback_data=f"scheduleadd:{channel_id}:{day}"
                    if mode == "a"
                    else f"scheduleinterval:{channel_id}:{day}",
                ),
                InlineKeyboardButton(
                    text="🏠 Главное меню",
                    callback_data="home:0",
                ),
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @staticmethod
    def _schedule_minute_keyboard(
        mode: str,
        channel_id: int,
        day: int,
        hour: int,
        tens: int,
    ) -> InlineKeyboardMarkup:
        buttons = [
            InlineKeyboardButton(
                text=f"{hour:02d}:{minute:02d}",
                callback_data=(
                    f"scheduleminute:{mode}:{channel_id}:{day}:{hour}:{minute}"
                ),
            )
            for minute in range(tens * 10, tens * 10 + 10)
        ]
        return InlineKeyboardMarkup(
            inline_keyboard=[
                buttons[:5],
                buttons[5:],
                [
                    InlineKeyboardButton(
                        text="« Назад к минутам",
                        callback_data=(
                            f"schedulehour:{mode}:{channel_id}:{day}:{hour}"
                        ),
                    ),
                    InlineKeyboardButton(
                        text="🏠 Главное меню",
                        callback_data="home:0",
                    ),
                ],
            ]
        )

    @staticmethod
    def _schedule_count_keyboard(
        channel_id: int,
        day: int,
        start: int,
    ) -> InlineKeyboardMarkup:
        buttons = [
            InlineKeyboardButton(
                text=str(count),
                callback_data=f"schedulecount:{channel_id}:{day}:{start}:{count}",
            )
            for count in range(1, 13)
        ]
        rows = [buttons[index : index + 4] for index in range(0, len(buttons), 4)]
        rows.append(
            [
                InlineKeyboardButton(
                    text="« Назад",
                    callback_data=f"scheduleinterval:{channel_id}:{day}",
                ),
                InlineKeyboardButton(
                    text="🏠 Главное меню",
                    callback_data="home:0",
                ),
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @staticmethod
    def _schedule_gap_keyboard(
        channel_id: int,
        day: int,
        start: int,
        count: int,
    ) -> InlineKeyboardMarkup:
        choices = (
            (30, "30 мин"),
            (60, "1 ч"),
            (90, "1 ч 30 мин"),
            (120, "2 ч"),
            (180, "3 ч"),
            (240, "4 ч"),
            (360, "6 ч"),
        )
        buttons = [
            InlineKeyboardButton(
                text=label,
                callback_data=(
                    f"scheduleintgap:{channel_id}:{day}:{start}:{count}:{minutes}"
                ),
            )
            for minutes, label in choices
        ]
        rows = [buttons[index : index + 2] for index in range(0, len(buttons), 2)]
        rows.extend(
            [
                [
                    InlineKeyboardButton(
                        text="Другой интервал",
                        callback_data=(
                            f"schedulegapcustom:{channel_id}:{day}:{start}:{count}"
                        ),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="« Назад",
                        callback_data=(
                            f"scheduleminute:i:{channel_id}:{day}:"
                            f"{start // 60}:{start % 60}"
                        ),
                    ),
                    InlineKeyboardButton(
                        text="🏠 Главное меню",
                        callback_data="home:0",
                    ),
                ],
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @staticmethod
    def _schedule_gap_hour_keyboard(
        channel_id: int,
        day: int,
        start: int,
        count: int,
    ) -> InlineKeyboardMarkup:
        buttons = [
            InlineKeyboardButton(
                text=str(hours),
                callback_data=(
                    f"schedulegaphour:{channel_id}:{day}:{start}:{count}:{hours}"
                ),
            )
            for hours in range(13)
        ]
        rows = [buttons[index : index + 5] for index in range(0, len(buttons), 5)]
        rows.append(
            [
                InlineKeyboardButton(
                    text="« Назад",
                    callback_data=(
                        f"schedulecount:{channel_id}:{day}:{start}:{count}"
                    ),
                ),
                InlineKeyboardButton(
                    text="🏠 Главное меню",
                    callback_data="home:0",
                ),
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @staticmethod
    def _schedule_gap_minute_keyboard(
        channel_id: int,
        day: int,
        start: int,
        count: int,
        hours: int,
    ) -> InlineKeyboardMarkup:
        buttons = [
            InlineKeyboardButton(
                text=f"{minute:02d}",
                callback_data=(
                    f"schedulegapminute:{channel_id}:{day}:{start}:"
                    f"{count}:{hours}:{minute}"
                ),
            )
            for minute in range(0, 60, 5)
        ]
        rows = [buttons[index : index + 4] for index in range(0, len(buttons), 4)]
        rows.append(
            [
                InlineKeyboardButton(
                    text="« Назад к часам",
                    callback_data=(
                        f"schedulegapcustom:{channel_id}:{day}:{start}:{count}"
                    ),
                ),
                InlineKeyboardButton(
                    text="🏠 Главное меню",
                    callback_data="home:0",
                ),
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @staticmethod
    def _content_plan_item_keyboard(draft_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Изменить время",
                        callback_data=f"planreschedule:{draft_id}",
                    ),
                    InlineKeyboardButton(
                        text="Опубликовать сейчас",
                        callback_data=f"pubnow:{draft_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Другой заголовок",
                        callback_data=f"title:{draft_id}",
                    ),
                    InlineKeyboardButton(
                        text="Другие хэштеги",
                        callback_data=f"tags:{draft_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Другое изображение",
                        callback_data=f"image:{draft_id}",
                    ),
                    InlineKeyboardButton(
                        text="Переписать всё",
                        callback_data=f"regen:{draft_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Снять с расписания",
                        callback_data=f"pubunschedule:{draft_id}",
                    ),
                    InlineKeyboardButton(
                        text="Канал публикации",
                        callback_data="targetmenu:0",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Назад к плану",
                        callback_data="planrefresh:0",
                    )
                ],
            ]
        )

    async def _help(self, message: Message) -> None:
        if not message.from_user or not await self._is_owner(message.from_user.id):
            return
        await message.answer(
            "Перешли сюда пост или дождись нового материала в одном из "
            "подключённых RSS или Telegram-источников. "
            "Подготовленный материал появится в редакторском канале. Управление выполняется "
            "кнопками под черновиком. Текст можно изменить прямо через меню Telegram «⋯ → Изменить». "
            "Очередь публикаций и её настройки доступны "
            "через /plan, /schedule и кнопки под черновиком."
        )

    @classmethod
    def _rich_text_plain(cls, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, (list, tuple)):
            return "".join(cls._rich_text_plain(item) for item in value)
        if hasattr(value, "model_dump"):
            value = value.model_dump(exclude_none=True)
        if not isinstance(value, dict):
            return ""
        if "text" in value:
            return cls._rich_text_plain(value["text"])
        for key in ("children", "content"):
            if key in value:
                return cls._rich_text_plain(value[key])
        return ""

    @classmethod
    def _rich_block_plain(cls, value: Any) -> str:
        if hasattr(value, "model_dump"):
            value = value.model_dump(exclude_none=True)
        if not isinstance(value, dict):
            return cls._rich_text_plain(value)
        for key in ("text", "caption"):
            if key in value:
                text = cls._rich_text_plain(value[key]).strip()
                if text:
                    return text
        nested: list[str] = []
        for key in ("blocks", "items"):
            children = value.get(key)
            if isinstance(children, list):
                nested.extend(
                    part
                    for child in children
                    if (part := cls._rich_block_plain(child).strip())
                )
        return "\n".join(nested)

    @classmethod
    def _editor_message_text(cls, message: Message) -> str:
        plain = str(
            getattr(message, "text", None)
            or getattr(message, "caption", None)
            or ""
        ).strip()
        if plain:
            return plain
        rich_message = getattr(message, "rich_message", None)
        blocks = getattr(rich_message, "blocks", None)
        if not isinstance(blocks, list):
            return ""
        return "\n\n".join(
            part
            for block in blocks
            if (part := cls._rich_block_plain(block).strip())
        )

    async def _sync_editor_post(
        self,
        message: Message,
        *,
        draft: dict[str, Any] | None = None,
        notify_on_error: bool = False,
        verify_origin: bool = True,
    ) -> tuple[bool, str | None]:
        if draft is None:
            draft = await self.repository.get_draft_by_editor_message(
                message.chat.id,
                message.message_id,
            )
        if not draft or draft.get("status") == "published":
            return False, None
        editor_message_ids = {
            int(message_id)
            for message_id in (
                draft.get("editor_message_id"),
                draft.get("editor_media_message_id"),
            )
            if message_id is not None
        }
        if verify_origin and (
            int(draft.get("editor_chat_id") or 0) != message.chat.id
            or message.message_id not in editor_message_ids
        ):
            return False, None
        text = self._editor_message_text(message)
        if not text:
            return False, None
        post = parse_editor_post_text(text, str(draft.get("body") or ""))
        errors = validate_post(
            post,
            self.settings.max_post_chars,
            required_hashtag_count=None,
            max_source_links=_draft_source_link_limit(draft),
        )
        if errors:
            error = "; ".join(errors)
            if notify_on_error:
                await self.bot.send_message(
                    message.chat.id,
                    f"Ручная правка черновика #{draft['id']} не сохранена. "
                    f"{html.escape(error)}.",
                )
            return False, error

        editor_changed = (
            post.title.strip() != str(draft.get("title") or "")
            or post.body != str(draft.get("body") or "")
            or post.hashtags != list(draft.get("hashtags") or [])
        )
        fields: dict[str, Any] = {
            "title": post.title.strip(),
            "body": post.body,
            "hashtags_json": json.dumps(post.hashtags, ensure_ascii=False),
            "schedule_error": None,
        }
        if message.photo:
            file_id = message.photo[-1].file_id
            selected_media = self._selected_media(draft)
            editor_changed = editor_changed or not selected_media or (
                selected_media.get("telegram_file_id") != file_id
            )
            media = [
                item
                for item in draft["media"]
                if item.get("telegram_file_id") != file_id
            ]
            fields["media_json"] = json.dumps(
                [
                    {
                        "type": "photo",
                        "telegram_file_id": file_id,
                        "page_url": None,
                        "image_url": None,
                    },
                    *media,
                ],
                ensure_ascii=False,
            )
            fields["preview_index"] = 0
        elif message.video:
            file_id = message.video.file_id
            selected_media = self._selected_media(draft)
            editor_changed = editor_changed or not selected_media or (
                selected_media.get("telegram_file_id") != file_id
            )
            media = [
                item
                for item in draft["media"]
                if item.get("telegram_file_id") != file_id
            ]
            fields["media_json"] = json.dumps(
                [
                    {
                        "type": "video",
                        "telegram_file_id": file_id,
                        "page_url": None,
                        "image_url": None,
                    },
                    *media,
                ],
                ensure_ascii=False,
            )
            fields["preview_index"] = 0
        if editor_changed:
            fields["editor_touched_at"] = datetime.now(UTC).isoformat()
        await self.repository.update_draft(int(draft["id"]), **fields)
        logger.info("Synced native Telegram edit for draft %s", draft["id"])
        return True, None

    async def _sync_current_editor_post(
        self,
        draft: dict[str, Any],
    ) -> tuple[bool, str | None]:
        editor_chat_id = draft.get("editor_chat_id")
        editor_message_id = draft.get("editor_message_id")
        if not editor_chat_id or not editor_message_id:
            return False, None
        owners = await self.repository.owner_ids()
        if not owners:
            return False, "не найден владелец для проверки ручной правки"

        snapshot: Message | None = None
        try:
            snapshot = await self.bot.forward_message(
                chat_id=owners[0],
                from_chat_id=int(editor_chat_id),
                message_id=int(editor_message_id),
                disable_notification=True,
            )
            synced, error = await self._sync_editor_post(
                snapshot,
                draft=draft,
                verify_origin=False,
            )
            if not synced and error is None:
                return False, "не удалось прочитать текущую версию поста"
            return synced, error
        except TelegramBadRequest as error:
            logger.warning(
                "Could not fetch current Telegram version for draft %s: %s",
                draft["id"],
                error,
            )
            return False, "не удалось проверить текущую версию поста"
        finally:
            if snapshot is not None:
                try:
                    await self.bot.delete_message(
                        chat_id=snapshot.chat.id,
                        message_id=snapshot.message_id,
                    )
                except TelegramBadRequest:
                    logger.warning(
                        "Could not remove temporary snapshot for draft %s",
                        draft["id"],
                    )

    async def _edited_editor_post(self, message: Message) -> None:
        await self._sync_editor_post(message, notify_on_error=True)

    async def _editor_channel_post(self, message: Message) -> None:
        editor_chat_id = await self.repository.get_setting("editor_chat_id")
        if not editor_chat_id or message.chat.id != int(editor_chat_id):
            return
        if getattr(message, "reply_markup", None) and not message.forward_origin:
            return
        request = await self.repository.get_source_input_request(message.chat.id)
        if request:
            if message.message_id == request.get("prompt_message_id"):
                return
            await self._consume_source_input(message, request)
            return
        if await self.repository.get_draft_by_editor_message(
            message.chat.id,
            message.message_id,
        ):
            return
        candidate = self._candidate_from_message(message, force_editorial=True)
        await self._hydrate_public_forward(candidate)
        if not candidate.text:
            await self.bot.send_message(
                message.chat.id,
                "Не удалось прочитать текст пересланного поста. Если канал публичный, "
                "перешли публикацию ещё раз целиком вместе с подписью.",
            )
            return

        progress = await self.bot.send_message(
            message.chat.id,
            "Материал принят. Проверяю факты и готовлю черновик.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="« В главное меню", callback_data="home:0")]
                ]
            ),
        )
        logger.info(
            "Queued editorial submission from chat %s message %s",
            message.chat.id,
            message.message_id,
        )

        async def process() -> None:
            draft_id = await self.pipeline.process_manual(candidate)
            if draft_id:
                logger.info(
                    "Editorial submission %s produced draft %s",
                    message.message_id,
                    draft_id,
                )
                try:
                    await self.bot.delete_message(
                        progress.chat.id,
                        progress.message_id,
                    )
                except TelegramBadRequest:
                    pass
                return
            logger.warning(
                "Editorial submission %s could not be prepared",
                message.message_id,
            )
            try:
                await self.bot.edit_message_text(
                    "Не удалось подготовить черновик. Независимые источники не "
                    "подтвердили материал, не ответил сервис проверки или не нашлась "
                    "пригодная иллюстрация. Исходный текст не публиковался.",
                    chat_id=progress.chat.id,
                    message_id=progress.message_id,
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="« В главное меню",
                                    callback_data="home:0",
                                )
                            ]
                        ]
                    ),
                )
            except TelegramBadRequest:
                await self.bot.send_message(
                    message.chat.id,
                    "Не удалось подготовить черновик. Перешли материал ещё раз.",
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="« В главное меню",
                                    callback_data="home:0",
                                )
                            ]
                        ]
                    ),
                )

        asyncio.create_task(process())

    async def _hydrate_public_forward(self, candidate: StoryCandidate) -> None:
        if candidate.text.strip() or not candidate.origin_ref:
            return
        parsed = urlparse(candidate.origin_ref)
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        parts = [part for part in parsed.path.split("/") if part]
        if host not in {"t.me", "telegram.me", "telegram.dog"} or len(parts) < 2:
            return
        username, raw_message_id = parts[0], parts[1]
        if not raw_message_id.isdigit():
            return
        try:
            snapshot = await TelegramPublicFeed(
                username,
                self.settings.http_timeout_seconds,
            ).fetch()
        except Exception:  # noqa: BLE001 - restoring a forwarded post is best effort
            logger.warning(
                "Could not restore text for forwarded public Telegram post %s/%s",
                username,
                raw_message_id,
            )
            return
        entry = next(
            (
                item
                for item in snapshot.entries
                if item.external_id == raw_message_id
            ),
            None,
        )
        if not entry:
            return
        candidate.title = entry.title
        candidate.text = entry.summary
        candidate.urls = list(dict.fromkeys([*candidate.urls, *entry.urls]))
        candidate.media_urls = list(
            dict.fromkeys([*candidate.media_urls, *entry.raw.get("media_urls", [])])
        )

    async def _consume_source_input(
        self,
        message: Message,
        request: dict[str, Any],
    ) -> None:
        kind = str(request.get("kind") or "telegram_web")
        if kind == EDITORIAL_REWRITE_RULES_REQUEST:
            value = (message.text or message.caption or "").strip()
            if not value:
                await message.answer(
                    "Правила не могут быть пустыми. Отправь их одним "
                    "текстовым сообщением."
                )
                return
            if len(value) > MAX_EDITORIAL_REWRITE_RULES_CHARS:
                await message.answer(
                    "Правила слишком длинные. Сократи их до "
                    f"{MAX_EDITORIAL_REWRITE_RULES_CHARS} знаков."
                )
                return
            await self.repository.set_setting(
                EDITORIAL_REWRITE_RULES_SETTING,
                value,
            )
            await self.repository.clear_source_input_request(message.chat.id)
            if message.chat.type == ChatType.CHANNEL:
                try:
                    await self.bot.delete_message(
                        message.chat.id,
                        message.message_id,
                    )
                except TelegramBadRequest:
                    logger.info("Could not delete editorial rules input post")
            await self._show_editorial_rules_menu(
                message.chat.id,
                message_id=request.get("prompt_message_id"),
            )
            return

        if kind == TELETYPE_PUBLICATION_REQUEST:
            value = (message.text or message.caption or "").strip()
            try:
                parse_teletype_blog_name(value)
            except ValueError as error:
                await message.answer(f"{html.escape(str(error))}. Попробуй ещё раз.")
                return
            if not self.teletype_publisher:
                await message.answer(
                    "Авторизация Teletype не настроена. Не отправляй сюда токен — "
                    "его нужно ввести в Terminal на сервере."
                )
                return
            progress = await message.answer("Проверяю блог и права аккаунта…")
            try:
                blog = await self.teletype_publisher.resolve_blog(value)
                if not blog.can_publish:
                    raise ValueError(
                        "Подключённый аккаунт Teletype не может публиковать в этом блоге"
                    )
            except (ValueError, TeletypeApiError, httpx.HTTPError) as error:
                logger.warning(
                    "Could not add Teletype publication target: %s",
                    type(error).__name__,
                )
                try:
                    await self.bot.delete_message(progress.chat.id, progress.message_id)
                except TelegramBadRequest:
                    pass
                await message.answer(
                    "Не удалось подключить Teletype-блог.\n\n"
                    f"<code>{html.escape(str(error))}</code>\n\n"
                    "Проверь ссылку, токен и права аккаунта."
                )
                return
            target_id = await self._remember_teletype_publication_channel(
                blog.blog_id,
                blog.title,
                blog.uri,
            )
            await self._select_publication_channel(target_id)
            await self.repository.clear_source_input_request(message.chat.id)
            if message.chat.type == ChatType.CHANNEL:
                try:
                    await self.bot.delete_message(message.chat.id, message.message_id)
                except TelegramBadRequest:
                    logger.info("Could not delete Teletype blog URL from editor channel")
            try:
                await self.bot.delete_message(progress.chat.id, progress.message_id)
            except TelegramBadRequest:
                pass
            await self._show_target_channel_menu(
                message.chat.id,
                message_id=request.get("prompt_message_id"),
                user_id=int(request["user_id"]),
            )
            return

        if kind == VK_CROSSPOST_REQUEST:
            value = (message.text or message.caption or "").strip()
            try:
                parse_vk_group_name(value)
            except ValueError as error:
                await message.answer(f"{html.escape(str(error))}. Попробуй ещё раз.")
                return
            if not self.crossposting or not self.crossposting.vk_publisher:
                await message.answer(
                    "Авторизация VK не настроена. Не отправляй сюда ключ — "
                    "его нужно ввести в Terminal на сервере."
                )
                return
            progress = await message.answer("Проверяю сообщество и права ключа VK…")
            try:
                group = await self.crossposting.vk_publisher.resolve_group(value)
            except (ValueError, VkApiError, httpx.HTTPError) as error:
                logger.warning(
                    "Could not configure VK crossposting target: %s",
                    type(error).__name__,
                )
                try:
                    await self.bot.delete_message(progress.chat.id, progress.message_id)
                except TelegramBadRequest:
                    pass
                await message.answer(
                    "Не удалось подключить сообщество VK.\n\n"
                    f"<code>{html.escape(str(error))}</code>\n\n"
                    "Проверь ссылку, ID сообщества и право ключа «Стена»."
                )
                return
            await self.crossposting.set_vk_target(group)
            await self.crossposting.set_vk_enabled(True)
            await self.repository.clear_source_input_request(message.chat.id)
            if message.chat.type == ChatType.CHANNEL:
                try:
                    await self.bot.delete_message(message.chat.id, message.message_id)
                except TelegramBadRequest:
                    logger.info("Could not delete VK group URL from editor channel")
            try:
                await self.bot.delete_message(progress.chat.id, progress.message_id)
            except TelegramBadRequest:
                pass
            await self._show_crossposting_menu(
                message.chat.id,
                user_id=int(request["user_id"]),
                message_id=request.get("prompt_message_id"),
            )
            return

        manager = self.rss_sources if kind == "rss" else self.telegram_sources
        if not manager:
            await message.answer("Этот тип источников сейчас недоступен.")
            return
        value = (message.text or message.caption or "").strip()
        try:
            if kind == "rss":
                normalize_rss_url(value)
            else:
                parse_public_channel_username(value)
        except ValueError as error:
            await message.answer(f"{html.escape(str(error))}. Попробуй ещё раз.")
            return
        progress_text = (
            "Проверяю RSS/Atom-ленту…"
            if kind == "rss"
            else "Проверяю открытую веб-ленту Telegram…"
        )
        progress = await message.answer(progress_text)
        try:
            await manager.add(value)
        except Exception as error:  # noqa: BLE001 - keep the input flow recoverable
            logger.warning("Could not add content source: %s", type(error).__name__)
            try:
                await self.bot.delete_message(progress.chat.id, progress.message_id)
            except TelegramBadRequest:
                pass
            if kind == "rss":
                await message.answer(
                    "Не удалось подключить RSS/Atom-ленту.\n\n"
                    f"<code>{html.escape(str(error))}</code>\n\n"
                    "Проверь, что ссылка открывается без входа и "
                    "возвращает RSS или Atom."
                )
            else:
                await message.answer(
                    "Не удалось открыть публичную ленту.\n\n"
                    f"<code>{html.escape(str(error))}</code>\n\n"
                    "Проверь username и что адрес <code>t.me/s/username</code> "
                    "открывается без входа."
                )
            return

        await self.repository.clear_source_input_request(message.chat.id)
        if message.chat.type == ChatType.CHANNEL:
            try:
                await self.bot.delete_message(message.chat.id, message.message_id)
            except TelegramBadRequest:
                logger.info("Could not delete source username post from editor channel")
        try:
            await self.bot.delete_message(progress.chat.id, progress.message_id)
        except TelegramBadRequest:
            pass
        await self._show_sources_menu(
            message.chat.id,
            user_id=int(request["user_id"]),
            message_id=request.get("prompt_message_id"),
        )

    async def _private_message(self, message: Message) -> None:
        if not message.from_user or not await self._is_owner(message.from_user.id):
            return
        if message.text and message.text.startswith("/"):
            return

        source_request = await self.repository.get_source_input_request(message.chat.id)
        if source_request and int(source_request["user_id"]) == message.from_user.id:
            await self._consume_source_input(message, source_request)
            return

        pending = await self.repository.pop_pending_action(message.from_user.id)
        if pending:
            action, draft_id = pending
            await self._apply_pending_edit(message, action, draft_id)
            return

        if not message.forward_origin:
            await message.answer("Перешли пост из канала или используй команды меню.")
            return
        candidate = self._candidate_from_message(message)
        await self._hydrate_public_forward(candidate)
        if not candidate.text:
            await message.answer(
                "Не удалось прочитать текст пересланного поста. Перешли его ещё раз "
                "целиком вместе с подписью."
            )
            return
        await message.answer("Материал принят. Проверяю источники и релевантность.")

        async def process() -> None:
            draft_id = await self.pipeline.process_manual(candidate)
            if draft_id:
                await message.answer(f"Черновик #{draft_id} подготовлен.")
            else:
                await message.answer("Материал отклонен фильтром или не удалось его обработать.")

        asyncio.create_task(process())

    async def _apply_pending_edit(self, message: Message, action: str, draft_id: int) -> None:
        draft = await self.repository.get_draft(draft_id)
        if not draft:
            await message.answer("Черновик не найден.")
            return
        if action == "schedule_time":
            text = (message.text or message.caption or "").strip()
            try:
                scheduled_at = parse_publish_time(
                    text,
                    utc_offset_hours=self.settings.publish_schedule_utc_offset_hours,
                )
            except ValueError as error:
                await self.repository.set_pending_action(message.from_user.id, action, draft_id)
                await message.answer(f"{error}. Попробуй еще раз.")
                return
            await self.schedule_draft(draft_id, message.from_user.id, scheduled_at)
            return
        if action == "media":
            file_id = None
            media_type = None
            if message.photo:
                file_id = message.photo[-1].file_id
                media_type = "photo"
            elif message.video:
                file_id = message.video.file_id
                media_type = "video"
            if not file_id or not media_type:
                await self.repository.set_pending_action(message.from_user.id, action, draft_id)
                await message.answer("Пришли фотографию или видео одним сообщением.")
                return
            custom_media = {
                "type": media_type,
                "telegram_file_id": file_id,
                "page_url": None,
                "image_url": None,
            }
            media = [custom_media, *draft["media"]]
            await self.repository.update_draft(
                draft_id,
                media_json=json.dumps(media, ensure_ascii=False),
                preview_index=0,
                editor_touched_at=datetime.now(UTC).isoformat(),
            )
            await self.refresh_draft(
                draft_id,
                replace_message=True,
            )
            await message.answer("Медиа сохранено.")
            return
        text = (message.text or message.caption or "").strip()
        if action == "title":
            if not text or ":" in text or "：" in text or EMOJI_RE.search(text):
                await self.repository.set_pending_action(message.from_user.id, action, draft_id)
                await message.answer("Заголовок пустой либо содержит двоеточие или эмодзи. Пришли другой.")
                return
            post = GeneratedPost(text, draft["body"], draft["hashtags"])
            errors = validate_post(
                post,
                self.settings.max_post_chars,
                max_source_links=_draft_source_link_limit(draft),
            )
            if errors:
                await self.repository.set_pending_action(message.from_user.id, action, draft_id)
                await message.answer("Не удалось применить заголовок. " + "; ".join(errors))
                return
            await self.repository.update_draft(
                draft_id,
                title=text,
                editor_touched_at=datetime.now(UTC).isoformat(),
            )
        elif action == "hashtags":
            tags = [part.strip() for part in re.split(r"[\s,]+", text) if part.strip()]
            tags = [tag if tag.startswith("#") else f"#{tag}" for tag in tags]
            post = GeneratedPost(draft["title"], draft["body"], tags)
            errors = validate_post(
                post,
                self.settings.max_post_chars,
                max_source_links=_draft_source_link_limit(draft),
            )
            if errors:
                await self.repository.set_pending_action(message.from_user.id, action, draft_id)
                await message.answer("Не удалось применить хэштеги. " + "; ".join(errors))
                return
            await self.repository.update_draft(
                draft_id,
                hashtags_json=json.dumps(tags, ensure_ascii=False),
                editor_touched_at=datetime.now(UTC).isoformat(),
            )
        await self.refresh_draft(draft_id)
        await message.answer("Изменения сохранены.")

    async def _callback(self, callback: CallbackQuery) -> None:
        if not callback.from_user or not await self._is_owner(callback.from_user.id):
            await callback.answer("Недостаточно прав", show_alert=True)
            return
        source_draft = await self._remember_navigation_from_callback(callback)
        parts = (callback.data or "").split(":")
        action = parts[0]
        schedule_actions = {
            "schedule",
            "schedulechannels",
            "schedulechannel",
            "scheduleday",
            "scheduleadd",
            "scheduleinterval",
            "schedulereset",
            "scheduledel",
            "schedulehour",
            "scheduletens",
            "scheduleminute",
            "schedulecount",
            "scheduleintgap",
            "schedulegapcustom",
            "schedulegaphour",
            "schedulegapminute",
        }
        if action in schedule_actions:
            if action in {"schedule", "schedulechannels"}:
                valid = len(parts) == 2 and parts[1].isdigit()
            elif action == "schedulechannel":
                valid = len(parts) == 2 and parts[1].lstrip("-").isdigit()
            elif action == "scheduledel":
                valid = (
                    len(parts) == 4
                    and parts[1].lstrip("-").isdigit()
                    and parts[2].isdigit()
                    and parts[3].isdigit()
                )
            elif action in {
                "scheduleday",
                "scheduleadd",
                "scheduleinterval",
                "schedulereset",
            }:
                valid = (
                    len(parts) == 3
                    and parts[1].lstrip("-").isdigit()
                    and parts[2].isdigit()
                )
            elif action == "schedulehour":
                valid = (
                    len(parts) == 5
                    and parts[1] in {"a", "i"}
                    and parts[2].lstrip("-").isdigit()
                    and parts[3].isdigit()
                    and parts[4].isdigit()
                )
            elif action in {"scheduletens", "scheduleminute"}:
                valid = (
                    len(parts) == 6
                    and parts[1] in {"a", "i"}
                    and parts[2].lstrip("-").isdigit()
                    and all(part.isdigit() for part in parts[3:])
                )
            elif action in {"schedulecount", "schedulegapcustom"}:
                valid = (
                    len(parts) == 5
                    and parts[1].lstrip("-").isdigit()
                    and all(part.isdigit() for part in parts[2:])
                )
            elif action in {"scheduleintgap", "schedulegaphour"}:
                valid = (
                    len(parts) == 6
                    and parts[1].lstrip("-").isdigit()
                    and all(part.isdigit() for part in parts[2:])
                )
            else:
                valid = (
                    len(parts) == 7
                    and parts[1].lstrip("-").isdigit()
                    and all(part.isdigit() for part in parts[2:])
                )
            if not valid:
                await callback.answer("Некорректная команда", show_alert=True)
                return
            message_id = callback.message.message_id if callback.message else None
            chat_id = callback.message.chat.id if callback.message else callback.from_user.id
            if action == "schedule":
                await callback.answer("Открываю расписание")
                edit_message_id = None if source_draft else message_id
                await self._show_schedule_menu(
                    chat_id,
                    message_id=edit_message_id,
                    user_id=callback.from_user.id,
                )
                return
            if action == "schedulechannels":
                await callback.answer("Выбери канал")
                await self._show_schedule_channel_picker(
                    chat_id,
                    message_id,
                    callback.from_user.id,
                )
                return
            if action == "schedulechannel":
                channel_id = int(parts[1])
                await callback.answer("Канал выбран")
                await self._show_schedule_menu(
                    chat_id,
                    channel_id,
                    message_id=message_id,
                    user_id=callback.from_user.id,
                )
                return
            if action in {
                "scheduleday",
                "scheduledel",
                "schedulereset",
                "scheduleadd",
                "scheduleinterval",
            }:
                channel_id = int(parts[1])
                day = int(parts[2])
                if not 0 <= day <= 6:
                    await callback.answer("Некорректный день", show_alert=True)
                    return
                if action == "scheduleday":
                    enabled_days = set(await self._channel_enabled_days(channel_id))
                    if day in enabled_days:
                        enabled_days.remove(day)
                        state = "выключен"
                    else:
                        enabled_days.add(day)
                        state = "включён"
                    await self._set_channel_enabled_days(channel_id, enabled_days)
                    await callback.answer(
                        f"{WEEKDAY_NAMES[day].capitalize()}: {state}"
                    )
                    await self._show_schedule_menu(
                        chat_id,
                        channel_id,
                        message_id=message_id,
                        user_id=callback.from_user.id,
                    )
                    return
                if action == "scheduledel":
                    slot = int(parts[3])
                    enabled_days = await self._channel_enabled_days(channel_id)
                    if not enabled_days:
                        await callback.answer(
                            "Сначала выбери хотя бы один день",
                            show_alert=True,
                        )
                        return
                    weekly = await self._channel_stored_weekly_schedule(channel_id)
                    slots = [value for value in weekly[enabled_days[0]] if value != slot]
                    await self._set_channel_days_schedule(
                        channel_id,
                        enabled_days,
                        slots,
                    )
                    await callback.answer(f"{format_clock_minutes(slot)} удалено")
                    await self._show_schedule_menu(
                        chat_id,
                        channel_id,
                        message_id=message_id,
                        user_id=callback.from_user.id,
                    )
                    return
                if action == "schedulereset":
                    enabled_days = await self._channel_enabled_days(channel_id)
                    if not enabled_days:
                        await callback.answer(
                            "Сначала выбери хотя бы один день",
                            show_alert=True,
                        )
                        return
                    await self._set_channel_days_schedule(channel_id, enabled_days, [])
                    await callback.answer("Время для выбранных дней сброшено")
                    await self._show_schedule_menu(
                        chat_id,
                        channel_id,
                        message_id=message_id,
                        user_id=callback.from_user.id,
                    )
                    return
                enabled_days = await self._channel_enabled_days(channel_id)
                if not enabled_days:
                    await callback.answer(
                        "Сначала выбери хотя бы один день публикации",
                        show_alert=True,
                    )
                    return
                await self.repository.pop_pending_action(callback.from_user.id)
                mode = "a" if action == "scheduleadd" else "i"
                day = enabled_days[0]
                await callback.answer("Выбери час")
                await self._show_schedule_hour_picker(
                    chat_id,
                    message_id,
                    channel_id,
                    day,
                    mode,
                )
                return
            if action == "schedulehour":
                mode = parts[1]
                channel_id = int(parts[2])
                day = int(parts[3])
                hour = int(parts[4])
                if not 0 <= day <= 6 or not 0 <= hour <= 23:
                    await callback.answer("Некорректное время", show_alert=True)
                    return
                await callback.answer(f"Час {hour:02d}")
                await self._show_schedule_minute_tens_picker(
                    chat_id,
                    message_id,
                    channel_id,
                    day,
                    mode,
                    hour,
                )
                return
            if action == "scheduletens":
                mode = parts[1]
                channel_id = int(parts[2])
                day, hour, tens = (int(value) for value in parts[3:])
                if not 0 <= day <= 6 or not 0 <= hour <= 23 or not 0 <= tens <= 5:
                    await callback.answer("Некорректное время", show_alert=True)
                    return
                await callback.answer("Выбери точные минуты")
                await self._show_schedule_minute_picker(
                    chat_id,
                    message_id,
                    channel_id,
                    day,
                    mode,
                    hour,
                    tens,
                )
                return
            if action == "scheduleminute":
                mode = parts[1]
                channel_id = int(parts[2])
                day, hour, minute = (int(value) for value in parts[3:])
                if not 0 <= day <= 6 or not 0 <= hour <= 23 or not 0 <= minute <= 59:
                    await callback.answer("Некорректное время", show_alert=True)
                    return
                slot = hour * 60 + minute
                if mode == "a":
                    enabled_days = await self._channel_enabled_days(channel_id)
                    if not enabled_days:
                        await callback.answer(
                            "Сначала выбери хотя бы один день",
                            show_alert=True,
                        )
                        return
                    weekly = await self._channel_stored_weekly_schedule(channel_id)
                    await self._set_channel_days_schedule(
                        channel_id,
                        enabled_days,
                        [*weekly[enabled_days[0]], slot],
                    )
                    await callback.answer(f"{format_clock_minutes(slot)} добавлено")
                    await self._show_schedule_menu(
                        chat_id,
                        channel_id,
                        message_id=message_id,
                        user_id=callback.from_user.id,
                    )
                    return
                await callback.answer("Выбери количество постов")
                await self._show_schedule_count_picker(
                    chat_id,
                    message_id,
                    channel_id,
                    day,
                    slot,
                )
                return
            if action == "schedulecount":
                channel_id = int(parts[1])
                day, start, count = (int(value) for value in parts[2:])
                if (
                    not 0 <= day <= 6
                    or not 0 <= start < 24 * 60
                    or not 1 <= count <= 12
                ):
                    await callback.answer("Некорректные параметры", show_alert=True)
                    return
                if count == 1:
                    enabled_days = await self._channel_enabled_days(channel_id)
                    if not enabled_days:
                        await callback.answer(
                            "Сначала выбери хотя бы один день",
                            show_alert=True,
                        )
                        return
                    await self._set_channel_days_schedule(
                        channel_id,
                        enabled_days,
                        [start],
                    )
                    await callback.answer("Расписание сохранено")
                    await self._show_schedule_menu(
                        chat_id,
                        channel_id,
                        message_id=message_id,
                        user_id=callback.from_user.id,
                    )
                    return
                await callback.answer("Выбери интервал")
                await self._show_schedule_gap_picker(
                    chat_id,
                    message_id,
                    channel_id,
                    day,
                    start,
                    count,
                )
                return
            if action == "schedulegapcustom":
                channel_id = int(parts[1])
                day, start, count = (int(value) for value in parts[2:])
                if (
                    not 0 <= day <= 6
                    or not 0 <= start < 24 * 60
                    or not 2 <= count <= 12
                ):
                    await callback.answer("Некорректные параметры", show_alert=True)
                    return
                await callback.answer("Выбери часы")
                await self._show_schedule_gap_hour_picker(
                    chat_id,
                    message_id,
                    channel_id,
                    day,
                    start,
                    count,
                )
                return
            if action == "schedulegaphour":
                channel_id = int(parts[1])
                day, start, count, hours = (int(value) for value in parts[2:])
                if (
                    not 0 <= day <= 6
                    or not 0 <= start < 24 * 60
                    or not 2 <= count <= 12
                    or not 0 <= hours <= 12
                ):
                    await callback.answer("Некорректные параметры", show_alert=True)
                    return
                await callback.answer("Выбери минуты")
                await self._show_schedule_gap_minute_picker(
                    chat_id,
                    message_id,
                    channel_id,
                    day,
                    start,
                    count,
                    hours,
                )
                return
            if action == "schedulegapminute":
                channel_id = int(parts[1])
                day, start, count, hours, minutes = (
                    int(value) for value in parts[2:]
                )
                if (
                    not 0 <= day <= 6
                    or not 0 <= start < 24 * 60
                    or not 2 <= count <= 12
                    or not 0 <= hours <= 12
                    or minutes not in range(0, 60, 5)
                ):
                    await callback.answer("Некорректные параметры", show_alert=True)
                    return
                gap = hours * 60 + minutes
            else:
                channel_id = int(parts[1])
                day, start, count, gap = (int(value) for value in parts[2:])
                if (
                    not 0 <= day <= 6
                    or not 0 <= start < 24 * 60
                    or not 2 <= count <= 12
                ):
                    await callback.answer("Некорректные параметры", show_alert=True)
                    return
            error = await self._save_equal_schedule(
                channel_id,
                day,
                start,
                count,
                gap,
            )
            if error:
                await callback.answer(error, show_alert=True)
                return
            await callback.answer("Расписание с интервалом сохранено")
            await self._show_schedule_menu(
                chat_id,
                channel_id,
                message_id=message_id,
                user_id=callback.from_user.id,
            )
            return

        is_slot_action = action == "pubslot"
        if is_slot_action:
            valid = len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit()
        elif action in {"target", "targetcurrent"}:
            valid = len(parts) == 2 and parts[1].lstrip("-").isdigit()
        else:
            valid = len(parts) == 2 and parts[1].isdigit()
        if not valid:
            await callback.answer("Некорректная команда", show_alert=True)
            return

        rules_actions = {
            "writerules",
            "writerulesedit",
            "writerulesreset",
            "writerulescancel",
        }
        if action in rules_actions:
            if not callback.message:
                await callback.answer("Сообщение меню не найдено", show_alert=True)
                return
            chat_id = callback.message.chat.id
            message_id = callback.message.message_id
            if action == "writerules":
                await callback.answer("Открываю правила")
                await self._show_editorial_rules_menu(
                    chat_id,
                    message_id=None if source_draft else message_id,
                )
                return
            if action == "writerulesedit":
                await callback.answer("Жду новые правила")
                await self.bot.edit_message_text(
                    text=(
                        "<b>Изменение правил переписывания</b>\n\n"
                        "Отправь следующим сообщением полный новый набор "
                        "дополнительных правил. Прежний набор будет заменён целиком.\n\n"
                        "Можно писать обычным текстом или списком. "
                        f"Лимит — {MAX_EDITORIAL_REWRITE_RULES_CHARS} знаков. "
                        "Не вставляй сюда пароли или API-ключи."
                    ),
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="Отмена",
                                    callback_data="writerulescancel:0",
                                )
                            ]
                        ]
                    ),
                )
                await self.repository.set_source_input_request(
                    chat_id,
                    callback.from_user.id,
                    message_id,
                    EDITORIAL_REWRITE_RULES_REQUEST,
                )
                return
            await self.repository.clear_source_input_request(chat_id)
            if action == "writerulesreset":
                await self.repository.set_setting(
                    EDITORIAL_REWRITE_RULES_SETTING,
                    "",
                )
                await callback.answer("Базовые правила восстановлены")
            else:
                await callback.answer("Изменение отменено")
            await self._show_editorial_rules_menu(
                chat_id,
                message_id=message_id,
            )
            return

        source_actions = {
            "sources",
            "sourceitem",
            "sourceadd",
            "sourceaddrss",
            "sourceaddtelegram",
            "sourcecancel",
            "sourcecheck",
            "sourcecheckall",
            "sourcetoggle",
            "sourcedelask",
            "sourcedel",
        }
        if action in source_actions:
            if not callback.message:
                await callback.answer("Сообщение меню не найдено", show_alert=True)
                return
            chat_id = callback.message.chat.id
            message_id = callback.message.message_id
            source_id = int(parts[1])
            if action == "sources":
                await callback.answer("Открываю источники")
                await self._show_sources_menu(
                    chat_id,
                    user_id=callback.from_user.id,
                    message_id=None if source_draft else message_id,
                )
                return
            if action in {"sourceadd", "sourceaddrss", "sourceaddtelegram"}:
                kind = "rss" if action == "sourceaddrss" else "telegram_web"
                manager = self.rss_sources if kind == "rss" else self.telegram_sources
                if not manager:
                    await callback.answer("Функция недоступна", show_alert=True)
                    return
                await callback.answer(
                    "Жду RSS-ссылку" if kind == "rss" else "Жду username"
                )
                if kind == "rss":
                    prompt_text = (
                        "<b>Добавление RSS/Atom-источника</b>\n\n"
                        "Отправь следующим сообщением публичную ссылку "
                        "на RSS или Atom, например:\n"
                        "<code>https://example.com/feed.xml</code>"
                    )
                else:
                    prompt_text = (
                        "<b>Добавление Telegram-источника</b>\n\n"
                        "Отправь следующим сообщением <code>@username</code> "
                        "или <code>https://t.me/username</code>.\n\n"
                        "Канал должен открываться по адресу "
                        "<code>t.me/s/username</code> без входа."
                    )
                prompt = await self.bot.send_message(
                    chat_id,
                    prompt_text,
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="Отмена",
                                    callback_data="sourcecancel:0",
                                )
                            ]
                        ]
                    ),
                )
                await self.repository.set_source_input_request(
                    chat_id,
                    callback.from_user.id,
                    prompt.message_id,
                    kind,
                )
                return
            if action == "sourcecancel":
                await self.repository.clear_source_input_request(chat_id)
                await callback.answer("Добавление отменено")
                await self._show_sources_menu(
                    chat_id,
                    user_id=callback.from_user.id,
                    message_id=message_id,
                )
                return
            if action in {"sourcecheck", "sourcecheckall"}:
                await callback.answer("Проверяю в фоновом режиме")
                asyncio.create_task(
                    self._run_source_check(
                        chat_id,
                        None if action == "sourcecheckall" else source_id,
                    )
                )
                return
            source = await self.repository.get_content_source(source_id)
            if not source:
                await callback.answer("Источник не найден", show_alert=True)
                return
            if action == "sourceitem":
                await callback.answer("Открываю источник")
                await self._show_source_item(chat_id, message_id, source)
                return
            if action == "sourcetoggle":
                enabled = not bool(source["enabled"])
                await self.repository.update_content_source(
                    source_id,
                    enabled=int(enabled),
                )
                source["enabled"] = int(enabled)
                await callback.answer("Источник включён" if enabled else "Источник выключен")
                await self._show_source_item(chat_id, message_id, source)
                return
            if action == "sourcedelask":
                if source["source_key"] == RssSourceManager.builtin_source_key:
                    await callback.answer(
                        "Solidot можно выключить, но не удалить",
                        show_alert=True,
                    )
                    return
                await callback.answer("Нужно подтверждение")
                await self.bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="✅ Удалить",
                                    callback_data=f"sourcedel:{source_id}",
                                ),
                                InlineKeyboardButton(
                                    text="Отмена",
                                    callback_data=f"sourceitem:{source_id}",
                                ),
                            ]
                        ]
                    ),
                )
                return
            if action == "sourcedel":
                if source["source_key"] == RssSourceManager.builtin_source_key:
                    await callback.answer(
                        "Solidot можно выключить, но не удалить",
                        show_alert=True,
                    )
                    return
                await self.repository.delete_content_source(source_id)
                await callback.answer("Источник удалён")
                await self._show_sources_menu(
                    chat_id,
                    user_id=callback.from_user.id,
                    message_id=message_id,
                )
                return

        if action == "home":
            await callback.answer("Главное меню")
            if callback.message:
                await self._show_home_menu(
                    callback.message.chat.id,
                    message_id=(
                        None if source_draft else callback.message.message_id
                    ),
                )
            return

        if action == "crossposting":
            await callback.answer("Открываю кросспостинг")
            if callback.message:
                await self._show_crossposting_menu(
                    callback.message.chat.id,
                    user_id=callback.from_user.id,
                    message_id=(
                        None if source_draft else callback.message.message_id
                    ),
                )
            return
        if action == "crosspostvksetup":
            await callback.answer("Подключение VK")
            if callback.message:
                await self._show_vk_crosspost_setup(
                    callback.message.chat.id,
                    user_id=callback.from_user.id,
                    message_id=callback.message.message_id,
                )
            return
        if action == "crosspostvkcancel":
            if callback.message:
                await self.repository.clear_source_input_request(
                    callback.message.chat.id
                )
                await self._show_crossposting_menu(
                    callback.message.chat.id,
                    user_id=callback.from_user.id,
                    message_id=callback.message.message_id,
                )
            await callback.answer("Подключение отменено")
            return
        if action == "crosspostchannel":
            if not self.crossposting or not self.crossposting.channel_publisher:
                await callback.answer("Канал VK Мессенджера не настроен", show_alert=True)
                return
            enabled = parts[1:] == ["1"]
            await self.crossposting.set_channel_enabled(enabled)
            await callback.answer("Канал включён" if enabled else "Канал выключен")
            if callback.message:
                await self._show_crossposting_menu(
                    callback.message.chat.id, user_id=callback.from_user.id,
                    message_id=callback.message.message_id,
                )
            return
        if action in {"crosspostwall", "crosspostvktoggle"}:
            if not self.crossposting or not self.crossposting.vk_publisher:
                await callback.answer(
                    "Сначала настрой ключ VK на сервере",
                    show_alert=True,
                )
                return
            if not await self.crossposting.vk_target():
                await callback.answer(
                    "Сначала подключи сообщество VK",
                    show_alert=True,
                )
                return
            enabled = (not await self.crossposting.vk_enabled() if action == "crosspostvktoggle"
                       else parts[1:] == ["1"])
            await self.crossposting.set_vk_enabled(enabled)
            await callback.answer("VK включён" if enabled else "VK выключен")
            if callback.message:
                await self._show_crossposting_menu(
                    callback.message.chat.id,
                    user_id=callback.from_user.id,
                    message_id=callback.message.message_id,
                )
            return
        if action in {"crosspostvkretry", "crosspostchannelretry"}:
            count = (
                await self.crossposting.retry_failed("vk_channel" if action == "crosspostchannelretry" else "vk")
                if self.crossposting
                else 0
            )
            await callback.answer(f"Вернуто в очередь: {count}")
            if callback.message:
                await self._show_crossposting_menu(
                    callback.message.chat.id,
                    user_id=callback.from_user.id,
                    message_id=callback.message.message_id,
                )
            return

        if action == "unpublished":
            await callback.answer("Открываю неопубликованные посты")
            if callback.message:
                await self._show_unpublished(
                    callback.message.chat.id,
                    callback.from_user.id,
                    page=int(parts[1]),
                    message_id=(
                        None if source_draft else callback.message.message_id
                    ),
                )
            return

        if action in {"plan", "planrefresh"}:
            await callback.answer("Открываю контент-план")
            if callback.message:
                message_id = (
                    callback.message.message_id
                    if action == "planrefresh" or source_draft is None
                    else None
                )
                await self._show_content_plan(
                    callback.message.chat.id,
                    message_id,
                    callback.from_user.id,
                )
            return
        if action == "targetmenu":
            await callback.answer("Выбери канал")
            if callback.message:
                await self._show_target_channel_menu(
                    callback.message.chat.id,
                    message_id=(
                        None if source_draft else callback.message.message_id
                    ),
                    user_id=callback.from_user.id,
                )
            return
        if action == "targethelp":
            await callback.answer("Открываю инструкцию")
            if callback.message:
                current_channel_id = (
                    callback.message.chat.id
                    if callback.message.chat.type == ChatType.CHANNEL
                    else None
                )
                await self._show_target_channel_help(
                    callback.message.chat.id,
                    current_channel_id,
                    callback.from_user.id,
                    None if source_draft else callback.message.message_id,
                )
            return
        if action == "targetadd":
            await callback.answer("Выбери площадку")
            if callback.message:
                await self._show_target_type_picker(
                    callback.message.chat.id,
                    None if source_draft else callback.message.message_id,
                    callback.from_user.id,
                )
            return
        if action == "targetaddtelegram":
            await callback.answer("Показываю инструкцию")
            if callback.message:
                current_channel_id = (
                    callback.message.chat.id
                    if callback.message.chat.type == ChatType.CHANNEL
                    else None
                )
                await self._show_target_channel_add_flow(
                    callback.message.chat.id,
                    current_channel_id,
                    callback.from_user.id,
                    callback.message.message_id,
                )
            return
        if action == "targetaddteletype":
            await callback.answer("Подключение Teletype")
            if callback.message:
                await self._show_teletype_target_add_flow(
                    callback.message.chat.id,
                    user_id=callback.from_user.id,
                    message_id=callback.message.message_id,
                )
            return
        if action == "targetteletypecancel":
            if callback.message:
                await self.repository.clear_source_input_request(
                    callback.message.chat.id
                )
                await self._show_target_type_picker(
                    callback.message.chat.id,
                    callback.message.message_id,
                    callback.from_user.id,
                )
            await callback.answer("Добавление отменено")
            return
        if action == "targetpicker":
            await callback.answer("Системный выбор открыт в личном боте")
            await self._send_target_channel_picker(callback.from_user.id)
            return
        if action == "targetcurrent":
            channel_id = int(parts[1])
            if not callback.message or callback.message.chat.id != channel_id:
                await callback.answer("Канал не совпадает", show_alert=True)
                return
            try:
                me = await self.bot.get_me()
                member = await self.bot.get_chat_member(channel_id, me.id)
                selected_chat = await self.bot.get_chat(channel_id)
            except TelegramBadRequest:
                await callback.answer(
                    "Не удалось проверить права бота в канале",
                    show_alert=True,
                )
                return
            if member.status not in {
                ChatMemberStatus.ADMINISTRATOR,
                ChatMemberStatus.CREATOR,
            }:
                await callback.answer(
                    "Сначала добавь бота администратором канала",
                    show_alert=True,
                )
                return
            await self._remember_publication_channel(
                channel_id,
                str(selected_chat.title or channel_id),
                selected_chat.username,
            )
            await self._select_publication_channel(channel_id)
            await callback.answer("Канал добавлен и включён", show_alert=True)
            await self._show_target_channel_menu(
                callback.message.chat.id,
                user_id=callback.from_user.id,
            )
            return
        if action == "target":
            channel_id = int(parts[1])
            channels = await self._publication_channels()
            selected = next(
                (
                    channel
                    for channel in channels
                    if int(channel["chat_id"]) == channel_id
                ),
                None,
            )
            if not selected:
                await callback.answer("Канал не найден", show_alert=True)
                return
            title = str(selected.get("title") or selected.get("username") or channel_id)
            enabled = await self._toggle_publication_channel(channel_id)
            await callback.answer(
                f"{title}: {'включён' if enabled else 'выключен'}",
            )
            if callback.message:
                await self._show_target_channel_menu(
                    callback.message.chat.id,
                    callback.message.message_id,
                    callback.from_user.id,
                )
            return

        draft_id = int(parts[1])
        draft = await self.repository.get_draft(draft_id)
        if not draft:
            await callback.answer("Черновик не найден", show_alert=True)
            return
        if callback.message and source_draft is None:
            await self.repository.set_navigation_context(
                callback.from_user.id,
                callback.message.chat.id,
                draft_id,
            )

        if action == "undelivered":
            await callback.answer(
                "Этот черновик создан, но ещё не доставлен в редакционный канал.",
                show_alert=True,
            )
            return

        if action == "manualedit":
            await callback.answer(
                "Открой меню ⋯ у этого поста, выбери «Изменить», "
                "отредактируй текст и нажми «Готово». Бот сохранит правку автоматически.",
                show_alert=True,
            )
            return

        if action in {"publish", "pubnow", "pubnext", "pubslot"} and isinstance(
            callback.message,
            Message,
        ):
            _, sync_error = await self._sync_editor_post(
                callback.message,
                draft=draft,
            )
            if sync_error:
                await callback.answer(
                    f"Исправь ручную правку: {sync_error}"[:190],
                    show_alert=True,
                )
                return
            draft = await self.repository.get_draft(draft_id) or draft

        if action == "pubslot":
            try:
                scheduled_at = datetime.fromtimestamp(int(parts[2]), UTC)
            except (OverflowError, OSError, ValueError):
                await callback.answer("Некорректное время", show_alert=True)
                return
            await callback.answer("Ставлю в расписание")
            await self.schedule_draft(draft_id, callback.from_user.id, scheduled_at)
            await self._refresh_plan_from_callback(callback)
            return
        if action == "pubnow":
            await callback.answer("Публикую сейчас")
            await self.publish_draft(draft_id, callback.from_user.id)
            await self._refresh_plan_from_callback(callback)
            return
        if action == "pubnext":
            await callback.answer("Ставлю в следующие окна")
            await self.schedule_draft_in_next_slots(
                draft_id,
                callback.from_user.id,
            )
            await self._refresh_plan_from_callback(callback)
            return
        if action == "pubtime":
            await callback.answer("Жду время в боте")
            await self.repository.set_pending_action(
                callback.from_user.id,
                "schedule_time",
                draft_id,
            )
            await self.bot.send_message(
                callback.from_user.id,
                f"Пришли время публикации для #{draft_id}.\n\n"
                "Примеры\n"
                "<code>18:30</code>\n"
                "<code>сегодня 18:30</code>\n"
                "<code>завтра 10:00</code>\n"
                "<code>25.10.2026 12:00</code>",
            )
            return
        if action == "pubunschedule":
            await callback.answer("Снимаю с расписания")
            await self.unschedule_draft(draft_id, callback.from_user.id)
            await self._refresh_plan_from_callback(callback)
            return
        if action == "pubback":
            await callback.answer("Возвращаю к черновику")
            if callback.message:
                await self.bot.edit_message_reply_markup(
                    chat_id=callback.message.chat.id,
                    message_id=callback.message.message_id,
                    reply_markup=await self._editor_keyboard_for(draft),
                )
            return

        if action == "planitem":
            await callback.answer(f"Открываю пост #{draft_id}")
            if callback.message:
                await self._show_plan_item(
                    callback.message.chat.id,
                    callback.message.message_id,
                    draft,
                    callback.from_user.id,
                )
            return
        if action == "planreschedule":
            await callback.answer("Выбери новое время")
            slots = await self._upcoming_slots_for_draft(
                draft,
                exclude_current=True,
            )
            keyboard = self._publish_options_keyboard(
                draft_id,
                slots=slots,
                utc_offset_hours=self.settings.publish_schedule_utc_offset_hours,
                back_callback=f"planitem:{draft_id}",
            )
            if callback.message:
                await self.bot.edit_message_reply_markup(
                    chat_id=callback.message.chat.id,
                    message_id=callback.message.message_id,
                    reply_markup=keyboard,
                )
            return

        if action == "title":
            await callback.answer("Подбираю новый заголовок")
            await self._run_automatic_edit(
                callback.from_user.id,
                draft_id,
                "title",
                "Заголовок обновлен.",
            )
            await self._refresh_plan_from_callback(callback)
            return
        elif action == "tags":
            await callback.answer("Подбираю новые хэштеги")
            await self._run_automatic_edit(
                callback.from_user.id,
                draft_id,
                "hashtags",
                "Хэштеги обновлены.",
            )
            await self._refresh_plan_from_callback(callback)
            return
        elif action in {"preview", "media", "image"}:
            await callback.answer("Подбираю другое изображение")
            await self._run_automatic_edit(
                callback.from_user.id,
                draft_id,
                "image",
                "Изображение обновлено.",
            )
            await self._refresh_plan_from_callback(callback)
            return
        elif action == "sources":
            await self._send_sources(callback.from_user.id, draft)
        elif action == "regen":
            await callback.answer("Переписываю материал")
            if await self.pipeline.regenerate(draft_id):
                await self.repository.update_draft(
                    draft_id,
                    editor_touched_at=datetime.now(UTC).isoformat(),
                )
                await self.refresh_draft(draft_id)
                await self.bot.send_message(callback.from_user.id, f"Черновик #{draft_id} переписан.")
            else:
                await self.bot.send_message(callback.from_user.id, "Не удалось переписать материал.")
            await self._refresh_plan_from_callback(callback)
            return
        elif action == "publish":
            await callback.answer("Выбери время публикации")
            slots = await self._upcoming_slots_for_draft(draft)
            keyboard = self._publish_options_keyboard(
                draft_id,
                slots=slots,
                utc_offset_hours=self.settings.publish_schedule_utc_offset_hours,
            )
            if callback.message:
                try:
                    await self.bot.edit_message_reply_markup(
                        chat_id=callback.message.chat.id,
                        message_id=callback.message.message_id,
                        reply_markup=keyboard,
                    )
                except TelegramBadRequest:
                    logger.exception(
                        "Could not show publication menu in editor channel for draft %s",
                        draft_id,
                    )
            await self.bot.send_message(
                callback.from_user.id,
                f"Когда опубликовать черновик #{draft_id}?",
                reply_markup=keyboard,
            )
            return
        elif action == "skip":
            await self.repository.update_draft(draft_id, status="rejected")
            if draft["editor_chat_id"] and draft["editor_message_id"]:
                await self.bot.edit_message_reply_markup(
                    chat_id=draft["editor_chat_id"],
                    message_id=draft["editor_message_id"],
                    reply_markup=None,
                )
            await self.bot.send_message(callback.from_user.id, f"Черновик #{draft_id} отклонен.")
        await callback.answer()

    async def _run_automatic_edit(
        self,
        user_id: int,
        draft_id: int,
        component: str,
        success_message: str,
    ) -> None:
        try:
            if component == "image":
                changed = await self.pipeline.regenerate_media(draft_id)
            else:
                changed = await self.pipeline.regenerate_component(draft_id, component)
            if not changed:
                await self.bot.send_message(
                    user_id,
                    f"Не удалось подобрать другой вариант для #{draft_id}.",
                )
                return
            await self.repository.update_draft(
                draft_id,
                editor_touched_at=datetime.now(UTC).isoformat(),
            )
            await self.refresh_draft(
                draft_id,
                replace_message=component == "image",
            )
        except Exception:
            logger.exception(
                "Automatic %s regeneration failed for draft %s",
                component,
                draft_id,
            )
            await self.bot.send_message(
                user_id,
                f"Не удалось обновить черновик #{draft_id}. Попробуй еще раз.",
            )
            return
        await self.bot.send_message(
            user_id,
            f"Черновик #{draft_id}. {success_message}",
        )

    async def _refresh_plan_from_callback(self, callback: CallbackQuery) -> None:
        if not callback.message:
            return
        text = str(getattr(callback.message, "text", "") or "")
        if not text.startswith("Контент-план"):
            return
        await self._show_content_plan(
            callback.message.chat.id,
            callback.message.message_id,
            callback.from_user.id,
        )

    async def deliver_draft(self, draft_id: int) -> None:
        draft = await self.repository.get_draft(draft_id)
        if not draft:
            return
        editor_chat_id = await self.repository.get_setting("editor_chat_id")
        if not editor_chat_id:
            for owner_id in await self.repository.owner_ids():
                await self.bot.send_message(
                    owner_id,
                    f"Черновик #{draft_id} готов, но редакторский канал не привязан. Используй /setup.",
                )
            return
        sources = [SourceDocument.from_dict(item) for item in draft["sources"]]
        post = GeneratedPost(draft["title"], draft["body"], draft["hashtags"])
        rendered = render_post(
            post,
            sources,
            self.settings.max_post_chars,
            max_source_links=_draft_source_link_limit(draft),
        )
        preview_url = self._preview_url(draft)
        message, media_message_id = await self._send_editor_message(
            int(editor_chat_id),
            draft,
            rendered.html,
            rendered.rich_html,
            rendered.char_count,
            preview_url,
        )
        await self.repository.update_draft(
            draft_id,
            editor_chat_id=int(editor_chat_id),
            editor_message_id=message.message_id,
            editor_media_message_id=media_message_id,
        )

    async def refresh_draft(
        self,
        draft_id: int,
        *,
        replace_message: bool = False,
    ) -> None:
        draft = await self.repository.get_draft(draft_id)
        if not draft or not draft["editor_chat_id"] or not draft["editor_message_id"]:
            return
        sources = [SourceDocument.from_dict(item) for item in draft["sources"]]
        post = GeneratedPost(draft["title"], draft["body"], draft["hashtags"])
        rendered = render_post(
            post,
            sources,
            self.settings.max_post_chars,
            max_source_links=_draft_source_link_limit(draft),
        )
        old_message_id = int(draft["editor_message_id"])
        old_media_message_id = draft.get("editor_media_message_id")
        media = self._selected_media(draft)
        file_value = await self._media_input(media)
        keyboard = await self._editor_keyboard_for(draft)
        if file_value and not replace_message:
            try:
                edited = await self.bot.edit_message_text(
                    text=None,
                    chat_id=int(draft["editor_chat_id"]),
                    message_id=old_message_id,
                    parse_mode=None,
                    link_preview_options=None,
                    rich_message=self._rich_message(
                        rendered.rich_html,
                        file_value,
                        str(media.get("type") or "photo"),
                    ),
                    reply_markup=keyboard,
                )
                if isinstance(edited, Message):
                    if old_media_message_id and int(old_media_message_id) != old_message_id:
                        try:
                            await self.bot.delete_message(
                                chat_id=draft["editor_chat_id"],
                                message_id=int(old_media_message_id),
                            )
                        except TelegramBadRequest:
                            logger.warning(
                                "Could not remove legacy media message for draft %s",
                                draft_id,
                            )
                    await self.repository.update_draft(
                        draft_id,
                        editor_media_message_id=None,
                    )
                    return
            except TelegramBadRequest:
                logger.info(
                    "In-place rich edit failed for draft %s; replacing the message",
                    draft_id,
                )
        message, media_message_id = await self._send_editor_message(
            int(draft["editor_chat_id"]),
            draft,
            rendered.html,
            rendered.rich_html,
            rendered.char_count,
            self._preview_url(draft),
        )
        await self.repository.update_draft(
            draft_id,
            editor_message_id=message.message_id,
            editor_media_message_id=media_message_id,
        )
        try:
            await self.bot.delete_message(
                chat_id=draft["editor_chat_id"],
                message_id=old_message_id,
            )
            if old_media_message_id and int(old_media_message_id) != old_message_id:
                await self.bot.delete_message(
                    chat_id=draft["editor_chat_id"],
                    message_id=int(old_media_message_id),
                )
        except TelegramBadRequest:
            logger.warning("Could not remove previous editor message for draft %s", draft_id)

    async def _send_editor_message(
        self,
        chat_id: int,
        draft: dict[str, Any],
        text: str,
        rich_html: str,
        char_count: int,
        preview_url: str | None,
    ) -> tuple[Message, int | None]:
        media = self._selected_media(draft)
        file_value = await self._media_input(media)
        keyboard = await self._editor_keyboard_for(draft)
        if file_value:
            try:
                message = await self.bot.send_rich_message(
                    chat_id=chat_id,
                    rich_message=self._rich_message(
                        rich_html,
                        file_value,
                        str(media.get("type") or "photo"),
                    ),
                    reply_markup=keyboard,
                )
                return message, None
            except TelegramBadRequest:
                logger.warning(
                    "Rich media delivery failed for draft %s",
                    draft["id"],
                )
                if char_count <= 1024:
                    if media.get("type") == "video":
                        message = await self.bot.send_video(
                            chat_id,
                            video=file_value,
                            caption=text,
                            reply_markup=keyboard,
                        )
                    else:
                        message = await self.bot.send_photo(
                            chat_id,
                            photo=file_value,
                            caption=text,
                            reply_markup=keyboard,
                        )
                    return message, None
                if not preview_url:
                    raise
        if not preview_url:
            raise RuntimeError(f"Draft {draft['id']} has neither downloadable media nor preview")
        message = await self.bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=keyboard,
            link_preview_options=self._preview_options(preview_url),
        )
        return message, None

    @staticmethod
    def _draft_status_for_publications(publications: list[dict[str, Any]]) -> str:
        if any(item.get("status") == "scheduled" for item in publications):
            return "scheduled"
        if any(item.get("status") == "failed" for item in publications):
            return "draft"
        if any(item.get("status") == "published" for item in publications):
            return "published"
        return "draft"

    async def _save_draft_publications(
        self,
        draft_id: int,
        publications: list[dict[str, Any]],
        *,
        target_message_id: int | None = None,
    ) -> str:
        scheduled = [
            item for item in publications if item.get("status") == "scheduled"
        ]
        scheduled_times = [
            value
            for item in scheduled
            if (value := self._publication_scheduled_at(item)) is not None
        ]
        status = self._draft_status_for_publications(publications)
        fields: dict[str, Any] = {
            "publications_json": json.dumps(publications, ensure_ascii=False),
            "status": status,
            "scheduled_at": (
                min(scheduled_times).isoformat() if scheduled_times else None
            ),
            "schedule_attempts": max(
                (int(item.get("attempts") or 0) for item in publications),
                default=0,
            ),
            "schedule_error": next(
                (
                    str(item["error"])
                    for item in publications
                    if item.get("error")
                ),
                None,
            ),
        }
        if scheduled:
            fields["target_chat_id"] = int(scheduled[0]["target_chat_id"])
        if target_message_id is not None:
            fields["target_message_id"] = target_message_id
        await self.repository.update_draft(draft_id, **fields)
        if status == "published":
            draft = await self.repository.get_draft(draft_id)
            if draft and draft["editor_chat_id"] and draft["editor_message_id"]:
                try:
                    await self.bot.edit_message_reply_markup(
                        chat_id=draft["editor_chat_id"],
                        message_id=draft["editor_message_id"],
                        reply_markup=None,
                    )
                except TelegramBadRequest:
                    logger.warning(
                        "Could not clear editor keyboard for draft %s",
                        draft_id,
                    )
        else:
            await self._set_editor_keyboard(draft_id)
        self.schedule_wakeup.set()
        return status

    async def _schedule_draft_at_times(
        self,
        draft: dict[str, Any],
        owner_id: int,
        schedule: dict[int, datetime],
    ) -> bool:
        if not schedule:
            await self.bot.send_message(
                owner_id,
                "Не выбрано ни одного канала публикации.",
            )
            return False
        now = datetime.now(UTC)
        normalized = {
            channel_id: value.astimezone(UTC)
            for channel_id, value in schedule.items()
        }
        if any(value <= now for value in normalized.values()):
            await self.bot.send_message(
                owner_id,
                "Время публикации должно быть в будущем.",
            )
            return False
        publications = [dict(item) for item in draft.get("publications", [])]
        for channel_id, scheduled_at in normalized.items():
            existing = next(
                (
                    item
                    for item in publications
                    if int(item.get("target_chat_id") or 0) == channel_id
                ),
                None,
            )
            values = {
                "target_chat_id": channel_id,
                "scheduled_at": scheduled_at.isoformat(),
                "status": "scheduled",
                "attempts": 0,
                "error": None,
                "target_message_id": None,
            }
            if existing is None:
                publications.append(values)
            elif existing.get("status") != "published":
                existing.update(values)
        await self._save_draft_publications(int(draft["id"]), publications)
        lines = [f"Черновик #{draft['id']} запланирован:"]
        for channel_id, scheduled_at in normalized.items():
            label = await self._channel_label(channel_id)
            formatted = format_publish_time(
                scheduled_at,
                self.settings.publish_schedule_utc_offset_hours,
            )
            lines.append(f"• {label} — {formatted}")
        await self.bot.send_message(owner_id, "\n".join(lines))
        return True

    async def schedule_draft(
        self,
        draft_id: int,
        owner_id: int,
        scheduled_at: datetime,
    ) -> bool:
        draft = await self.repository.get_draft(draft_id)
        if not draft:
            await self.bot.send_message(owner_id, "Черновик не найден.")
            return False
        channel_ids = await self._draft_publication_channel_ids(draft)
        return await self._schedule_draft_at_times(
            draft,
            owner_id,
            {channel_id: scheduled_at for channel_id in channel_ids},
        )

    async def schedule_draft_in_next_slots(
        self,
        draft_id: int,
        owner_id: int,
    ) -> bool:
        draft = await self.repository.get_draft(draft_id)
        if not draft:
            await self.bot.send_message(owner_id, "Черновик не найден.")
            return False
        channel_ids = await self._draft_publication_channel_ids(draft)
        schedule: dict[int, datetime] = {}
        missing: list[str] = []
        for channel_id in channel_ids:
            slots = await self._upcoming_slots_for_channel(
                draft,
                channel_id,
                exclude_current=True,
            )
            if slots:
                schedule[channel_id] = slots[0]
            else:
                missing.append(await self._channel_label(channel_id))
        if missing:
            await self.bot.send_message(
                owner_id,
                "Нет свободных окон в расписании: " + ", ".join(missing),
            )
            return False
        return await self._schedule_draft_at_times(draft, owner_id, schedule)

    async def unschedule_draft(self, draft_id: int, owner_id: int) -> None:
        draft = await self.repository.get_draft(draft_id)
        if not draft or not any(
            item.get("status") == "scheduled"
            for item in draft.get("publications", [])
        ):
            await self.bot.send_message(owner_id, "Черновик не стоит в расписании.")
            return
        publications = [
            item
            for item in draft.get("publications", [])
            if item.get("status") != "scheduled"
        ]
        await self._save_draft_publications(draft_id, publications)
        await self.bot.send_message(
            owner_id,
            f"Черновик #{draft_id} снят со всех запланированных публикаций.",
        )

    async def _set_editor_keyboard(self, draft_id: int) -> None:
        draft = await self.repository.get_draft(draft_id)
        if not draft or not draft["editor_chat_id"] or not draft["editor_message_id"]:
            return
        try:
            await self.bot.edit_message_reply_markup(
                chat_id=int(draft["editor_chat_id"]),
                message_id=int(draft["editor_message_id"]),
                reply_markup=await self._editor_keyboard_for(draft),
            )
        except TelegramBadRequest:
            logger.warning("Could not update schedule keyboard for draft %s", draft_id)

    async def scheduled_publish_worker(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            self.schedule_wakeup.clear()
            now = datetime.now(UTC)
            due = await self.repository.due_scheduled_drafts(now)
            for draft in due:
                draft_id = int(draft["id"])
                target_chat_id = int(draft["publication_target_chat_id"])
                owners = await self.repository.owner_ids()
                owner_id = owners[0] if owners else None
                try:
                    published = await self.publish_draft(
                        draft_id,
                        None,
                        target_chat_id=target_chat_id,
                    )
                except Exception as error:
                    logger.exception(
                        "Scheduled publication failed for draft %s in channel %s",
                        draft_id,
                        target_chat_id,
                    )
                    published = False
                    failure = f"{type(error).__name__}: {error}"
                else:
                    failure = "Publication target rejected the post"
                if published:
                    continue
                current = await self.repository.get_draft(draft_id)
                if not current:
                    continue
                publications = [
                    dict(item) for item in current.get("publications", [])
                ]
                publication = next(
                    (
                        item
                        for item in publications
                        if int(item.get("target_chat_id") or 0) == target_chat_id
                    ),
                    None,
                )
                if publication is None or publication.get("status") == "published":
                    continue
                attempts = int(publication.get("attempts") or 0) + 1
                label = await self._channel_label(target_chat_id)
                if attempts >= MAX_SCHEDULE_ATTEMPTS:
                    publication.update(
                        status="failed",
                        attempts=attempts,
                        error=failure,
                    )
                    await self._save_draft_publications(
                        draft_id,
                        publications,
                    )
                    if owner_id is not None:
                        await self.bot.send_message(
                            owner_id,
                            f"Отложенная публикация #{draft_id} не удалась "
                            f"в канале {label} после трёх попыток.",
                        )
                else:
                    retry_at = datetime.now(UTC) + SCHEDULE_RETRY_DELAY
                    publication.update(
                        status="scheduled",
                        scheduled_at=retry_at.isoformat(),
                        attempts=attempts,
                        error=failure,
                    )
                    await self._save_draft_publications(
                        draft_id,
                        publications,
                    )
                    if owner_id is not None:
                        await self.bot.send_message(
                            owner_id,
                            f"Публикация #{draft_id} в {label} не прошла. "
                            "Повторю через 5 минут.",
                        )

            next_at = await self.repository.next_scheduled_publication()
            timeout = 3600.0
            if next_at is not None:
                timeout = max(
                    1.0,
                    min(timeout, (next_at - datetime.now(UTC)).total_seconds()),
                )
            stop_task = asyncio.create_task(stop_event.wait())
            wake_task = asyncio.create_task(self.schedule_wakeup.wait())
            done, pending = await asyncio.wait(
                {stop_task, wake_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if stop_task in done and stop_event.is_set():
                return

    async def publish_draft(
        self,
        draft_id: int,
        owner_id: int | None,
        *,
        target_chat_id: int | None = None,
    ) -> bool:
        lock = self._publication_locks.setdefault(draft_id, asyncio.Lock())
        async with lock:
            return await self._publish_draft_unlocked(
                draft_id,
                owner_id,
                target_chat_id=target_chat_id,
            )

    async def _publish_draft_unlocked(
        self,
        draft_id: int,
        owner_id: int | None,
        *,
        target_chat_id: int | None = None,
    ) -> bool:
        draft = await self.repository.get_draft(draft_id)
        if not draft:
            return False
        _, sync_error = await self._sync_current_editor_post(draft)
        if sync_error:
            if owner_id is not None:
                await self.bot.send_message(
                    owner_id,
                    f"Публикация #{draft_id} остановлена: "
                    f"{sync_error}.",
                )
            return False
        draft = await self.repository.get_draft(draft_id)
        if not draft:
            return False
        publications = [dict(item) for item in draft.get("publications", [])]
        published_channels = {
            int(item["target_chat_id"])
            for item in publications
            if item.get("status") == "published"
        }
        if target_chat_id is not None:
            target_chat_ids = [target_chat_id]
        else:
            target_chat_ids = [
                int(item["target_chat_id"])
                for item in publications
                if item.get("status") == "scheduled"
            ]
            if not target_chat_ids:
                target_chat_ids = await self._selected_publication_channel_ids()
        target_chat_ids = list(
            dict.fromkeys(
                channel_id
                for channel_id in target_chat_ids
                if channel_id not in published_channels
            )
        )
        if not target_chat_ids:
            if owner_id is not None:
                await self.bot.send_message(
                    owner_id,
                    "Нет выбранных каналов либо пост уже опубликован во всех из них.",
                )
            return bool(published_channels)
        sources = [SourceDocument.from_dict(item) for item in draft["sources"]]
        post = GeneratedPost(draft["title"], draft["body"], draft["hashtags"])
        rendered = render_post(
            post,
            sources,
            self.settings.max_post_chars,
            max_source_links=_draft_source_link_limit(draft),
        )
        media = self._selected_media(draft)
        if not media:
            if owner_id is not None:
                await self.bot.send_message(
                    owner_id,
                    "Публикация остановлена. У материала нет изображения.",
                )
            return False
        succeeded: list[str] = []
        failed: list[str] = []
        for channel_id in target_chat_ids:
            label = await self._channel_label(channel_id)
            channel = await self._publication_channel(channel_id)
            target_message_id: int | None = None
            target_error: str | None = None
            if channel and channel.get("kind") == "teletype":
                if not self.teletype_publisher:
                    target_error = "Teletype authorization is not configured"
                else:
                    try:
                        teletype_image = await self._teletype_image(draft, media)
                        if not teletype_image:
                            raise ValueError(
                                "Не удалось подготовить изображение для Teletype"
                            )
                        teletype_sharing_image = (
                            await self._teletype_sharing_image(teletype_image)
                        )
                        article = await self.teletype_publisher.publish_article(
                            blog_id=int(channel["blog_id"]),
                            blog_uri=str(channel["username"]),
                            article_uri=f"itvibe-{draft_id}",
                            post=post,
                            sources=sources,
                            image=teletype_image,
                            sharing_image=teletype_sharing_image,
                        )
                        target_message_id = article.article_id
                        if self.crossposting:
                            try:
                                await self.crossposting.enqueue_teletype_article(
                                    draft_id=draft_id,
                                    article_id=article.article_id,
                                    article_url=article.url,
                                )
                            except Exception:
                                logger.exception(
                                    "Could not enqueue VK crosspost for Teletype article %s",
                                    article.article_id,
                                )
                    except (
                        TeletypeApiError,
                        httpx.HTTPError,
                        KeyError,
                        ValueError,
                    ) as error:
                        logger.warning(
                            "Teletype publication failed for draft %s in blog %s: %s",
                            draft_id,
                            channel.get("blog_id"),
                            type(error).__name__,
                        )
                        target_error = str(error)
            else:
                file_value = await self._media_input(media)
                sent = None
                if file_value:
                    try:
                        sent = await self.bot.send_rich_message(
                            chat_id=channel_id,
                            rich_message=self._rich_message(
                                rendered.rich_html,
                                file_value,
                                str(media.get("type") or "photo"),
                            ),
                        )
                    except TelegramBadRequest:
                        if rendered.char_count <= 1024:
                            try:
                                if media.get("type") == "video":
                                    sent = await self.bot.send_video(
                                        channel_id,
                                        video=file_value,
                                        caption=rendered.html,
                                    )
                                else:
                                    sent = await self.bot.send_photo(
                                        channel_id,
                                        photo=file_value,
                                        caption=rendered.html,
                                    )
                            except TelegramBadRequest:
                                sent = None
                if sent is not None:
                    target_message_id = sent.message_id
                else:
                    target_error = "Telegram rejected post"
            publication = next(
                (
                    item
                    for item in publications
                    if int(item.get("target_chat_id") or 0) == channel_id
                ),
                None,
            )
            if target_message_id is None:
                logger.warning(
                    "Rich media publication failed for draft %s in channel %s",
                    draft_id,
                    channel_id,
                )
                failed.append(label)
                if target_chat_id is None:
                    if publication is None:
                        publication = {"target_chat_id": channel_id}
                        publications.append(publication)
                    publication.update(
                        status="failed",
                        error=target_error or "Publication failed",
                    )
                continue
            if publication is None:
                publication = {"target_chat_id": channel_id}
                publications.append(publication)
            publication.update(
                status="published",
                scheduled_at=None,
                attempts=0,
                error=None,
                target_message_id=target_message_id,
            )
            succeeded.append(label)
            await self._save_draft_publications(
                draft_id,
                publications,
                target_message_id=target_message_id,
            )
        if failed and target_chat_id is None:
            await self._save_draft_publications(draft_id, publications)
        if owner_id is not None:
            if succeeded:
                await self.bot.send_message(
                    owner_id,
                    f"Черновик #{draft_id} опубликован: "
                    + ", ".join(succeeded),
                )
            if failed:
                await self.bot.send_message(
                    owner_id,
                    f"Не удалось опубликовать #{draft_id}: "
                    + ", ".join(failed),
                )
        return not failed

    async def _send_sources(self, user_id: int, draft: dict[str, Any]) -> None:
        lines = [f"Источники черновика #{draft['id']}\n"]
        linkable_sources = [
            (index, source)
            for index, source in enumerate(draft["sources"])
            if source.get("linkable")
        ]
        for index, source in linkable_sources[:12]:
            title = html.escape(source.get("title") or source.get("publisher") or "Без названия")
            url = html.escape(source.get("url") or "")
            marker = "Основной" if index == draft["triage"].get("primary_source_index") else str(index)
            if url:
                lines.append(f"{marker}  <a href=\"{url}\">{title}</a>")
            else:
                lines.append(f"{marker}  {title}")
        if not linkable_sources:
            lines.append("Подтверждённые первоисточники не найдены.")
        unresolved = draft.get("material", {}).get("digest_source_review", {}).get("unresolved", [])
        if unresolved:
            numbers = ", ".join(str(index + 1) for index in unresolved)
            lines.append(f"\nНе найден первоисточник для пунктов {numbers}. Эти новости оставлены без ссылок.")
        text = "\n".join(lines)
        await self.bot.send_message(user_id, text[:4000], link_preview_options=LinkPreviewOptions(is_disabled=True))

    @classmethod
    def _editor_keyboard(
        cls,
        draft: dict[str, Any],
        unpublished_count: int | None = None,
    ) -> InlineKeyboardMarkup:
        draft_id = int(draft["id"])
        if draft.get("status") == "scheduled":
            keyboard = cls._scheduled_keyboard(draft_id, unpublished_count)
        else:
            keyboard = cls._draft_keyboard(draft_id, unpublished_count)
        unresolved = draft.get("material", {}).get("digest_source_review", {}).get("unresolved", [])
        if unresolved:
            keyboard.inline_keyboard.insert(0, [InlineKeyboardButton(
                text=f"⚠️ Без первоисточника — {len(unresolved)}",
                callback_data=f"sources:{draft_id}",
            )])
        return keyboard

    @staticmethod
    def _publish_options_keyboard(
        draft_id: int,
        *,
        slots: list[datetime] | None = None,
        utc_offset_hours: int = 4,
        now: datetime | None = None,
        back_callback: str | None = None,
    ) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text="Сейчас",
                    callback_data=f"pubnow:{draft_id}",
                ),
                InlineKeyboardButton(
                    text="Следующие окна",
                    callback_data=f"pubnext:{draft_id}",
                ),
            ],
        ]
        slot_buttons = [
            InlineKeyboardButton(
                text=publish_slot_label(
                    value,
                    utc_offset_hours=utc_offset_hours,
                    now=now,
                ),
                callback_data=f"pubslot:{draft_id}:{int(value.timestamp())}",
            )
            for value in slots or []
        ]
        rows.extend(
            slot_buttons[index : index + 2]
            for index in range(0, len(slot_buttons), 2)
        )
        rows.extend(
            [
                [
                    InlineKeyboardButton(
                        text="Указать другое время",
                        callback_data=f"pubtime:{draft_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Назад",
                        callback_data=back_callback or f"pubback:{draft_id}",
                    ),
                    InlineKeyboardButton(
                        text="🏠 Главное меню",
                        callback_data="home:0",
                    ),
                ],
            ]
        )
        return InlineKeyboardMarkup(
            inline_keyboard=rows,
        )

    @staticmethod
    def _scheduled_keyboard(
        draft_id: int,
        unpublished_count: int | None = None,
    ) -> InlineKeyboardMarkup:
        unpublished_label = "🗂 Неопубликованные"
        if unpublished_count is not None:
            unpublished_label += f" — {unpublished_count}"
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Опубликовать сейчас",
                        callback_data=f"pubnow:{draft_id}",
                    ),
                    InlineKeyboardButton(
                        text="Изменить время",
                        callback_data=f"publish:{draft_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Снять с расписания",
                        callback_data=f"pubunschedule:{draft_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="✏️ Ручная правка в Telegram",
                        callback_data=f"manualedit:{draft_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Контент-план",
                        callback_data="plan:0",
                    ),
                    InlineKeyboardButton(
                        text="Расписание",
                        callback_data="schedule:0",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Канал публикации",
                        callback_data="targetmenu:0",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=unpublished_label,
                        callback_data="unpublished:0",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🏠 Главное меню",
                        callback_data="home:0",
                    )
                ],
            ]
        )

    @staticmethod
    def _draft_keyboard(
        draft_id: int,
        unpublished_count: int | None = None,
    ) -> InlineKeyboardMarkup:
        unpublished_label = "🗂 Неопубликованные"
        if unpublished_count is not None:
            unpublished_label += f" — {unpublished_count}"
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Опубликовать", callback_data=f"publish:{draft_id}"),
                    InlineKeyboardButton(text="Отклонить", callback_data=f"skip:{draft_id}"),
                ],
                [
                    InlineKeyboardButton(
                        text="Другой заголовок",
                        callback_data=f"title:{draft_id}",
                    ),
                    InlineKeyboardButton(
                        text="Другие хэштеги",
                        callback_data=f"tags:{draft_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Другое изображение",
                        callback_data=f"image:{draft_id}",
                    ),
                    InlineKeyboardButton(text="Переписать всё", callback_data=f"regen:{draft_id}"),
                ],
                [
                    InlineKeyboardButton(
                        text="✏️ Ручная правка в Telegram",
                        callback_data=f"manualedit:{draft_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(text="Источники", callback_data=f"sources:{draft_id}"),
                ],
                [
                    InlineKeyboardButton(
                        text="Контент-план",
                        callback_data="plan:0",
                    ),
                    InlineKeyboardButton(
                        text="Расписание",
                        callback_data="schedule:0",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Канал публикации",
                        callback_data="targetmenu:0",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=unpublished_label,
                        callback_data="unpublished:0",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🏠 Главное меню",
                        callback_data="home:0",
                    )
                ],
            ]
        )

    @staticmethod
    def _selected_media(draft: dict[str, Any]) -> dict[str, Any] | None:
        media = draft["media"]
        if not media:
            return None
        return media[int(draft["preview_index"]) % len(media)]

    def _preview_url(self, draft: dict[str, Any]) -> str | None:
        media = self._selected_media(draft)
        if media and str(media.get("page_url", "")).startswith("http"):
            source_index = media.get("source_index")
            if (
                isinstance(source_index, int)
                and source_index < len(draft["sources"])
                and draft["sources"][source_index].get("linkable")
            ):
                return str(media["page_url"])
        for source in draft["sources"]:
            if (
                source.get("linkable")
                and source.get("og_image")
                and str(source.get("url", "")).startswith("http")
            ):
                return str(source["url"])
        return None

    async def _media_input(self, media: dict[str, Any] | None) -> str | BufferedInputFile | None:
        if not media:
            return None
        if media.get("telegram_file_id"):
            return str(media["telegram_file_id"])
        media = await cache_media(
            media,
            self.settings.database_path.parent,
            self.pipeline.extractor.download_image,
        )
        if media is None:
            return None
        local_path = self._trusted_local_media_path(media)
        if local_path:
            try:
                content = await asyncio.to_thread(local_path.read_bytes)
            except OSError:
                logger.warning("Local media file is unavailable: %s", local_path.name)
            else:
                return BufferedInputFile(content, filename=local_path.name)
        image_url = str(media.get("image_url") or "")
        if not image_url:
            return None
        downloaded = await self.pipeline.extractor.download_image(image_url)
        if not downloaded:
            return None
        content, filename = downloaded
        return BufferedInputFile(content, filename=filename)

    def _trusted_local_media_path(self, media: dict[str, Any]) -> Path | None:
        value = str(media.get("local_path") or "").strip()
        if not value:
            return None
        path = Path(value).resolve()
        data_root = self.settings.database_path.parent.resolve()
        if path == data_root or data_root not in path.parents:
            logger.warning("Ignoring local media path outside the data directory")
            return None
        return path

    async def _teletype_image(
        self,
        draft: dict[str, Any],
        preferred_media: dict[str, Any] | None,
    ) -> TeletypeImage | None:
        if not self.teletype_publisher:
            return None
        candidates = [
            item
            for item in [preferred_media, *draft.get("media", [])]
            if item and item.get("type") == "photo"
        ]
        seen: set[tuple[str, str, str]] = set()
        for media in candidates:
            image_url = str(media.get("image_url") or "").strip()
            file_id = str(media.get("telegram_file_id") or "").strip()
            local_path = self._trusted_local_media_path(media)
            key = (image_url, file_id, str(local_path or ""))
            if key in seen:
                continue
            seen.add(key)
            if local_path:
                try:
                    content = await asyncio.to_thread(local_path.read_bytes)
                except OSError:
                    continue
                content_type = {
                    ".png": "image/png",
                    ".webp": "image/webp",
                    ".gif": "image/gif",
                }.get(local_path.suffix.casefold(), "image/jpeg")
                return await self.teletype_publisher.upload_image(
                    content,
                    local_path.name,
                    content_type,
                )
            if image_url.startswith(("http://", "https://")):
                downloaded = await self.pipeline.extractor.download_image(image_url)
                if downloaded:
                    content, filename = downloaded
                    content_type = (
                        "image/png"
                        if filename.casefold().endswith(".png")
                        else "image/gif"
                        if filename.casefold().endswith(".gif")
                        else "image/jpeg"
                    )
                    try:
                        return await self.teletype_publisher.upload_image(
                            content,
                            filename,
                            content_type,
                        )
                    except (TeletypeApiError, httpx.HTTPError):
                        logger.warning(
                            "Could not mirror source image to Teletype; using source URL"
                        )
                return TeletypeImage(url=image_url)
            if not file_id:
                continue
            try:
                telegram_file = await self.bot.get_file(file_id)
                destination = io.BytesIO()
                await self.bot.download_file(
                    telegram_file.file_path,
                    destination=destination,
                )
            except TelegramBadRequest:
                continue
            content = destination.getvalue()
            if not content:
                continue
            filename = str(telegram_file.file_path or "image.jpg").rsplit("/", 1)[-1]
            content_type = (
                "image/png"
                if filename.casefold().endswith(".png")
                else "image/gif"
                if filename.casefold().endswith(".gif")
                else "image/jpeg"
            )
            return await self.teletype_publisher.upload_image(
                content,
                filename or "image.jpg",
                content_type,
            )
        return None

    async def _teletype_sharing_image(
        self,
        image: TeletypeImage,
    ) -> TeletypeImage:
        if not self.teletype_publisher:
            return image
        try:
            response = await self.teletype_publisher.client.get(image.url)
            response.raise_for_status()
            content = await asyncio.to_thread(
                build_teletype_sharing_image,
                response.content,
            )
            return await self.teletype_publisher.upload_image(
                content,
                "sharing-cover.png",
                "image/png",
            )
        except (OSError, ValueError, TeletypeApiError, httpx.HTTPError):
            logger.warning(
                "Could not create Teletype social preview; using original cover"
            )
            return image

    @staticmethod
    def _rich_message(
        rich_html: str,
        file_value: str | BufferedInputFile,
        media_type: str,
    ) -> InputRichMessage:
        media_id = "cover"
        if media_type == "video":
            tag = f'<video src="tg://video?id={media_id}"></video>'
            input_media = InputMediaVideo(media=file_value, parse_mode=None)
        else:
            tag = f'<img src="tg://photo?id={media_id}"/>'
            input_media = InputMediaPhoto(media=file_value, parse_mode=None)
        return InputRichMessage(
            html=f"{tag}{rich_html}",
            media=[InputRichMessageMedia(id=media_id, media=input_media)],
        )

    @staticmethod
    def _preview_options(url: str | None) -> LinkPreviewOptions:
        if not url:
            return LinkPreviewOptions(is_disabled=True)
        return LinkPreviewOptions(
            url=url,
            prefer_large_media=True,
            show_above_text=True,
        )

    @classmethod
    def _candidate_from_message(
        cls,
        message: Message,
        *,
        force_editorial: bool = False,
    ) -> StoryCandidate:
        text = cls._editor_message_text(message)
        urls = URL_RE.findall(text)
        for entity in list(message.entities or []) + list(message.caption_entities or []):
            if entity.url:
                urls.append(entity.url)

        origin_ref = ""
        origin = message.forward_origin
        if origin and hasattr(origin, "chat") and hasattr(origin, "message_id"):
            chat = origin.chat
            if getattr(chat, "username", None):
                origin_ref = f"https://t.me/{chat.username}/{origin.message_id}"
                urls.insert(0, origin_ref)

        file_id = None
        media_type = None
        if message.photo:
            file_id = message.photo[-1].file_id
            media_type = "photo"
        elif message.video:
            file_id = message.video.file_id
            media_type = "video"

        title = text.splitlines()[0][:240] if text else "Пересланный материал"
        return StoryCandidate(
            origin_type="editorial_submission" if force_editorial else "telegram_forward",
            origin_ref=origin_ref,
            title=title,
            text=text,
            urls=list(dict.fromkeys(urls)),
            telegram_file_id=file_id,
            telegram_media_type=media_type,
            force_editorial=force_editorial,
        )
