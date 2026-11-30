from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.crossposting import (
    CROSSPOST_VK_ENABLED_SETTING,
    CROSSPOST_VK_GROUP_SETTING,
    CrosspostingService,
)


def _setting_reader(enabled: bool = True):
    async def get_setting(key: str) -> str | None:
        if key == CROSSPOST_VK_ENABLED_SETTING:
            return "1" if enabled else "0"
        if key == CROSSPOST_VK_GROUP_SETTING:
            return json.dumps(
                {
                    "group_id": 42,
                    "title": "IT Vibe",
                    "screen_name": "it_vibe",
                    "url": "https://vk.ru/it_vibe",
                }
            )
        return None

    return get_setting


@pytest.mark.asyncio
async def test_teletype_publication_enqueues_enabled_vk_crosspost() -> None:
    repository = SimpleNamespace(
        get_setting=AsyncMock(side_effect=_setting_reader()),
        record_teletype_event=AsyncMock(return_value=7),
    )
    publisher = SimpleNamespace()
    service = CrosspostingService(repository, publisher)

    result = await service.enqueue_teletype_article(
        draft_id=12,
        article_id=99,
        article_url="https://teletype.in/@itvibe/launch",
    )

    assert result == 7
    repository.record_teletype_event.assert_awaited_once_with(
        draft_id=12,
        post=None,
        article_id=99,
        source_url="https://teletype.in/@itvibe/launch",
        targets=[("vk", "vk:42")],
    )
    assert service.wakeup.is_set()


@pytest.mark.asyncio
async def test_disabled_vk_does_not_create_queue_item() -> None:
    repository = SimpleNamespace(
        get_setting=AsyncMock(side_effect=_setting_reader(enabled=False)),
        record_teletype_event=AsyncMock(return_value=None),
    )
    service = CrosspostingService(repository, SimpleNamespace())

    result = await service.enqueue_teletype_article(
        draft_id=12,
        article_id=99,
        article_url="https://teletype.in/@itvibe/launch",
    )

    assert result is None
    assert repository.record_teletype_event.await_args.kwargs["targets"] == []


@pytest.mark.asyncio
async def test_worker_publishes_due_vk_crosspost_and_marks_it_complete() -> None:
    repository = SimpleNamespace(
        get_setting=AsyncMock(side_effect=_setting_reader()),
        claim_due_crossposts=AsyncMock(
            return_value=[
                {
                    "id": 5,
                    "draft_id": 12,
                    "source_external_id": "99",
                    "source_url": "https://teletype.in/@itvibe/launch",
                    "target_kind": "vk",
                    "target_key": "vk:42",
                    "attempts": 0,
                }
            ]
        ),
        get_draft=AsyncMock(
            return_value={
                "title": "Новый релиз",
                "body": "Полный текст.",
                "hashtags": ["#IT", "#новости", "#технологии"],
            }
        ),
        mark_crosspost_published=AsyncMock(),
        mark_crosspost_failed=AsyncMock(),
    )
    publisher = SimpleNamespace(
        publish_article=AsyncMock(return_value=101),
    )
    service = CrosspostingService(repository, publisher)

    processed = await service.process_due()

    assert processed == 1
    repository.claim_due_crossposts.assert_awaited_once_with(target_kind="vk", limit=1)
    publisher.publish_article.assert_awaited_once()
    call = publisher.publish_article.await_args.kwargs
    assert call["group_id"] == 42
    assert call["article_url"] == "https://teletype.in/@itvibe/launch"
    assert call["guid"] == "itvibe-teletype-99-vk-42"
    assert call["message"].startswith("Новый релиз\n\nПолный текст.")
    assert call["fallback_title"] == "Новый релиз"
    repository.mark_crosspost_published.assert_awaited_once_with(5, "101")
    repository.mark_crosspost_failed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('prior_attempts,transient,delay_minutes,notify', [
    (0, True, 1, False), (1, True, 5, False), (2, True, 15, False),
    (3, True, 30, True), (4, True, 60, False), (100, True, 60, False),
    (3, False, None, True),
])
async def test_retries_continue_after_four_failures_without_notification_spam(
    prior_attempts, transient, delay_minutes, notify,
):
    from app.vk import VkApiError, VkRetryableError

    repository = SimpleNamespace(
        get_setting=AsyncMock(side_effect=_setting_reader()),
        claim_due_crossposts=AsyncMock(return_value=[{
            'id': 5, 'draft_id': 12, 'source_external_id': '99',
            'source_url': 'https://teletype.in/test', 'target_kind': 'vk',
            'target_key': 'vk:42', 'attempts': prior_attempts,
        }]),
        get_draft=AsyncMock(return_value={'title': 'Title', 'body': 'Full text', 'hashtags': []}),
        mark_crosspost_failed=AsyncMock(), mark_crosspost_published=AsyncMock(),
    )
    error = VkRetryableError('cover upload timeout') if transient else VkApiError('invalid cover')
    publisher = SimpleNamespace(publish_article=AsyncMock(side_effect=error))
    service = CrosspostingService(repository, publisher)
    notifier = AsyncMock()
    service.set_failure_notifier(notifier)
    assert await service.process_due() == 1
    delay = repository.mark_crosspost_failed.await_args.kwargs['retry_in']
    assert (delay.total_seconds() / 60 if delay is not None else None) == delay_minutes
    assert notifier.await_count == int(notify)
    if notify:
        assert notifier.await_args.args[0]['retry_scheduled'] is transient
    repository.mark_crosspost_published.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_retry_survives_restart_and_publishes_only_once(tmp_path):
    from datetime import timedelta

    from app.db import Repository
    from app.vk import VkRetryableError

    path = tmp_path / 'editor.sqlite3'
    repository = Repository(path)
    await repository.initialize()
    await repository.set_setting(CROSSPOST_VK_ENABLED_SETTING, '1')
    await repository.set_setting(CROSSPOST_VK_GROUP_SETTING,
                                 json.dumps({'group_id': 42, 'title': 'IT Vibe'}))
    draft = await repository.create_draft(
        origin_type='test', origin_ref='test', title='Title', body='Full text',
        hashtags=[], sources=[], media=[], material={}, triage={},
    )
    publisher = SimpleNamespace(publish_article=AsyncMock(
        side_effect=VkRetryableError('VK unavailable', retry_after=timedelta(hours=2))))
    service = CrosspostingService(repository, publisher)
    job = await service.enqueue_teletype_article(draft_id=draft, article_id=99,
                                                article_url='https://teletype.in/test')
    async with repository.connect() as db:
        await db.execute('UPDATE crossposts SET attempts=4 WHERE id=?', (job,))
        await db.commit()
    await service.process_due()
    async with repository.connect() as db:
        row = await (await db.execute('SELECT * FROM crossposts WHERE id=?', (job,))).fetchone()
        assert row['status'] == 'retry'
        assert row['attempts'] == 5
        from datetime import datetime
        assert datetime.fromisoformat(row['available_at']) - datetime.fromisoformat(
            row['updated_at']) == timedelta(hours=2)
    # New process reads the same persistent queue; no premature retry before due time.
    repository = Repository(path)
    await repository.initialize()
    service = CrosspostingService(repository, publisher)
    assert await service.process_due() == 0
    async with repository.connect() as db:
        await db.execute("UPDATE crossposts SET available_at='2000-01-01' WHERE id=?", (job,))
        await db.commit()
    publisher.publish_article.side_effect = None
    publisher.publish_article.return_value = 123
    assert await service.process_due() == 1
    assert await service.process_due() == 0
    assert publisher.publish_article.await_count == 2
    assert publisher.publish_article.await_args_list[0] == publisher.publish_article.await_args_list[1]
    stats = await repository.crosspost_stats('vk')
    assert stats['published'] == 1
    assert not stats['failed']


@pytest.mark.asyncio
async def test_messenger_and_wall_have_independent_durable_switches(tmp_path):
    from app.db import Repository

    repo = Repository(tmp_path / 'queue.db')
    await repo.initialize()
    await repo.set_setting(CROSSPOST_VK_GROUP_SETTING, '{"group_id":42}')
    wall = SimpleNamespace(publish_article=AsyncMock(return_value=1))
    channel = SimpleNamespace(channel_id=-242748816, publish_article=AsyncMock(return_value=2))
    service = CrosspostingService(repo, wall, channel)
    await service.set_vk_enabled(True)
    draft = await repo.create_draft(origin_type='test', origin_ref='x', title='A', body='B',
                                   hashtags=[], sources=[], media=[], material={}, triage={})
    async def enqueue(i):
        return await service.enqueue_teletype_article(draft_id=draft, article_id=i,
                                                     article_url=f'https://teletype.in/test-{i}')
    assert await enqueue(1) == await enqueue(1)
    await service.set_channel_enabled(False)
    await enqueue(2)
    service = CrosspostingService(repo, wall, channel)
    assert not await service.channel_enabled()
    assert await service.process_due() == 1
    channel.publish_article.assert_not_awaited()
    await service.set_vk_enabled(False)
    assert await enqueue(3) is None
    await service.set_channel_enabled(True)
    await enqueue(4)
    assert await service.process_due() == 1
    assert await service.process_due() == 1
    assert await service.process_due() == 0
    assert [call.kwargs['article_url'] for call in channel.publish_article.await_args_list] == [
        'https://teletype.in/test-1', 'https://teletype.in/test-4']
    assert (await service.stats('vk_channel'))['published'] == 2
    assert (await service.stats('vk'))['pending'] == 1
