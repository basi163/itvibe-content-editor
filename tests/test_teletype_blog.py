import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.crossposting import CrosspostingService
from app.db import Repository
from app.models import GeneratedPost
from app.teletype_blog import TeletypeBlogReader

STAMP = '2026-01-01T01:00:00+00:00'


@asynccontextmanager
async def reader(tmp_path, *, enabled=True):
    repo = Repository(tmp_path / 'queue.sqlite')
    await repo.initialize()
    channel = SimpleNamespace(channel_id=-42, publish_article=AsyncMock(return_value=11))
    wall = SimpleNamespace(publish_article=AsyncMock(return_value=19))
    service = CrosspostingService(repo, wall, channel)
    await repo.set_setting('crosspost_vk_group', '{"group_id":23}')
    await service.set_vk_enabled(enabled)
    await service.set_channel_enabled(enabled)
    reads = []

    def respond(request):
        name = request.url.path.split('/')[-1]
        reads.append((name, request.url.params.get('last_article')))
        if name == 'articles':
            old = request.url.params.get('last_article') == '2'
            values = [1] if old else [3, 2]
            return httpx.Response(200, json={'articles': [
                {'id': n, 'published_at': STAMP, 'uri': f'post-{n}', 'visibility': 'all'}
                for n in values]})
        n = int(name.split('-')[-1])
        return httpx.Response(200, json={
            'id': n, 'title': f'Article {n}', 'text': '<document><p>Text.</p></document>',
            'visibility': 'all' if n != 2 else 'private',
        })
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        blog = TeletypeBlogReader('itvibe', service, client)
        yield repo, service, blog, wall, channel, reads


@pytest.mark.asyncio
async def test_blog_follows_new_public_posts_across_pages_and_restarts(tmp_path, monkeypatch):
    monkeypatch.setattr('app.teletype_blog.PAGE_SIZE', 2)
    async with reader(tmp_path) as (repo, svc, blog, wall, channel, reads):
        assert await blog.poll() == 0  # First activation must skip history.
        await repo.set_setting(blog.cursor_key, json.dumps([STAMP, 0]))
        assert await blog.poll() == 3
        assert ('articles', '2') in reads
        assert (await svc.stats())['pending'] == (await svc.stats('vk_channel'))['pending'] == 2
        assert await svc.process_due() == await svc.process_due() == 2
        assert await svc.process_due() == 0
        assert 'https://t.me/+N-T1IdJLA0s3MTli' in wall.publish_article.await_args.kwargs['message']
        assert channel.publish_article.await_args.kwargs['post'].body == 'Text.'
        assert await blog.poll() == 0
        assert not await repo.has_teletype_event(2)


@pytest.mark.asyncio
async def test_receipt_keeps_pause_and_deduplicates_simultaneous_blog_and_editor(tmp_path):
    async with reader(tmp_path, enabled=False) as (repo, svc, *_rest):
        published = GeneratedPost('Article 3', 'Text.', [])
        event = {'article_id': 3, 'article_url': 'https://teletype.in/@itvibe/post-3'}
        await svc.enqueue_teletype_article(draft_id=None, post=published, **event)
        await svc.set_vk_enabled(True)
        await svc.set_channel_enabled(True)
        assert await svc.enqueue_teletype_article(draft_id=None, post=published, **event) is None
        draft_id = await repo.create_draft(origin_type='test', origin_ref='editor', title='Article 4',
                                           body='Text.', hashtags=[], sources=[], media=[],
                                           material={}, triage={})
        event = {'article_id': 4, 'article_url': 'https://teletype.in/@itvibe/post-4'}
        a, b = await asyncio.gather(
            svc.enqueue_teletype_article(draft_id=draft_id, **event),
            svc.enqueue_teletype_article(draft_id=None, post=published, **event),
        )
        assert a == b
        assert (await svc.stats())['pending'] == (await svc.stats('vk_channel'))['pending'] == 1
