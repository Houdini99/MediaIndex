"""GoFile links, read into the files they hold.

A GoFile link (`https://gofile.io/d/<code>`) is a folder page, even when
it holds a single video. yt-dlp used to read it; since 2026.12 it refuses
the whole site with "This website is no longer supported since it has
been determined to be primarily used for piracy", so the bots read it
themselves, the way the page's own script does (gofile.io/dist/js, as
gallery-dl 1.32 reads it, 2026-12) —

  1. `POST https://api.gofile.io/accounts` hands out a guest account's
     token. One is kept for the bot's lifetime, and replaced when GoFile
     stops taking it;
  2. `GET https://api.gofile.io/contents/<code>` lists the folder, with
     the token as `Authorization: Bearer …` and an `X-Website-Token`: a
     SHA-256 of the User-Agent, the language, the token, the current
     four-hour window and the site's salt (its wt.obf.js);
  3. each file's `link` is on one of GoFile's store servers, which serves
     it to the same token as an `accountToken` cookie.

A folder is read once, when the message arrives, into an Album, like a
MEGA folder: the images and videos it holds, its sub-folders' included
(at most MAX_FOLDERS listings), up to the caller's limit. Each file is
kept as `https://gofile.io/d/<folder id>#<file id>`, not as its store
link, which is only good with the token that listed it: download.fetch
asks for the folder again right before the transfer (file_source), so a
Telegram link parked while its sender picks tags, or a Discord retry
hours later or after a restart, still works. A listing is kept for
LISTING_TTL, so a folder's files don't each cost a request.

With albums turned off (limit 0), a folder that holds one image or video
is still taken: that is what most GoFile links are. One with more is
refused.

Every request goes through sniff.follow_public, the download included, so
the store server an answer names can't point the bot at the stack's own
services. When GoFile changes its API or its salt, the step that broke
says so in the log (`gofile:`) and the sender is told the link could not
be read, rather than handed a web page as a video.
"""
import asyncio
import collections
import hashlib
import json
import logging
import posixpath
import re
import time
import urllib.parse

import aiohttp

from . import sniff
from .albums import Album
from .parsing import file_ext

API = 'https://api.gofile.io'

_HOST_RE = re.compile(r'^(?:www\.)?gofile\.io$')
#: A folder page; the code is the short one people share, or a folder's id.
_PATH_RE = re.compile(r'^/d/(?P<id>[A-Za-z0-9][A-Za-z0-9-]{0,63})/?$')
#: A file's id, as read_folder puts it after the `#`. Anything else after
#: a `#` (someone's own anchor) leaves the link a folder link.
_FILE_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9-]{5,63}$')

#: The browser the API is asked as. The website token is a hash of it, so
#: the two always go together.
USER_AGENT = ('Mozilla/5.0 (X11; Linux x86_64; rv:146.0) Gecko/20100101 '
              'Firefox/146.0')
LANGUAGE = 'en-US'
#: The site's salt for the website token, and the seconds one token lasts.
WT_SALT = '12af056dacea0b'
WT_WINDOW = 4 * 60 * 60

#: Seconds for each API request. The download itself runs on the bot
#: session's own timeouts.
LOOKUP_TIMEOUT = 30
#: The most read from one API answer: a full page of 1000 entries is
#: well under a megabyte.
MAX_ANSWER_BYTES = 8 * 1024 * 1024
#: Entries asked for per listing — the most the site's own page asks for.
PAGE_SIZE = 1000
#: The most folder listings one link is read with, its own included.
MAX_FOLDERS = 20
#: GoFile links read per message; the rest are left alone.
MAX_PER_MESSAGE = 10
#: Seconds a listing is reused for, and how many are kept. Only what
#: the bots use of each entry is kept (_KEPT).
LISTING_TTL = 10 * 60
MAX_LISTINGS = 64
_KEPT = ('id', 'type', 'name', 'code', 'canAccess', 'link', 'size')


class Unreadable(Exception):
    """GoFile answered, but not with the folder or file the link names —
    it is gone, password-protected, or the site changed. The message is
    shown to the sender."""


class Busy(Exception):
    """GoFile is rate-limiting this address for now. The message is shown
    to the sender."""


class _Refused(Exception):
    """GoFile refused the request for a reason that a new guest account
    may get past (an expired token, a changed website token)."""


#: The guest account's token, once there is one, and the request for a
#: new one while it runs: the links of one message are read in parallel,
#: and they share it.
_account = {'token': None, 'pending': None}
#: content id → (monotonic expiry, listing, token it was listed with).
_listings = collections.OrderedDict()


def forget():
    """Drop the guest account and every listing (tests, and a store
    server that turned the token down)."""
    _account.update(token=None, pending=None)
    _listings.clear()


# ── Links ─────────────────────────────────────────────────────────────────
def _parse(url):
    """(content id, file id or '') of a GoFile link, else None."""
    if not isinstance(url, str):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or '').lower()
    if parts.scheme not in ('http', 'https') or not _HOST_RE.match(host):
        return None
    m = _PATH_RE.match(parts.path)
    if not m:
        return None
    file_id = parts.fragment if _FILE_ID_RE.match(parts.fragment) else ''
    return m.group('id'), file_id


def is_link(url):
    """True for any GoFile folder link, or one file in a folder."""
    return _parse(url) is not None


def is_file_link(url):
    """True for one file in a GoFile folder (`/d/<folder>#<file id>`),
    the links read() hands out."""
    found = _parse(url)
    return bool(found and found[1])


def file_link(content_id, file_id):
    """The link read() keeps for one file in a folder."""
    return f'https://gofile.io/d/{content_id}#{file_id}'


def source_id(url):
    """The index's source id for one file in a GoFile folder, else None."""
    found = _parse(url)
    return f'gofile:{found[1]}' if found and found[1] else None


# ── The API ───────────────────────────────────────────────────────────────
def website_token(token, now=None):
    """The `X-Website-Token` GoFile's page sends with `token`."""
    window = int((time.time() if now is None else now) // WT_WINDOW)
    data = f'{USER_AGENT}::{LANGUAGE}::{token}::{window}::{WT_SALT}'
    return hashlib.sha256(data.encode()).hexdigest()


def _headers(token=None):
    headers = {'User-Agent': USER_AGENT}
    if token:
        headers.update({'Authorization': f'Bearer {token}',
                        'X-Website-Token': website_token(token),
                        'X-BL': LANGUAGE})
    return headers


async def _answer(resp):
    """The API's JSON answer. GoFile says what went wrong in the JSON of
    a 4xx too, so it is read rather than raised; a 5xx is the site
    having a bad moment and surfaces as aiohttp's own error."""
    if resp.status >= 500:
        resp.raise_for_status()
    body = bytearray()
    async for chunk in resp.content.iter_chunked(64 * 1024):
        body += chunk
        if len(body) > MAX_ANSWER_BYTES:
            raise Unreadable("GoFile's API answered far more than a folder "
                             "listing")
    try:
        payload = json.loads(bytes(body))
    except ValueError:
        if resp.status == 429:
            raise Busy("GoFile is limiting how often I can ask right now — "
                       "try again in a while") from None
        resp.raise_for_status()
        raise Unreadable("GoFile's API did not answer with JSON — the site "
                         "may have changed") from None
    return payload if isinstance(payload, dict) else {}


async def _api(session, method, path, token=None, what='folder'):
    """The `data` of one API answer. Raises Unreadable, Busy, _Refused,
    sniff.Blocked and aiohttp's own errors."""
    async with sniff.follow_public(
            session, method, API + path, headers=_headers(token),
            timeout=aiohttp.ClientTimeout(total=LOOKUP_TIMEOUT)) as (_, resp):
        payload = await _answer(resp)
        http = resp.status
    status = payload.get('status')
    data = payload.get('data')
    if status == 'ok' and isinstance(data, dict):
        return data
    if status == 'error-notFound':
        raise Unreadable(f"that GoFile {what} doesn't exist any more")
    if status == 'error-passwordRequired':
        raise Unreadable(f"that GoFile {what} is password-protected")
    if status == 'error-rateLimit' or http == 429:
        raise Busy("GoFile is limiting how often I can ask right now — try "
                   "again in a while")
    raise _Refused(status if isinstance(status, str) and status
                   else f'HTTP {http}')


async def _token(session, fresh=False):
    """The guest account's token, made on first use (or when `fresh`).
    Reads running side by side wait for the same new account."""
    if fresh:
        _account['token'] = None
    if _account['token']:
        return _account['token']
    pending = _account['pending']
    if pending is None or pending.get_loop() is not \
            asyncio.get_running_loop():
        pending = _account['pending'] = asyncio.ensure_future(
            _new_account(session))
        pending.add_done_callback(_settled)
    # One waiter giving up (a stopped ingest) must not cancel the request
    # the others wait for.
    return await asyncio.shield(pending)


def _settled(done):
    if _account['pending'] is done:
        _account['pending'] = None


async def _new_account(session):
    try:
        data = await _api(session, 'POST', '/accounts', what='account')
    except _Refused as e:
        raise Unreadable(f"GoFile wouldn't hand out a guest account ({e}) "
                         f"— the site may have changed") from None
    token = data.get('token')
    if not isinstance(token, str) or not token:
        raise Unreadable("GoFile's guest account came without a token — the "
                         "site may have changed")
    _account['token'] = token
    logging.info("gofile: new guest account")
    return token


async def _contents(session, content_id):
    """(listing, token) for one folder or file id. An answer a new guest
    account may get past is asked once more with one."""
    query = urllib.parse.urlencode({
        'contentFilter': '', 'page': 1, 'pageSize': PAGE_SIZE,
        'sortField': 'name', 'sortDirection': 1})
    path = f"/contents/{urllib.parse.quote(content_id, safe='')}?{query}"
    for attempt in (0, 1):
        token = await _token(session, fresh=attempt > 0)
        try:
            return await _api(session, 'GET', path, token), token
        except _Refused as e:
            if attempt:
                raise Unreadable(f"GoFile won't list that folder for me "
                                 f"({e}) — the site may have changed") \
                    from None
            logging.info("gofile: %s refused with the guest account (%s); "
                         "trying a new one", content_id, e)
    raise AssertionError('unreachable')


async def _listing(session, content_id, fresh=False):
    """(listing, token) for `content_id`, reused for LISTING_TTL unless
    `fresh`."""
    now = time.monotonic()
    hit = _listings.get(content_id)
    if hit and hit[0] > now and not fresh:
        return hit[1], hit[2]
    listing, token = await _contents(session, content_id)
    listing = _slim(listing)
    _listings[content_id] = (now + LISTING_TTL, listing, token)
    _listings.move_to_end(content_id)
    while len(_listings) > MAX_LISTINGS:
        _listings.popitem(last=False)
    return listing, token


def _slim(listing):
    """A listing with only what the bots use of it and its entries."""
    slim = {k: listing[k] for k in _KEPT if k in listing}
    if listing.get('type') != 'file':
        slim['children'] = [{k: c[k] for k in _KEPT if k in c}
                            for c in _children(listing)]
    return slim


def _children(listing):
    """A folder listing's entries, in the API's order (by name). A file's
    own listing is that one file."""
    if listing.get('type') == 'file':
        return [listing]
    children = listing.get('children')
    if isinstance(children, dict):
        children = list(children.values())
    if not isinstance(children, list):
        return []
    return [c for c in children if isinstance(c, dict)]


def _name(entry):
    """An entry's filename, made safe to save under."""
    name = entry.get('name')
    if not isinstance(name, str) or not name.strip():
        name = str(entry.get('id') or 'gofile')
    return posixpath.basename(name.replace('\\', '/')).strip() or 'gofile'


def _id(entry):
    value = entry.get('id')
    return value if isinstance(value, str) and _FILE_ID_RE.match(value) \
        else None


def _check_access(listing, what):
    if listing.get('canAccess') is False:
        raise Unreadable(f"that GoFile {what} is password-protected or "
                         f"private")


# ── Reading a link ────────────────────────────────────────────────────────
async def read(session, url, allowed_ext, limit):
    """The Album behind a GoFile link: the images and videos its folder
    holds, sub-folders included, at most `limit` of them (see the module
    docstring for limit 0). A link to one file in a folder is an Album of
    that file, not `grouped`.

    Never raises: a failure comes back as an Album with no files and its
    `reason`, logged here, so the bot only has to word it.
    """
    found = _parse(url)
    try:
        if found is None:
            raise Unreadable("that is not a GoFile link")
        content_id, file_id = found
        if file_id:
            entry, _ = await _entry(session, content_id, file_id)
            name = _name(entry)
            if file_ext(name) not in allowed_ext:
                raise Unreadable(f"“{name}” is not an image or video the "
                                 f"index takes")
            return Album(url, name, [(url, name)], 1, noun='file',
                         grouped=False)
        return await _read_folder(session, url, content_id, allowed_ext,
                                  limit)
    except (Unreadable, Busy, sniff.Blocked) as e:
        reason = str(e)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
        status = getattr(e, 'status', None)
        reason = (f"GoFile answered HTTP {status}" if status
                  else f"couldn't read that GoFile folder "
                       f"({type(e).__name__})")
    logging.info("gofile: %s — %s", url, reason)
    return Album(url, reason=reason, noun='folder')


async def _read_folder(session, url, content_id, allowed_ext, limit):
    top, _ = await _listing(session, content_id)
    _check_access(top, 'folder')
    files, skipped = await _walk(session, content_id, top, deep=bool(limit))
    media = [(file_link(parent, entry_id), name)
             for parent, entry_id, name in files
             if file_ext(name) in allowed_ext]
    # Off (0), albums still let in the one file most GoFile links are.
    take = limit or (1 if len(media) == 1 else 0)
    name = top.get('name')
    title = name.strip() if isinstance(name, str) and name.strip() not in (
        '', content_id, top.get('code')) else ''
    album = Album(url, title, media[:take], len(files),
                  unsupported=len(files) - len(media),
                  over_limit=0 if not limit else max(0, len(media) - take),
                  noun='folder', grouped=take > 1 and len(media) > 1)
    shown = f'“{title}”' if title else 'that GoFile folder'
    if not media:
        album.reason = (f"{shown} has no images or videos the index takes"
                        if files else f"{shown} is empty")
    elif not take:
        album.reason = (f"{shown} holds {len(media)} images and videos, and "
                        f"folders are turned off on this bot")
    logging.info("gofile: %s (%s) — %d files%s, %d the index takes, "
                 "taking %d", url, title or content_id, len(files),
                 f", {skipped} sub-folders not read" if skipped else '',
                 len(media), len(album.files))
    return album


async def _walk(session, content_id, top, deep):
    """([(folder id, file id, name)] in a folder, sub-folders after their
    parent's own files when `deep`; how many sub-folders were left
    unread (past MAX_FOLDERS, or refused)."""
    files, queue, skipped, listed = [], collections.deque(), 0, 1
    listing, folder = top, content_id
    while True:
        for entry in _children(listing):
            entry_id = _id(entry)
            if entry_id is None:
                continue
            if entry.get('type') == 'folder':
                if deep:
                    queue.append(entry_id)
            elif entry.get('type') == 'file':
                files.append((folder, entry_id, _name(entry)))
        if not queue:
            return files, skipped
        folder = queue.popleft()
        if listed >= MAX_FOLDERS:
            skipped += 1 + len(queue)
            return files, skipped
        listed += 1
        try:
            listing, _ = await _listing(session, folder)
            _check_access(listing, 'folder')
        except Unreadable as e:
            logging.info("gofile: sub-folder %s of %s — %s", folder,
                         content_id, e)
            skipped += 1
            listing = {}


async def _entry(session, content_id, file_id, fresh=False):
    """(entry, token) for one file of a folder. A cached listing without
    it is asked for again before the file is called gone."""
    for again in ((False, True) if not fresh else (True,)):
        listing, token = await _listing(session, content_id, fresh=again)
        _check_access(listing, 'folder')
        for entry in _children(listing):
            if entry.get('id') == file_id and entry.get('type') == 'file':
                return entry, token
    raise Unreadable("that file is no longer in the GoFile folder")


# ── Downloading ───────────────────────────────────────────────────────────
class File:
    """Where one file's bytes are: `url` on a store server, the `headers`
    to ask it with, and its `size` (0 when unknown)."""
    __slots__ = ('url', 'name', 'size', 'headers')

    def __init__(self, url, name, size, headers):
        self.url, self.name, self.size, self.headers = (url, name, size,
                                                        headers)


async def file_source(session, url, fresh=False):
    """The File behind one file of a GoFile folder, as read() hands them
    out. `fresh` asks with a new guest account and a new listing, for a
    store server that turned the last token down. Raises Unreadable,
    Busy, sniff.Blocked and aiohttp's own errors."""
    found = _parse(url)
    if not found or not found[1]:
        raise Unreadable("that is not a link to a file in a GoFile folder")
    content_id, file_id = found
    if fresh:
        await _token(session, fresh=True)
    entry, token = await _entry(session, content_id, file_id, fresh)
    link = entry.get('link')
    parts = urllib.parse.urlsplit(link) if isinstance(link, str) else None
    if not parts or parts.scheme != 'https' or not parts.hostname:
        raise Unreadable("GoFile didn't hand out a download link for that "
                         "file")
    headers = {'User-Agent': USER_AGENT}
    host = parts.hostname.lower()
    if host == 'gofile.io' or host.endswith('.gofile.io'):
        # The guest token goes to GoFile's own servers only.
        headers['Cookie'] = f'accountToken={token}'
    size = entry.get('size')
    logging.info("gofile: %s is %s on %s", url, _name(entry), host)
    return File(link, _name(entry), size if isinstance(size, int) else 0,
                headers)
