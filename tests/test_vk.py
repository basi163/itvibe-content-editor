from urllib.parse import parse_qs

import httpx
import pytest

from app.models import GeneratedPost
from app.vk import VkApiError, VkPublisher, parse_vk_group_name, render_vk_crosspost


def test_parse_vk_group_name_accepts_public_vk_urls():
    assert parse_vk_group_name("https://vk.ru/it_vibe") == "it_vibe"
    assert parse_vk_group_name("https://vk.com/it_vibe/") == "it_vibe"
    assert parse_vk_group_name("@it_vibe") == "it_vibe"


@pytest.mark.parametrize(("channel", "invite"), [
    (False, "https://t.me/+N-T1IdJLA0s3MTli"),
    (True, "https://t.me/+ztxPhdv1Ot9lNTli"),
])
def test_vk_footer_depends_on_destination(channel, invite):
    post = GeneratedPost(
        "Новый релиз", "Компания опубликовала [[source:0|отчёт]].",
        ["#IT", "#разработка", "#новости", "#лишний"],
    )
    assert render_vk_crosspost(post, channel=channel) == (
        "Новый релиз\n\nКомпания опубликовала отчёт.\n\n#IT #разработка #новости\n\n"
        f"IT Vibe в Телеграм → {invite}\nЗаказать внедрении ИИ → itvibe.ru"
    )


@pytest.mark.asyncio
async def test_group_token_only_resolves_group_never_publishes_without_browser():
    calls = []
    def handler(request):
        calls.append(request.url.path)
        body = parse_qs(request.content.decode())
        assert body['access_token'] == ['community-token']
        if request.url.path.endswith('/groups.getTokenPermissions'):
            return httpx.Response(200, json={'response': {'permissions': [{'name': 'wall'}]}})
        assert request.url.path.endswith('/groups.getById')
        assert body['group_ids'] == ['42']
        return httpx.Response(200, json={'response': {'groups': [
            {'id': 42, 'name': 'IT Vibe', 'screen_name': 'it_vibe'}]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = VkPublisher('community-token', 42, client=client)
        group = await p.resolve_group('https://vk.ru/it_vibe')
        assert group.title == 'IT Vibe'
        assert group.url == 'https://vk.ru/it_vibe'
        with pytest.raises(VkApiError, match='не настроен браузер'):
            await p.publish_article(group_id=42, message='text',
                                    article_url='https://teletype.in/@itvibe/release', guid='test')
        assert p.post_url(99) == 'https://vk.ru/wall-42_99'
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['cover', 'browser', None])
async def test_verified_browser_result_is_required_without_api_fallback(failure):
    browser_calls = []
    class Cover:
        async def prepare(self, url):
            if failure == 'cover':
                raise RuntimeError('cover unavailable')
            return b'jpeg'
    class Browser:
        async def publish(self, **kwargs):
            browser_calls.append(kwargs)
            if failure == 'browser':
                raise RuntimeError('photo not verified')
            return 99
    def forbidden_api(request):
        pytest.fail('Publication must never fall back to a text-only API post')
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden_api)) as client:
        p = VkPublisher('token', 42, client=client, cover_service=Cover(),
                        browser_publisher=Browser())
        kwargs = {'group_id': 42, 'message': 'Title\n\nText',
                  'article_url': 'https://teletype.in/@itvibe/test', 'guid': 'stable-guid'}
        if failure:
            with pytest.raises(VkApiError, match='не подтверждена'):
                await p.publish_article(**kwargs)
        else:
            assert await p.publish_article(**kwargs) == 99
    assert len(browser_calls) == (0 if failure == 'cover' else 1)
    if browser_calls:
        assert browser_calls[0] == {**kwargs, 'image': b'jpeg'}


@pytest.mark.asyncio
@pytest.mark.parametrize('failure,retryable', [
    ('cover_timeout', True), ('browser_timeout', True),
    (502, True), (429, True), (404, False), ('changed_text', False),
])
async def test_publish_preserves_retryable_failures(failure, retryable):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.vk import VkRetryableError
    from app.vk_browser import VkBrowserError, VkBrowserRetryableError

    cover = SimpleNamespace(prepare=AsyncMock(return_value=b'jpeg'))
    browser = SimpleNamespace(publish=AsyncMock(return_value=7))
    if isinstance(failure, int):
        response = httpx.Response(failure, headers={'Retry-After': '7200'},
                                  request=httpx.Request('GET', 'https://teletype.in/cover'))
        cover.prepare.side_effect = httpx.HTTPStatusError('cover HTTP error',
                                                         request=response.request, response=response)
    elif failure == 'cover_timeout':
        cover.prepare.side_effect = httpx.ReadTimeout('network timeout')
    elif failure == 'browser_timeout':
        browser.publish.side_effect = VkBrowserRetryableError('cover upload timeout')
    else:
        browser.publish.side_effect = VkBrowserError('changed text')
    p = VkPublisher('token', 42, cover_service=cover, browser_publisher=browser)
    try:
        with pytest.raises(VkApiError) as caught:
            await p.publish_article(group_id=42, message='text',
                                    article_url='https://teletype.in/test', guid='article')
        assert isinstance(caught.value, VkRetryableError) is retryable
        if failure in {429, 502}:
            assert caught.value.retry_after.total_seconds() == 7200
    finally:
        await p.close()
