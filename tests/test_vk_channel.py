from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app import vk_channel
from app.models import GeneratedPost
from app.vk import VkRetryableError
from app.vk_browser import VkBrowserError, VkBrowserPublisher
from app.vk_channel import ChannelBrowser, VkChannelPublisher


@pytest.mark.asyncio
async def test_channel_reconciles_uncertain_send_after_restart(tmp_path, monkeypatch):
    session = Mock()
    session.wait.side_effect = lambda fn, *args, **kwargs: fn()
    session.latest_post_id.return_value = 5
    session.record.return_value = None
    session.composer_state.return_value = {"text": "", "count": 0}
    session.click.side_effect = httpx.ReadTimeout('lost response')
    monkeypatch.setattr(vk_channel, 'ChannelBrowser', Mock(return_value=session))
    cover = SimpleNamespace(prepare=AsyncMock(return_value=b'jpeg'))
    def publisher():
        return VkChannelPublisher(-42, VkBrowserPublisher('http://browser', tmp_path), cover)
    args = {'post': GeneratedPost('Заголовок', 'Текст.', ['#IT']),
            'article_url': 'https://teletype.in/@itvibe/a', 'guid': 'channel-a'}
    with pytest.raises(VkRetryableError):
        await publisher().publish_article(**args)
    message = ('Заголовок\n\nТекст.\n\n#IT\n\nIT Vibe в Телеграм → '
               'https://t.me/+ztxPhdv1Ot9lNTli\nЗаказать внедрении ИИ → itvibe.ru')
    session.prepare_channel.assert_called_once_with('https://vk.ru/im/channels/-42', message, b'jpeg', resume=False)
    session.record.return_value = {'id': '7', 'pics': ['photo123_1']}
    assert await publisher().publish_article(**args) == 7
    assert await publisher().publish_article(**args) == 7
    session.click.assert_called_once()
    cover.prepare.assert_awaited_once()
    assert session.record.call_args.args[-1] == 7
    assert session.record.call_args_list[0].kwargs == {"after": 5}


def test_channel_never_appends_to_an_unrelated_draft():
    browser = Mock(spec=ChannelBrowser)
    browser.composer_state.return_value = {'text': 'Другой черновик', 'count': 0}
    with pytest.raises(VkBrowserError, match='другой черновик'):
        ChannelBrowser.prepare_channel(browser, 'url', 'Новая статья', b'jpeg', resume=False)
    browser.click.assert_not_called()


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("known_footer", [False, True])
def test_link_only_draft_at_start_or_retry(tmp_path, monkeypatch, resume, known_footer):
    driver = VkBrowserPublisher('http://browser', tmp_path)
    publisher = VkChannelPublisher(-42, driver, Mock())
    driver.journal.reserve('next', 'hash')
    if resume:
        driver.journal.preparing('next')
    session = Mock()
    session.composer_state.side_effect = [
        {'text': '', 'count': 1, 'links': 1}, {'text': '', 'count': 0, 'links': 0},
    ]
    session.clear_footer_preview.return_value = known_footer
    session.latest_post_id.return_value = 41
    session.wait.side_effect = lambda fn, *args, **kwargs: fn()
    session.record.return_value = {'id': '42', 'pics': ['photo-42_12']}
    monkeypatch.setattr(vk_channel, 'ChannelBrowser', Mock(return_value=session))
    args = ('Следующая статья', 'https://teletype.in/@itvibe/b', 'next', 'hash', b'jpeg')
    if known_footer:
        assert publisher._publish(*args) == 42
        session.prepare_channel.assert_called_once_with(publisher.url, args[0], b'jpeg', resume=resume)
        session.click.assert_called_once()
    else:
        with pytest.raises(VkBrowserError, match='незавершённый черновик'):
            publisher._publish(*args)
        session.prepare_channel.assert_not_called()
        session.click.assert_not_called()
    session.clear_footer_preview.assert_called_once_with(publisher.url)


@pytest.mark.parametrize("photo_still_matches", [True, False])
def test_restored_link_preview_rechecks_published_copy_after_removal(photo_still_matches):
    browser = Mock(spec=ChannelBrowser)
    browser.execute.side_effect = ["Статья", "preview", photo_still_matches]
    states = [{"links": 0, "text": "Статья", "count": 1}, {"text": "", "count": 0}]
    browser.composer_state.side_effect = states
    browser.wait.side_effect = lambda predicate, label: predicate()
    result = ChannelBrowser.clear_published_copy(
        browser, "https://vk.ru/im/channels/-42", "Статья", 16, "https://vk.ru/photo-42_10",
    )
    assert result is photo_still_matches
    assert browser.execute.call_args_list[1] == browser.execute.call_args_list[2]
    assert browser.composer_state.call_count == (2 if photo_still_matches else 1)


@pytest.mark.parametrize(('confirmed', 'same_photo', 'can_send'), [
    (False, True, False), (True, False, False), (True, True, True),
])
def test_retained_draft_requires_published_receipt_and_visible_copy(
    tmp_path, monkeypatch, confirmed, same_photo, can_send,
):
    driver = VkBrowserPublisher('http://browser', tmp_path)
    publisher = VkChannelPublisher(-42, driver, Mock())
    old = 'Уже опубликованный материал'
    driver.journal.reserve('old', vk_channel.channel_fingerprint(publisher.url, old))
    if confirmed:
        driver.journal.confirmed('old', 3, 'https://vk.ru/photo-42_10')
    session = Mock()
    session.composer_state.return_value = {'text': old, 'count': 1}
    session.clear_published_copy.return_value = same_photo
    session.latest_post_id.return_value = 3
    session.wait.side_effect = lambda fn, *args, **kwargs: fn()
    session.record.return_value = {'id': '4', 'pics': ['photo-42_11']}
    monkeypatch.setattr(vk_channel, 'ChannelBrowser', Mock(return_value=session))
    args = ('Следующий материал', 'https://teletype.in/@itvibe/b', 'new', 'new-hash', b'jpg')
    if can_send:
        assert publisher._publish(*args) == 4
        session.click.assert_called_once()
    else:
        with pytest.raises(VkBrowserError, match='незавершённый черновик'):
            publisher._publish(*args)
        session.click.assert_not_called()
        assert driver.journal.reserve('new', 'new-hash')['state'] == 'ready'
    if confirmed:
        session.clear_published_copy.assert_called_once_with(
            publisher.url, old, 3, 'https://vk.ru/photo-42_10',
        )
    else:
        session.clear_published_copy.assert_not_called()


@pytest.mark.asyncio
async def test_editor_menu_buttons_switch_only_the_selected_destination():
    from app.bot import EditorBot
    from app.crossposting import CrosspostingService

    settings = {"crosspost_vk_group": '{"group_id":42,"title":"ITVibe","url":"https://vk.ru/it_vibe"}',
                "crosspost_vk_enabled": "1"}
    def set_value(key, value):
        settings[key] = value
    repo = SimpleNamespace(get_setting=AsyncMock(side_effect=settings.get),
                           set_setting=AsyncMock(side_effect=set_value),
                           crosspost_stats=AsyncMock(return_value={
                               "pending": 0, "processing": 0, "published": 0, "failed": 0}))
    editor = object.__new__(EditorBot)
    editor.crossposting = CrosspostingService(repo, Mock(), SimpleNamespace(
        channel_id=-242748816, url='https://vk.ru/im/channels/-242748816'))
    editor._is_owner = AsyncMock(return_value=True)
    editor._remember_navigation_from_callback = AsyncMock(return_value=None)
    editor._with_navigation = AsyncMock(side_effect=lambda keyboard, *args, **kwargs: keyboard)
    editor.bot = SimpleNamespace(edit_message_text=AsyncMock())
    callback = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=-100), message_id=1),
                               from_user=SimpleNamespace(id=7), answer=AsyncMock())
    for data in ('crosspostchannel:0', 'crosspostchannel:0', 'crosspostwall:0', 'crosspostchannel:1'):
        callback.data = data
        await editor._callback(callback)
        menu = editor.bot.edit_message_text.await_args.kwargs
        buttons = {b.callback_data for row in menu['reply_markup'].inline_keyboard for b in row}
        assert f"crosspostwall:{int(not await editor.crossposting.vk_enabled())}" in buttons
        assert f"crosspostchannel:{int(not await editor.crossposting.channel_enabled())}" in buttons
    assert await editor.crossposting.channel_enabled()
    assert not await editor.crossposting.vk_enabled()


def test_link_preview_alongside_photo_enables_send_only_with_both_text_and_cover():
    browser = Mock(spec=ChannelBrowser)
    browser.sid = 'test'
    empty = {'text': '', 'count': 0, 'editor': 'editor'}
    text = {'text': 'Статья и ссылка', 'count': 1, 'photos': 0, 'links': 1, 'file': 'file'}
    ready = {**text, 'count': 2, 'photos': 1, 'photo': True, 'send': 'send'}
    browser.composer_state.side_effect = [empty, text, ready]
    browser.wait.side_effect = lambda check, *args, **kwargs: check()
    assert ChannelBrowser.prepare_channel(browser, 'url', text['text'], b'jpeg', resume=False) == 'send'
    browser.upload.assert_called_once_with('file', b'jpeg')
