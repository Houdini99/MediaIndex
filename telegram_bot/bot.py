"""Telegram → index ingest bot.

Everything a *linked* Telegram account sends — a photo, a video, or a
link to one — is indexed under that account's index user. Everything else
is dropped without being downloaded.

Two rules shape the whole module:

**Nothing untagged is indexed.** Media whose caption does not parse as a
tag list is parked (as a file_id, or a URL for a link — see pending.py)
and the sender is asked for tags. The tags arrive either as a reply to
that item or as a plain follow-up message, which tags everything the
sender has waiting.

**The gate comes first.** `_gate` runs before a file_id is parked, a
byte is downloaded, a URL is fetched, or a reply is composed, and it fails
closed — an unreachable web app pauses ingest rather than opening it.
Everything past that point reaches yt-dlp here and ffmpeg in the web
container, which runs as root.
"""
import asyncio
import html
import logging
import os
import tempfile
import types
import uuid

import aiohttp
from telegram import ReplyParameters, Update
from telegram.error import NetworkError, TelegramError
from telegram.ext import (
    ApplicationBuilder,
    BaseUpdateProcessor,
    CommandHandler,
    MessageHandler,
    filters,
)

from bots_common import (env, gofile, mega, realdebrid, resolver, retry,
                         site_logins, sniff, sources)
from bots_common.index_client import AuthError, IndexUnavailable

from . import config, download, parsing
from .index_client import IndexClient
from .pending import PendingStore

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(name)s: %(message)s',
)
# httpx logs a line per API call at INFO, which at one getUpdates every few
# seconds buries everything this bot actually says.
logging.getLogger('httpx').setLevel(logging.WARNING)

BASE_TAGS = parsing.split_tags(config.INGEST_TAGS)


class _Item:
    """One ingestible thing, normalized away from Telegram's message shapes.

    A photo, a video, an animation and a document arrive as four different
    payloads with different fields; past this class they are all the same
    values. A link is the fifth shape: it carries a `url` instead of a
    `file_id`, and — when only yt-dlp can say what the file will turn out
    to be — an empty filename and extension that the resolver fills in
    before the upload.
    """
    __slots__ = ('file_id', 'filename', 'ext', 'size', 'message_id',
                 'caption', 'url', 'key', 'site', 'retry')

    def __init__(self, file_id, filename, ext, size, message_id, caption,
                 url=None, key=None):
        self.file_id = file_id
        self.filename = filename
        self.ext = ext
        self.size = size
        self.message_id = message_id
        self.caption = caption
        self.url = url
        # The pending-store field this item parks under. Normally the
        # message it arrived on, so a reply can target it; links are keyed
        # per-URL because one message can carry several of them.
        self.key = key if key is not None else message_id
        self.site = None      # set by the resolver: 'youtube', 'tiktok', …
        # Why the last attempt failed, when trying again later could
        # work (the retry queue reads it); None otherwise.
        self.retry = None

    def as_entry(self, prompt_message_id=None, private=False):
        return {
            'file_id': self.file_id,
            'filename': self.filename,
            'ext': self.ext,
            'size': self.size,
            'message_id': self.message_id,
            'prompt_message_id': prompt_message_id,
            'private': private,
            'url': self.url,
        }

    @classmethod
    def from_entry(cls, entry):
        # .get() on file_id, url and key: a link has no file_id, and an
        # entry parked before url and key existed has neither. Such an
        # entry can outlive an upgrade: PENDING_TTL is per user and starts
        # over with every item that user parks.
        return cls(entry.get('file_id'), entry['filename'], entry['ext'],
                   entry.get('size') or 0, entry['message_id'], None,
                   url=entry.get('url'), key=entry.get('key'))


def _label(name):
    """A filename or link, safe to drop into an HTML reply.

    Every reply goes out as HTML and everything named in one is chosen by
    the sender — a document called `a&b.mp4`, a link with a query string
    (`…?v=x&t=90`). Unescaped, Telegram rejects the whole message with
    "can't parse entities" and the sender hears nothing back at all.
    """
    return f"<code>{html.escape(name or '', quote=False)}</code>"


class _ChatRef:
    """Where a retry replies: the message it retries, in the sender's
    private chat. A bot can't fetch a message again, only send to its chat
    — which, private chats being the only ones the bot reads, has the
    sender's own id."""
    __slots__ = ('_bot', 'from_user', 'message_id')

    def __init__(self, bot, user, message_id):
        self._bot = bot
        self.from_user = user
        self.message_id = message_id

    async def reply_html(self, text, **kw):
        return await self._bot.send_message(
            self.from_user.id, text, parse_mode='HTML',
            reply_parameters=ReplyParameters(
                message_id=self.message_id, allow_sending_without_reply=True),
            **kw)


class _Turn:
    """One sender's place in line: the lock their updates take turns on,
    and how many are holding it or waiting for it."""
    __slots__ = ('lock', 'users')

    def __init__(self):
        self.lock = asyncio.Lock()
        self.users = 0


def extract_item(message):
    """The ingestible file in a message, or None.

    Telegram re-encodes photos and strips their filename, so a photo gets
    a synthetic one; `PhotoSize`s are ordered smallest-first, so the last
    is the full-resolution original.
    """
    caption = message.caption or ''
    if message.photo:
        photo = message.photo[-1]
        return _Item(photo.file_id, f"telegram_{message.message_id}.jpg",
                     'jpg', photo.file_size or 0, message.message_id, caption)
    for payload in (message.video, message.animation, message.document):
        if payload is None:
            continue
        name = getattr(payload, 'file_name', None)
        ext = parsing.file_ext(name)
        if not ext:
            # No filename (or no extension in it) — fall back to the MIME
            # subtype, which is how an animation or a camera video usually
            # arrives.
            mime = (getattr(payload, 'mime_type', '') or '').lower()
            ext = mime.rsplit('/', 1)[-1] if '/' in mime else ''
            ext = {'quicktime': 'mov', 'x-matroska': 'mkv', 'x-m4v': 'm4v',
                   'jpeg': 'jpg'}.get(ext, ext)
            name = f"telegram_{message.message_id}.{ext or 'bin'}"
        return _Item(payload.file_id, name, ext, payload.file_size or 0,
                     message.message_id, caption)
    return None


class IndexBot:
    def __init__(self, index=None, store=None, downloader=None,
                 retry_queue=None):
        # `index`, `store`, `downloader` and `retry_queue` are injectable
        # so tests can drive the gate, the tag routing, the link paths and
        # the retries against doubles; production passes none of them.
        self.index = index or IndexClient(
            config.INDEX_INTERNAL_URL,
            config.INDEX_BOT_USERNAME,
            config.INDEX_BOT_APP_PASSWORD,
            auth_cooldown=config.AUTH_RETRY_SECONDS,
            lookup_ttl=config.LOOKUP_TTL)
        self.store = store or PendingStore()
        self.downloads = downloader or download.LinkDownloader(
            debrid=realdebrid.build(config.REAL_DEBRID_API_KEY,
                                    config.REAL_DEBRID_PROXY))
        # media_group_id -> {'items': [...], 'task': Task, 'message': Message}
        self._albums = {}
        # Strong references: asyncio only weakly references scheduled
        # tasks, so without these the GC can destroy an album's flush
        # mid-await and the album is silently never ingested.
        self._album_tasks = set()
        if retry_queue is None and config.INGEST_RETRY:
            retry_queue = retry.RetryQueue(
                config.REDIS_URL, config.RETRY_KEY,
                max_attempts=config.INGEST_RETRY_ATTEMPTS,
                base_delay=config.INGEST_RETRY_DELAY,
                max_delay=config.INGEST_RETRY_MAX_DELAY)
        self._retry = retry_queue or None
        self._retry_loop_task = None
        self._retry_tasks = set()
        # Taking turns and stopping (see "Turns and /stop" below).
        self._turns = {}        # user id -> _Turn
        self._running = {}      # user id -> {Task}: work in progress
        self._epochs = {}       # user id -> how many times they /stop-ped

    # ── The ingest gate ────────────────────────────────────────────────
    async def _owner_for(self, user):
        """Index username that owns this sender's uploads, or None.

        The client caches the answer briefly, "not linked" included, so a
        flood from one unlinked account costs one lookup per minute rather
        than one per message. A rejected app password is an outage here.
        """
        try:
            return await self.index.lookup_telegram_user(user.id, user.username)
        except AuthError as e:
            logging.error("gate: index auth failed; backing off %.0fs",
                          self.index.blocked(), exc_info=True)
            raise IndexUnavailable("the index rejected the bot's login") from e

    async def _gate(self, message, user):
        """The owner for this sender, or None once the reason has been
        explained. Every handler starts here.

        Both refusals leave the sender without an ingest, but they are
        different situations and must read differently: "you are not
        linked" sends someone to the settings page, and saying that during
        an index restart would send a correctly-linked user to fix
        something that is not broken.
        """
        try:
            owner = await self._owner_for(user)
        except IndexUnavailable:
            await self._reply(
                message,
                "⏳ I can't reach the index right now, so I haven't saved "
                "anything. Send it again in a few minutes.")
            return None
        if owner is None:
            await self._refuse_unlinked(message, user)
            return None
        return owner

    async def _refuse_unlinked(self, message, user):
        """Tell an unlinked sender why nothing happened — at most once an
        hour, so a stranger cannot make the bot chatty."""
        logging.info("gate: dropping message from unlinked telegram id %s (@%s)",
                     user.id, user.username or '-')
        if not await self.store.claim_notice(user.id):
            return
        await self._reply(
            message,
            f"This Telegram account is not linked to an index user, so "
            f"nothing was saved.\n\nOpen {config.INDEX_PUBLIC_URL}/settings "
            f"and put this ID in the Telegram box:\n<code>{user.id}</code>")

    @staticmethod
    async def _reply(message, text):
        """Best-effort reply, returning the sent Message or None.

        A send failure must never kill a handler: a user who blocked the
        bot mid-album would otherwise abort the rest of the album.
        """
        try:
            return await message.reply_html(text,
                                            disable_web_page_preview=True)
        except TelegramError:
            logging.warning("could not reply to message %s", message.message_id,
                            exc_info=True)
            return None

    @staticmethod
    async def _delete(message):
        """Best-effort removal of one of the bot's own messages — the
        "downloading…" notice, which has said all it has to say once the
        result arrives. Never raises: a notice that outlives its download
        is untidy, not broken."""
        if message is None:
            return
        try:
            await message.delete()
        except TelegramError:
            logging.debug("could not delete a progress notice", exc_info=True)

    # ── Media ──────────────────────────────────────────────────────────
    async def on_media(self, update, context):
        message = update.effective_message
        user = update.effective_user
        if message is None or user is None:
            return
        owner = await self._gate(message, user)
        if owner is None:
            return
        item = extract_item(message)
        if item is None:
            return
        if message.media_group_id:
            return self._buffer_album(message, item, context)
        await self._handle_batch(message, [item], item.caption, owner, context)

    def _buffer_album(self, message, item, context):
        """Collect one album, then handle it as a single batch.

        Telegram delivers an album as N separate updates sharing a
        media_group_id, and only ONE of them carries the caption — usually
        the first, but that is not guaranteed. Handling each update on its
        own would ingest one tagged photo and hold the other nine for tags
        that were already sent.

        Each arriving member restarts the timer, so the wait measures the
        gap between updates rather than capping the album's size.
        """
        gid = message.media_group_id
        album = self._albums.get(gid)
        if album is None:
            album = {'items': [], 'task': None, 'message': message,
                     'user': message.from_user}
            self._albums[gid] = album
        album['items'].append(item)
        if album['task'] is not None:
            album['task'].cancel()
        task = asyncio.create_task(self._flush_album(gid, context))
        album['task'] = task
        self._album_tasks.add(task)
        task.add_done_callback(self._album_task_done)

    def _album_task_done(self, task):
        self._album_tasks.discard(task)
        if not task.cancelled() and task.exception():
            logging.error("album: flush task crashed",
                          exc_info=task.exception())

    async def _flush_album(self, gid, context):
        await asyncio.sleep(config.ALBUM_WAIT)
        album = self._albums.pop(gid, None)
        if not album or not album['items']:
            return
        # Its own turn: the album's last update finished long ago, and a
        # big album is work /stop must be able to end.
        user_id = album['user'].id
        await self._in_turn(user_id, self._handle_album(album, context),
                            self._epoch(user_id))

    async def _handle_album(self, album, context):
        items = sorted(album['items'], key=lambda i: i.message_id)
        caption = parsing.group_caption([i.caption for i in items])
        owner = await self._gate(album['message'], album['user'])
        if owner is None:
            return
        await self._handle_batch(album['message'], items, caption, owner,
                                 context)

    async def _handle_batch(self, message, items, caption, owner, context):
        """Ingest a message's media if the caption names tags; otherwise
        park it and ask."""
        tags = parsing.parse_message_tags(caption)
        private = await self.store.get_flag(message.from_user.id, 'private')
        if tags:
            await self._ingest_all(message, [(item, private) for item in items],
                                   tags, owner, context)
            return
        if len(items) > 1:
            what, it, only = f'these {len(items)} files', 'them', 'these'
        else:
            what, it, only = 'this', 'it', 'it'
        prompt = await self._reply(
            message,
            f"🏷️ Send tags for {what} and I'll index {it} "
            f"— e.g. <code>cats,funny</code>.\n"
            f"Reply to this message to tag only {only}, "
            f"or just send a tag list to tag everything you have waiting.")
        prompt_id = prompt.message_id if prompt else None
        for item in items:
            await self.store.add(message.from_user.id, item.key,
                                 item.as_entry(prompt_id, private))

    # ── Tags arriving as their own message ─────────────────────────────
    async def on_text(self, update, context):
        message = update.effective_message
        user = update.effective_user
        if message is None or user is None:
            return
        owner = await self._gate(message, user)
        if owner is None:
            return
        # A MEGA key someone was asked for comes first: on its own it would
        # pass for a one-word tag list.
        key = mega.parse_key(message.text) if config.LINKS_ENABLED else None
        if key and await self.store.count(user.id, config.KEYLESS_KEY):
            if await self._use_key(message, key, owner, context):
                return
        # Links first: a message carrying one is never a tag list (a URL
        # disqualifies the whole string), so there is nothing to weigh up.
        urls = parsing.extract_urls(message.text) if config.LINKS_ENABLED else []
        if urls:
            await self._handle_links(message, urls, owner, context)
            return
        tags = parsing.parse_message_tags(message.text)
        if not tags:
            if await self.store.count(user.id):
                await self._reply(
                    message,
                    "That doesn't look like a tag list. Send something like "
                    "<code>cats,funny</code> — one line, comma-separated.")
            return
        # A reply targets exactly one item; a bare message drains
        # everything. Order matters: a reply is the more specific
        # intent, so it must be tested first.
        if message.reply_to_message:
            entries = await self._take_by_reply(
                user.id, message.reply_to_message.message_id)
            if entries:
                await self._ingest_entries(message, entries, tags, owner,
                                           context)
                return
            # Replying to something we aren't holding is not an error —
            # fall through and treat it as a plain tag message.
        entries = await self.store.drain(user.id)
        if not entries:
            await self._reply(message, "Nothing is waiting for tags.")
            return
        await self._ingest_entries(message, entries, tags, owner, context)

    async def _take_by_reply(self, user_id, reply_message_id):
        """The waiting entries a reply refers to, removed from the store.

        A user may reply either to their own media message or to the
        bot's "send tags" prompt, and both are natural — so both are
        accepted. The direct hit covers the common case, where an item is
        keyed by the message it arrived on; the scan covers the two that
        are not — a reply to the prompt, and a link, which is keyed
        per-URL because one message can carry several.

        The scan takes every entry it matches, not the first: one prompt
        asks about a whole photo album, every link in a message or every
        file of a Bunkr album, and says "reply to tag only these".
        """
        entry = await self.store.take(user_id, reply_message_id)
        if entry:
            return [entry]
        taken = []
        for candidate in await self.store.list(user_id):
            if reply_message_id in (candidate.get('prompt_message_id'),
                                    candidate.get('message_id')):
                entry = await self.store.take(
                    user_id, candidate.get('key') or candidate['message_id'])
                if entry:
                    taken.append(entry)
        return taken

    async def _ingest_entries(self, message, entries, tags, owner, context,
                              attempts=0):
        """_ingest_all for parked entries, each with its own private flag."""
        await self._ingest_all(
            message, [(_Item.from_entry(e), bool(e.get('private')))
                      for e in entries],
            tags, owner, context, attempts)

    # ── Links ──────────────────────────────────────────────────────────
    @staticmethod
    def _resolver_enabled():
        return config.LINKS_ENABLED and config.YTDLP_ENABLED \
            and resolver.available()

    async def _handle_links(self, message, urls, owner, context,
                            tag_text=None):
        """A message with links in it: index whatever can be downloaded
        from them, under whatever tags came alongside.

        The tag rules do not change for a link. `strip_urls` leaves the
        rest of the message as the tag candidate, so `cats,funny https://…`
        indexes straight away and a bare link is held and asked about —
        exactly as a photo is. Nothing is fetched until the tags exist:
        what is parked is the URL, never the bytes. `tag_text` stands in
        for the message's own text when the link came from an earlier
        message (a MEGA link opened with the key sent now).
        """
        if tag_text is None:
            tag_text = parsing.strip_urls(message.text)
        items, answered = await self._link_items(message, urls, tag_text)
        fetched = bool(items)
        items = await self._drop_known(message, items)
        if fetched and not items:
            return              # all of it is in the index already
        if not items:
            if set(urls) <= answered:
                return          # every link already has its own answer
            extra = ("" if self._resolver_enabled() else
                     "\n\n(The link resolver is unavailable on this "
                     "deployment, so only direct file links work.)")
            await self._reply(
                message,
                f"🚫 I can't download anything from that. Send a link to a "
                f"media file, or to a site yt-dlp supports (YouTube, TikTok, "
                f"Reddit, …).{extra}")
            return
        await self._handle_batch(message, items, tag_text, owner, context)

    async def _link_items(self, message, urls, tag_text=''):
        """The links in one message the bot can actually fetch, in the
        order they were sent, and the links already answered on the way
        (a Bunkr album or MEGA link nothing comes of, a keyless MEGA link
        whose key was asked for).

        A Bunkr album, a MEGA folder or a GoFile folder becomes one item
        per file, a MEGA file one item (see _read_albums). A MEGA link without its key is
        parked until the sender sends the key (_ask_for_key); `tag_text`
        goes with it.

        A URL that already names a media file is a plain download. Every
        other one is offered to yt-dlp's extractor list; the generic
        extractor is excluded, so only real platform pages go to yt-dlp.
        What is left gets one HEAD request, public addresses only, because
        plenty of CDNs serve a file from a URL that names none (a path
        like `…/ab/cd/<md5>` can be an mp4). When the server's
        Content-Type says media, it is a plain download too. The first
        YTDLP_MAX_PROBES of the rest are probed for a video only the
        generic extractor finds (_probe_pages), and a page with one goes
        to yt-dlp. Anything else is refused here rather than fetched blind.
        """
        urls = list(dict.fromkeys(urls))
        keyless = [url for url in urls if mega.needs_key(url)]
        for n, url in enumerate(keyless):
            await self._ask_for_key(message, url, n, tag_text)
        albums = await self._read_albums(
            message, [url for url in urls if url not in keyless])
        names = {url: parsing.media_url_info(url, config.ALLOWED_EXT)
                 for url in urls}
        # MEGA and GoFile links are settled above, one way or the other:
        # no other path could read them (yt-dlp refuses GoFile outright).
        pages = [url for url in urls if not names[url] and url not in albums
                 and not mega.is_link(url) and not gofile.is_link(url)]
        resolvable = set()
        if pages and self._resolver_enabled():
            # The first call compiles every extractor's URL regex (~2000
            # of them), which is far too slow for the event loop.
            resolvable = set(await asyncio.to_thread(
                resolver.filter_resolvable, pages))
        unclaimed = [url for url in pages if url not in resolvable]
        served = await self.downloads.sniff_links(
            unclaimed, config.ALLOWED_EXT) if unclaimed else {}
        probed, refused = set(), set()
        if self._resolver_enabled():
            probed, refused = await self._probe_pages(
                message, [url for url in unclaimed if url not in served])
        resolvable |= probed
        items = []
        for n, url in enumerate(urls):
            if url in albums:
                # Keyed per file: one album parks many items.
                items.extend(
                    _Item(None, name, parsing.file_ext(name), 0,
                          message.message_id, None, url=link,
                          key=f"{message.message_id}#{n}.{i}")
                    for i, (link, name) in enumerate(albums[url].files))
                continue
            fetch_url, name = served.get(url, (url, names[url]))
            if mega.is_link(url) or gofile.is_link(url):
                continue        # keyless (asked about) or past the cap
            if not name and url not in resolvable:
                logging.info("links: nothing ingestible behind %s", url)
                continue
            items.append(_Item(None, name or url, parsing.file_ext(name), 0,
                               message.message_id, None, url=fetch_url,
                               key=f"{message.message_id}#{n}"))
        return items, set(keyless) | refused | {
            url for url, album in albums.items() if not album.files}

    async def _probe_pages(self, message, urls):
        """(found, answered) for the first YTDLP_MAX_PROBES of `urls`,
        pages no extractor claims and no HEAD found a file behind: the
        ones holding a video only yt-dlp's generic extractor finds (a
        page's own `<video>` player), and the ones whose reason for not
        being downloadable has been told to the sender here.

        That extractor "accepts" any page, so it is never handed one to
        download on a hunch: each page is checked first, exactly as the
        Discord bot checks it — public address only, metadata only, with
        the site's stored login. A page with several videos is refused
        rather than guessed at. One with none is left for the caller's
        refusal, which is about the whole message.
        """
        urls = urls[:config.YTDLP_MAX_PROBES]
        if not urls:
            return set(), set()
        verdicts = await asyncio.gather(*(self._probe_page(url)
                                          for url in urls))
        found, answered = set(), set()
        for url, verdict in zip(urls, verdicts):
            if verdict is True:
                found.add(url)
            elif verdict:
                answered.add(url)
                await self._reply(
                    message, f"{verdict[0]} {html.escape(url, quote=False)} "
                             f"— {html.escape(verdict[1], quote=False)}.")
        return found, answered

    async def _probe_page(self, url):
        """True when `url` holds one video, None when it holds none, or
        (emoji, reason) when there is more to say than that."""
        try:
            await asyncio.to_thread(sniff.require_public, url)
        except sniff.Blocked as e:
            return '🚫', str(e)
        try:
            async with site_logins.cookies_for(
                    self.index, url, tempfile.gettempdir(),
                    config.YTDLP_COOKIES) as login:
                try:
                    meta = await asyncio.wait_for(
                        asyncio.to_thread(resolver.probe, url, login.path,
                                          config.YTDLP_POT_PROVIDER),
                        timeout=config.YTDLP_PROBE_TIMEOUT)
                except resolver.ResolveError as e:
                    # yt-dlp's own reason, which is genuinely informative.
                    return e.emoji, e.reason + login.hint(e)
        except (AuthError, IndexUnavailable):
            return '⏳', ("I can't fetch the site login from the index "
                         "right now. Send the link again in a few minutes")
        except asyncio.TimeoutError:
            logging.info("resolver: probe of %s took longer than %gs", url,
                         config.YTDLP_PROBE_TIMEOUT)
            return '❌', (f"reading the page took longer than "
                         f"{config.YTDLP_PROBE_TIMEOUT:g}s")
        except Exception:
            logging.exception("resolver: probe of %s failed", url)
            return '❌', "checking the page for a video failed"
        if meta is None:
            return None         # resolver unavailable
        if meta.is_playlist and meta.entry_count > 1:
            return '🚫', (f"that page holds {meta.entry_count} videos — "
                         f"send a link to the one you mean")
        if not meta.has_media():
            logging.info("resolver: probe of %s found no video", url)
            return None
        return True

    async def _drop_known(self, message, items):
        """`items` less the link files the index holds from an earlier
        time — known by the link they came from (bots_common/sources.py),
        before any is downloaded or asked about — and a reply saying what
        was left out. Without an answer from the index, nothing is left
        out."""
        ids = {item.key: sources.source_id(item.url) for item in items}
        wanted = [sid for sid in ids.values() if sid]
        if not wanted:
            return items
        try:
            known = await self.index.known_sources(wanted)
        except Exception as e:
            logging.warning("links: couldn't ask the index which links it "
                            "has seen: %s", e)
            return items
        skip = [item for item in items if ids[item.key] in known]
        if not skip:
            return items
        logging.info("links: %d file(s) are in the index from an earlier "
                     "time, not downloaded again", len(skip))
        if len(skip) == 1:
            dup = known[ids[skip[0].key]]
            await self._reply(
                message, f"♻️ {_label(skip[0].filename)} — not downloaded, "
                         f"{self._describe_duplicate(dup)}")
        else:
            which = ("All" if len(skip) == len(items)
                     else f"{len(skip)} of the {len(items)}")
            await self._reply(
                message, f"♻️ {which} files are already in the index from "
                         f"an earlier time — not downloaded again.")
        return [item for item in items if ids[item.key] not in known]

    async def _read_albums(self, message, urls):
        """{url: albums.Album} for the Bunkr albums, the MEGA links (with
        their key) and the GoFile links among `urls`, each read into the
        files it holds — at most TELEGRAM_ALBUM_MAX_FILES of an album's or
        folder's.

        Reading one is a request for its file list, not a download, so it
        happens before the tags are asked for — the prompt can then say
        how many files are waiting. What an album or folder leaves out is
        said here, and so is why nothing comes of a link; yt-dlp has no
        Bunkr or MEGA support and refuses GoFile, so no later path could do
        better with it. With albums turned off (0), only MEGA and GoFile
        links are read: a folder is then refused, a single MEGA file or a
        GoFile folder of one still taken.
        """
        urls = [u for u in urls if config.ALBUM_MAX_FILES or mega.is_link(u)
                or gofile.is_link(u)]
        if not urls:
            return {}
        albums = await self.downloads.read_albums(
            urls, config.ALLOWED_EXT, config.ALBUM_MAX_FILES)
        for url, album in albums.items():
            note = album.note()
            if note:
                icon = '📚' if album.files else '🚫'
                await self._reply(
                    message, f"{icon} {html.escape(url, quote=False)} — "
                             f"{html.escape(note, quote=False)}.")
        return albums

    async def _ask_for_key(self, message, url, n, tag_text):
        """MEGA encrypts everything, names included, so a link without its
        key can't even be read: park it, with the tags its message
        carried, and ask the sender for the key. The next message that is
        a key opens it (_use_key); like an untagged item, it waits
        TELEGRAM_PENDING_TTL."""
        noun = mega.parse(url).noun
        prompt = await self._reply(
            message,
            f"🔑 {html.escape(url, quote=False)} came without its key, so I "
            f"can't open the {noun}. Send me the key — the part after "
            f"<code>#</code> in the full link. If more than one link waits "
            f"for a key, reply to this message with it.")
        await self.store.add(
            message.from_user.id, f"{message.message_id}#key{n}",
            {'url': url, 'tag_text': tag_text,
             'message_id': message.message_id,
             'prompt_message_id': prompt.message_id if prompt else None},
            config.KEYLESS_KEY)
        logging.info("mega: %s from %s waits for its key",
                     mega.parse(url).shown, message.from_user.id)

    async def _use_key(self, message, key, owner, context):
        """A message that is a MEGA key, from a sender with keyless links
        waiting: open the first one it opens and handle it as if the full
        link had been sent, under the tags its own message carried. A
        reply to the link or to the bot's question picks that link.

        False when the key's length fits no waiting link, so the message
        is handled as usual; a key that fits but opens none of them is
        said to be wrong, and the links keep waiting."""
        user_id = message.from_user.id
        entries = await self.store.list(user_id, config.KEYLESS_KEY)
        fits = [e for e in entries if mega.key_fits(e.get('url', ''), key)]
        if not fits:
            return False
        if message.reply_to_message:
            replied = message.reply_to_message.message_id
            fits.sort(key=lambda e: replied not in (
                e.get('message_id'), e.get('prompt_message_id')))
        for entry in fits:
            url = mega.with_key(entry['url'], key)
            if await self.downloads.key_opens(url) is False:
                continue
            if not await self.store.take(user_id, entry['key'],
                                         config.KEYLESS_KEY):
                continue        # the same key, sent twice
            await self._handle_links(message, [url], owner, context,
                                     tag_text=entry.get('tag_text') or '')
            return True
        what = "that MEGA link" if len(fits) == 1 \
            else "any of the MEGA links waiting for one"
        await self._reply(message, f"❌ That key doesn't open {what}. Check "
                                   f"it and send it again.")
        return True

    async def _fetch_link(self, message, item, label):
        """Download what a link points at, or None once the failure has
        been reported.

        A URL that names a media file is streamed straight to disk;
        anything else goes to yt-dlp, which also decides what the file
        turns out to be — so the type check that a Telegram upload gets
        before its download happens here, after it.
        """
        notice = await self._reply(message, f"⬇️ Downloading {label} …")
        try:
            path = (await self._download_link(message, item, label)
                    if item.ext else
                    await self._resolve_link(message, item, label))
        finally:
            await self._delete(notice)
        if path is None:
            return None
        if item.ext not in config.ALLOWED_EXT:
            # yt-dlp muxes to mp4 whenever it merges two streams, but a
            # site that serves one pre-muxed format decides for itself.
            self._discard(path)
            await self._reply(
                message,
                f"🚫 {_label(item.filename)} came back as a "
                f".{item.ext or '?'} file, which the index does not take.")
            return None
        return path

    async def _download_link(self, message, item, label):
        """Stream a direct media link to a temp file."""
        cap = f"{config.LINK_MAX_BYTES / 1e6:.0f} MB"
        tmp = os.path.join(tempfile.gettempdir(),
                           f"tg-link-{uuid.uuid4().hex}.{item.ext}")
        try:
            await self.downloads.download(item.url, tmp, item.filename,
                                          config.LINK_MAX_BYTES)
        except asyncio.CancelledError:
            self._discard(tmp)      # /stop: the bytes so far are ours too
            raise
        except download.Blocked as e:
            # Not a bad link so much as a refused one — say which, since
            # the sender may simply have pasted a LAN URL by accident.
            self._discard(tmp)
            await self._reply(
                message, f"🚫 {label} — {html.escape(str(e), quote=False)}.")
            return None
        except download.TooLarge as e:
            # Discard here rather than leaving it to the caller: an
            # aborted transfer has already written bytes, and returning
            # None means the caller never learns the path.
            self._discard(tmp)
            size = f" ({e.size / 1e6:.0f} MB)" if e.size else ""
            await self._reply(
                message, f"🚫 {label}{size} is over the {cap} link limit.")
            return None
        except download.NotAFile as e:
            self._discard(tmp)
            await self._reply(
                message, f"🚫 {label} — {html.escape(str(e), quote=False)}.")
            return None
        except download.TryLater as e:
            # A host refusing for now — MEGA's free transfer quota.
            self._discard(tmp)
            item.retry = str(e)
            await self._reply(
                message, f"⏳ {label} — {html.escape(str(e), quote=False)}. "
                         f"{self._again('Send the link again later.')}")
            return None
        except aiohttp.ClientResponseError as e:
            logging.warning("links: %s returned HTTP %s", item.url, e.status)
            self._discard(tmp)
            # 5xx/429 is the site having a bad moment; a 404/410 is not
            # going to start existing later.
            if e.status >= 500 or e.status == 429:
                item.retry = f"the site answered HTTP {e.status}"
            await self._reply(
                message, f"❌ {label} — the site answered HTTP {e.status}.")
            return None
        except Exception as e:
            logging.warning("links: download of %s failed: %s",
                            item.url, type(e).__name__, exc_info=True)
            self._discard(tmp)
            if isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError)):
                item.retry = (f"network error during the download "
                              f"({type(e).__name__})")
            await self._reply(
                message,
                f"❌ {label} — the download failed ({type(e).__name__}).")
            return None
        return tmp

    async def _resolve_link(self, message, item, label):
        """Hand a platform link to yt-dlp, logged in with the index's stored
        login for its site, and name the file it produced.

        The login is fetched first, and an index that can't be asked is
        reported as itself — resolving logged out instead would turn a
        restart into a "login required" verdict.
        """
        try:
            async with site_logins.cookies_for(
                    self.index, item.url, tempfile.gettempdir(),
                    config.YTDLP_COOKIES) as login:
                return await self._run_resolver(message, item, label, login)
        except AuthError:
            logging.error("resolver: index auth failed fetching the site "
                          "login; backing off %.0fs", self.index.blocked(),
                          exc_info=True)
            item.retry = "the index rejected the bot's login"
            await self._reply(
                message, f"⏳ {label} — the index rejected my login. An "
                         f"admin needs to check the bot's app password.")
            return None
        except IndexUnavailable:
            item.retry = "couldn't reach the index for the site login"
            await self._reply(
                message, f"⏳ {label} — I can't reach the index right now. "
                         f"{self._again('Send it again in a few minutes.')}")
            return None

    async def _run_resolver(self, message, item, label, login):
        """The resolve itself (resolver.resolve_async): the downloaded
        file's path, or None once the failure has been reported."""
        res = await resolver.resolve_async(
            item.url, login, env.YtdlpSettings.from_config(config))
        if isinstance(res, resolver.Failure):
            if res.retryable:
                item.retry = res.reason
            await self._reply(
                message,
                f"{res.emoji} {label} — {html.escape(res.reason, quote=False)}.")
            return None
        item.filename = res.filename
        item.ext = parsing.file_ext(res.filename)
        item.site = res.site
        return res.path

    # ── Ingest ─────────────────────────────────────────────────────────
    async def _ingest_all(self, message, pairs, tags, owner, context,
                          attempts=0):
        """Ingest each (item, private) pair of one message under the same
        tags, then queue a retry of the ones that failed for a reason that
        may pass. Only those: what was indexed, a duplicate, or refused
        for good is not tried again. `attempts` is how many attempts at
        these items were made before this one."""
        failed = []
        for item, private in pairs:
            # Saved first: a resolved link renames itself after the file
            # yt-dlp made, and a retry has to start from the link again.
            entry = item.as_entry(private=private)
            item.retry = None
            await self._ingest(message, item, tags, owner, private, context)
            if item.retry:
                failed.append((entry, item.retry))
        if failed:
            await self._queue_retry(message, failed, tags, attempts)

    def _again(self, hint):
        """What to tell a sender whose item failed for a reason that may
        pass: that the bot tries again itself, or (retries off) `hint`."""
        return "I'll try again on my own." if self._retry else hint

    async def _queue_retry(self, message, failed, tags, attempts):
        """Queue the failed items ([(entry, reason)]) of one message for a
        later attempt, and say when — or that the bot gives up."""
        if self._retry is None:
            return
        reason = failed[0][1]
        if len(failed) > 1:
            reason += f" (+{len(failed) - 1} more)"
        user = message.from_user
        delay = await self._retry.schedule(
            user.id, message.message_id, reason, attempts,
            state={'user_id': user.id, 'username': user.username,
                   'tags': list(tags), 'items': [e for e, _ in failed]})
        what = f"{len(failed)} files" if len(failed) > 1 else "it"
        shown = html.escape(reason, quote=False)
        if delay is None:
            logging.info("retry: giving up on %d item(s) of message %s after "
                         "%d attempt(s): %s", len(failed), message.message_id,
                         attempts + 1, reason)
            await self._reply(
                message, f"❌ Giving up on {what} after {attempts + 1} "
                         f"attempt(s) — {shown}.")
            return
        logging.info("retry: %d item(s) of message %s in %.0fs (attempt %d): "
                     "%s", len(failed), message.message_id, delay,
                     attempts + 2, reason)
        await self._reply(
            message,
            f"🔁 Trying {what} again in {parsing.format_duration(delay)} "
            f"(attempt {attempts + 2}/{config.INGEST_RETRY_ATTEMPTS + 1}) — "
            f"{shown}. /stop cancels it.")

    def start_retries(self, tg_bot):
        """Start draining the retry queue (from the application's
        post_init, once there is a bot to send with)."""
        if self._retry is not None and self._retry_loop_task is None:
            self._retry_loop_task = asyncio.create_task(
                self._retry_loop(tg_bot))

    async def close_retries(self):
        """Stop draining the queue (at shutdown). Entries not yet due stay
        in Redis for the next start."""
        tasks = [t for t in [self._retry_loop_task, *self._retry_tasks] if t]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._retry_loop_task = None
        if self._retry is not None:
            await self._retry.close()

    async def _retry_loop(self, tg_bot):
        """Start the entries that have come due, each as its own task.

        Nothing is drained while the index login backs off: every entry
        would only fail the same way and spend an attempt.
        """
        while True:
            await asyncio.sleep(config.INGEST_RETRY_POLL)
            try:
                if self.index.blocked():
                    continue
                for entry in await self._retry.due():
                    task = asyncio.create_task(self._retry_one(entry, tg_bot))
                    self._retry_tasks.add(task)
                    task.add_done_callback(self._retry_tasks.discard)
            except Exception:
                logging.exception("retry: the queue loop failed")

    async def _retry_one(self, entry, tg_bot):
        """Try one claimed entry again, in its sender's turn."""
        user_id = entry.get('user_id') or entry.get('channel_id')
        if not user_id:
            return
        user = types.SimpleNamespace(id=user_id,
                                     username=entry.get('username'))
        message = _ChatRef(tg_bot, user, entry.get('message_id'))
        context = types.SimpleNamespace(bot=tg_bot)
        await self._in_turn(user_id,
                            self._retry_entry(message, entry, context),
                            self._epoch(user_id))

    async def _retry_entry(self, message, entry, context):
        attempts = entry.get('attempts', 1)
        items = [e for e in entry.get('items') or [] if isinstance(e, dict)]
        tags = entry.get('tags') or []
        if not items:
            return
        logging.info("retry: %d item(s) of message %s, attempt %d",
                     len(items), message.message_id, attempts + 1)
        # Asked again: the sender may have unlinked since.
        try:
            owner = await self._owner_for(message.from_user)
        except IndexUnavailable:
            await self._queue_retry(
                message, [(e, "couldn't reach the index") for e in items],
                tags, attempts)
            return
        if owner is None:
            await self._reply(
                message, "❌ Not trying again: this Telegram account is no "
                         "longer linked to an index user.")
            return
        await self._ingest_entries(message, items, tags, owner, context,
                                   attempts)

    async def _ingest(self, message, item, tags, owner, private, context):
        """Download one item and upload it to the index, then report."""
        label = _label(item.filename)
        # A link's type is only settled once it has been fetched — a
        # platform page becomes whatever yt-dlp muxes it into — so for
        # those this check happens on the far side of _fetch instead.
        if not item.url and item.ext not in config.ALLOWED_EXT:
            await self._reply(message, f"🚫 {label} — unsupported file type.")
            return
        if item.size and item.size > config.MAX_DOWNLOAD_BYTES:
            limit = parsing.human_size(config.MAX_DOWNLOAD_BYTES)
            extra = ("" if config.LOCAL_MODE else
                     " Telegram does not let bots download larger files — "
                     f"use the WebDAV queue at {config.INDEX_PUBLIC_URL}/queue.")
            await self._reply(
                message,
                f"🚫 {label} is {parsing.human_size(item.size)}, over the "
                f"{limit} limit.{extra}")
            return
        if self.index.blocked():
            item.retry = "the index login is backing off"
            await self._reply(
                message, f"⏳ {label} — the index rejected my login; I am "
                         f"backing off. {self._again('Try again shortly.')}")
            return

        # The path is acquired and removed in one try/finally spanning both
        # the fetch and the upload: a download that fails *part way* has
        # already written bytes, so cleaning up only on the upload path
        # would leak a partial file per failure.
        path = None
        try:
            path = await self._fetch(message, item, label, context)
            if path is None:
                return
            # A resolved link only names itself now — yt-dlp reports the
            # video's title, and the site it came from rides along as a
            # tag the way it does on the Discord side.
            label = _label(item.filename)
            tag_str = parsing.merge_tags(
                list(tags) + ([item.site] if item.site else []), BASE_TAGS)
            try:
                result = await self.index.upload(
                    path, item.filename, tag_str, uploaded_for=owner,
                    private=private, source=sources.source_id(item.url))
            except AuthError:
                logging.error("ingest: index auth failed; backing off %.0fs",
                              self.index.blocked(), exc_info=True)
                item.retry = "the index rejected the bot's login"
                await self._reply(
                    message,
                    f"⏳ {label} — the index rejected my login. An admin "
                    f"needs to check the bot's app password.")
                return
            except Exception as e:
                logging.exception("ingest: upload of %s failed", item.filename)
                if isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError)):
                    item.retry = (f"network error during the upload to the "
                                  f"index ({type(e).__name__})")
                await self._reply(message, f"❌ {label} — the upload failed.")
                return
        finally:
            self._discard(path)
        await self._report(message, label, item, result, tag_str, private,
                           owner)

    async def _fetch(self, message, item, label, context):
        """Put the file on a path this process can read, or None once the
        failure has been reported.

        A link is fetched from the wider internet and has its own two
        paths (see `_fetch_link`). For a file the sender uploaded to
        Telegram there are two more, and the difference between *those* is
        the whole point of running a local Bot API server:

        * **Local server.** The file is already on disk in the shared work
          dir, and `download_to_drive()` *with no argument* hands back that
          path instead of copying it. Passing a custom path here would
          `shutil.copyfile` it — a second 2 GB on the volume for no reason.
        * **api.telegram.org.** PTB reads the whole response into memory
          before writing it out, which is survivable only because that path
          is capped at 20 MB.

        Either way the file is ours to delete afterwards: the local server
        never cleans its work dir up.
        """
        if item.url:
            return await self._fetch_link(message, item, label)
        try:
            tg_file = await context.bot.get_file(item.file_id)
        except TelegramError as e:
            logging.warning("ingest: could not fetch %s: %s", item.filename, e)
            if isinstance(e, NetworkError):
                item.retry = f"Telegram would not give me the file ({e})"
            await self._reply(
                message,
                f"❌ {label} — Telegram would not give me the file ({e}).")
            return None
        if not config.LOCAL_MODE:
            tmp = os.path.join(tempfile.gettempdir(),
                               f"tg-{item.file_id[:24]}.{item.ext}")
            try:
                await tg_file.download_to_drive(tmp)
            except asyncio.CancelledError:
                self._discard(tmp)  # /stop part way through
                raise
            except TelegramError as e:
                logging.warning("ingest: download of %s failed: %s",
                                item.filename, e)
                # Discard here rather than leaving it to the caller: a
                # download that fails part way has already written bytes,
                # and returning None means the caller's cleanup never
                # learns the path.
                self._discard(tmp)
                if isinstance(e, NetworkError):
                    item.retry = f"the download from Telegram failed ({e})"
                await self._reply(
                    message, f"❌ {label} — the download failed ({e}).")
                return None
            return tmp
        # Local mode. PTB decides "is this a local file?" by stat-ing the
        # path the server reported (telegram._utils.files.is_local_file), so
        # a work dir that is not mounted here does not raise — it silently
        # falls back to treating the path as a URL and writing a junk file
        # into the working directory. Check it ourselves and say so.
        server_path = tg_file.file_path or ''
        if not os.path.isfile(server_path):
            logging.error(
                "ingest: the Bot API server reported %r, which this "
                "container cannot see — is the work dir volume mounted at "
                "the same path in both services?", server_path)
            await self._reply(
                message,
                f"❌ {label} — I can't reach the file the Bot API server "
                f"downloaded. An admin needs to check the shared work-dir "
                f"volume.")
            return None
        return str(await tg_file.download_to_drive())

    @staticmethod
    def _discard(path):
        """Remove a consumed file, whether it was our temp copy or the
        local server's original.

        A failure here is logged rather than raised: it never invalidates
        an ingest that already succeeded, and in local mode it is the
        symptom of one specific misconfiguration — the bot running as a uid
        that cannot write the server's work dir — which the message names
        so it does not have to be guessed at.
        """
        if not path:
            return
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            logging.warning(
                "ingest: could not delete %s — files will accumulate in the "
                "Bot API work dir. The bot container must run as the same "
                "uid as the telegram-bot-api service (101).", path,
                exc_info=True)

    async def _report(self, message, label, item, result, tag_str, private,
                      owner):
        # Tags and owner are echoed into an HTML reply; both can carry an
        # '&' (see _label for what that costs).
        shown = html.escape(parsing.format_tag_list(tag_str), quote=False)
        owner = html.escape(owner or '', quote=False)
        if result.status == 'ok':
            # The index names the file after the upload; one from before
            # stored names were kept does not say, and used the hash.
            suffix = '.enc' if private else ''
            stored = (result.filepath
                      or f"{result.filehash}.{item.ext}{suffix}")
            url = html.escape(parsing.media_link(config.INDEX_PUBLIC_URL,
                                                 stored))
            lock = '🔒 ' if private else ''
            await self._reply(
                message,
                f"✅ {lock}{label} indexed as <b>{owner}</b> — "
                f"tags: {shown}\n{url}")
            logging.info("ingest: %s -> %s (%s)", item.filename, owner, tag_str)
        elif result.status == 'duplicate':
            await self._reply(message,
                              f"♻️ {label} — {self._duplicate_note(result)}")
        else:
            detail = result.detail or 'the index refused it'
            if result.retryable:
                item.retry = detail
            await self._reply(message, f"❌ {label} — {detail}.")

    @classmethod
    def _duplicate_note(cls, result):
        """Describe what a duplicate collided with.

        A private item reports only that it exists: the index withholds
        its tags and owner on purpose, and repeating that omission here
        keeps the bot from becoming the side channel that leaks them.
        """
        return cls._describe_duplicate(result.duplicate)

    @staticmethod
    def _describe_duplicate(dup):
        """_duplicate_note for the index's description of the item."""
        if not dup:
            return "already in the index"
        if dup.get('is_private'):
            return "already in the index (a private item)"
        tags = html.escape(parsing.format_tag_list(dup.get('tags')),
                           quote=False)
        who = html.escape(dup.get('uploaded_by') or 'someone', quote=False)
        note = f"already in the index, uploaded by {who}"
        return f"{note} — tags: {tags}" if tags else note

    # ── Turns and /stop ────────────────────────────────────────────────
    #
    # Updates are handled as they arrive, many at once, but each sender's
    # take turns: their messages are handled in the order they were sent
    # (a tag list after the photo it tags), while another sender's 500-file
    # folder doesn't hold them up. Commands skip the line, so /pending
    # answers mid-download, and /stop can end what holds it.
    #
    # /stop ends a sender's work: the download running now, the messages
    # waiting their turn, albums still being collected, queued retries.
    # What is already in the index stays; what waits for tags or a key is
    # /cancel's.

    def _epoch(self, user_id):
        return self._epochs.get(user_id, 0)

    async def take_turn(self, update, coroutine):
        """Handle one update (UserTurns' do_process_update)."""
        user = getattr(update, 'effective_user', None)
        message = getattr(update, 'effective_message', None)
        text = getattr(message, 'text', None) or ''
        if user is None or text.startswith('/'):
            await coroutine
            return
        await self._in_turn(user.id, coroutine, self._epoch(user.id))

    async def _in_turn(self, user_id, work, epoch):
        """Run `work` (a coroutine) once it is the sender's turn, as a task
        of its own that /stop can cancel without taking the caller with
        it. Work queued before a /stop (`epoch` behind) is not started."""
        turn = self._turns.get(user_id)
        if turn is None:
            turn = self._turns[user_id] = _Turn()
        turn.users += 1
        try:
            async with turn.lock:
                if self._epoch(user_id) != epoch:
                    work.close()
                    logging.info("stop: not starting work queued for %s "
                                 "before their /stop", user_id)
                    return
                task = asyncio.get_running_loop().create_task(work)
                self._track(user_id, task)
                try:
                    await task
                except asyncio.CancelledError:
                    if not task.cancelled() \
                            or asyncio.current_task().cancelling():
                        raise       # we are being cancelled ourselves
        finally:
            turn.users -= 1
            if not turn.users and self._turns.get(user_id) is turn:
                del self._turns[user_id]

    def _track(self, user_id, task):
        """Register `task` as the sender's work, until it ends."""
        self._running.setdefault(user_id, set()).add(task)

        def done(task):
            tasks = self._running.get(user_id)
            if tasks is not None:
                tasks.discard(task)
                if not tasks:
                    del self._running[user_id]
        task.add_done_callback(done)

    async def stop(self, user_id):
        """Stop the sender's work (see above). Returns what was stopped, as
        phrases, empty when there was nothing."""
        self._epochs[user_id] = self._epoch(user_id) + 1
        stopped = []
        tasks = self._running.pop(user_id, set())
        turn = self._turns.get(user_id)
        waiting = turn.users - (1 if tasks else 0) if turn else 0
        albums = [gid for gid, album in self._albums.items()
                  if album['user'].id == user_id]
        for gid in albums:
            task = self._albums.pop(gid)['task']
            if task is not None:
                task.cancel()
        for task in tasks:
            task.cancel()
        if tasks:
            # Let it wind down before the retries go: it may be queueing
            # one right now.
            await asyncio.wait(tasks)
            stopped.append("the download that was running")
        if waiting > 0:
            stopped.append(f"{waiting} message(s) waiting their turn")
        if albums:
            stopped.append(f"{len(albums)} album(s) still arriving")
        if self._retry is not None:
            dropped = await self._retry.drop_all(user_id)
            if dropped:
                stopped.append(f"{dropped} queued retr"
                               f"{'y' if dropped == 1 else 'ies'}")
        if stopped:
            logging.info("stop: %s — %s", user_id, ", ".join(stopped))
        return stopped

    async def cmd_stop(self, update, context):
        message, user = update.effective_message, update.effective_user
        if message is None or user is None:
            return
        stopped = await self.stop(user.id)
        waiting = (await self.store.count(user.id)
                   + await self.store.count(user.id, config.KEYLESS_KEY))
        still = (f"\n\n{waiting} item(s) waiting for tags or a MEGA key are "
                 f"still waiting — /cancel forgets them." if waiting else "")
        if stopped:
            await self._reply(
                message, f"🛑 Stopped {', '.join(stopped)}. What's already "
                         f"in the index stays.{still}")
            return
        # Nothing to stop: answer like any other command, gate first.
        if await self._gate(message, user) is None:
            return
        await self._reply(message, f"Nothing is downloading or waiting to be "
                                   f"tried again.{still}")

    # ── Commands ───────────────────────────────────────────────────────
    async def cmd_start(self, update, context):
        message, user = update.effective_message, update.effective_user
        # Not routed through _gate: /start is how someone finds out what
        # to paste into the website, so it must still answer usefully when
        # the index is unreachable.
        try:
            owner = await self._owner_for(user)
        except IndexUnavailable:
            owner = None
        if owner:
            await self._reply(
                message,
                f"👋 You are linked as <b>{owner}</b>.\n\n"
                f"Send me photos or videos with the tags in the caption "
                f"(<code>cats,funny</code>) — or a <b>link</b> to one, and "
                f"I'll download it (YouTube, TikTok, Reddit, a MEGA file or "
                f"folder, a direct file URL, …). No tags and I'll ask for "
                f"them before saving anything.\n\n"
                f"/private — save what you send next as private\n"
                f"/public — back to public\n"
                f"/pending — what is waiting for tags\n"
                f"/cancel — forget what is waiting\n"
                f"/stop — stop the downloads I'm doing for you")
            return
        await self._reply(
            message,
            f"👋 This Telegram account is not linked yet.\n\n"
            f"Open {config.INDEX_PUBLIC_URL}/settings, sign in, and paste "
            f"this ID into the Telegram box:\n\n<code>{user.id}</code>\n\n"
            f"Then send me media, or a link to some, and I'll index it "
            f"under your account.")

    async def cmd_private(self, update, context):
        await self._set_private(update, True)

    async def cmd_public(self, update, context):
        await self._set_private(update, False)

    async def _set_private(self, update, private):
        message, user = update.effective_message, update.effective_user
        if await self._gate(message, user) is None:
            return
        await self.store.set_flag(user.id, 'private', private)
        await self._reply(
            message,
            "🔒 What you send from now on will be saved as private "
            "(encrypted, visible only to you). /public undoes this."
            if private else
            "🌐 What you send from now on will be saved as public.")

    async def cmd_pending(self, update, context):
        message, user = update.effective_message, update.effective_user
        if await self._gate(message, user) is None:
            return
        entries = await self.store.list(user.id)
        keyless = await self.store.list(user.id, config.KEYLESS_KEY)
        if not entries and not keyless:
            await self._reply(message, "Nothing is waiting for tags.")
            return
        parts = []
        if entries:
            names = '\n'.join(f"• {_label(e['filename'])}"
                              for e in entries[:20])
            more = (f"\n…and {len(entries) - 20} more"
                    if len(entries) > 20 else '')
            parts.append(f"{len(entries)} file(s) waiting for tags:\n"
                         f"{names}{more}\n\nSend a tag list to index them "
                         f"all, or /cancel to forget them.")
        if keyless:
            links = '\n'.join(f"• {_label(e.get('url'))}"
                              for e in keyless[:20])
            parts.append(f"🔑 {len(keyless)} MEGA link(s) waiting for their "
                         f"key:\n{links}\n\nSend the key (the part after "
                         f"<code>#</code>), or /cancel to forget them.")
        await self._reply(message, '\n\n'.join(parts))

    async def cmd_cancel(self, update, context):
        message, user = update.effective_message, update.effective_user
        if await self._gate(message, user) is None:
            return
        dropped = await self.store.clear(user.id)
        links = await self.store.clear(user.id, config.KEYLESS_KEY)
        said = []
        if dropped:
            said.append(f"Forgot {dropped} waiting file(s).")
        if links:
            said.append(f"Forgot {links} MEGA link(s) waiting for a key.")
        await self._reply(message, ' '.join(said) or "Nothing was waiting.")


class UserTurns(BaseUpdateProcessor):
    """Handle updates concurrently, each sender's in turn (see
    IndexBot.take_turn)."""

    def __init__(self, bot, max_concurrent_updates=256):
        super().__init__(max_concurrent_updates)
        self._bot = bot

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_process_update(self, update, coroutine):
        await self._bot.take_turn(update, coroutine)


async def _on_error(update, context):
    logging.error("unhandled error while processing an update",
                  exc_info=context.error)


async def _post_init(application):
    bot = application.bot_data.get('bot')
    if bot:
        bot.start_retries(application.bot)


async def _post_shutdown(application):
    bot = application.bot_data.get('bot')
    if bot:
        await bot.close_retries()
        await bot.index.close()
        await bot.store.close()
        await bot.downloads.close()


def build_application(bot=None):
    """Wire the handlers. Separated from main() so tests can inspect them."""
    bot = bot or IndexBot()
    builder = ApplicationBuilder().token(config.BOT_TOKEN)
    if config.API_BASE:
        # A local Bot API server lifts the 20 MB download ceiling to
        # 2000 MB, and in local mode getFile answers with a path on disk
        # instead of a URL — so the download becomes a file copy.
        builder = builder.base_url(f"{config.API_BASE}/bot").local_mode(True)
    application = (builder.concurrent_updates(UserTurns(bot))
                   .post_init(_post_init)
                   .post_shutdown(_post_shutdown).build())
    application.bot_data['bot'] = bot

    application.add_handler(CommandHandler('start', bot.cmd_start))
    application.add_handler(CommandHandler('private', bot.cmd_private))
    application.add_handler(CommandHandler('public', bot.cmd_public))
    application.add_handler(CommandHandler('pending', bot.cmd_pending))
    application.add_handler(CommandHandler('cancel', bot.cmd_cancel))
    application.add_handler(CommandHandler('stop', bot.cmd_stop))

    # Private chats only. In a group the bot would see every member's
    # media, and only the *sender's* link decides ownership — a group is
    # a confusing place for that, and Telegram's privacy mode would hide
    # most of it anyway.
    private_chat = filters.ChatType.PRIVATE
    media = (filters.PHOTO | filters.VIDEO | filters.ANIMATION
             | filters.Document.ALL)
    application.add_handler(MessageHandler(private_chat & media, bot.on_media))
    application.add_handler(MessageHandler(
        private_chat & filters.TEXT & ~filters.COMMAND, bot.on_text))
    application.add_error_handler(_on_error)
    return application


def _check_local_mode():
    """Warn loudly about a local-mode setup that will fail per-file.

    Both of these are silent at startup and only surface as a failed
    ingest much later, so they are worth naming here, at the one moment
    someone is actually reading the log.
    """
    work_dir = config.API_WORK_DIR
    if not os.path.isdir(work_dir):
        logging.error(
            "TELEGRAM_API_BASE is set but %s is not mounted in this "
            "container. getFile will answer with a path this process "
            "cannot see and every ingest will fail — mount the Bot API "
            "server's work dir at the same path in both services.",
            work_dir)
        return
    if not os.access(work_dir, os.W_OK):
        logging.warning(
            "%s is not writable by uid %s. Ingests will work, but consumed "
            "files cannot be deleted and the volume will grow without "
            "bound — run this container as the same uid as the "
            "telegram-bot-api service (101).", work_dir, os.getuid())


def _link_summary():
    """One phrase for the startup line: what this build will do with a
    link someone sends it."""
    if not config.LINKS_ENABLED:
        return "off"
    if not config.YTDLP_ENABLED:
        return "direct file links only (resolver disabled)"
    if not resolver.available():
        return "direct file links only (yt-dlp is not installed)"
    imp = "" if resolver.impersonation_available() else ", no impersonation"
    pot = (f", PO tokens via {config.YTDLP_POT_PROVIDER}"
           if config.YTDLP_POT_PROVIDER else ", no PO tokens")
    return (f"on (yt-dlp {resolver.version()}{imp}, "
            f"≤{config.YTDLP_QUALITY}p{pot}, site logins from the index)")


def main():
    gate = ("local Bot API server at " + config.API_BASE if config.LOCAL_MODE
            else "api.telegram.org (20 MB download limit)")
    logging.info("starting: index=%s as %s, base tags=%s, max file=%s, "
                 "via %s, links=%s, MEGA=%s",
                 config.INDEX_INTERNAL_URL, config.INDEX_BOT_USERNAME,
                 config.INGEST_TAGS,
                 parsing.human_size(config.MAX_DOWNLOAD_BYTES), gate,
                 _link_summary(),
                 "through Real-Debrid over Cloudflare WARP, else straight "
                 "from MEGA"
                 if config.REAL_DEBRID_API_KEY and config.REAL_DEBRID_PROXY
                 else "straight from MEGA (%s)"
                 % realdebrid.off_reason(config.REAL_DEBRID_API_KEY))
    if config.LINKS_ENABLED and config.YTDLP_ENABLED and not resolver.available():
        logging.warning("resolver: yt-dlp is not installed — links to a "
                        "platform page will be refused, and only links that "
                        "already name a media file will work")
    if config.LOCAL_MODE:
        _check_local_mode()
    # Long polling: no inbound port, no reverse-proxy route, the container
    # stays outbound-only — the same posture as the Discord gateway.
    build_application().run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()
