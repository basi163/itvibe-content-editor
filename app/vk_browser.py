"""Publish through VK's visible editor; confirm the persisted post, not a button click.

The authenticated browser is a separate container. No VK user tokens/cookies are
exported. A durable submission gate prevents a retry from clicking Publish twice.
"""
from __future__ import annotations

import asyncio
import base64
import fcntl
import hashlib
import io
import json
import logging
import re
import sqlite3
import time
import zipfile
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

import httpx

from app.vk import previous_vk_messages

ELEMENT = "element-6066-11e4-a52e-4f735466cecf"
EDITOR = '[contenteditable=true][role=textbox][aria-label="Напишите что-нибудь..."]'
POSTS = 'div[data-spa-post-legacy-selector="1"][data-post-id][data-post-nesting-lvl="0"]'
READ_POST_TEXT = """
    const readPostText = t => {
        if (!t) return '';
        const copy = t.cloneNode(true);
        for (const c of copy.querySelectorAll('button,[role=button]')) {
            // VK Messenger renders hashtags in the article text as interactive spans.
            if (!c.classList.contains('PostText__hashtag')) c.remove();
        }
        for (const i of copy.querySelectorAll('img[alt]'))
            i.replaceWith(document.createTextNode(i.alt));
        for (const br of copy.querySelectorAll('br'))
            br.replaceWith(document.createTextNode('\\n'));
        for (const a of copy.querySelectorAll('a')) {
            const u = new URL(a.getAttribute('href'), location.origin);
            if (u.pathname === '/away.php' && u.searchParams.has('to'))
                a.textContent = u.searchParams.get('to');
        }
        return copy.textContent || '';
    };
"""


class VkBrowserError(RuntimeError):
    pass


class VkBrowserRetryableError(VkBrowserError):
    """A page/transport failure; retry through the durable submission gate."""


class VkTabCrashedError(VkBrowserRetryableError):
    """The renderer stopped responding and the browser session must be replaced."""


def normalized(value: str) -> str:
    return " ".join(value.split())


def post_text_matches(actual: str, expected: str) -> bool:
    actual, expected = normalized(actual), normalized(expected)
    if actual == expected:
        return True
    # VK adds a protocol to bare domains and hides protocols in published link
    # labels. readPostText restores the destination; allow its protocol to have
    # been absent in the source, but never accept a different explicit protocol,
    # destination, or any missing/changed words.
    parts, offset = [], 0
    for match in re.finditer(r"(?<![\w:/])https?://(?=[\w-]+(?:\.[\w-]+)+)", actual):
        parts.extend([re.escape(actual[offset:match.start()]),
                      f"(?:{re.escape(match.group())})?"])
        offset = match.end()
    parts.append(re.escape(actual[offset:]))
    return re.fullmatch("".join(parts), expected) is not None


class PublicationJournal:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS publications (
                guid TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                state TEXT NOT NULL, post_id INTEGER, photo_url TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS channel_submission_history (
                guid TEXT PRIMARY KEY, prior_post_id INTEGER NOT NULL)""")
        path.chmod(0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def reserve(self, guid: str, fingerprint: str, *, previous: tuple[str, ...] = ()) -> dict:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO publications (guid, fingerprint, state) VALUES (?,?,'ready')",
                       (guid, fingerprint))
            row = dict(db.execute(
                "SELECT p.*, h.prior_post_id FROM publications p "
                "LEFT JOIN channel_submission_history h USING(guid) WHERE p.guid=?", (guid,),
            ).fetchone())
            if row["fingerprint"] != fingerprint:
                if row["fingerprint"] not in previous:
                    raise VkBrowserError("Содержимое ранее отправленной публикации изменилось")
                if row["state"] == "ready" and row["post_id"] is None:
                    db.execute("UPDATE publications SET fingerprint=? WHERE guid=?", (fingerprint, guid))
                    row["fingerprint"] = fingerprint
            return row

    def reserve_message(self, guid: str, message: str, older: tuple[str, ...],
                        digest: Callable[[str], str]) -> tuple[dict, str]:
        previous = {digest(text): text for text in older}
        row = self.reserve(guid, digest(message), previous=tuple(previous))
        return row, previous.get(row["fingerprint"], message)

    def preparing(self, guid: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE publications SET state='preparing' WHERE guid=? AND state='ready'",
                       (guid,))

    def submitting(self, guid: str, *, prior_post_id: int | None = None) -> None:
        with self.connect() as db:
            changed = db.execute("UPDATE publications SET state='submitting' "
                                 "WHERE guid=? AND state IN ('ready','preparing')", (guid,)).rowcount
            if changed != 1:
                raise VkBrowserError("Отправка уже выполнялась; требуется проверка записи")

            if prior_post_id is not None:
                db.execute("INSERT INTO channel_submission_history VALUES (?,?)", (guid, prior_post_id))

    def candidate(self, guid: str, post_id: int) -> None:
        with self.connect() as db:
            db.execute("UPDATE publications SET post_id=? WHERE guid=?", (post_id, guid))

    def confirmed(self, guid: str, post_id: int, photo_url: str) -> None:
        if post_id <= 0 or not re.fullmatch(r"https://vk\.ru/photo-?\d+_\d+", photo_url):
            raise VkBrowserError("Нет подтверждённой фотографии в записи VK")
        with self.connect() as db:
            db.execute("UPDATE publications SET state='published',post_id=?,photo_url=? "
                       "WHERE guid=?", (post_id, photo_url, guid))

    def confirmed_by_fingerprint(self, fingerprint: str) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT post_id, photo_url FROM publications WHERE fingerprint=? "
                "AND state='published' ORDER BY post_id DESC LIMIT 1", (fingerprint,),
            ).fetchone()
            return dict(row) if row else None


class Browser:
    def __init__(self, endpoint: str, state_dir: Path):
        self.http = httpx.Client(base_url=endpoint.rstrip('/'), timeout=90, trust_env=False)
        self.state_file = state_dir / "session.json"
        self.sid = ""

    def command(self, method: str, path: str, payload=None):
        response = self.http.request(method, path, json=payload)
        try:
            value = response.json().get("value")
        except ValueError:
            raise VkBrowserError("Браузер VK вернул некорректный ответ") from None
        if response.is_error or (isinstance(value, dict) and "error" in value):
            # Driver error messages may contain private page data; never log them.
            code = value.get("error", "unknown") if isinstance(value, dict) else "unknown"
            if code == "tab crashed":
                raise VkTabCrashedError("Браузер VK: tab crashed")
            error_type = (VkBrowserRetryableError if code in {
                "timeout", "script timeout", "stale element reference", "invalid session id",
                "element click intercepted", "element not interactable",
            } else VkBrowserError)
            raise error_type(f"Браузер VK: {code}")
        return value

    def connect(self):
        if self.state_file.exists():
            self.sid = json.loads(self.state_file.read_text())["id"]
            try:
                self.command("GET", f"/session/{self.sid}/title")
                return
            except VkTabCrashedError:
                # Chrome keeps the failed session registered in Selenium's only slot.
                try:
                    self.command("DELETE", f"/session/{self.sid}")
                except VkBrowserError as error:
                    if "invalid session id" not in str(error):
                        raise
            except VkBrowserError as error:
                if "invalid session id" not in str(error):
                    raise
        result = self.command("POST", "/session", {"capabilities": {"alwaysMatch": {
            "browserName": "chrome", "pageLoadStrategy": "eager",
            "goog:chromeOptions": {"args": [
                "--user-data-dir=/home/seluser/vk-profile", "--profile-directory=Default",
                "--lang=ru-RU", "--window-size=1440,1000", "--disable-notifications",
                "--no-first-run", "--no-default-browser-check",
            ]},
        }}})
        self.sid = result["sessionId"]
        temporary = self.state_file.with_suffix('.tmp')
        temporary.write_text(json.dumps({"id": self.sid}))
        temporary.chmod(0o600)
        temporary.replace(self.state_file)

    def execute(self, script: str, *args):
        return self.command("POST", f"/session/{self.sid}/execute/sync",
                            {"script": script, "args": list(args)})

    def navigate(self, url: str):
        self.command("POST", f"/session/{self.sid}/url", {"url": url})

    def wait(self, callback, label: str, timeout: float = 45):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = callback()
            if value:
                return value
            time.sleep(0.5)
        raise VkBrowserRetryableError(f"VK: не удалось {label} за отведённое время")

    def button(self, text: str, *, dialog=False):
        return self.execute(r"""
            const selector = arguments[1] ? '[role=dialog] button,[role=dialog] [role=button]'
                                          : 'button,[role=button]';
            const found = Array.from(document.querySelectorAll(selector)).filter(e =>
                e.getClientRects().length &&
                e.innerText.replace(/\s+/g, ' ').trim() === arguments[0] &&
                !e.disabled && e.getAttribute('aria-disabled') !== 'true');
            return found.length === 1 ? found[0] : null;
        """, text, dialog)

    def click(self, element):
        self.command("POST", f"/session/{self.sid}/element/{element[ELEMENT]}/click", {})

    def click_button(self, text: str, *, dialog=False):
        self.click(self.wait(lambda: self.button(text, dialog=dialog), f"найти «{text}»"))

    def editor_state(self):
        return self.execute("""
            const e = document.querySelector(arguments[0]);
            if (!e) return null;
            const copy = e.cloneNode(true);
            for (const i of copy.querySelectorAll('img[alt]'))
                i.replaceWith(document.createTextNode(i.alt));
            for (const br of copy.querySelectorAll('br'))
                br.replaceWith(document.createTextNode('\\n'));
            const d = e.closest('[role=dialog]');
            return {text:copy.textContent || '', has_media:
                Array.from(d.querySelectorAll('img')).some(i => i.naturalWidth > 100) ||
                Array.from(d.querySelectorAll('button,[role=button]'))
                    .some(b => b.innerText.trim() === 'Удалить')};
        """, EDITOR)

    def open_empty_editor(self):
        self.click_button("Создать")
        self.click_button("Пост")
        state = self.wait(self.editor_state, "открыть редактор поста")
        if normalized(state['text']) or state['has_media']:
            # VK restores an unsent composer across navigation and browser restarts.
            # Discard the whole bot draft, including its cover, instead of appending
            # to it or clearing only the text. This browser is dedicated to the bot.
            self.click_button('Закрыть', dialog=True)
            self.click_button('Выйти без сохранения', dialog=True)
            self.wait(lambda: self.editor_state() is None, "закрыть старый черновик")
            self.click_button("Создать")
            self.click_button("Пост")
            state = self.wait(self.editor_state, "открыть пустой редактор")
        if normalized(state['text']) or state['has_media']:
            raise VkBrowserError("Не удалось очистить старый черновик VK; отправка остановлена")
        return self.execute("return document.querySelector(arguments[0])", EDITOR)

    def records(self):
        return self.execute(READ_POST_TEXT + """
            return Array.from(document.querySelectorAll(arguments[0])).map(p => {
                const t = p.querySelector('span[data-post-id] [data-vkit-show-more-text]');
                return {id:p.getAttribute('data-post-id'), text:readPostText(t),
                    photos:Array.from(p.querySelectorAll('a[aria-label="Фотография"]'))
                        .filter(a => {const i=a.querySelector('img[data-vkit-primary-attachment-image]');
                            return i && i.complete && i.naturalWidth > 100;})
                        .map(a=>a.getAttribute('href'))};
            });
        """, POSTS)

    def preview_state(self):
        return self.execute(READ_POST_TEXT + """
            const dialogs = [...document.querySelectorAll('[role=dialog]')]
                .filter(d => d.getClientRects().length &&
                    d.querySelector('[data-vkit-show-more-text]'));
            if (dialogs.length !== 1) return null;
            const d = dialogs[0];
            return {text:readPostText(d.querySelector('[data-vkit-show-more-text]')),
                has_media:[...d.querySelectorAll('img')].some(i =>
                    i.complete && i.naturalWidth > 100)};
        """)

    def ensure_preview(self, message: str):
        def ready():
            state = self.preview_state()
            return state and post_text_matches(state['text'], message) and state['has_media']
        # The dialog can appear before its text/image finishes rendering.
        self.wait(ready, 'дождаться полного текста и обложки в предпросмотре VK')

    def matching(self, group_id: int, message: str):
        found = [r for r in self.records()
                 if re.fullmatch(fr"-{group_id}_\d+", r["id"])
                 and post_text_matches(r["text"], message)]
        if len(found) > 1:
            raise VkBrowserError("Найдено несколько одинаковых записей; нужна ручная проверка")
        return found[0] if found else None

    def verify(self, group_id: int, post_id: int, message: str) -> str:
        # Navigate from scratch even when the just-created feed card looks correct.
        self.navigate(f"https://vk.ru/wall-{group_id}_{post_id}")
        record = self.wait(lambda: self.matching(group_id, message), "проверить текст записи")
        if record["id"] != f"-{group_id}_{post_id}":
            raise VkBrowserError("VK открыл другую запись")
        def photo():
            r = self.matching(group_id, message)
            return next((p for p in (r or {}).get('photos', [])
                         if re.fullmatch(fr"/photo-{group_id}_\d+", p)), None)
        return "https://vk.ru" + self.wait(photo, "подтвердить фото в опубликованной записи")

    def upload(self, file, image: bytes) -> None:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('cover.jpg', image)
        remote = self.command("POST", f"/session/{self.sid}/se/file",
                              {"file": base64.b64encode(archive.getvalue()).decode()})
        self.command("POST", f"/session/{self.sid}/element/{file[ELEMENT]}/value",
                     {"text": remote})

    def prepare(self, message: str, image: bytes):
        editor = self.open_empty_editor()
        self.click(editor)
        # Native text insertion handles Cyrillic, emoji and multiline text together.
        self.command("POST", f"/session/{self.sid}/goog/cdp/execute",
                     {"cmd": "Input.insertText", "params": {"text": message}})
        actual = self.editor_state()['text']
        if normalized(actual) != normalized(message):
            raise VkBrowserError("Редактор VK изменил текст; публикация остановлена")
        file = self.execute("""
            const d = document.querySelector(arguments[0]).closest('[role=dialog]');
            const items = Array.from(d.querySelectorAll('input[type=file]'))
                .filter(e=>e.accept.split(',').includes('image/jpeg'));
            return items.length === 1 ? items[0] : null;
        """, EDITOR)
        if not file:
            raise VkBrowserError("Не найдено поле загрузки фото в редакторе VK")
        self.upload(file, image)
        self.wait(lambda: self.execute(r"""
            const d=document.querySelector(arguments[0])?.closest('[role=dialog]');
            return d && !d.querySelector('[role=progressbar],[aria-busy=true]') &&
                Array.from(d.querySelectorAll('img')).some(i=>i.complete &&
                    i.naturalWidth > 100 && /^https:\/\//.test(i.src) &&
                    /(^|\.)vkuserphoto\.(ru|com)$/.test(new URL(i.src).hostname));
        """, EDITOR), "дождаться загрузки обложки", timeout=90)
        if normalized(self.editor_state()['text']) != normalized(message):
            raise VkBrowserError('Текст VK изменился после загрузки обложки; отправка остановлена')
        self.click_button("Далее", dialog=True)
        self.wait(lambda: self.button("Опубликовать", dialog=True), "подготовить публикацию")
        self.ensure_preview(message)


class VkBrowserPublisher:
    def __init__(self, endpoint: str, state_dir: Path):
        self.endpoint = endpoint
        self.state_dir = state_dir
        self.journal = PublicationJournal(state_dir / 'publications.sqlite3')

    @contextmanager
    def lock_browser(self):
        with (self.state_dir / 'browser.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise VkBrowserRetryableError("Браузер VK занят другой публикацией") from None
            yield

    async def publish(self, *, group_id: int, message: str, article_url: str,
                      guid: str, image: bytes) -> int:
        return await asyncio.to_thread(self.publish_sync, group_id=group_id, message=message,
                                       article_url=article_url, guid=guid, image=image)

    def publish_sync(self, *, group_id: int, message: str, article_url: str,
                     guid: str, image: bytes) -> int:
        if group_id <= 0 or not message.strip() or not image or not guid:
            raise VkBrowserError("Недостаточно данных для публикации VK с обложкой")
        def digest(text: str) -> str:
            return hashlib.sha256(json.dumps(
                [group_id, text, article_url], ensure_ascii=False).encode()).hexdigest()

        older = previous_vk_messages(message, article_url, channel=False)
        with self.lock_browser():
            row, message = self.journal.reserve_message(guid, message, older, digest)
            fingerprint = row["fingerprint"]
            for attempt in range(2):
                row = self.journal.reserve(guid, fingerprint)
                if row['state'] == 'published':
                    return int(row['post_id'])
                browser = Browser(self.endpoint, self.state_dir)
                try:
                    browser.connect()
                    if attempt:
                        # Unload the stalled document, keeping the authenticated profile.
                        browser.navigate('about:blank')
                    return self._publish_once(browser, row, group_id=group_id,
                                              message=message, guid=guid, image=image)
                except (VkBrowserRetryableError, httpx.TransportError):
                    # After a click may have reached VK, only the queue may reconcile
                    # the persisted submission. Never clear that gate to retry a send.
                    if attempt or self.journal.reserve(guid, fingerprint)['state'] != 'ready':
                        raise
                    logging.getLogger(__name__).warning(
                        'Reloading VK editor before submission for %s', guid)
                finally:
                    browser.http.close()
                time.sleep(3)

    def _publish_once(self, browser: Browser, row: dict, *, group_id: int,
                      message: str, guid: str, image: bytes) -> int:
        if row['post_id']:
            post_id = int(row['post_id'])
        else:
            browser.navigate(f"https://vk.ru/club{group_id}")
            browser.wait(lambda: browser.records(), "загрузить записи сообщества")
            existing = browser.matching(group_id, message)
            if existing:
                post_id = int(existing['id'].split('_')[1])
            elif row['state'] != 'ready':
                raise VkBrowserRetryableError(
                    "Результат прошлой отправки VK не подтверждён. Повторная отправка "
                    "заблокирована, чтобы не создать дубль; проверка будет повторена")
            else:
                browser.wait(lambda: browser.button('Создать'), "найти редактор сообщества")
                browser.prepare(message, image)
                browser.ensure_preview(message)
                button = browser.button('Опубликовать', dialog=True)
                if not button:
                    raise VkBrowserRetryableError("Кнопка публикации VK недоступна")
                self.journal.submitting(guid)
                browser.click(button)
                record = browser.wait(lambda: browser.matching(group_id, message),
                                      "найти отправленную запись", timeout=60)
                post_id = int(record['id'].split('_')[1])
            self.journal.candidate(guid, post_id)
        photo = browser.verify(group_id, post_id, message)
        self.journal.confirmed(guid, post_id, photo)
        return post_id


if __name__ == '__main__':
    import os

    from dotenv import load_dotenv

    load_dotenv()
    state = Path(os.environ.get('DATABASE_PATH', 'data/editor.sqlite3')).parent / 'vk-browser'
    state.mkdir(parents=True, exist_ok=True)
    with (state / 'browser.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        browser = Browser(os.environ['VK_BROWSER_ENDPOINT'], state)
        try:
            browser.connect()
            group_id = int(os.environ['VK_COMMUNITY_GROUP_ID'])
            browser.navigate(f'https://vk.ru/club{group_id}')
            print('VK открыт в серверном браузере. При необходимости войдите через SSH-туннель.')
        finally:
            browser.http.close()
