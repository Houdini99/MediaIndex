"""Fetching a URL a bot was handed, onto disk.

Both bots download files they were sent a link to: the Discord bot for
attachments, embeds and links in a message, the Telegram bot for links.
They share how that fetch is made —

  * **Streaming, not buffering.** Bytes go to disk in 1 MiB chunks. The
    obvious `await resp.read()` would put a whole video in the container's
    memory first, and the bot containers are deliberately small.
  * **Public addresses only.** The bots sit on `proxy` and `backend`, so
    without `require_public` (bots_common/sniff.py), a link ending in
    `.jpg` would be a way to make one fetch `http://web:5001/…`, or any of
    the stack's internal services, and put the answer in the sender's
    library. Redirects are followed by hand (sniff.follow_public) so
    every hop is checked.
  * **A cap that is enforced twice.** `Content-Length` is checked before a
    byte is written, and the running total is checked again during the
    transfer: a chunked response carries no length to trust, and the
    sender chooses the URL.
  * **A file, not a page.** A link can end in `.mp4` and still answer
    with a web page (a file host's viewer, a login wall). An HTML answer
    is refused rather than saved under the video's name.
  * **Hosts that sign their files.** A Bunkr or Filester link is a page
    whose file needs a fresh token; fetch() asks for one right before the
    transfer (bots_common/bunkr.py, bots_common/filester.py). A Bunkr
    album is read into its files' links first (Downloader.read_albums).
  * **MEGA.** A MEGA link is read into its file, or its folder's files,
    first (Downloader.read_albums too). Each file then comes through
    Real-Debrid when the bot has an account there — over Cloudflare WARP
    only, the link included (bots_common/realdebrid.py) — and otherwise
    straight from MEGA, decrypted on the way to disk
    (bots_common/mega.py).
  * **GoFile.** A GoFile link is a folder, read into its files first
    (Downloader.read_albums as well). Each file is asked of GoFile's API
    again right before the transfer, with the guest account's cookie
    (bots_common/gofile.py).

— and the Downloader that owns the session both use. Each bot subclasses
it with what it does around the fetch (the Discord bot re-signs an
expired CDN link and tries once more).
"""
import asyncio
import logging
import time

import aiohttp

from . import bunkr, filester, gofile, mega, parsing, sniff
from .resolver import PROGRESS_INTERVAL

#: Content types that mean "you got the web page, not the file".
_PAGE_TYPES = frozenset({'text/html', 'application/xhtml+xml'})

#: File hosts whose links are pages in front of a file that needs a fresh
#: token. Each module offers is_file_link, sniff_link (named at message
#: time), file_url (tokened at download time) and Unreadable.
_TOKEN_HOSTS = (bunkr, filester)


def _token_host(url):
    """The module that fetches `url`'s file, when it is one of
    _TOKEN_HOSTS' file links; else None."""
    return next((h for h in _TOKEN_HOSTS if h.is_file_link(url)), None)


class TooLarge(Exception):
    """The response is over the configured cap. Carries the size when the
    server declared one, so the reply can name it."""

    def __init__(self, size=None):
        super().__init__("the file is over the size limit")
        self.size = size


class NotAFile(Exception):
    """The link answered with a web page instead of the file it seemed to
    name, or with a page the bot could not find the file on. The message
    is shown to the sender."""


class TryLater(Exception):
    """The host refuses for now — a download quota, a rate limit,
    maintenance — and the same download can work later. The message is
    shown to the sender."""


class Downloader:
    """Owns a bot's download session for the bot's lifetime.

    The session is created lazily on first use and closed by the bot's
    shutdown, which is why this is an object rather than a handful of
    free functions.
    """

    def __init__(self, debrid=None):
        self._session = None
        # A realdebrid.RealDebrid when REAL_DEBRID_API_KEY is set: MEGA
        # files come through it (see fetch).
        self.debrid = debrid

    def session(self):
        """Lazy aiohttp session. No total timeout — a 400 MB video takes as
        long as it takes — but a stalled read dies."""
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None, connect=30,
                                              sock_read=120))
        return self._session

    async def close(self):
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def sniff_links(self, urls, allowed_ext):
        """{url: (fetch_url, filename)} for the first sniff.MAX_PER_MESSAGE
        distinct `urls` that name no file but serve one, asked in
        parallel — one HEAD each, every hop past `require_public` first
        (see bots_common/sniff.py).

        A Bunkr or Filester link is asked through the site's own API
        instead, since a HEAD only ever finds its page, and keeps the link
        as the URL to fetch: its file needs a token minted at download
        time (see fetch)."""
        urls = list(dict.fromkeys(urls))[:sniff.MAX_PER_MESSAGE]
        session = self.session()
        found = await asyncio.gather(*(
            (host.sniff_link if (host := _token_host(url)) else sniff.sniff)(
                session, url, allowed_ext)
            for url in urls))
        return {url: hit for url, hit in zip(urls, found) if hit}

    async def read_albums(self, urls, allowed_ext, limit):
        """{url: albums.Album} for the links among `urls` that stand for
        files to be read first, in message order and read in parallel, one
        request each:

          * Bunkr albums — the first sniff.MAX_PER_MESSAGE of them;
          * MEGA links that carry their key — the first
            mega.MAX_PER_MESSAGE: a folder becomes its files at every
            depth, a file an Album of one, not `grouped`;
          * GoFile links — the first gofile.MAX_PER_MESSAGE: a folder
            becomes its files, sub-folders included.

        The files are links fetch downloads like any other. `limit` caps
        how many are taken from each album or folder; 0 turns them off,
        while a single MEGA file, or a GoFile folder of one, is still
        read."""
        urls = list(dict.fromkeys(urls))
        albums = set([url for url in urls if limit
                      and bunkr.is_album_link(url)][:sniff.MAX_PER_MESSAGE])
        megas = set([url for url in urls if (link := mega.parse(url))
                     and link.has_key][:mega.MAX_PER_MESSAGE])
        gofiles = set([url for url in urls
                       if gofile.is_link(url)][:gofile.MAX_PER_MESSAGE])
        wanted = [url for url in urls
                  if url in albums or url in megas or url in gofiles]
        if not wanted:
            return {}
        session = self.session()
        found = await asyncio.gather(*(
            bunkr.read_album(session, url, allowed_ext, limit)
            if url in albums else
            mega.read(session, url, allowed_ext, limit)
            if url in megas else
            gofile.read(session, url, allowed_ext, limit)
            for url in wanted))
        return dict(zip(wanted, found))

    async def key_opens(self, url):
        """Whether the key in a MEGA link opens it (mega.opens): True,
        False, or None when MEGA couldn't say."""
        return await mega.opens(self.session(), url)


async def fetch(session, url, dst, label, max_bytes=None, debrid=None):
    """Stream `url` to `dst`, refusing anything over `max_bytes` (None
    means no cap). `dst` is reopened each call, so a retry cleanly
    overwrites a partial first attempt.

    A Bunkr or Filester link is swapped for a freshly tokened link to its
    file first. A MEGA file comes through `debrid` (a
    realdebrid.RealDebrid) when there is one and it can, else from MEGA
    (see _fetch_mega). A file of a GoFile folder is looked up again and
    fetched with the guest account's cookie (see _fetch_gofile).

    Raises Blocked for a URL that is not on the public internet, TooLarge
    for an oversized file, NotAFile for a web page where the file should
    be, TryLater for a host that refuses for now, and aiohttp's own errors
    (ClientResponseError for an error status) for everything else.
    """
    if mega.is_link(url):
        await _fetch_mega(session, url, dst, label, max_bytes, debrid)
        return
    if gofile.is_file_link(url):
        await _fetch_gofile(session, url, dst, label, max_bytes)
        return
    host = _token_host(url)
    if host:
        try:
            url = await host.file_url(session, url)
        except host.Unreadable as e:
            raise NotAFile(str(e)) from e
    async with sniff.follow_public(session, 'GET', url) as (_, resp):
        await _stream(resp, dst, label, max_bytes)


async def _fetch_mega(session, url, dst, label, max_bytes, debrid):
    """A MEGA file onto disk: through Real-Debrid's link when it hands
    one out, else MEGA's encrypted file, decrypted and checked on the way
    (mega.Decryptor). A Real-Debrid link that fails — an error status, or
    WARP dropping mid-transfer — falls back to MEGA too, so Real-Debrid can
    only ever add a way in. `dst` is rewritten from the start."""
    try:
        source = await mega.fetch_source(session, url, debrid)
        if source.decryptor is None:
            try:
                await _fetch_source(session, source, dst, label, max_bytes)
                return
            except aiohttp.ClientResponseError as e:
                logging.info("download: %s — Real-Debrid's link answered "
                             "HTTP %s; downloading from MEGA instead", label,
                             e.status)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logging.info("download: %s — Real-Debrid's link failed "
                             "through WARP (%s); downloading from MEGA "
                             "instead", label, type(e).__name__)
            source = await mega.fetch_source(session, url)
        await _fetch_source(session, source, dst, label, max_bytes)
    except mega.Unreadable as e:
        raise NotAFile(str(e)) from e
    except (mega.Busy, mega.Corrupt) as e:
        raise TryLater(str(e)) from e


async def _fetch_gofile(session, url, dst, label, max_bytes):
    """One file of a GoFile folder onto disk, from the store server a
    fresh look at the folder names. A store server that turns the guest
    account's token down (401, 403) gets one more try, with a new account
    and a new listing; `dst` is rewritten from the start."""
    for attempt in (0, 1):
        try:
            found = await gofile.file_source(session, url, fresh=attempt > 0)
        except gofile.Unreadable as e:
            raise NotAFile(str(e)) from e
        except gofile.Busy as e:
            raise TryLater(str(e)) from e
        if max_bytes and found.size and found.size > max_bytes:
            raise TooLarge(found.size)   # known up front: nothing transferred
        async with sniff.follow_public(session, 'GET', found.url,
                                       headers=found.headers) as (_, resp):
            if resp.status in (401, 403) and not attempt:
                logging.info("download: %s — GoFile's server answered HTTP "
                             "%s; asking again with a new guest account",
                             label, resp.status)
                continue
            await _stream(resp, dst, label, max_bytes)
        return


async def _fetch_source(session, source, dst, label, max_bytes):
    """Stream one mega.Source to disk, every hop through its proxy when
    it names one (Real-Debrid's link: WARP only)."""
    if max_bytes and source.size and source.size > max_bytes:
        raise TooLarge(source.size)   # known up front: nothing transferred
    through = {'proxy': source.proxy} if source.proxy else {}
    async with sniff.follow_public(session, 'GET', source.url,
                                   **through) as (_, resp):
        if resp.status == 509 and source.decryptor is not None:
            # MEGA's answer once this address has used up its free
            # transfer quota for the next few hours.
            raise mega.Busy("MEGA's free transfer quota for this server is "
                            "used up for now")
        await _stream(resp, dst, label, max_bytes, source.decryptor)
    logging.info("download: %s — from %s", label, source.via)


async def _stream(resp, dst, label, max_bytes, decryptor=None):
    """Write one response to disk, through `decryptor` (a
    mega.Decryptor) when there is one. Progress lands in the log every few
    seconds so a big download never looks like a hang; quick ones stay
    silent."""
    resp.raise_for_status()
    ctype = (resp.headers.get('Content-Type') or '').split(';')[0]
    if ctype.strip().lower() in _PAGE_TYPES:
        logging.info("download: %s — the link answered with a web page (%s)",
                     label, ctype)
        raise NotAFile("that link opens a web page, not the file itself")
    total = resp.content_length
    if max_bytes and total and total > max_bytes:
        # Declared too big: give up before writing anything.
        raise TooLarge(total)
    done = 0
    started = time.monotonic()
    next_log = started + PROGRESS_INTERVAL
    with open(dst, 'wb') as fh:
        async for chunk in resp.content.iter_chunked(1 << 20):
            done += len(chunk)
            if max_bytes and done > max_bytes:
                # No Content-Length, or a lying one. Stop here rather than
                # filling the disk; the caller deletes the partial file.
                raise TooLarge()
            fh.write(decryptor.update(chunk) if decryptor else chunk)
            now = time.monotonic()
            if now >= next_log:
                next_log = now + PROGRESS_INTERVAL
                logging.info(
                    "download: %s — %s", label,
                    parsing.format_progress(done, total,
                                            done / (now - started)))
    if decryptor is not None:
        decryptor.finish()           # mega.Corrupt unless it checks out
    if time.monotonic() - started >= PROGRESS_INTERVAL:
        logging.info("download: %s — complete (%.1f MB)", label, done / 1e6)
