import json
from concurrent.futures import ThreadPoolExecutor
from typing import ClassVar

import httpx
import pytest

from app import vk_browser
from app.vk_browser import Browser, PublicationJournal, VkBrowserError, VkBrowserPublisher


def test_crashed_tab_releases_selenium_slot_and_reconnects(tmp_path):
    browser = Browser('http://browser', tmp_path)
    browser.http.close()
    browser.state_file.write_text('{"id":"old"}')
    requests = []
    def driver(request):
        requests.append((request.method, request.url.path))
        if request.method == 'GET':
            return httpx.Response(500, json={'value': {'error': 'tab crashed'}})
        if request.method == 'DELETE':
            return httpx.Response(200, json={'value': None})
        return httpx.Response(200, json={'value': {'sessionId': 'fresh'}})
    with httpx.Client(base_url='http://browser', transport=httpx.MockTransport(driver)) as client:
        browser.http = client
        browser.connect()
    assert requests == [('GET', '/session/old/title'), ('DELETE', '/session/old'), ('POST', '/session')]
    assert json.loads(browser.state_file.read_text()) == {'id': 'fresh'}


@pytest.mark.parametrize('actual,expected,matches', [
    ('Домен http://cdn.optimizely.com работает', 'Домен cdn.optimizely.com работает', True),
    ('Канал https://t.me/itvibenews', 'Канал https://t.me/itvibenews', True),
    ('http://example.com и http://example.com', 'example.com и http://example.com', True),
    ('https://example.com/a?x=1', 'example.com/a?x=1', True),
    ('http://example.com', 'https://example.com', False),
    ('https://example.com', 'http://example.com', False),
    ('http://other.example.com', 'example.com', False),
    ('http://example.com/a?x=2', 'example.com/a?x=1', False),
    ('Домен http://example.com', 'Домен example.com работает', False),
    ('', 'Домен example.com работает', False),
])
def test_post_text_comparison_accepts_only_added_link_protocol(actual, expected, matches):
    assert vk_browser.post_text_matches(actual, expected) is matches


@pytest.mark.parametrize('draft', [
    {'text': 'Old unfinished article', 'has_media': True},
    {'text': '', 'has_media': True},
    {'text': 'Previous retry', 'has_media': False},
])
def test_recovered_draft_is_discarded_before_inserting_another_article(tmp_path, draft):
    b = Browser('http://unused', tmp_path)
    state = {'open': False, 'draft': draft.copy(), 'discarded': 0}
    def click(text, **kwargs):
        if text == 'Пост':
            state['open'] = True
        if text == 'Выйти без сохранения':
            state.update(open=False, draft={'text': '', 'has_media': False}, discarded=1)
    b.click_button = click
    b.editor_state = lambda: state['draft'] if state['open'] else None
    b.execute = lambda *args: 'empty-editor'
    try:
        assert b.open_empty_editor() == 'empty-editor'
        assert state['discarded'] == 1
        assert state['draft'] == {'text': '', 'has_media': False}
    finally:
        b.http.close()


def test_failed_draft_discard_never_allows_text_insertion(tmp_path):
    b = Browser('http://unused', tmp_path)
    states = iter([{'text': 'Old draft', 'has_media': True}, None,
                   {'text': 'Still old draft', 'has_media': True}])
    b.editor_state = lambda: next(states)
    b.click_button = lambda *args, **kwargs: None
    b.execute = lambda *args: pytest.fail('Dirty editor must not be returned for insertion')
    try:
        with pytest.raises(VkBrowserError, match='Не удалось очистить старый черновик'):
            b.open_empty_editor()
    finally:
        b.http.close()


@pytest.mark.parametrize('preview', [
    {'text': '', 'has_media': True},
    {'text': 'Expected article', 'has_media': False},
    {'text': 'Another article', 'has_media': True},
])
def test_final_preview_rejects_missing_or_changed_content(tmp_path, preview):
    b = Browser('http://unused', tmp_path)
    b.preview_state = lambda: preview
    def wait(callback, label, **kwargs):
        if not callback():
            raise vk_browser.VkBrowserRetryableError(label)
    b.wait = wait
    try:
        with pytest.raises(VkBrowserError, match='предпросмотре VK'):
            b.ensure_preview('Expected article')
    finally:
        b.http.close()


def test_preview_waits_for_both_text_and_loaded_cover(tmp_path):
    b = Browser('http://unused', tmp_path)
    states = iter([None, {'text': '', 'has_media': True},
                   {'text': 'Expected article', 'has_media': False},
                   {'text': 'Expected article', 'has_media': True}])
    b.preview_state = lambda: next(states)
    def wait(callback, label, **kwargs):
        for _ in range(3):
            assert not callback()
        assert callback()
    b.wait = wait
    try:
        b.ensure_preview('Expected article')
    finally:
        b.http.close()


def test_durable_gate_allows_only_one_sender_and_survives_restart(tmp_path):
    path = tmp_path / 'journal.sqlite3'
    j = PublicationJournal(path)
    j.reserve('article', 'content')
    def attempt(_):
        try:
            PublicationJournal(path).submitting('article')
            return True
        except VkBrowserError:
            return False
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt, range(8))) == 1
    assert PublicationJournal(path).reserve('article', 'content')['state'] == 'submitting'
    with pytest.raises(VkBrowserError):
        j.reserve('article', 'changed content')


class FakeBrowser:
    clicks = 0
    existing = None
    fail_click = True
    def __init__(self, *args):
        self.http = self
    def close(self):
        pass
    def connect(self):
        pass
    def navigate(self, url):
        pass
    def wait(self, callback, label, timeout=45):
        value = callback()
        if not value:
            raise VkBrowserError('not found')
        return value
    def records(self):
        return [{'id': '-42_1', 'text': 'other post', 'photos': []}]
    def button(self, *args, **kwargs):
        return True
    def matching(self, *args):
        return self.existing
    def prepare(self, *args):
        pass
    def ensure_preview(self, *args):
        pass
    def click(self, button):
        type(self).clicks += 1
        if self.fail_click:
            raise VkBrowserError('connection lost after click')
    def verify(self, group, post, message):
        return 'https://vk.ru/photo-42_123'


def test_timeout_after_submit_reconciles_without_second_click(tmp_path, monkeypatch):
    monkeypatch.setattr(vk_browser, 'Browser', FakeBrowser)
    FakeBrowser.clicks, FakeBrowser.existing = 0, None
    args = {'group_id': 42, 'message': 'text', 'article_url': 'https://teletype.in/test',
            'guid': 'article', 'image': b'jpeg'}
    with pytest.raises(VkBrowserError, match='connection lost'):
        VkBrowserPublisher('http://browser', tmp_path).publish_sync(**args)
    with pytest.raises(VkBrowserError, match='Повторная отправка заблокирована'):
        VkBrowserPublisher('http://browser', tmp_path).publish_sync(**args)
    assert FakeBrowser.clicks == 1
    FakeBrowser.existing = {'id': '-42_7', 'text': 'text'}
    assert VkBrowserPublisher('http://browser', tmp_path).publish_sync(**args) == 7
    FakeBrowser.existing = None
    assert VkBrowserPublisher('http://browser', tmp_path).publish_sync(**args) == 7
    assert FakeBrowser.clicks == 1


@pytest.mark.parametrize('failure_stage', ['editor', 'cover'])
def test_transient_failure_reopens_editor_and_keeps_cover(tmp_path, monkeypatch, failure_stage):
    class RecoveringBrowser(FakeBrowser):
        clicks, preparations = 0, []
        existing, fail_click = None, False
        failed = False
        navigations: ClassVar[list] = []
        def navigate(self, url):
            self.navigations.append(url)
        def wait(self, callback, label, timeout=45):
            if failure_stage == 'editor' and label == 'найти редактор сообщества' and not self.failed:
                type(self).failed = True
                raise vk_browser.VkBrowserRetryableError('editor timeout')
            return super().wait(callback, label, timeout)
        def prepare(self, text, cover):
            self.preparations.append((text, cover))
            if failure_stage == 'cover' and not self.failed:
                type(self).failed = True
                raise vk_browser.VkBrowserRetryableError('cover timeout')
        def click(self, button):
            super().click(button)
            type(self).existing = {'id': '-42_8', 'text': 'full text'}
    monkeypatch.setattr(vk_browser, 'Browser', RecoveringBrowser)
    monkeypatch.setattr(vk_browser.time, 'sleep', lambda seconds: None)
    p = VkBrowserPublisher('http://browser', tmp_path)
    assert p.publish_sync(group_id=42, message='full text', image=b'cover jpeg',
                          article_url='https://teletype.in/test', guid='retry') == 8
    assert 'about:blank' in RecoveringBrowser.navigations
    assert RecoveringBrowser.preparations == [('full text', b'cover jpeg')] * (
        2 if failure_stage == 'cover' else 1)
    assert RecoveringBrowser.clicks == 1
    with p.journal.connect() as db:
        assert dict(db.execute('SELECT * FROM publications').fetchone())['state'] == 'published'


def test_repeated_cover_timeout_returns_to_queue_without_any_submission(tmp_path, monkeypatch):
    class UnavailableBrowser(FakeBrowser):
        clicks, preparations = 0, 0
        existing = None
        def prepare(self, *args):
            type(self).preparations += 1
            raise vk_browser.VkBrowserRetryableError('cover timeout')
    monkeypatch.setattr(vk_browser, 'Browser', UnavailableBrowser)
    monkeypatch.setattr(vk_browser.time, 'sleep', lambda seconds: None)
    p = VkBrowserPublisher('http://browser', tmp_path)
    with pytest.raises(vk_browser.VkBrowserRetryableError):
        p.publish_sync(group_id=42, message='text', image=b'jpeg',
                       article_url='https://teletype.in/test', guid='retry')
    assert UnavailableBrowser.preparations == 2
    assert UnavailableBrowser.clicks == 0
    with p.journal.connect() as db:
        assert dict(db.execute('SELECT * FROM publications').fetchone())['state'] == 'ready'


def test_transport_failure_after_click_never_repeats_send(tmp_path, monkeypatch):
    import httpx

    class LostResponseBrowser(FakeBrowser):
        clicks = 0
        existing = None
        def click(self, button):
            type(self).clicks += 1
            raise httpx.ReadTimeout('driver connection lost')
    monkeypatch.setattr(vk_browser, 'Browser', LostResponseBrowser)
    args = {'group_id': 42, 'message': 'text', 'image': b'jpeg',
            'article_url': 'https://teletype.in/test', 'guid': 'retry'}
    with pytest.raises(httpx.ReadTimeout):
        VkBrowserPublisher('http://browser', tmp_path).publish_sync(**args)
    # Simulate process restart while VK has not yet rendered the accepted post.
    with pytest.raises(vk_browser.VkBrowserRetryableError, match='Повторная отправка'):
        VkBrowserPublisher('http://browser', tmp_path).publish_sync(**args)
    LostResponseBrowser.existing = {'id': '-42_9', 'text': 'text'}
    assert VkBrowserPublisher('http://browser', tmp_path).publish_sync(**args) == 9
    assert LostResponseBrowser.clicks == 1


@pytest.mark.parametrize('photos', [[], ['/photo42_99'], ['/photo-43_99'],
                                  ['/doc-42_99'], ['/photo-42_99?invalid=1']])
def test_permalink_verification_rejects_missing_or_wrong_attachment(tmp_path, photos):
    b = Browser('http://unused', tmp_path)
    b.navigate = lambda url: None
    b.matching = lambda group, message: {'id': '-42_7', 'photos': photos}
    def wait(callback, label, timeout=0):
        result = callback()
        if not result:
            raise VkBrowserError('no photo')
        return result
    b.wait = wait
    try:
        with pytest.raises(VkBrowserError, match='no photo'):
            b.verify(42, 7, 'text')
    finally:
        b.http.close()


@pytest.mark.parametrize("state", ["ready", "preparing", "submitting", "published"])
def test_signature_upgrade_only_rewrites_jobs_that_have_not_been_prepared(tmp_path, state):
    journal = PublicationJournal(tmp_path / "journal.sqlite3")
    journal.reserve("job", "original")
    if state != "ready":
        journal.preparing("job")
    if state in {"submitting", "published"}:
        journal.submitting("job", prior_post_id=4)
    if state == "published":
        journal.confirmed("job", 5, "https://vk.ru/photo-1_2")
    record, text = journal.reserve_message("job", "updated", ("original",), str)
    assert record["state"] == state
    assert text == ("updated" if state == "ready" else "original")
    if state in {"submitting", "published"}:
        assert record["prior_post_id"] == 4
