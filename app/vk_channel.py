"""Teletype delivery through the visible VK Messenger channel composer."""
from __future__ import annotations

import asyncio
import hashlib

import httpx

from app.models import GeneratedPost
from app.vk import (
    VK_CHANNEL_INVITE,
    VK_SERVICE_HOST,
    VkApiError,
    VkRetryableError,
    http_retry_after,
    previous_vk_messages,
    render_vk_crosspost,
    vk_signature,
)
from app.vk_browser import (
    READ_POST_TEXT,
    Browser,
    VkBrowserError,
    VkBrowserPublisher,
    VkBrowserRetryableError,
    normalized,
    post_text_matches,
)
from app.vk_media import TeletypeCoverService, VkMediaError

# The floating chats on the same page have their own composers and send buttons.
CHANNEL = '[data-testid="vkme_channel_posts_history"]'
COMPOSER = CHANNEL + ' .ChannelComposer'

# Some VK web versions expose the preview destination only as the link prop
# of the rendered card. Never infer an orphan attachment's URL from its title.
READ_PREVIEW_URL = """
    const previewURL = card => {
        const label = card.querySelector('.ComposerAttachCard__main');
        if (label?.innerText.trim() !== 'Ссылка') return null;
        const anchor = card.querySelector('a[href]');
        if (anchor) {
            const u = new URL(anchor.href);
            return u.pathname === '/away.php' ? u.searchParams.get('to') : u.href;
        }
        const key = Object.keys(label).find(k => k.startsWith('__reactFiber$'));
        let node = label[key];
        for (let depth = 0; node && depth < 10; depth++, node = node.return) {
            if (node.stateNode === card) break;
            const link = node.memoizedProps?.link;
            if (typeof link?.url === 'string') return link.url;
        }
        return null;
    };
"""


def channel_fingerprint(url: str, message: str) -> str:
    return hashlib.sha256(f"{url}\n{message}".encode()).hexdigest()


class ChannelBrowser(Browser):
    def open_channel(self, url: str) -> None:
        self.navigate(url)
        self.wait(lambda: self.execute(
            "return location.origin + location.pathname === arguments[0] && "
            "!!document.querySelector(arguments[1])", url, COMPOSER,
        ), "открыть редактор указанного канала VK", timeout=75)

    def composer_state(self, url: str) -> dict:
        state = self.execute("""
            if (location.origin + location.pathname !== arguments[0]) return null;
            const c = document.querySelector(arguments[1]);
            const editor = c?.querySelector('[contenteditable=true].ChannelComposer__input');
            if (!editor) return null;
            const items = c.querySelectorAll('.ComposerAttaches__item');
            const photos = [...items].filter(e => e.querySelector('.ComposerAttachPhoto'));
            const img = photos[0]?.querySelector('.ComposerAttachPreview__img');
            const links = [...items].filter(e =>
                e.querySelector('.ComposerAttachCard__main')?.innerText.trim() === 'Ссылка');
            const send = c.querySelector('button.ChannelComposer__button--submitActive');
            return {editor, text:editor.innerText, count:items.length,
                file:c.querySelector('input.ChannelComposer__fileInput[type=file]'),
                photos:photos.length, links:links.length,
                photo:img && img.src.startsWith('https://') &&
                    !photos[0].querySelector('[role=progressbar],[aria-busy=true]'),
                send:send && !send.disabled && send.getClientRects().length ? send : null};
        """, url, COMPOSER)
        if not state:
            raise VkBrowserRetryableError("Исчез редактор выбранного канала VK")
        return state

    def clear_footer_preview(self, url: str) -> bool:
        removed = self.execute(READ_PREVIEW_URL + """
            const [url, selector, invite, host] = arguments;
            if (location.origin + location.pathname !== url) return false;
            const c = document.querySelector(selector);
            const editor = c?.querySelector('[contenteditable=true].ChannelComposer__input');
            if (!editor || editor.innerText.trim() ||
                c.closest('[data-testid=vkme_channel_posts_history]').querySelector('.ComposerOverMessage'))
                return false;
            const items = c.querySelectorAll('.ComposerAttaches__item');
            if (items.length !== 1 || items[0].querySelector('.ComposerAttachPhoto')) return false;
            const dest = previewURL(items[0]);
            const allowed = [invite, 'https://' + host, 'http://' + host];
            if (!dest || !allowed.some(link => dest === link || dest === link + '/')) return false;
            const remove = items[0].querySelector('[data-testid=vkme_composer_attach_remove]');
            if (!remove || remove.disabled) return false;
            remove.click();
            return true;
        """, url, COMPOSER, VK_CHANNEL_INVITE, VK_SERVICE_HOST)
        if removed:
            self.wait(lambda: self.composer_state(url)["count"] == 0,
                      "дождаться удаления карточки подписи")
        return bool(removed)

    def clear_published_copy(self, url: str, text: str, post_id: int, photo_url: str) -> bool:
        # VK can restore the last sent text and upload when the history is reopened.
        # The draft photo uses the uploader's ID, but both copies show the same CDN asset.
        selector = f'{CHANNEL} .PostsList__item[data-itemkey="{post_id}"]'
        rendered = self.execute(READ_POST_TEXT + """
            return readPostText(document.querySelector(arguments[0] + ' .PostText'));
        """, selector)
        if not rendered or not post_text_matches(rendered, text):
            return False
        clear_copy = READ_POST_TEXT + READ_PREVIEW_URL + r"""
            const [url, selector, composer, text, published, photo] = arguments;
            if (location.origin + location.pathname !== url) return false;
            const c = document.querySelector(composer), row = document.querySelector(selector);
            const editor = c?.querySelector('[contenteditable=true].ChannelComposer__input');
            if (!editor || editor.innerText !== text || !row ||
                c.closest('[data-testid=vkme_channel_posts_history]').querySelector('.ComposerOverMessage') ||
                readPostText(row.querySelector('.PostText')) !== published) return false;
            const items = [...c.querySelectorAll('.ComposerAttaches__item')];
            const photos = items.filter(item => item.querySelector('.ComposerAttachPhoto'));
            const pictures = row.querySelectorAll('a.AttachPhotos__link');
            if (photos.length !== 1 || pictures.length !== 1 || items.length > 2) return false;
            const ref = new URL(pictures[0].href).searchParams.get('z')?.split('/')[0];
            if ('https://vk.ru/' + ref !== photo) return false;
            const asset = img => {
                if (!img?.src) return null;
                const u = new URL(img.src);
                if (u.protocol !== 'https:' || !/\.(vkuserphoto\.ru|userapi\.com)$/.test(u.hostname) ||
                    !/^\/s\/v\d+\/.+\.(jpg|jpeg|png|webp)$/i.test(u.pathname)) return null;
                return u.pathname;
            };
            const uploaded = asset(photos[0].querySelector('.ComposerAttachPhoto img.ComposerAttachPreview__img'));
            const saved = asset(pictures[0].querySelector('img[data-testid=vkme_photo_attachment]'));
            const removeSelector = '[data-testid=vkme_composer_attach_remove]';
            const remove = photos[0].querySelector(removeSelector);
            if (!uploaded || uploaded !== saved || !remove) return false;
            const card = items.find(item => item !== photos[0]);
            if (card) {
                if (card.querySelector('.ComposerAttachCard__main')?.innerText.trim() !== 'Ссылка')
                    return false;
                const button = card.querySelector(removeSelector);
                if (!button || button.disabled) return false;
                // VK exposes the site's title, even when its generated preview has no anchor.
                const label = card.innerText.trim().split(/\s*\n\s*/).at(-1).trim();
                const links = [...row.querySelectorAll('.PostText a[href]')].map(a => {
                    const u = new URL(a.href);
                    return u.pathname === '/away.php' ? u.searchParams.get('to') : u.href;
                });
                const dest = previewURL(card);
                if (dest) {
                    if (!links.includes(dest)) return false;
                } else if (label !== 'IT VIBE' || !links.some(link =>
                    link && /^https?:\/\/itvibe\.ru\/?$/i.test(link))) return false;
                button.click();
                return 'preview';
            }
            remove.click();
            if (!editor.isConnected || editor.innerText !== text) return false;
            editor.focus();
            const range = document.createRange(); range.selectNodeContents(editor);
            const selection = window.getSelection();
            selection.removeAllRanges(); selection.addRange(range);
            return document.execCommand('delete');
        """
        args = (url, selector, COMPOSER, text, rendered, photo_url)
        cleared = self.execute(clear_copy, *args)
        if cleared == "preview":
            self.wait(lambda: self.composer_state(url)["links"] == 0,
                      "дождаться удаления карточки отправленного поста")
            # React can replace the nodes after removing the preview. Recheck the
            # receipt, article and photo in the new DOM before clearing the editor.
            cleared = self.execute(clear_copy, *args)
        if cleared is True:
            def empty():
                state = self.composer_state(url)
                return not normalized(state["text"]) and not state["count"]
            self.wait(empty, "дождаться освобождения редактора канала")
        return cleared is True

    def prepare_channel(self, url: str, message: str, image: bytes, *, resume: bool) -> dict:
        state = self.composer_state(url)
        text = normalized(state["text"])
        if (text or state["count"]) and not (resume and text == normalized(message)):
            raise VkBrowserRetryableError(
                "В редакторе канала есть другой черновик. Освободите поле публикации"
            )
        if not text:
            self.click(state["editor"])
            self.command("POST", f"/session/{self.sid}/goog/cdp/execute",
                         {"cmd": "Input.insertText", "params": {"text": message}})
        state = self.composer_state(url)
        if normalized(state["text"]) != normalized(message):
            raise VkBrowserError("Текст в редакторе канала отличается от статьи")
        if state["count"] != state["photos"] + state["links"] or state["photos"] > 1:
            raise VkBrowserError("Проверьте вложения в черновике канала VK")
        if not state["photos"]:
            if not state["file"]:
                raise VkBrowserError("В редакторе канала отсутствует загрузка фото")
            self.upload(state["file"], image)

        def ready():
            current = self.composer_state(url)
            if normalized(current["text"]) != normalized(message):
                raise VkBrowserError("Текст изменился перед отправкой в канал")
            # VK can add a native link card alongside the uploaded photograph.
            if (current["photos"] == 1 and current["photo"]
                    and current["count"] == 1 + current["links"]):
                return current["send"]
            return None

        return self.wait(ready, "подготовить текст и обложку для канала VK", timeout=90)

    def latest_post_id(self, url: str) -> int:
        def history():
            return self.execute("""
                if (location.origin + location.pathname !== arguments[0]) return null;
                const root = document.querySelector(arguments[1]);
                if (!root) return null;
                const ids = [...root.querySelectorAll('.PostsList__item[data-itemkey]')]
                    .filter(e => e.querySelector('[data-testid=vkme_channel_post]'))
                    .map(e => Number(e.dataset.itemkey)).filter(id => id > 0);
                if (ids.length) return {id:Math.max(...ids)};
                return root.querySelector('.ChannelEmpty__Button') ? {id:0} : null;
            """, url, CHANNEL)
        return self.wait(history, "прочитать историю перед отправкой")["id"]

    def record(self, url: str, message: str, article_url: str, post_id: int | None,
               *, after: int = 0):
        new_signature = message.endswith(vk_signature(channel=True))
        records = self.execute(READ_POST_TEXT + r"""
            if (location.origin + location.pathname !== arguments[0]) return [];
            const root = document.querySelector(arguments[1]);
            return [...(root?.querySelectorAll('.PostsList__item[data-itemkey]') || [])]
                .map(e => {
                    const t = e.querySelector('.PostText');
                    if (!t) return null;
                    const links = [...t.querySelectorAll('a[href]')].map(a=>{
                        const u = new URL(a.href);
                        return u.pathname === '/away.php' ? u.searchParams.get('to') : a.href;
                    });
                    if (!links.includes(arguments[2])) return null;
                    if (arguments[3] && !links.some(link => {
                        const u = new URL(link);
                        return ['http:', 'https:'].includes(u.protocol) &&
                            u.host === arguments[3] && u.pathname === '/' && !u.search && !u.hash;
                    })) return null;
                    const pics = [...e.querySelectorAll('a.AttachPhotos__link')].map(a => {
                        const img = a.querySelector('img[data-testid=vkme_photo_attachment]');
                        const ref = new URL(a.href).searchParams.get('z')?.split('/')[0];
                        return img && /^photo-?\d+_\d+$/.test(ref || '') ? ref : null;
                    }).filter(Boolean);
                    return {id:e.dataset.itemkey, text:readPostText(t), pics};
                }).filter(Boolean);
        """, url, CHANNEL, VK_CHANNEL_INVITE if new_signature else article_url,
            VK_SERVICE_HOST if new_signature else None)
        matches = [r for r in records if r["id"].isdigit() and int(r["id"]) > after
                   and (post_id is None or int(r["id"]) == post_id)
                   and post_text_matches(r["text"], message)]
        if len(matches) > 1:
            raise VkBrowserError("В канале уже несколько записей с этой статьёй")
        return matches[0] if matches else None


class VkChannelPublisher:
    def __init__(self, channel_id: int, browser: VkBrowserPublisher, covers: TeletypeCoverService):
        if channel_id >= 0:
            raise ValueError("Нужен отрицательный ID канала VK Мессенджера")
        self.channel_id = channel_id
        self.url = f"https://vk.ru/im/channels/{channel_id}"
        self.browser = browser
        self.covers = covers

    async def publish_article(self, *, post: GeneratedPost, article_url: str, guid: str) -> int:
        message = render_vk_crosspost(post, channel=True)

        def digest(text: str) -> str:
            return channel_fingerprint(self.url, text)
        try:
            row, message = self.browser.journal.reserve_message(
                guid, message, previous_vk_messages(message, article_url, channel=True), digest,
            )
            fingerprint = row["fingerprint"]
            if row["state"] == "published":
                return int(row["post_id"])
            image = await self.covers.prepare(article_url) if row["state"] in {"ready", "preparing"} else None
            return await asyncio.to_thread(self._publish, message, article_url, guid,
                                           fingerprint, image)
        except (VkBrowserRetryableError, httpx.TransportError) as error:
            raise VkRetryableError(str(error)) from error
        except httpx.HTTPStatusError as error:
            if error.response.status_code in {408, 425, 429} or error.response.status_code >= 500:
                raise VkRetryableError(str(error), retry_after=http_retry_after(error)) from error
            raise VkApiError(str(error)) from error
        except (VkBrowserError, VkMediaError) as error:
            raise VkApiError(str(error)) from error

    def _publish(self, message: str, article_url: str, guid: str, fingerprint: str,
                 image: bytes | None) -> int:
        journal = self.browser.journal
        with self.browser.lock_browser():
            row = journal.reserve(guid, fingerprint)
            if row["state"] == "published":
                return int(row["post_id"])
            browser = ChannelBrowser(self.browser.endpoint, self.browser.state_dir)
            try:
                browser.connect()
                browser.open_channel(self.url)

                after = row["prior_post_id"] or 0
                if row["state"] in {"ready", "preparing"}:
                    if not image:
                        raise VkBrowserError("Для публикации в канал нужна обложка Teletype")
                    resume = row["state"] == "preparing"
                    current = browser.composer_state(self.url)
                    if (not normalized(current["text"]) and current["count"] == 1
                            and current["links"] == 1):
                        if not browser.clear_footer_preview(self.url):
                            raise VkBrowserRetryableError("В редакторе канала есть незавершённый черновик")
                        current = browser.composer_state(self.url)
                    if not resume:
                        if normalized(current["text"]) or current["count"]:
                            sent = journal.confirmed_by_fingerprint(
                                channel_fingerprint(self.url, current["text"])
                            )
                            if not sent or not browser.clear_published_copy(
                                self.url, current["text"], sent["post_id"], sent["photo_url"]
                            ):
                                raise VkBrowserRetryableError("В редакторе канала есть незавершённый черновик")
                        journal.preparing(guid)
                    button = browser.prepare_channel(self.url, message, image, resume=resume)
                    # The standard footer no longer contains an article-specific URL.
                    after = browser.latest_post_id(self.url)
                    journal.submitting(guid, prior_post_id=after)
                    browser.click(button)
                record = browser.wait(
                    lambda: browser.record(self.url, message, article_url, row["post_id"], after=after),
                    "найти отправленную статью в канале", timeout=65,
                )
                post_id = int(record["id"])
                journal.candidate(guid, post_id)
                browser.open_channel(self.url)

                def verified_photo():
                    record = browser.record(self.url, message, article_url, post_id)
                    if record and len(record["pics"]) == 1:
                        return "https://vk.ru/" + record["pics"][0]
                    return None

                photo = browser.wait(verified_photo, "проверить запись канала и её фотографию")
                journal.confirmed(guid, post_id, photo)
                return post_id
            finally:
                browser.http.close()
