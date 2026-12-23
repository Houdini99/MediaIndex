"""Entrypoint: Discord gateway client wiring both directions.

Channel A (NOTIFY_CHANNEL_ID): announcements from the Redis event queue.
Channel B (INGEST_CHANNEL_ID): media is downloaded and uploaded to the
index — attachments (incl. forwarded ones), direct media links in the
text, media behind embeds (GIF picker, unfurled image links), and
platform links (YouTube, TikTok, …) resolved to files by yt-dlp, logged
in with the site login the index stores for the link's site (see
bots_common/site_logins.py). MEGA files and folders come through
Real-Debrid or straight from MEGA (bots_common/mega.py); a MEGA link sent
without its key is answered with a request for the key, and the sender's
next message (or reply) that is a key opens it. The
result is signalled by reacting to the message (✅ ok, ♻️ duplicate,
🚫 unsupported type, ❌ error, ⏳ auth backoff; ⬇️ marks a yt-dlp
download in progress, 🔁 that a transient failure was queued for retry,
🔑 that a MEGA link waits for its key).

DMs: a member holding the ingest role may DM the bot instead. Everything
above applies, except that the media is indexed *privately* for them and
the status lines that would go to the bot-logs channel are sent back into
the DM — a shared channel never learns what someone filed privately.

Who owns an ingest is the index's answer: a user links their Discord
account by DMing the bot the `link CODE` line from the index's /settings
page, which the bot redeems with the sender's id.
"""
import asyncio
import contextlib
import functools
import hashlib
import logging
import os
import tempfile
import urllib.parse
import uuid

import aiohttp
import discord

from bots_common import (env, gofile, mega, realdebrid, resolver,
                         site_logins, sniff, sources)
from bots_common.download import NotAFile, TooLarge, TryLater
from bots_common.index_client import AuthError, IndexUnavailable

from . import config, download, notifier, parsing, retry
from .album_status import AlbumStatus
from .index_client import IndexClient

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s %(levelname)s %(name)s: %(message)s')

# Privileged intent: also enable "Message Content Intent" for the bot in
# the Discord Developer Portal, or attachments/content arrive empty.
intents = discord.Intents.default()
intents.message_content = True

# Reaction vocabulary. Outcomes: OK, DUPLICATE, UNSUPPORTED, ERROR,
# BACKOFF. Progress markers (posted then removed): DOWNLOADING, QUEUED.
OK = '✅'
DUPLICATE = '♻️'
UNSUPPORTED = '🚫'
ERROR = '❌'
BACKOFF = '⏳'
DOWNLOADING = '⬇️'
QUEUED = '🔁'
TAGGED = '🏷️'
KEY = '🔑'
STOP = '🛑'

#: How many stopped messages are remembered, so work for one is never
#: started again (IndexBot._stoppable).
STOPPED_MEMORY = 1000

#: Seconds a MEGA link sent without its key waits for the sender to send
#: the key (IndexBot._ask_for_keys).
MEGA_KEY_WAIT = 15 * 60


class _Outcome:
    """One source's result: the reaction to post, whether trying again
    later could plausibly succeed, and a short reason for the retry log."""
    __slots__ = ('emoji', 'retryable', 'reason')

    def __init__(self, emoji, retryable=False, reason=None):
        self.emoji = emoji
        self.retryable = retryable
        self.reason = reason


class _UrlSource:
    """Adapter so media behind links/embeds flows through _ingest exactly
    like an attachment (same .url/.filename/.size surface). A file from a
    Bunkr album or a MEGA folder knows its album, so its status goes in
    the album's one message (album_status.py)."""
    __slots__ = ('url', 'filename', 'size', 'album')

    def __init__(self, url, filename, album=None):
        self.url = url
        self.filename = filename
        self.size = 0   # unknown until downloaded
        self.album = album


class _LocalSource:
    """Adapter for a file yt-dlp already wrote to disk — flows through
    _ingest like an attachment, minus the download step."""
    __slots__ = ('path', 'url', 'filename', 'size')

    def __init__(self, path, filename, url):
        self.path = path
        self.filename = filename
        self.url = url
        self.size = os.path.getsize(path)


def _settled_key(item):
    """A source's (or a yt-dlp link's) id across attempts at one message,
    for the retry queue's record of what already settled. Stable where it
    has to be: an attachment by its id, since its CDN link is signed
    afresh on every fetch; anything else by its link. Hashed, because a
    MEGA file's link carries its key, and Redis has no need for it."""
    if isinstance(item, str):
        raw = f'link:{item}'
    elif not isinstance(item, (_UrlSource, _LocalSource)) \
            and getattr(item, 'id', None) is not None:
        raw = f'attachment:{item.id}'
    else:
        url = item.url
        if parsing.is_discord_cdn(url):
            url = url.split('?', 1)[0]
        raw = f'url:{url}'
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# How often a message waiting for its link embeds is looked at again.
EMBED_POLL_SECONDS = 0.5


def _message_embeds(message):
    """A message's embeds, its forwarded snapshots' included."""
    embeds = list(getattr(message, 'embeds', None) or [])
    for snapshot in getattr(message, 'message_snapshots', None) or []:
        embeds.extend(getattr(snapshot, 'embeds', None) or [])
    return embeds


def _link_key(url):
    """A link as Discord's embed may spell it back: same site and path,
    give or take the scheme, `www.`, a trailing slash or a fragment."""
    parts = urllib.parse.urlsplit(url or '')
    host = (parts.hostname or '').removeprefix('www.')
    return host, parts.path.rstrip('/'), parts.query


def _unfurled(pages, embeds, others):
    """Whether every link in `pages` has its embed. An embed is matched to
    its link by URL; one naming no link of the message (a site's canonical
    URL can differ from the one posted) stands in for one unmatched page.
    `others` are the message's other links, whose embeds count for none."""
    page_keys = {_link_key(u) for u in pages}
    other_keys = {_link_key(u) for u in others} - page_keys
    embed_keys = {_link_key(e.url) for e in embeds
                  if getattr(e, 'url', None)} - other_keys
    missing = page_keys - embed_keys
    return len(missing) <= len(embed_keys - page_keys)


class _PendingKey:
    """A MEGA link that came without its key, waiting for its sender to
    send the key (IndexBot._take_mega_key). `tags` are the tags its
    message carried; `prompt` is the bot's question, which a reply may
    answer; `task` ends the wait."""
    __slots__ = ('message', 'url', 'tags', 'prompt', 'task')

    def __init__(self, message, url, tags, prompt):
        self.message = message
        self.url = url
        self.tags = list(tags)
        self.prompt = prompt
        self.task = None


class _PendingForward:
    """A forwarded ingest waiting out its tag grace window: forwards can't
    carry a comment, so the author's tag list arrives as a separate text
    message right after (see IndexBot._ingest_forward)."""
    def __init__(self):
        self.tags = []
        self.event = asyncio.Event()


class IndexBot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.index = IndexClient(config.INDEX_INTERNAL_URL,
                                 config.INDEX_BOT_USERNAME,
                                 config.INDEX_BOT_APP_PASSWORD,
                                 auth_cooldown=config.AUTH_RETRY_SECONDS,
                                 lookup_ttl=config.LOOKUP_TTL)
        # Strong references: asyncio only weakly references scheduled
        # tasks, so without these the GC destroys the loops mid-await.
        self._notify_task = None
        self._retry_task = None
        # (channel_id, author_id) -> [_PendingForward, …]. Keyed by channel
        # too, so a tag list typed in a DM never tags the same person's
        # channel forwards, or the other way round.
        self._pending_forwards = {}
        self._forward_tasks = set()   # strong refs, same asyncio gotcha
        self._downloader = download.CdnDownloader(
            debrid=realdebrid.build(config.REAL_DEBRID_API_KEY,
                                    config.REAL_DEBRID_PROXY))
        # (channel_id, author_id) -> [_PendingKey, …]: MEGA links waiting
        # for their key, per sender and place like the forwards above.
        self._pending_keys = {}
        self._key_tasks = set()       # strong refs, same asyncio gotcha
        # message id -> {asyncio.Task, …}: the ingest running for it (or a
        # forward waiting for its tags), so a 🛑 or deleting the message
        # can stop it (_stop).
        self._running = {}
        # Message ids stopped lately, oldest first (a dict as an ordered
        # set): no work is started for them again.
        self._stopped = {}
        self._log_channel = None      # resolved bot-logs channel (cache)
        self._announced = False       # startup line posted once per process
        self._retry = retry.RetryQueue(
            config.REDIS_URL, key=config.RETRY_KEY,
            max_attempts=config.INGEST_RETRY_ATTEMPTS,
            base_delay=config.INGEST_RETRY_DELAY,
            max_delay=config.INGEST_RETRY_MAX_DELAY,
        ) if config.INGEST_RETRY else None

    async def setup_hook(self):
        self._notify_task = self.loop.create_task(notifier.notify_loop(self))
        self._notify_task.add_done_callback(self._loop_task_done('notifier'))
        if self._retry is not None:
            self._retry_task = self.loop.create_task(self._retry_loop())
            self._retry_task.add_done_callback(self._loop_task_done('retry'))

    @staticmethod
    def _loop_task_done(name):
        def done(task):
            if task.cancelled():
                return
            logging.error("%s: loop exited unexpectedly", name,
                          exc_info=task.exception())
        return done

    async def on_ready(self):
        logging.info("gateway: logged in as %s", self.user)
        if not self._announced:
            self._announced = True
            if config.YTDLP_ENABLED and not resolver.available():
                logging.warning("resolver: yt-dlp is not installed — "
                                "platform links will be skipped")
            if not config.INGEST_ROLE:
                logging.warning(
                    "ingest: DISCORD_INGEST_ROLE is not set — ANY member who "
                    "can post in the ingest channel can feed arbitrary media "
                    "to yt-dlp and to ffmpeg in the web container")
            imp = "" if resolver.impersonation_available() \
                else ", no impersonation"
            ytdlp = (f"on (yt-dlp {resolver.version()}{imp}, "
                     f"≤{config.YTDLP_QUALITY}p)"
                     if self._resolver_enabled() else "off")
            logins = await self._logins_status()
            tokens = await self._pot_status()
            megas = await self._mega_status()
            queued = await self._retry.pending() if self._retry else 0
            retries = (f"on, {queued} queued" if self._retry else "off")
            gate = (f"@{config.INGEST_ROLE} only" if config.INGEST_ROLE
                    else "⚠️ OPEN TO EVERYONE")
            dms = ("private" if self._dm_enabled()
                   else "off (needs DISCORD_INGEST_ROLE)" if config.DM_INGEST
                   else "off")
            await self._log(
                f"🤖 online as **{self.user}** — watching "
                f"<#{config.INGEST_CHANNEL_ID}> for media "
                f"(ingest: {gate}, DMs: {dms}, "
                f"forward tag wait: {config.FORWARD_TAG_WAIT:g}s, "
                f"link resolver: {ytdlp}, "
                f"site logins: {logins}, "
                f"PO tokens: {tokens}, "
                f"MEGA: {megas}, "
                f"retries: {retries})")

    async def _logins_status(self):
        """Which sites the index holds a login for, for the startup line.
        Names only — the cookies never leave the index for this. It can
        never raise out of on_ready."""
        if not self._resolver_enabled():
            return "off"
        try:
            logins = await self.index.site_logins()
        except Exception as e:
            reason = str(e) or type(e).__name__
            logging.warning("site-logins: startup lookup failed — %s", reason)
            return f"⚠️ unknown — {reason}"
        if not logins:
            return "none stored"
        names = []
        for entry in logins:
            name = entry.get('name') or entry.get('platform') or '?'
            if not entry.get('readable'):
                name += " (⚠️ unreadable)"
            elif not entry.get('logged_in') and entry.get('platform') != 'other':
                name += " (⚠️ no login cookie)"
            names.append(name)
        return ", ".join(names)

    async def _pot_status(self):
        """Whether the PO-token server answers, for the startup line — so a
        missing sidecar shows at boot, not as a YouTube bot check later."""
        if not (self._resolver_enabled() and config.YTDLP_POT_PROVIDER):
            return "off"
        try:
            async with self._downloader.session().get(
                    f"{config.YTDLP_POT_PROVIDER}/ping",
                    timeout=aiohttp.ClientTimeout(total=10)) as resp:
                resp.raise_for_status()
                data = await resp.json(content_type=None)
        except Exception as e:
            logging.warning("resolver: PO-token server %s unreachable — %s",
                            config.YTDLP_POT_PROVIDER, type(e).__name__)
            return f"⚠️ unreachable — {type(e).__name__}"
        version = data.get('version') if isinstance(data, dict) else None
        return f"on (bgutil {version or '?'})"

    async def _mega_status(self):
        """How MEGA files arrive, for the startup line: through which
        Real-Debrid account (over Cloudflare WARP), or straight from MEGA.
        It can never raise out of on_ready."""
        debrid = self._downloader.debrid
        if debrid is None:
            return (f"straight from MEGA "
                    f"({realdebrid.off_reason(config.REAL_DEBRID_API_KEY)})")
        try:
            user = await debrid.account(self._downloader.session())
        except Exception as e:
            logging.warning("real-debrid: startup check failed — %s", e)
            return (f"⚠️ Real-Debrid not reachable over WARP ({e}), "
                    f"straight from MEGA until it is")
        until = str(user.get('expiration') or '')[:10]
        return (f"through Real-Debrid over Cloudflare WARP "
                f"({user.get('type') or '?'}"
                f"{' until ' + until if until else ''}), else straight "
                f"from MEGA")

    @staticmethod
    def _resolver_enabled():
        return config.YTDLP_ENABLED and resolver.available()

    @staticmethod
    def _dm_enabled():
        return config.DM_INGEST and bool(config.INGEST_ROLE)

    @staticmethod
    def _is_dm(message):
        return isinstance(message.channel, discord.DMChannel)

    def _report_suffix(self, message):
        """What _report adds below a status line: the link back to a
        channel message. A DM's line is a reply to it already."""
        return "" if self._is_dm(message) else f"\n{message.jump_url}"

    async def _report(self, message, text):
        """Status line about one message. A channel ingest's goes to the
        bot-logs channel with a link back; a DM's goes back into the DM,
        because its filenames, tags and links describe private media.
        Returns the posted discord.Message, or None when there is nowhere
        to post it or posting failed."""
        if not self._is_dm(message):
            return await self._log(text + self._report_suffix(message))
        try:
            return await message.channel.send(
                text[:2000], suppress_embeds=True,
                reference=message.to_reference(fail_if_not_exists=False))
        except discord.HTTPException:
            logging.warning("dm: could not reply to message %s", message.id,
                            exc_info=True)
            return None

    async def _edit_report(self, message, sent, text):
        """Replace the text of a status line _report posted for `message`.
        True when Discord took the edit; on False the caller posts anew
        (the line may have been deleted)."""
        try:
            await sent.edit(content=(text + self._report_suffix(message))[:2000],
                            suppress=True)
            return True
        except discord.HTTPException:
            logging.warning("status: could not edit status message for %s",
                            message.id, exc_info=True)
            return False

    async def _log(self, text):
        """Best-effort status line to the bot-logs channel; never raises.
        The channel is optional (DISCORD_LOG_CHANNEL_ID unset = disabled).
        Returns the posted discord.Message, or None."""
        if not config.LOG_CHANNEL_ID:
            return None
        try:
            channel = self._log_channel or self.get_channel(config.LOG_CHANNEL_ID)
            if channel is None:
                channel = await self.fetch_channel(config.LOG_CHANNEL_ID)
            self._log_channel = channel
            return await channel.send(text[:2000], suppress_embeds=True)
        except Exception:
            logging.warning("botlog: could not post to channel %s",
                            config.LOG_CHANNEL_ID, exc_info=True)
            return None

    async def on_message(self, message):
        # Loop guard: never react to our own messages, even if the notify
        # and ingest channels are misconfigured to be the same one.
        if self.user and message.author.id == self.user.id:
            return
        if self._is_dm(message):
            code = parsing.parse_link_command(message.content)
            if code is not None:
                # Ahead of the DM gate on purpose: a link also decides who
                # owns channel posts, so it must work with DM ingest off,
                # and it runs nothing but one call to the index.
                await self._link_account(message, code)
                return
            await self._on_dm(message)
            return
        if message.channel.id != config.INGEST_CHANNEL_ID:
            return
        # Ingest gate. Deliberately the only place this is checked: the
        # retry loop calls _handle_message directly, but the retry queue is
        # only ever filled from inside _handle_message, so everything in it
        # already passed here. Re-checking on redrive would just add a
        # stale-member-state failure mode.
        if not config.author_is_verified(message.author):
            logging.info(
                "ingest: ignoring message %s — author %s lacks the %r role",
                message.id, message.author.id, config.INGEST_ROLE)
            return
        if await self._take_mega_key(message):
            return
        await self._stoppable(message, self._handle_message(message))

    async def _on_dm(self, message):
        """The DM ingest gate — the same role as the channel's, checked
        against the ingest channel's server. Fails closed: with the role
        gate off, an unreachable member lookup, or no role, the DM is
        ignored."""
        if not self._dm_enabled():
            return
        member = await self._home_member(message.author.id)
        if member is None or not config.author_is_verified(member):
            logging.info(
                "ingest: ignoring DM %s — author %s lacks the %r role",
                message.id, message.author.id, config.INGEST_ROLE)
            return
        if await self._take_mega_key(message):
            return
        await self._stoppable(message, self._handle_message(message))

    async def _home_member(self, user_id):
        """The DM author as a member of the ingest channel's server, or None.

        Always fetched rather than read from the member cache: without the
        privileged members intent the cache neither holds most members nor
        hears about role changes, so a cached Member could still carry a
        role that was taken away.
        """
        try:
            channel = self.get_channel(config.INGEST_CHANNEL_ID) \
                or await self.fetch_channel(config.INGEST_CHANNEL_ID)
            return await channel.guild.fetch_member(user_id)
        except discord.NotFound:
            return None      # not (or no longer) on the server
        except discord.HTTPException:
            logging.warning("dm: member lookup for %s failed", user_id,
                            exc_info=True)
            return None

    async def _dm_sender_linked(self, message, attempts, tags, done=None):
        """Whether a DM may go ahead: its sender linked an index account,
        so there is someone to store it privately for. Otherwise says why
        in the DM — and settles the message as retryable when the index
        simply could not be asked."""
        try:
            if await self.index.lookup_discord_user(message.author.id):
                return True
        except AuthError:
            outcome = await self._auth_failed(message, 'dm')
        except IndexUnavailable as e:
            outcome = _Outcome(ERROR, True, f"couldn't look up your account "
                                            f"— {e}")
        else:
            await self._tell_unlinked(message)
            return False
        await self._react(message, outcome.emoji)
        await self._report(message, f"{outcome.emoji} {outcome.reason}")
        await self._settle(message, [outcome], attempts, tags, done=done)
        return False

    async def _tell_unlinked(self, message):
        await self._report(
            message,
            f"🔒 This Discord account isn't linked to an index account, so "
            f"nothing was saved.\n\n{self._how_to_link()}")

    @staticmethod
    def _how_to_link():
        return (f"To link it, open {config.INDEX_PUBLIC_URL}/settings, press "
                f"**Get link code** under Connect Discord, and send me the "
                f"`link …` message it shows.")

    async def _link_account(self, message, code):
        """`link CODE` in a DM: redeem the code /settings issued, linking
        this Discord account to the index account that asked for it.
        Discord vouches for the sender's id, the code for the index account,
        so neither side can be claimed by typing someone else's."""
        if not code:
            await self._report(message, self._how_to_link())
            return
        try:
            username = await self.index.verify_discord_link(message.author.id,
                                                            code)
        except (AuthError, IndexUnavailable) as e:
            logging.warning("link: could not redeem a code for %s — %s",
                            message.author.id, e)
            text = ("⏳ I can't reach the index right now. Send the same "
                    "code again in a few minutes.")
        else:
            if username is None:
                text = (f"❌ That code is wrong, already used, or expired. Get "
                        f"a new one at {config.INDEX_PUBLIC_URL}/settings.")
            else:
                logging.info("link: discord id %s linked to %s",
                             message.author.id, username)
                text = (f"✅ Linked to index account **{username}**. What you "
                        f"post in the ingest channel is now credited to you")
                text += (", and media you DM me is saved privately (if you "
                         "have the ingest role)." if self._dm_enabled()
                         else ".")
        await self._report(message, text)

    async def _handle_message(self, message, attempts=0, tags=None,
                              keys=None, done=None):
        """Ingest everything ingestible in one message.

        `attempts` is how many attempts have already been made (0 for a
        live message, ≥1 when the retry queue redrives it). `tags`
        overrides the message's own tag list — the retry path passes the
        tags that were in effect the first time, since a forward's tags
        arrived as a follow-up message that will not be sent again.
        `keys` ({handle: key}) are the keys the sender sent for the
        message's keyless MEGA links, which a retry needs the same way.
        A keyless MEGA link without one is asked about (_ask_for_keys) —
        on the first attempt only. `done` holds the _settled_key of every
        source and link an earlier attempt settled for good; they are not
        downloaded again.
        """
        done = set(done or ())
        # Checked here rather than in _on_dm so a redrive re-checks it too,
        # and before anything is downloaded.
        if self._is_dm(message) and not await self._dm_sender_linked(
                message, attempts, tags, done):
            return
        if attempts:
            # A previous attempt's verdict no longer applies.
            for emoji in (ERROR, BACKOFF):
                await self._unreact(message, emoji)
        sources, tag_text, urls = await self._gather_sources(message, keys)
        user_tags = list(tags) if tags is not None \
            else parsing.parse_message_tags(tag_text)
        keyless = [] if attempts else self._keyless_links(message, keys)
        if keyless:
            await self._ask_for_keys(message, keyless, user_tags)
        if not sources:
            if urls:
                # Links, but no directly ingestible media behind them —
                # a platform page (YouTube, TikTok, …) may still resolve
                # through yt-dlp; otherwise it's an article/dead link.
                handled, outcomes = await self._resolve_and_ingest(
                    message, urls, user_tags, done)
                if not handled:
                    await self._react(message, UNSUPPORTED)
                    return
                await self._settle(message, outcomes, attempts, user_tags,
                                   keys, done)
                return
            if tags is None and not keyless:
                await self._apply_pending_tags(message)
            return
        backoff = await self._backing_off(message)
        if backoff:
            await self._settle(message, [backoff], attempts, user_tags, keys,
                               done)
            return
        if tags is None and message.message_snapshots and not user_tags \
                and config.FORWARD_TAG_WAIT > 0:
            # A forward can't carry its own comment — give the author a
            # grace window to post the tag list as the next message.
            self._schedule_forward_ingest(message, sources, attempts, keys)
            return
        await self._ingest_all(message, sources, user_tags, attempts, keys,
                               done)

    async def _ingest_all(self, message, sources, tags, attempts, keys=None,
                          done=None):
        """Ingest each source with the same tags, react with each outcome,
        and settle the message. The files of a Bunkr album or a MEGA folder
        report into one status message per album, edited as they settle,
        rather than a line each.

        A source in `done` (see _handle_message) settled for good in an
        earlier attempt and is skipped; every source that settles for good
        now joins it, so a retry only tries what failed for a reason that
        may pass — one file of a 500-file folder, not all 500 again.

        A link file the index already holds from an earlier time (see
        _known_sources) is not downloaded at all: an album counts those in
        its status, a lone link says which item it is."""
        done = set() if done is None else done
        keyed = [(src, _settled_key(src)) for src in sources]
        skipped, seen = {}, {}
        for src, key in keyed:
            if key in done:
                album = getattr(src, 'album', None)
                url = album.url if album is not None else None
                skipped[url] = skipped.get(url, 0) + 1
        if skipped:
            logging.info("retry: message %s — %d file(s) settled in an "
                         "earlier attempt, not downloaded again", message.id,
                         sum(skipped.values()))
        known = await self._known_sources(
            message, [(src, key) for src, key in keyed if key not in done])
        for src, key in keyed:
            album = getattr(src, 'album', None)
            if key in known and album is not None:
                seen[album.url] = seen.get(album.url, 0) + 1
        outcomes, albums = [], {}
        try:
            for src, key in keyed:
                if key in done:
                    continue
                album = getattr(src, 'album', None)
                status = None
                if album is not None:
                    status = albums.get(album.url)
                    if status is None:
                        status = albums[album.url] = self._album_status(
                            message, album, skipped.get(album.url, 0),
                            seen.get(album.url, 0))
                if key in known:
                    outcome = await self._already_known(
                        src, message, status, known[key])
                else:
                    outcome = await self._ingest(src, message, tags, status)
                if outcome.emoji not in {o.emoji for o in outcomes}:
                    await self._react(message, outcome.emoji)
                outcomes.append(outcome)
                if not outcome.retryable:
                    done.add(key)
        except asyncio.CancelledError:
            for status in albums.values():
                status.halt()       # stopped: say where
            raise
        finally:
            for status in albums.values():
                await status.finish()
        await self._settle(message, outcomes, attempts, tags, keys, done)

    def _album_status(self, message, album, skipped=0, known=0):
        """The AlbumStatus for one album's files, posting where _report
        would. `skipped` of them settled in an earlier attempt, `known`
        are in the index from an earlier time."""
        return AlbumStatus(
            album,
            post=functools.partial(self._report, message),
            edit=functools.partial(self._edit_report, message),
            room=2000 - len(self._report_suffix(message)),
            skipped=skipped, known=known)

    # ── Links fetched before ───────────────────────────────────────────
    async def _known_sources(self, message, keyed):
        """{settled key: duplicate description} for each link file of
        `keyed` ((source, _settled_key) pairs) the index already holds from
        an earlier time — by the link it came from (bots_common/
        sources.py), so it is known before a byte is downloaded. Without an
        answer from the index, nothing is known and everything is fetched
        as before."""
        ids = {}
        for src, key in keyed:
            if isinstance(src, _UrlSource):
                sid = sources.source_id(src.url)
                if sid:
                    ids[key] = sid
        if not ids:
            return {}
        try:
            answer = await self.index.known_sources(ids.values())
        except Exception as e:
            logging.warning("ingest: couldn't ask the index which links of "
                            "message %s it has seen: %s", message.id, e)
            return {}
        known = {key: answer[sid] for key, sid in ids.items()
                 if sid in answer}
        if known:
            logging.info("ingest: message %s — %d file(s) are in the index "
                         "from an earlier time, not downloaded again",
                         message.id, len(known))
        return known

    async def _already_known(self, src, message, status, duplicate):
        """Settle a link file the index holds already, without fetching it:
        an album counts it in its status, a lone link says which item."""
        if status is None:
            await self._report(
                message, f"♻️ `{src.filename}` — not downloaded, "
                         f"{self._describe_duplicate(duplicate)}")
        return _Outcome(DUPLICATE)

    # ── Index login backoff ────────────────────────────────────────────
    async def _backing_off(self, message):
        """While the index client cools down from a rejected app
        password, nothing is tried: every call would be refused. Reacts ⏳
        and returns the retryable outcome; None when not backing off."""
        if not self.index.blocked():
            return None
        await self._react(message, BACKOFF)
        return _Outcome(BACKOFF, True, "the index login is backing off")

    async def _auth_failed(self, message, where, what=None, say=None):
        """The index rejected the app password (the client starts its
        cooldown). Logs it, reports it on `what` (a file or link; without
        one the caller reports the outcome itself) and returns the
        retryable outcome, so the retry queue tries again later. `say`
        is where the line goes, _report by default."""
        wait = self.index.blocked()
        logging.exception("%s: index auth failed; backing off %.0fs",
                          where, wait)
        if what:
            say = say or functools.partial(self._report, message)
            await say(f"⏳ {what} — index login failed, "
                      f"backing off {wait:.0f}s")
        return _Outcome(BACKOFF, True, "the index rejected our login")

    # ── Retry queue ────────────────────────────────────────────────────
    async def _settle(self, message, outcomes, attempts, tags, keys=None,
                      done=None):
        """Close out a message: queue a retry when any outcome was a
        transient failure, otherwise clear the queued marker. `keys` and
        `done` ride along with the retry (see _handle_message)."""
        retryable = [o for o in outcomes if o.retryable]
        if not retryable:
            await self._unreact(message, QUEUED)
            return
        if self._retry is None:      # retries disabled — the ❌ stands
            return
        reason = retryable[0].reason or "a transient failure"
        if len(retryable) > 1:
            reason += f" (+{len(retryable) - 1} more)"
        delay = await self._retry.schedule(message.channel.id, message.id,
                                           reason, attempts, tags, keys,
                                           done)
        if delay is None:
            await self._unreact(message, QUEUED)
            await self._report(
                message,
                f"❌ giving up after {attempts + 1} attempt(s) — {reason}")
            return
        await self._react(message, QUEUED)
        await self._report(
            message,
            f"🔁 retrying in {parsing.format_duration(delay)} "
            f"(attempt {attempts + 2}/{config.INGEST_RETRY_ATTEMPTS + 1}) "
            f"— {reason}")

    async def _retry_loop(self):
        """Redrive due entries from the retry queue.

        Nothing is drained while the index auth backoff is active: the
        entries would only fail the same way and burn an attempt each.
        """
        await self.wait_until_ready()
        while not self.is_closed():
            await asyncio.sleep(config.INGEST_RETRY_POLL)
            if self.index.blocked():
                continue
            for entry in await self._retry.due():
                try:
                    await self._retry_one(entry)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logging.exception("retry: attempt for message %s failed",
                                      entry.get('message_id'))
                    # Claiming already removed it; put it back so a blip on
                    # Discord's side doesn't silently end the retry. The
                    # attempt count came back incremented, so a permanently
                    # broken entry still runs out of budget.
                    await self._retry.schedule(
                        entry['channel_id'], entry['message_id'],
                        "the retry attempt itself failed",
                        entry['attempts'], entry.get('tags'),
                        entry.get('keys'), entry.get('done'))

    async def _retry_one(self, entry):
        channel = self.get_channel(entry['channel_id']) \
            or await self.fetch_channel(entry['channel_id'])
        try:
            message = await channel.fetch_message(entry['message_id'])
        except discord.NotFound:
            logging.info("retry: message %s is gone — dropping it",
                         entry['message_id'])
            return
        await self._unreact(message, QUEUED)
        logging.info("retry: attempt %d for message %s (%s)",
                     entry['attempts'] + 1, message.id,
                     entry.get('reason'))
        await self._stoppable(message, self._handle_message(
            message, attempts=entry['attempts'],
            tags=entry.get('tags') or None,
            keys=entry.get('keys') or None, done=entry.get('done')))

    # ── Source discovery ───────────────────────────────────────────────
    async def _gather_sources(self, message, keys=None):
        """Everything ingestible in a message: attachments (incl. forwarded
        snapshots), direct media links in the text, the files of a Bunkr
        album, a MEGA folder or a GoFile folder, a MEGA file, and media
        behind embeds (GIF picker, unfurled image/GIF links). Returns
        (sources, tag_text, urls) — tag_text is the author's text with URLs
        removed, so a link post can carry a tag list too; urls feed the
        yt-dlp fallback when nothing was directly ingestible, and leave out
        the albums and every MEGA and GoFile link, which are settled here
        (yt-dlp refuses GoFile outright; a keyless MEGA link is settled by
        _handle_message, which asks for its key). `keys` fill in the
        keys the sender sent for keyless MEGA links."""
        sources, seen = [], set()
        texts = [message.content or '']
        attachments = list(message.attachments)
        embeds = _message_embeds(message)
        for snapshot in message.message_snapshots:
            attachments.extend(snapshot.attachments)
            texts.append(getattr(snapshot, 'content', None) or '')
        sources.extend(attachments)

        urls = [mega.complete(u, keys)
                for text in texts for u in parsing.extract_urls(text)]
        for url in urls:
            fname = parsing.media_url_info(url, config.ALLOWED_EXT)
            if fname and url not in seen:
                seen.add(url)
                sources.append(_UrlSource(url, fname))
        albums = await self._read_albums(
            message, [u for u in urls if u not in seen
                      and not mega.needs_key(u)])
        sources.extend(self._album_sources(albums, seen))
        urls = [u for u in urls if u not in albums and not mega.is_link(u)
                and not gofile.is_link(u)]
        # First call compiles every extractor's URL regex — off the loop.
        claimed = set(await asyncio.to_thread(resolver.filter_resolvable,
                                              list(dict.fromkeys(urls)))) \
            if urls and self._resolver_enabled() else set()
        served = await self._sniff_links(
            [u for u in urls if u not in seen and u not in claimed])
        for url, (fetch_url, fname) in served.items():
            seen.update((url, fetch_url))
            sources.append(_UrlSource(fetch_url, fname))

        # Page links (Tenor, image hosts) carry their media in an embed,
        # which Discord unfurls asynchronously — it may not exist yet at
        # message time. Wait for the embeds of the links nothing else took;
        # the ones a yt-dlp extractor claims don't need one.
        pages = [u for u in dict.fromkeys(urls)
                 if u not in seen and u not in claimed]
        if pages:
            embeds = await self._await_unfurls(message, pages,
                                               seen | set(urls))

        for embed in embeds:
            if embed.url and embed.url in seen:
                continue   # the raw link itself is already being ingested
            for candidate in self._embed_media(embed):
                fname = candidate and parsing.media_url_info(candidate,
                                                             config.ALLOWED_EXT)
                if not fname or candidate in seen:
                    continue
                seen.add(candidate)
                if embed.url:
                    seen.add(embed.url)
                sources.append(_UrlSource(candidate, fname))
                break

        return sources, parsing.strip_urls(message.content), urls

    @staticmethod
    def _album_sources(albums, seen):
        """The _UrlSource of every file in `albums` not in `seen` (which
        this updates). A grouped album's files carry it, so they report
        into its one status message; a single MEGA file reports on its
        own."""
        sources = []
        for url, album in albums.items():
            group = album if album.grouped else None
            for link, fname in album.files:
                # A single MEGA file's link is the album's own link.
                if link not in seen:
                    seen.add(link)
                    sources.append(_UrlSource(link, fname, group))
            seen.add(url)
        return sources

    async def _read_albums(self, message, urls):
        """{url: albums.Album} for the Bunkr albums, the MEGA links (with
        their key) and the GoFile links among `urls`, each read into the
        files it holds — at most DISCORD_ALBUM_MAX_FILES of an album's or
        folder's.

        A link nothing comes of is settled here, with its 🚫 and its
        reason. No later path could do better — yt-dlp has no Bunkr or
        MEGA support and refuses GoFile — so these links are not handed
        on. What an album with files leaves out is said at the top of its
        status message, once its files are ingested (_ingest_all). With
        albums turned off (0), only MEGA and GoFile links are read: a
        folder is then refused here, a single MEGA file or a GoFile folder
        of one still taken.
        """
        urls = [u for u in urls if config.ALBUM_MAX_FILES or mega.is_link(u)
                or gofile.is_link(u)]
        if not urls:
            return {}
        albums = await self._downloader.read_albums(
            urls, config.ALLOWED_EXT, config.ALBUM_MAX_FILES)
        for url, album in albums.items():
            if not album.files:
                await self._report(message, f"🚫 <{url}> — {album.note()}")
                await self._react(message, UNSUPPORTED)
        return albums

    async def _sniff_links(self, urls):
        """{url: (fetch_url, filename)} for links that name no file but
        serve one — a CDN path like `…/ab/cd/<md5>` can be an mp4,
        and only the server's Content-Type says so. Discord's unfurler
        asks the server; so does this, with one HEAD per link.

        The caller leaves out the links a yt-dlp extractor claims (YouTube,
        TikTok, …), so those are never asked. In practice this is the few
        links per message that would otherwise have gone to yt-dlp's
        metadata probe — which can't see a bare file as media, because it
        has no codec or height to show.
        """
        candidates = list(dict.fromkeys(urls))
        if not candidates:
            return {}
        return await self._downloader.sniff_links(candidates,
                                                  config.ALLOWED_EXT)

    @staticmethod
    async def _await_unfurls(message, pages, others):
        """The message's embeds, once Discord has unfurled `pages`.

        Discord adds a link's embed with a MESSAGE_UPDATE, often seconds
        after the message — longer for several links or a slow site.
        discord.py applies that update to the cached message object the
        bot was handed, so this polls the object itself, for at most
        EMBED_UNFURL_WAIT seconds, and asks the API once more at the end
        if an embed is still missing (a message not in the cache, such as
        a redrive's, never changes in place).

        A page that never gets an embed (a dead link, a site without
        preview tags) costs the full wait before yt-dlp gets its turn.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + config.EMBED_UNFURL_WAIT
        while True:
            embeds = _message_embeds(message)
            if _unfurled(pages, embeds, others):
                return embeds
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(EMBED_POLL_SECONDS, remaining))
        with contextlib.suppress(discord.HTTPException):
            message = await message.channel.fetch_message(message.id)
        return _message_embeds(message)

    @staticmethod
    def _embed_media(embed):
        """Candidate direct-media URLs of one embed, best first. Thumbnails
        only count for image/GIF embeds — on article/link embeds they are
        page previews, not media anyone meant to ingest."""
        candidates = [getattr(getattr(embed, 'video', None), 'url', None),
                      getattr(getattr(embed, 'image', None), 'url', None)]
        if getattr(embed, 'type', '') in ('image', 'gifv'):
            candidates.append(
                getattr(getattr(embed, 'thumbnail', None), 'url', None))
        return [c for c in candidates if c]

    # ── Link fallback: yt-dlp ──────────────────────────────────────────
    async def _resolve_and_ingest(self, message, urls, user_tags,
                                  done=None):
        """Second chance for links with no directly ingestible media:
        yt-dlp, logged in with whatever the index stores for the link's
        site. A link a real extractor claims is resolved straight away; one
        that only the generic extractor would take is probed first.
        Returns (handled, outcomes) — handled is False when there is
        nothing to try and the caller posts the 🚫. A link in `done`
        settled in an earlier attempt and is skipped; one that settles now
        is added (see _ingest_all)."""
        done = set() if done is None else done
        if not self._resolver_enabled():
            return False, []
        # First call compiles every extractor's URL regex — off the loop.
        claimed = set(await asyncio.to_thread(resolver.filter_resolvable,
                                              urls))
        plan = self._plan_links(urls, claimed)
        if not plan:
            return False, []
        # Checked before anything downloads, so no transfer is spent on a
        # file the index cannot accept right now.
        backoff = await self._backing_off(message)
        if backoff:
            return True, [backoff]
        await self._react(message, DOWNLOADING)
        outcomes = []
        try:
            for url, probe in plan:
                key = _settled_key(url)
                if key in done:
                    continue
                outcome = await self._resolve_one(url, probe, message,
                                                  user_tags)
                await self._react(message, outcome.emoji)
                outcomes.append(outcome)
                if not outcome.retryable:
                    done.add(key)
        finally:
            await self._unreact(message, DOWNLOADING)
        return True, outcomes

    @staticmethod
    def _plan_links(urls, claimed):
        """(url, probe first?) for every link worth handing to yt-dlp.

        A link a real extractor claims goes straight to a download. One
        nothing claims may still hide a video only the generic extractor
        finds, but that extractor "accepts" any page, so a download must
        not start on a hunch: it is probed first, and only the first
        YTDLP_MAX_PROBES of them — a link dump must not become a crawl.
        """
        plan, probes = [], 0
        for url in dict.fromkeys(urls):
            if url in claimed:
                plan.append((url, False))
            elif probes < config.YTDLP_MAX_PROBES:
                probes += 1
                plan.append((url, True))
        return plan

    async def _resolve_one(self, url, probe, message, user_tags):
        """Resolve one link and ingest the result, falling back cleanly on
        any failure. The site login is fetched first: an index that can't
        be asked is reported as itself, never as "login required"."""
        try:
            async with site_logins.cookies_for(
                    self.index, url, tempfile.gettempdir(),
                    config.YTDLP_COOKIES) as login:
                res = await self._run_resolver(url, probe, login, message)
        except AuthError:
            return await self._auth_failed(message, 'resolver', f"<{url}>")
        except IndexUnavailable as e:
            reason = f"couldn't fetch the site login — {e}"
            await self._report(message, f"❌ <{url}> — {reason}")
            return _Outcome(ERROR, True, reason)
        if isinstance(res, _Outcome):
            return res
        # The source site (youtube, tiktok, …) rides along as a tag.
        tags = list(user_tags) + ([res.site] if res.site else [])
        return await self._ingest(_LocalSource(res.path, res.filename, url),
                                  message, tags)

    async def _run_resolver(self, url, probe, login, message):
        """yt-dlp's Resolved for one link, or the _Outcome that settled it.
        `login` is the site_logins.LoginRun the download runs with."""
        if probe:
            verdict = await self._probe(url, login, message)
            if verdict is not None:
                return verdict          # not media, or a playlist
        res = await resolver.resolve_async(
            url, login, env.YtdlpSettings.from_config(config))
        if isinstance(res, resolver.Failure):
            await self._report(message, f"{res.emoji} <{url}> — {res.reason}")
            return _Outcome(res.emoji, res.retryable, res.reason)
        return res

    async def _probe(self, url, login, message):
        """Decide whether a link nothing claims has a video worth
        downloading. Returns None to go ahead, or the _Outcome that settles
        it here.

        Only the generic extractor is left for such a link, and it reads
        whatever page it is pointed at — so the address is checked first,
        exactly as a sniff checks it, and the probe fetches metadata only.
        """
        try:
            await asyncio.to_thread(sniff.require_public, url)
        except sniff.Blocked as e:
            await self._report(message, f"🚫 <{url}> — {e}")
            return _Outcome(UNSUPPORTED, False, str(e))
        try:
            meta = await asyncio.wait_for(
                asyncio.to_thread(resolver.probe, url, login.path,
                                  config.YTDLP_POT_PROVIDER),
                timeout=config.YTDLP_PROBE_TIMEOUT)
        except asyncio.TimeoutError:
            reason = (f"reading the page took longer than "
                      f"{config.YTDLP_PROBE_TIMEOUT:g}s")
            logging.info("resolver: probe of %s — %s", url, reason)
            await self._report(message, f"❌ <{url}> — {reason}")
            return _Outcome(ERROR, True, reason)
        except resolver.ResolveError as e:
            # yt-dlp's own reason for not being able to read the page,
            # which is genuinely informative — surface it verbatim.
            reason = e.reason + login.hint(e)
            await self._report(message, f"{e.emoji} <{url}> — {reason}")
            return _Outcome(e.emoji, e.retryable, reason)
        except Exception:
            logging.exception("resolver: probe of %s failed", url)
            return _Outcome(ERROR, True, "the metadata probe failed")
        if meta is None:
            return _Outcome(UNSUPPORTED)    # resolver unavailable
        if meta.is_playlist and meta.entry_count > 1:
            # Some page with several videos on it. The resolver would take
            # the first, and on a page nothing claims, "first" is whatever
            # the generic extractor happened to find first — say so instead.
            reason = (f"that page holds {meta.entry_count} videos — post a "
                      f"link to the one you mean")
            await self._report(message, f"🚫 <{url}> — {reason}")
            return _Outcome(UNSUPPORTED, False, reason)
        if not meta.has_media():
            reason = "no video behind that link"
            await self._report(message, f"🚫 <{url}> — {reason}")
            return _Outcome(UNSUPPORTED, False, reason)
        return None

    # ── MEGA links without their key ───────────────────────────────────
    @staticmethod
    def _keyless_links(message, keys=None):
        """The MEGA links in a message (and its forwarded snapshots) that
        came without their key and have none in `keys`."""
        texts = [getattr(message, 'content', None) or '']
        texts += [getattr(snapshot, 'content', None) or ''
                  for snapshot in getattr(message, 'message_snapshots',
                                          None) or ()]
        urls = [mega.complete(u, keys)
                for text in texts for u in parsing.extract_urls(text)]
        return [u for u in dict.fromkeys(urls) if mega.needs_key(u)]

    async def _ask_for_keys(self, message, urls, tags):
        """MEGA encrypts everything, names included, so a link without its
        key can't even be read: ask the sender for the key, in reply to
        the message, and wait MEGA_KEY_WAIT for it (_take_mega_key)."""
        waiting = self._pending_keys.setdefault(self._forward_key(message),
                                                [])
        for url in urls:
            if any(p.url == url for p in waiting):
                continue           # the same link, asked about already
            noun = mega.parse(url).noun
            prompt = await self._prompt(
                message,
                f"🔑 <{url}> came without its key, so I can't open the "
                f"{noun}. Send me the key — the part after `#` in the full "
                f"link — as your next message here, or reply to this one. "
                f"I'll wait {MEGA_KEY_WAIT // 60} minutes.")
            pending = _PendingKey(message, url, tags, prompt)
            waiting.append(pending)
            pending.task = asyncio.get_running_loop().create_task(
                self._expire_key(pending))
            self._key_tasks.add(pending.task)
            pending.task.add_done_callback(self._key_tasks.discard)
            logging.info("mega: %s from %s waits for its key",
                         mega.parse(url).shown, message.author.id)
        await self._react(message, KEY)

    async def _prompt(self, message, text):
        """A question for the sender, in reply to their message where they
        posted it — unlike a status line, it needs an answer there. Falls
        back to _report when the bot can't post in that channel."""
        try:
            return await message.channel.send(
                text[:2000], suppress_embeds=True,
                reference=message.to_reference(fail_if_not_exists=False))
        except discord.HTTPException:
            logging.warning("mega: could not ask for a key in reply to %s",
                            message.id, exc_info=True)
            return await self._report(message, text)

    def _drop_pending_key(self, pending):
        """Stop waiting for `pending`'s key. False when it no longer
        waited (taken, or expired)."""
        place = self._forward_key(pending.message)
        waiting = self._pending_keys.get(place) or []
        if pending not in waiting:
            return False
        waiting.remove(pending)
        if not waiting:
            self._pending_keys.pop(place, None)
        return True

    async def _expire_key(self, pending):
        await asyncio.sleep(MEGA_KEY_WAIT)
        if not self._drop_pending_key(pending):
            return
        await self._unreact(pending.message, KEY)
        await self._react(pending.message, UNSUPPORTED)
        await self._report(
            pending.message,
            f"🚫 <{pending.url}> — no key arrived within "
            f"{MEGA_KEY_WAIT // 60} minutes. Post the full link, with the "
            f"part after `#`, to try again.")

    async def _take_mega_key(self, message):
        """When `message` is the key to one of its author's keyless MEGA
        links here, open that link with it and ingest what it holds, under
        the tags its own message carried. True when the message was taken
        as a key, so nothing else is done with it (a key would otherwise
        pass for a one-word tag list).

        A reply to the link or to the bot's question picks that link;
        otherwise each waiting link the key's length fits is tried, oldest
        first. A key that opens none of them is said to be wrong, and the
        links keep waiting."""
        waiting = self._pending_keys.get(self._forward_key(message))
        key = mega.parse_key(message.content) if waiting else None
        fits = [p for p in waiting if mega.key_fits(p.url, key)] \
            if key else []
        if not fits:
            return False
        replied = getattr(getattr(message, 'reference', None),
                          'message_id', None)
        if replied:
            fits.sort(key=lambda p: replied not in (
                p.message.id, getattr(p.prompt, 'id', None)))
        for pending in fits:
            url = mega.with_key(pending.url, key)
            if await self._downloader.key_opens(url) is False:
                continue
            if not self._drop_pending_key(pending):
                continue           # it expired while MEGA was asked
            pending.task.cancel()
            await self._react(message, KEY)
            await self._stoppable(pending.message,
                                  self._ingest_keyed(pending, key, url))
            return True
        await self._react(message, ERROR)
        what = "that MEGA link" if len(fits) == 1 \
            else "any of the MEGA links waiting for one"
        await self._prompt(message, f"❌ That key doesn't open {what}. Check "
                                    f"it and send it again.")
        return True

    async def _ingest_keyed(self, pending, key, url):
        """A keyless MEGA link, opened with the key its sender sent:
        ingested as if the full link had been in its message, with that
        message's reactions and tags. The key rides along with a retry."""
        message = pending.message
        await self._unreact(message, KEY)
        albums = await self._read_albums(message, [url])
        sources = self._album_sources(albums, set())
        if not sources:
            return                 # _read_albums said why
        keys = {mega.parse(pending.url).handle: key}
        backoff = await self._backing_off(message)
        if backoff:
            await self._settle(message, [backoff], 0, pending.tags, keys)
            return
        await self._ingest_all(message, sources, pending.tags, 0, keys)

    # ── Stopping a message's ingest ────────────────────────────────────
    #
    # A 🛑 on a message (from its author, or from someone who may delete
    # it anyway), or deleting the message, stops everything the bot is
    # doing or will do for it: the downloads running now, a queued retry,
    # a forward waiting for its tags, MEGA links waiting for their key.
    # What is already in the index stays. Without this, the only way to
    # stop a 500-file MEGA folder was to stop the bot.

    def _track(self, message_id, task):
        """Register `task` as work for the message, until it ends."""
        self._running.setdefault(message_id, set()).add(task)

        def done(task):
            tasks = self._running.get(message_id)
            if tasks is not None:
                tasks.discard(task)
                if not tasks:
                    del self._running[message_id]
        task.add_done_callback(done)

    async def _stoppable(self, message, work):
        """Run `work` (a coroutine: the ingest for `message`) as a task of
        its own, registered under the message, so _stop can end it alone —
        cancelling the caller would take the event handler or the whole
        retry loop with it. A stop is not an error: it returns quietly.
        Work for a message stopped before is not started at all."""
        if message.id in self._stopped:
            work.close()
            logging.info("stop: not starting message %s — it was stopped",
                         message.id)
            return
        task = asyncio.get_running_loop().create_task(work)
        self._track(message.id, task)
        try:
            await task
        except asyncio.CancelledError:
            if not task.cancelled() or asyncio.current_task().cancelling():
                raise               # we are being cancelled ourselves

    def _waiting_keys(self, message_id):
        """The _PendingKeys of the message's keyless MEGA links."""
        return [p for waiting in self._pending_keys.values() for p in waiting
                if p.message.id == message_id]

    async def _has_work(self, channel_id, message_id):
        """Whether anything is running, queued or waiting for the message."""
        if message_id in self._running or self._waiting_keys(message_id):
            return True
        return self._retry is not None \
            and await self._retry.queued(channel_id, message_id)

    async def _stop(self, channel_id, message_id):
        """Stop everything for one message (see above). Returns what was
        stopped, in words, or '' when there was nothing."""
        self._stopped[message_id] = None
        while len(self._stopped) > STOPPED_MEMORY:
            del self._stopped[next(iter(self._stopped))]
        stopped = []
        tasks = self._running.pop(message_id, set())
        for task in tasks:
            task.cancel()
        if tasks:
            # Let them wind down (a folder's status says where it stopped)
            # before the retry is dropped: one may have just queued it.
            await asyncio.wait(tasks)
            stopped.append("nothing more is downloaded")
        keys = self._waiting_keys(message_id)
        for pending in keys:
            if self._drop_pending_key(pending):
                pending.task.cancel()
        if keys:
            stopped.append("no more waiting for the MEGA key")
        if self._retry is not None \
                and await self._retry.drop(channel_id, message_id):
            stopped.append("its retry is cancelled")
        if stopped:
            logging.info("stop: message %s — %s", message_id,
                         ", ".join(stopped))
        return ", ".join(stopped)

    async def on_raw_reaction_add(self, payload):
        """🛑 on a message in the ingest channel or a DM stops its ingest
        (_stop). Raw, because the message is rarely in the cache."""
        if str(payload.emoji) != STOP \
                or (self.user and payload.user_id == self.user.id):
            return
        dm = payload.guild_id is None
        if not dm and payload.channel_id != config.INGEST_CHANNEL_ID:
            return
        if not await self._has_work(payload.channel_id, payload.message_id):
            return
        try:
            channel = self.get_channel(payload.channel_id) \
                or await self.fetch_channel(payload.channel_id)
            message = await channel.fetch_message(payload.message_id)
        except discord.HTTPException:
            logging.warning("stop: could not read message %s",
                            payload.message_id, exc_info=True)
            return
        member = payload.member
        if not dm and payload.user_id != message.author.id and not (
                member is not None
                and channel.permissions_for(member).manage_messages):
            logging.info("stop: ignoring 🛑 from %s on message %s — not its "
                         "author", payload.user_id, message.id)
            return
        stopped = await self._stop(payload.channel_id, message.id)
        if not stopped:
            return
        for emoji in (DOWNLOADING, QUEUED, KEY):
            await self._unreact(message, emoji)
        await self._react(message, STOP)
        who = (member or message.author).display_name
        await self._report(message, f"🛑 Stopped by **{who}** — {stopped}. "
                                    f"What's already in the index stays.")

    async def on_raw_message_delete(self, payload):
        """A deleted message is stopped too: there is nothing left to
        retry from, and the sender asked for it to be gone."""
        await self._stop_deleted(payload.channel_id, payload.guild_id,
                                 [payload.message_id])

    async def on_raw_bulk_message_delete(self, payload):
        await self._stop_deleted(payload.channel_id, payload.guild_id,
                                 list(payload.message_ids))

    async def _stop_deleted(self, channel_id, guild_id, message_ids):
        for message_id in message_ids:
            if not await self._has_work(channel_id, message_id):
                continue
            stopped = await self._stop(channel_id, message_id)
            if stopped and guild_id is not None:
                # A DM's files are private: its deletion is only logged.
                await self._log(f"🛑 A message in <#{channel_id}> was "
                                f"deleted while I was on it — {stopped}.")

    # ── Forward tag grace window ───────────────────────────────────────
    async def _apply_pending_tags(self, message):
        """Text-only message: when it parses as a tag list and the author
        has forwards waiting in their grace window, tag them all."""
        tags = parsing.parse_message_tags(message.content)
        if not tags:
            return
        pending = self._pending_forwards.pop(self._forward_key(message), None)
        if not pending:
            return
        for entry in pending:
            entry.tags = tags
            entry.event.set()
        await self._react(message, TAGGED)
        await self._report(
            message,
            f"🏷️ tags `{', '.join(tags)}` from **{message.author.display_name}** "
            f"applied to {len(pending)} waiting forward(s)")

    @staticmethod
    def _forward_key(message):
        return (message.channel.id, message.author.id)

    def _schedule_forward_ingest(self, message, attachments, attempts=0,
                                 keys=None):
        entry = _PendingForward()
        self._pending_forwards.setdefault(self._forward_key(message),
                                          []).append(entry)
        task = self.loop.create_task(
            self._ingest_forward(message, attachments, entry, attempts, keys))
        self._forward_tasks.add(task)
        task.add_done_callback(self._forward_task_done)
        self._track(message.id, task)

    def _forward_task_done(self, task):
        self._forward_tasks.discard(task)
        if not task.cancelled() and task.exception():
            logging.error("ingest: forward grace-window task crashed",
                          exc_info=task.exception())
            self.loop.create_task(self._log(
                "❌ a forward ingest task crashed — check the container logs"))

    async def _ingest_forward(self, message, attachments, entry, attempts=0,
                              keys=None):
        """Wait for the author's follow-up tag message (or the grace-window
        timeout), then ingest the forwarded attachments."""
        try:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(entry.event.wait(),
                                       config.FORWARD_TAG_WAIT)
        finally:
            # Timeout (or 🛑) path: the entry is still registered — retire
            # it, so a tag list sent later doesn't count a stopped forward.
            key = self._forward_key(message)
            lst = self._pending_forwards.get(key)
            if lst and entry in lst:
                lst.remove(entry)
                if not lst:
                    del self._pending_forwards[key]
        backoff = await self._backing_off(message)
        if backoff:
            await self._settle(message, [backoff], attempts, entry.tags, keys)
            return
        await self._ingest_all(message, attachments, entry.tags, attempts,
                               keys)

    # ── Ingest ─────────────────────────────────────────────────────────
    async def _ingest(self, att, message, user_tags, status=None):
        """Download one attachment and upload it to the index; returns the
        _Outcome describing the result. The message author is the Discord
        user who posted (or forwarded) the attachment — when they linked
        their Discord account to an index account, the index entry is owned
        by that user instead of the bot account. A DM's is stored private
        to that user, and refused when there is none. `user_tags` (a list)
        is applied on top of INGEST_TAGS; all attachments of a message get
        the same tags.

        With `status` (an AlbumStatus) the result is a line in the album's
        message, and who it was indexed for, and under which tags, is said
        once at its top instead of on every line."""
        say = status.add if status else functools.partial(self._report,
                                                            message)
        size_mb = (att.size or 0) / 1e6
        label = f"`{att.filename}`" + (f" ({size_mb:.1f} MB)" if size_mb else "")
        ext = parsing.file_ext(att.filename)
        if ext not in config.ALLOWED_EXT:
            logging.info("ingest: skipping %s (unsupported type)", att.filename)
            if getattr(att, 'path', None):   # yt-dlp temp file, ours to drop
                with contextlib.suppress(FileNotFoundError):
                    os.remove(att.path)
            await say(f"🚫 {label} — unsupported type")
            return _Outcome(UNSUPPORTED)
        private = self._is_dm(message)
        tags = parsing.merge_tags(user_tags, parsing.split_tags(config.INGEST_TAGS))
        # A _LocalSource (yt-dlp) is already on disk; everything else is
        # downloaded first. Either way the temp file is ours to delete.
        local = getattr(att, 'path', None)
        tmp = local or os.path.join(tempfile.gettempdir(),
                                    f"ingest-{uuid.uuid4().hex}.{ext}")
        step = "the download"     # for a network error: where it happened
        try:
            # Asked before a byte is downloaded.
            uploaded_for = await self.index.lookup_discord_user(
                message.author.id)
            if private and not uploaded_for:
                # _handle_message turned unlinked DMs away, but the link can
                # be removed while a forward waits or a download runs — and
                # an unowned private item would land, encrypted, in the bot
                # account's own library.
                await self._tell_unlinked(message)
                return _Outcome(UNSUPPORTED)
            owner = uploaded_for or config.INDEX_BOT_USERNAME
            logging.info("ingest: %s (%.1f MB) from %s as %s%s",
                         att.filename, size_mb, message.author.id, owner,
                         " (private)" if private else "")
            if not local:
                await self._downloader.download(att, tmp)
            step = "the upload to the index"
            source = (sources.source_id(att.url)
                      if isinstance(att, _UrlSource) else None)
            result = await self.index.upload(tmp, att.filename, tags,
                                             uploaded_for=uploaded_for,
                                             private=private, source=source)
        except AuthError:
            return await self._auth_failed(message, 'ingest', label, say)
        except IndexUnavailable as e:
            reason = f"couldn't look up who posted it — {e}"
            await say(f"❌ {label} — {reason}")
            return _Outcome(ERROR, True, reason)
        except sniff.Blocked as e:
            # A link to a host that isn't on the public internet. Say which,
            # since the sender may simply have pasted a LAN URL by accident.
            await say(f"🚫 {label} — {e}")
            return _Outcome(UNSUPPORTED)
        except TooLarge as e:
            size = f" ({e.size / 1e6:.0f} MB)" if e.size else ""
            await say(f"🚫 {label}{size} is over the "
                      f"{config.LINK_MAX_BYTES / 1e6:.0f} MB link limit")
            return _Outcome(UNSUPPORTED)
        except NotAFile as e:
            # A file host's viewer page, or one it no longer lays out the
            # way the bot reads it: a settled answer, not a retry.
            await say(f"🚫 {label} — {e}")
            return _Outcome(UNSUPPORTED, False, str(e))
        except TryLater as e:
            # A host refusing for now (MEGA's transfer quota): the retry
            # queue tries again later.
            await say(f"⏳ {label} — {e}")
            return _Outcome(ERROR, True, str(e))
        except aiohttp.ClientResponseError as e:
            logging.warning("ingest: download of %s failed HTTP %s",
                            att.filename, e.status)
            reason = (f"couldn't fetch the file (source returned "
                      f"HTTP {e.status})")
            await say(f"❌ {label} — {reason}")
            # 5xx/429 is the source having a bad moment; a 404/410 is not
            # going to start existing later.
            return _Outcome(ERROR, e.status >= 500 or e.status == 429, reason)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logging.warning("ingest: %s of %s failed: %s: %s", step,
                            att.filename, type(e).__name__, e)
            reason = f"network error during {step} ({type(e).__name__})"
            await say(f"❌ {label} — {reason}")
            return _Outcome(ERROR, True, reason)
        except Exception as e:
            logging.exception("ingest: failed for %s", att.filename)
            await say(f"❌ {label} — {type(e).__name__} (see container log)")
            return _Outcome(ERROR)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.remove(tmp)
        logging.info("ingest: %s → %s", att.filename, result.status)
        if result.status == 'ok':
            how = "privately for" if private else "for"
            if status:
                status.indexed_as(f"Indexed {how} **{owner}** — tags: `{tags}`")
                await say(f"✅ {label}")
            else:
                await say(f"✅ {label} indexed {how} **{owner}** — tags: `{tags}`")
            return _Outcome(OK)
        if result.status == 'duplicate':
            await say(f"♻️ {label} — {self._duplicate_note(result)}")
            return _Outcome(DUPLICATE)
        reason = result.detail or 'the index rejected the upload'
        await say(f"❌ {label} — {reason}")
        return _Outcome(ERROR, result.retryable, reason)

    @classmethod
    def _duplicate_note(cls, result):
        """Human line for a rejected duplicate.

        The index names the item the file collided with, so say which one
        and link it. A private collision is reported without
        its tags or owner — the index withholds them on purpose, and a
        Discord channel is the wrong place to learn what is sitting in
        someone else's private library.
        """
        return cls._describe_duplicate(result.duplicate)

    @staticmethod
    def _describe_duplicate(dup):
        """_duplicate_note for the index's description of the item."""
        if not dup or not dup.get('filepath'):
            if dup and dup.get('is_private'):
                return (f"already indexed as a private item "
                        f"(#{dup.get('id', '?')})")
            return "already indexed (duplicate)"
        link = parsing.media_link(config.INDEX_PUBLIC_URL, dup['filepath'])
        note = (f"already indexed as [#{dup.get('id', '?')}]({link}) for "
                f"**{dup.get('uploaded_by') or 'Unknown'}**")
        tag_links = parsing.format_tag_links(dup.get('tags'),
                                             config.INDEX_PUBLIC_URL)
        return f"{note} — tags: {tag_links}" if tag_links else note

    # ── Reactions / lifecycle ──────────────────────────────────────────
    @staticmethod
    async def _react(message, emoji):
        with contextlib.suppress(discord.HTTPException):
            await message.add_reaction(emoji)

    async def _unreact(self, message, emoji):
        with contextlib.suppress(discord.HTTPException):
            await message.remove_reaction(emoji, self.user)

    async def close(self):
        await self.index.close()
        await self._downloader.close()
        if self._retry is not None:
            with contextlib.suppress(Exception):
                await self._retry.close()
        await super().close()


if __name__ == '__main__':
    IndexBot().run(config.BOT_TOKEN)
