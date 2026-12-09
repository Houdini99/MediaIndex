"""Filester links, turned into the file they show.

A Filester link (`https://filester.gg/d/<slug>`) is a page; yt-dlp has no
Filester support, so on its own the link ends in "Unsupported URL". The
file sits on Filester's CDN behind a token that expires after half an
hour, so no link to it can be kept: it has to be asked for at download
time, the way the page's own Download button does it (its
/js/file_dl.js, 2026-12) —

  1. `POST https://<host>/v2/api/public/download {"file_slug": "<slug>"}`
     answers with the CDN host (`server`), the file's name there (`file`),
     its original name (`name`) and a `token`;
  2. the file is `<server>/v2/<file>?token=<token>&download=true&n=<name>`.

No page is read: the slug is the link's own last segment, and the API
sits on the link's own host (filester.gg and filester.me both serve it).

download.fetch() runs this for every Filester link it is handed, so the
token is always minted right before the transfer: a Telegram link parked
while its sender picks tags, or a Discord retry hours later, still works.
`sniff_link` names the file at message time, from the same API answer,
and keeps the link itself as the URL to fetch.

Every request goes through sniff.follow_public, the download included, so
the CDN host the API names can't point the bot at the stack's own
services. When Filester changes its API, the step that broke says so in
the log (`filester:`) and the sender is told the link could not be read,
rather than handed a web page as a video.
"""
import asyncio
import json
import logging
import posixpath
import re
import urllib.parse

import aiohttp

from . import sniff
from .parsing import file_ext

#: The site's own hosts. Unlike Bunkr's, Filester's domain doesn't rotate,
#: so only the ones it serves are trusted with a request.
_HOST_RE = re.compile(r'^(?:www\.)?filester\.(?:gg|me)$')
#: A file page. (A folder is /f/<slug>: many files, not handled here.)
_FILE_RE = re.compile(r'^/d/(?P<slug>[A-Za-z0-9_-]+)/?$')

API_PATH = '/v2/api/public/download'

#: Seconds for the API request. The download itself runs on the bot
#: session's own timeouts.
LOOKUP_TIMEOUT = 30

#: The most read from an API answer, which is a couple of hundred bytes.
MAX_ANSWER_BYTES = 64 * 1024


class Unreadable(Exception):
    """Filester answered, but not with what the Download button expects —
    the file is gone, or the site changed. The message is shown to the
    sender."""


def _slug(url):
    """(host, slug) of a link to one Filester file, else None."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or '').lower()
    if parts.scheme not in ('http', 'https') or not _HOST_RE.match(host):
        return None
    m = _FILE_RE.match(parts.path)
    return (host, m.group('slug')) if m else None


def is_file_link(url):
    """True for a link to one Filester file (`/d/<slug>`)."""
    return _slug(url) is not None


def source_id(url):
    """The index's source id for a Filester file link, else None."""
    found = _slug(url)
    return f'filester:{found[1]}' if found else None


def api_file(payload):
    """(file URL, original filename) from the API's answer. The URL still
    carries its short-lived token, so it is only good for the download
    about to start."""
    if not isinstance(payload, dict):
        payload = {}
    if payload.get('success') is False:
        message = payload.get('message')
        raise Unreadable(f"Filester says: {message}"
                         if isinstance(message, str) and message.strip()
                         else "Filester refused to hand out that file")
    server, file, token = (payload.get(k) for k in ('server', 'file', 'token'))
    if not (isinstance(server, str) and server.startswith('https://')
            and isinstance(file, str) and file.strip('/')
            and isinstance(token, str) and token):
        raise Unreadable("Filester's download API answered something I don't "
                         "understand — the site may have changed")
    name = payload.get('name')
    if not isinstance(name, str) or not name.strip():
        name = file
    name = posixpath.basename(name.replace('\\', '/')).strip() or file
    query = urllib.parse.urlencode({'token': token, 'download': 'true',
                                    'n': name})
    path = urllib.parse.quote(file.strip('/'), safe='/%')
    return f"{server.rstrip('/')}/v2/{path}?{query}", name


async def _answer(resp):
    """The API's JSON answer. A 4xx carries the reason as JSON too
    (`{"success": false, "message": "File not found"}`), so it is read
    rather than raised; a 5xx or a 429 is the site having a bad moment and
    surfaces as aiohttp's own error, which the Discord bot retries."""
    if resp.status >= 500 or resp.status == 429:
        resp.raise_for_status()
    body = bytearray()
    async for chunk in resp.content.iter_chunked(16 * 1024):
        body += chunk
        if len(body) > MAX_ANSWER_BYTES:
            raise Unreadable("Filester's download API answered far more "
                             "than a download link")
    try:
        payload = json.loads(bytes(body))
    except ValueError:
        resp.raise_for_status()
        raise Unreadable("Filester's download API did not answer with JSON "
                         "— the site may have changed") from None
    if resp.status >= 400 and not (isinstance(payload, dict)
                                   and payload.get('success') is False):
        resp.raise_for_status()
    return payload


async def lookup(session, url):
    """(file URL with a fresh token, original filename) for a Filester
    link. Raises Unreadable, sniff.Blocked and aiohttp's own errors."""
    found = _slug(url)
    if not found:
        raise Unreadable("that is not a link to a Filester file")
    host, slug = found
    async with sniff.follow_public(
            session, 'POST', f'https://{host}{API_PATH}',
            json={'file_slug': slug},
            timeout=aiohttp.ClientTimeout(total=LOOKUP_TIMEOUT)) as (_, resp):
        file_url, name = api_file(await _answer(resp))
    logging.info("filester: %s is %s on %s", url, name,
                 urllib.parse.urlsplit(file_url).hostname)
    return file_url, name


async def file_url(session, url):
    """A freshly tokened URL for the file behind a Filester link, ready
    for download.fetch to stream. Raises Unreadable, sniff.Blocked and
    aiohttp's own errors."""
    return (await lookup(session, url))[0]


async def sniff_link(session, url, allowed_ext):
    """(url, filename) when a Filester link holds media the index takes,
    else None — sniff.sniff's contract. The URL handed back is the link
    itself: the token in the API's answer would be stale by the time a
    parked or retried link is downloaded.

    Never raises: like a sniff, a failure here means "not something to
    download directly", and the bot's other paths get their turn.
    """
    try:
        _, name = await lookup(session, url)
    except Unreadable as e:
        logging.info("filester: %s — %s", url, e)
        return None
    except sniff.Blocked as e:
        logging.info("filester: not fetching %s — %s", url, e)
        return None
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
        logging.info("filester: %s failed — %s", url, type(e).__name__)
        return None
    if file_ext(name) not in allowed_ext:
        logging.info("filester: %s is %s, which the index does not take",
                     url, name)
        return None
    return url, name
