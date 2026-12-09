"""MEGA links: files and whole folders, opened with the key in the link.

A MEGA link names a file or a folder and carries its decryption key
after the `#`:

    https://mega.nz/file/<handle>#<key>          one file (43-char key)
    https://mega.nz/folder/<handle>#<key>        a folder (22-char key)
    https://mega.nz/folder/<h>#<key>/folder/<n>  a sub-folder of it
    https://mega.nz/folder/<h>#<key>/file/<n>    one file in it

plus the older `https://mega.nz/#!<h>!<key>` and `#F!<h>!<key>` forms
and `mega.co.nz`. MEGA stores everything encrypted, names included, so a
link without its key can't even be named: the bots ask the sender for
the key instead (needs_key, parse_key, with_key).

Everything goes through MEGA's own API (`https://g.api.mega.co.nz/cs`),
the one its web app uses:

  * **A file** is read with `{"a": "g", "p": <handle>}`: its size and its
    attributes (the name), AES-CBC encrypted under the file key.
  * **A folder** is read with `{"a": "f", "c": 1, "r": 1}` and `n=<handle>`:
    every file and sub-folder in it, at every depth, in one answer. Each
    node's key is encrypted under the folder key. read() walks the tree
    from the folder (or the sub-folder linked to) and keeps the images
    and videos, files before sub-folders, by name. Each file becomes a
    self-contained link, `https://mega.co.nz/#!<node>!<node key>!<folder>`
    — the form Real-Debrid's own /unrestrict/folder answers with, so
    Real-Debrid takes it as it is, and it carries all a download needs.
  * **A download** goes through Real-Debrid when the bot has an account
    there (bots_common/realdebrid.py), which hands back a plain link to
    the decrypted file. Otherwise, or when Real-Debrid can't, it comes
    straight from MEGA: `"g": 1` adds the address of the encrypted file,
    which is decrypted (AES-128-CTR) as it streams to disk, and checked
    against the MAC in the key once it is all there (Decryptor). A file
    that doesn't match is not kept.

Reading a link costs no transfer quota; a direct download does — MEGA
lets one address download a few GB in a few hours for free, then answers
509 (or -17) until the window moves on, which comes back as Busy.

Every request goes through sniff.follow_public, so nothing MEGA answers
can point the bot at the stack's own services. The log names a link by
its handle only, never with its key.
"""
import asyncio
import base64
import binascii
import dataclasses
import json
import logging
import random
import re
import struct
import urllib.parse

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import realdebrid, sniff
from .albums import Album
from .parsing import file_ext

API = 'https://g.api.mega.co.nz/cs'

#: Seconds for one API request. The download itself runs on the bot
#: session's own timeouts.
LOOKUP_TIMEOUT = 30

#: The most read from one API answer. A folder's answer is ~300 bytes a
#: file: room for some 100 000.
MAX_ANSWER_BYTES = 32 * 1024 * 1024

#: MEGA links per message that are read (one API request each).
MAX_PER_MESSAGE = 10

#: Key lengths in a link: a file's key is 32 bytes, a folder's 16.
FILE_KEY_LEN = 43
FOLDER_KEY_LEN = 22

_HOST_RE = re.compile(r'^(?:www\.)?mega\.(?:nz|co\.nz)$')
_PATH_RE = re.compile(r'^/(?P<kind>file|embed|folder)/(?P<handle>[\w-]+)/?$',
                      re.ASCII)
_SUB_RE = re.compile(r'^(?P<kind>file|folder)/(?P<node>[\w-]+)/?$', re.ASCII)
_B64_RE = re.compile(r'^[\w-]+$', re.ASCII)
_KEY_RE = re.compile(r'^[#!]?(?P<key>[\w-]{%d}|[\w-]{%d})$'
                     % (FILE_KEY_LEN, FOLDER_KEY_LEN), re.ASCII)

#: MEGA's API error codes: (kind, words). 'busy' is worth trying later.
_ERRORS = {
    -2: ('gone', "MEGA didn't understand that link"),
    -3: ('busy', "MEGA is busy right now"),
    -4: ('busy', "MEGA is rate-limiting this server right now"),
    -6: ('busy', "MEGA is rate-limiting this server right now"),
    -9: ('gone', "that MEGA {noun} doesn't exist (any more)"),
    -11: ('gone', "MEGA refuses access to that {noun}"),
    -14: ('gone', "MEGA couldn't decrypt that {noun}"),
    -16: ('gone', "MEGA has blocked that {noun}"),
    -17: ('busy', "MEGA's free transfer quota for this server is used up "
                  "for now"),
    -18: ('busy', "MEGA is temporarily unavailable"),
}
#: Retries of an API request MEGA answered "busy" (-3) for.
_BUSY_RETRIES = 3


class Unreadable(Exception):
    """MEGA answered, and the answer settles it: the link is gone,
    blocked, or not something to download. Shown to the sender."""


class WrongKey(Unreadable):
    """The key in the link (or the one the sender gave) doesn't open it."""


class Busy(Exception):
    """MEGA refuses for now — a quota, a rate limit, maintenance. The same
    link can work later. Shown to the sender."""


class Corrupt(Exception):
    """The downloaded file doesn't match the MAC in its key: the transfer
    went wrong somewhere. Shown to the sender."""


# ── Links ─────────────────────────────────────────────────────────────────
@dataclasses.dataclass(frozen=True)
class Link:
    """One MEGA link, taken apart.

    `kind` is 'file' or 'folder' and `handle` the public handle. `key` is
    the key as it stands in the link ('' when there is none). Inside a
    folder, `node` is the file or sub-folder linked to (`node_kind`);
    `node_key` is a file's own key, which only the self-contained form
    read() hands out carries — such a file needs no folder key.
    """
    kind: str
    handle: str
    key: str = ''
    node: str = ''
    node_kind: str = ''
    node_key: str = ''

    @property
    def url(self):
        """The link in MEGA's current form (or the self-contained one)."""
        if self.node_key:
            return (f'https://mega.co.nz/#!{self.node}!{self.node_key}'
                    f'!{self.handle}')
        url = f'https://mega.nz/{self.kind}/{self.handle}'
        if not self.key:
            return url
        url += f'#{self.key}'
        if self.node:
            url += f'/{self.node_kind}/{self.node}'
        return url

    @property
    def is_file(self):
        """Whether the link names one file (on its own or in a folder)."""
        return self.kind == 'file' or self.node_kind == 'file'

    @property
    def noun(self):
        return 'file' if self.is_file else 'folder'

    @property
    def has_key(self):
        return bool(self.key or self.node_key)

    @property
    def shown(self):
        """The link for the log: its handles, never its key."""
        inner = f'/{self.node}' if self.node else ''
        return f'mega {self.noun} {self.handle}{inner}'


def _b64ok(value):
    return bool(_B64_RE.match(value or ''))


def parse(url):
    """The Link in a MEGA link, else None."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ('http', 'https') \
            or not _HOST_RE.match((parts.hostname or '').lower()):
        return None
    fragment = urllib.parse.unquote(parts.fragment).strip()
    m = _PATH_RE.match(parts.path)
    if m:
        kind = 'folder' if m.group('kind') == 'folder' else 'file'
        key, _, rest = fragment.partition('/')
        key = key if _b64ok(key) else ''
        node = _SUB_RE.match(rest) if kind == 'folder' and key else None
        if node:
            return Link(kind, m.group('handle'), key, node.group('node'),
                        node.group('kind'))
        return Link(kind, m.group('handle'), key)
    if parts.path not in ('', '/'):
        return None
    if fragment.startswith('F!'):
        # #F!<folder>!<key>, and #F!<folder>!<key>!<sub-folder>
        bits = fragment[2:].split('!')
        if not _b64ok(bits[0]):
            return None
        key = bits[1] if len(bits) > 1 and _b64ok(bits[1]) else ''
        if key and len(bits) > 2 and _b64ok(bits[2]):
            return Link('folder', bits[0], key, bits[2], 'folder')
        return Link('folder', bits[0], key)
    if fragment.startswith('!'):
        # #!<file>!<key>, and #!<file>!<key>!<folder> for a file in a
        # folder with its own key (what read() hands out).
        bits = fragment[1:].split('!')
        if not _b64ok(bits[0]):
            return None
        key = bits[1] if len(bits) > 1 and _b64ok(bits[1]) else ''
        if key and len(bits) > 2 and _b64ok(bits[2]):
            return Link('folder', bits[2], node=bits[0], node_kind='file',
                        node_key=key)
        return Link('file', bits[0], key)
    return None


def is_link(url):
    """Whether `url` is a MEGA file or folder link, key or not."""
    return parse(url) is not None


def needs_key(url):
    """Whether `url` is a MEGA link that came without its key."""
    link = parse(url)
    return bool(link and not link.has_key)


def source_id(url):
    """The index's source id for a link to one MEGA file, else None: its
    handle, plus its node inside a folder. Never its key — the same file
    is the same file whoever holds the key, and the index has no use for
    one."""
    link = parse(url)
    if not link or not link.is_file:
        return None
    return (f'mega:{link.handle}/{link.node}' if link.node
            else f'mega:{link.handle}')


def parse_key(text):
    """The MEGA key `text` is, else None: a file key (43 characters) or a
    folder key (22), as it stands after the `#` of a link — a leading `#`
    or `!` from copying it is allowed."""
    m = _KEY_RE.match((text or '').strip())
    return m.group('key') if m else None


def key_fits(url, key):
    """Whether `key` has the length of the key `url` wants."""
    link = parse(url)
    want = FILE_KEY_LEN if link and link.kind == 'file' else FOLDER_KEY_LEN
    return bool(link) and len(key) == want


def with_key(url, key):
    """`url` with `key` filled in."""
    return dataclasses.replace(parse(url), key=key).url


def complete(url, keys):
    """`url` with its key from `keys` ({handle: key}, the keys senders
    gave for their keyless links) when it came without one; else `url`."""
    link = parse(url) if keys else None
    if link and not link.has_key and link.handle in keys:
        return with_key(url, keys[link.handle])
    return url


# ── Keys and attributes ───────────────────────────────────────────────────
def _b64decode(value):
    try:
        return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
    except (binascii.Error, ValueError):
        return b''


def _key(value, size, noun):
    """The key bytes in a link's key, or WrongKey."""
    raw = _b64decode(value or '')
    if len(raw) != size:
        raise WrongKey(f"that key doesn't open the MEGA {noun} (it is "
                       f"{'not complete' if len(raw) < size else 'too long'})")
    return raw


def _fold(key32):
    """A file's AES key: the two halves of its 32-byte key XORed."""
    a = struct.unpack('>8I', key32)
    return struct.pack('>4I', a[0] ^ a[4], a[1] ^ a[5], a[2] ^ a[6],
                       a[3] ^ a[7])


def _attributes(key16, value):
    """A node's attributes ({'n': name, …}), or None when `key16` doesn't
    open them. They are `MEGA{json}`, zero-padded, AES-CBC with a zero IV."""
    raw = _b64decode(value or '')
    if not raw or len(raw) % 16:
        return None
    dec = Cipher(algorithms.AES(key16), modes.CBC(bytes(16))).decryptor()
    plain = dec.update(raw) + dec.finalize()
    if not plain.startswith(b'MEGA{'):
        return None
    try:
        attrs = json.loads(plain[4:].rstrip(b'\0').decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return None
    return attrs if isinstance(attrs, dict) else None


def _name(attrs, fallback):
    """A safe filename from a node's attributes."""
    name = attrs.get('n') if isinstance(attrs, dict) else None
    if not isinstance(name, str) or not name.strip():
        return fallback
    return name.replace('/', '_').replace('\\', '_').strip()


def _b64encode(raw):
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


# ── The API ───────────────────────────────────────────────────────────────
def _error(code, noun):
    kind, words = _ERRORS.get(code, ('gone', f"MEGA answered error {code}"))
    words = words.format(noun=noun)
    return Busy(words) if kind == 'busy' else Unreadable(words)


async def _api(session, request, noun, folder=None):
    """MEGA's answer to one API command; Unreadable or Busy for an error
    code. "Busy" (-3) is asked again a few times first, as MEGA's own
    clients do."""
    for attempt in range(_BUSY_RETRIES + 1):
        query = {'id': random.randrange(1 << 30)}
        if folder:
            query['n'] = folder
        async with sniff.follow_public(
                session, 'POST', f'{API}?{urllib.parse.urlencode(query)}',
                json=[request],
                timeout=aiohttp.ClientTimeout(total=LOOKUP_TIMEOUT)) \
                as (_, resp):
            if resp.status >= 500 or resp.status == 429:
                raise Busy(f"MEGA answered HTTP {resp.status}")
            resp.raise_for_status()
            body = bytearray()
            async for chunk in resp.content.iter_chunked(256 * 1024):
                body += chunk
                if len(body) > MAX_ANSWER_BYTES:
                    raise Unreadable(f"that MEGA {noun} is far too big to "
                                     f"read")
        try:
            answer = json.loads(bytes(body))
        except ValueError:
            raise Unreadable("MEGA answered something I don't understand") \
                from None
        if isinstance(answer, list) and answer:
            answer = answer[0]
        if isinstance(answer, dict):
            code = answer.get('e')
            if not (isinstance(code, int) and code < 0):
                return answer
        else:
            code = answer if isinstance(answer, int) else None
        if code == -3 and attempt < _BUSY_RETRIES:
            await asyncio.sleep(0.5 * 2 ** attempt)
            continue
        if isinstance(code, int) and code < 0:
            raise _error(code, noun)
        raise Unreadable("MEGA answered something I don't understand")


class _Node:
    __slots__ = ('handle', 'parent', 'is_folder', 'name', 'key', 'size')

    def __init__(self, handle, parent, is_folder, name, key, size):
        self.handle, self.parent, self.is_folder = handle, parent, is_folder
        self.name, self.key, self.size = name, key, size


def _nodes(answer, folder_key):
    """{handle: _Node} for every node of a folder's answer the folder key
    opens, keys decrypted. A node the key doesn't open is left out — with
    the right key that is none of them."""
    ecb = Cipher(algorithms.AES(folder_key), modes.ECB())
    nodes = {}
    for raw in answer.get('f') or ():
        if not isinstance(raw, dict) or raw.get('t') not in (0, 1):
            continue
        is_folder = raw['t'] == 1
        size = 16 if is_folder else 32
        enc = next((b for b in (_b64decode(part.partition(':')[2])
                                for part in str(raw.get('k', '')).split('/'))
                    if len(b) == size), None)
        if enc is None:
            continue
        dec = ecb.decryptor()
        key = dec.update(enc) + dec.finalize()
        attrs = _attributes(key if is_folder else _fold(key), raw.get('a'))
        if attrs is None:
            continue
        handle = str(raw.get('h', ''))
        nodes[handle] = _Node(handle, str(raw.get('p', '')), is_folder,
                              _name(attrs, handle), key,
                              raw.get('s') if isinstance(raw.get('s'), int)
                              else 0)
    return nodes


async def _folder(session, link):
    """(nodes, the folder or sub-folder linked to) for a folder link.
    Raises WrongKey when the key opens nothing in it."""
    folder_key = _key(link.key, 16, 'folder')
    answer = await _api(session, {'a': 'f', 'c': 1, 'r': 1, 'ca': 1},
                        'folder', link.handle)
    nodes = _nodes(answer, folder_key)
    if not nodes:
        if answer.get('f'):
            raise WrongKey("that key doesn't open the MEGA folder")
        raise Unreadable("that MEGA folder is empty")
    if link.node:
        top = nodes.get(link.node)
        if top is None:
            raise Unreadable(f"there is no {link.node_kind} {link.node} in "
                             f"that MEGA folder")
        return nodes, top
    roots = [n for n in nodes.values()
             if n.is_folder and n.parent not in nodes]
    if not roots:
        raise Unreadable("that MEGA folder has no top folder")
    return nodes, roots[0]


def _walk(nodes, top):
    """[(node, path)] for every file under `top`: a folder's own files
    first, then its sub-folders, each by name; `path` is the sub-folder a
    file sits in, relative to `top` ('' for its own files)."""
    children = {}
    for node in nodes.values():
        children.setdefault(node.parent, []).append(node)
    for kids in children.values():
        kids.sort(key=lambda n: (n.name.casefold(), n.handle))
    found, stack, seen = [], [(top, '')], set()
    while stack:
        folder, path = stack.pop()
        if folder.handle in seen:      # a malformed answer must not loop
            continue
        seen.add(folder.handle)
        kids = children.get(folder.handle, [])
        found.extend((n, path) for n in kids if not n.is_folder)
        stack.extend((n, f'{path}/{n.name}'.lstrip('/'))
                     for n in reversed([k for k in kids if k.is_folder]))
    return found


class _Target:
    """One file, ready to be asked for: the API command, the folder it is
    asked in (None for a file link), its 32-byte key, and the link
    Real-Debrid is given."""
    __slots__ = ('request', 'folder', 'key', 'link')

    def __init__(self, request, folder, key, link):
        self.request, self.folder, self.key, self.link = (request, folder,
                                                          key, link)


async def _target(session, link):
    if link.kind == 'file':
        return _Target({'a': 'g', 'p': link.handle}, None,
                       _key(link.key, 32, 'file'), link.url)
    if link.node_key:
        return _Target({'a': 'g', 'n': link.node}, link.handle,
                       _key(link.node_key, 32, 'file'), link.url)
    if link.node_kind != 'file':
        raise Unreadable("that is a MEGA folder, not a file")
    nodes, top = await _folder(session, link)
    if top.is_folder:
        raise Unreadable(f"{top.name} is a folder, not a file")
    own = dataclasses.replace(link, key='', node_key=_b64encode(top.key))
    return _Target({'a': 'g', 'n': top.handle}, link.handle, top.key, own.url)


async def _file(session, link):
    """(name, size, self-contained link) of a file link."""
    target = await _target(session, link)
    answer = await _api(session, target.request, 'file', target.folder)
    attrs = _attributes(_fold(target.key), answer.get('at'))
    if attrs is None:
        raise WrongKey("that key doesn't open the MEGA file")
    size = answer.get('s')
    return (_name(attrs, link.node or link.handle),
            size if isinstance(size, int) else 0, target.link)


# ── Reading a link ────────────────────────────────────────────────────────
async def read(session, url, allowed_ext, limit):
    """The Album behind a MEGA link that has its key: one file (not
    `grouped`), or a folder's images and videos at every depth, at most
    `limit` of them. One request; the files download later, one at a time
    (fetch_source).

    Never raises: a failure comes back as an Album with no files and its
    `reason`, logged here, so the bot only has to word it.
    """
    link = parse(url)
    noun = link.noun if link else 'file'
    try:
        if link is None or not link.has_key:
            raise Unreadable("that MEGA link has no key")
        if link.is_file:
            name, _, fetch_url = await _file(session, link)
            if file_ext(name) not in allowed_ext:
                raise Unreadable(f"“{name}” is not an image or video the "
                                 f"index takes")
            logging.info("mega: %s is %s", link.shown, name)
            return Album(url, name, [(fetch_url, name)], 1, noun='file',
                         grouped=False)
        if not limit:
            raise Unreadable("folders are turned off on this bot")
        return await _read_folder(session, url, link, allowed_ext, limit)
    except (Unreadable, Busy, sniff.Blocked) as e:
        reason = str(e)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
        status = getattr(e, 'status', None)
        reason = (f"MEGA answered HTTP {status}" if status
                  else f"couldn't read that MEGA {noun} ({type(e).__name__})")
    logging.info("mega: %s — %s", link.shown if link else url, reason)
    return Album(url, reason=reason, noun=noun, grouped=noun == 'folder')


async def _read_folder(session, url, link, allowed_ext, limit):
    nodes, top = await _folder(session, link)
    if not top.is_folder:
        raise Unreadable(f"{top.name} is a file, not a folder")
    files = _walk(nodes, top)
    media = [(dataclasses.replace(link, key='', node=node.handle,
                                  node_kind='file',
                                  node_key=_b64encode(node.key)).url,
              node.name)
             for node, _ in files if file_ext(node.name) in allowed_ext]
    album = Album(url, top.name, media[:limit], len(files),
                  unsupported=len(files) - len(media),
                  over_limit=max(0, len(media) - limit), noun='folder')
    if not media:
        album.reason = (f"“{top.name}” has no images or videos the index "
                        f"takes" if files else f"“{top.name}” is empty")
    folders = {path for _, path in files if path}
    logging.info("mega: %s (%s) — %d files in %d sub-folders, %d the index "
                 "takes, taking %d", link.shown, top.name, len(files),
                 len(folders), len(media), len(album.files))
    return album


async def opens(session, url):
    """Whether the key in `url` opens it: True, False, or None when MEGA
    couldn't be asked (or the link is gone) — the read that follows then
    says why."""
    link = parse(url)
    if link is None or not link.has_key:
        return False
    try:
        if link.is_file:
            await _file(session, link)
        else:
            await _folder(session, link)
    except WrongKey:
        return False
    except (Unreadable, Busy, sniff.Blocked, aiohttp.ClientError,
            asyncio.TimeoutError, ValueError):
        return None
    return True


# ── Downloading ───────────────────────────────────────────────────────────
class Source:
    """Where one file's bytes come from: `url`, its size (0 when unknown),
    and the Decryptor they go through on the way to disk (None for
    Real-Debrid's link, which serves the file decrypted). `proxy` is the
    proxy every request for it has to go through (Real-Debrid's WARP
    proxy), or None. `via` names it for the log."""
    __slots__ = ('url', 'size', 'decryptor', 'via', 'proxy')

    def __init__(self, url, size, decryptor, via, proxy=None):
        self.url, self.size, self.decryptor, self.via = (url, size,
                                                         decryptor, via)
        self.proxy = proxy


async def fetch_source(session, url, debrid=None):
    """The Source to download a MEGA file link from: Real-Debrid's link
    when `debrid` (a realdebrid.RealDebrid) hands one out, else MEGA's own
    encrypted file. Raises Unreadable, Busy, sniff.Blocked and aiohttp's
    own errors."""
    link = parse(url)
    if link is None or not link.has_key:
        raise Unreadable("that MEGA link has no key")
    if not link.is_file:
        raise Unreadable("that is a MEGA folder, not a file")
    target = await _target(session, link)
    if debrid is not None:
        try:
            found = await debrid.unrestrict(session, target.link)
        except realdebrid.Refused as e:
            logging.info("mega: %s through Real-Debrid — %s; downloading "
                         "from MEGA instead", link.shown, e)
        else:
            logging.info("mega: %s comes through Real-Debrid", link.shown)
            return Source(found.url, found.size, None,
                          'Real-Debrid through WARP', debrid.proxy)
    answer = await _api(session, dict(target.request, g=1, ssl=1), 'file',
                        target.folder)
    if _attributes(_fold(target.key), answer.get('at')) is None:
        raise WrongKey("that key doesn't open the MEGA file")
    where = answer.get('g')
    if isinstance(where, list):
        where = next((w for w in where if isinstance(w, str)), None)
    if not (isinstance(where, str) and where.startswith(('https://',
                                                          'http://'))):
        if answer.get('tl'):
            raise _error(-17, 'file')
        raise Unreadable("MEGA didn't say where that file is")
    size = answer.get('s') if isinstance(answer.get('s'), int) else 0
    return Source(where, size, Decryptor(target.key), 'MEGA')


def _xor(a, b):
    return (int.from_bytes(a, 'big') ^ int.from_bytes(b, 'big')).to_bytes(
        16, 'big')


class Decryptor:
    """Decrypts a MEGA file as it streams in, and checks it.

    The data is AES-128-CTR under the folded key, starting at the nonce
    in the key's third quarter. The check is MEGA's MAC: the file is cut
    into chunks (128 KiB, 256 KiB, … growing to 1 MiB, then 1 MiB each),
    each chunk is CBC-MACed with the nonce twice as its IV, and those
    MACs are CBC-MACed in turn; the result, folded to 8 bytes, must be
    the key's last quarter. A key that opens the name but not the data,
    or a transfer that went wrong, ends in Corrupt rather than a broken
    file in the index.
    """

    _FIRST = 0x20000      # 128 KiB
    _MOST = 0x100000      # 1 MiB

    def __init__(self, key32):
        a = struct.unpack('>8I', key32)
        self._aes = algorithms.AES(_fold(key32))
        nonce = struct.pack('>2I', a[4], a[5])
        self._ctr = Cipher(self._aes, modes.CTR(nonce + bytes(8))).decryptor()
        self._mac_iv = nonce * 2
        self._want = (a[6], a[7])
        self._meta = bytes(16)
        self._meta_cbc = Cipher(self._aes, modes.ECB()).encryptor()
        self._chunk = self._FIRST     # size of the current chunk
        self._new_chunk()
        self.total = 0

    def _new_chunk(self):
        self._cbc = Cipher(self._aes, modes.CBC(self._mac_iv)).encryptor()
        self._left = self._chunk
        self._fed = 0
        self._last = b''

    def _close_chunk(self):
        out = self._cbc.update(bytes(-self._fed % 16)) + self._cbc.finalize()
        if out:
            self._last = out[-16:]
        self._meta = self._meta_cbc.update(_xor(self._meta, self._last))
        self._chunk = min(self._chunk + self._FIRST, self._MOST)
        self._new_chunk()

    def update(self, data):
        """The plain bytes of the next piece of the file."""
        plain = self._ctr.update(bytes(data))
        view, pos = memoryview(plain), 0
        while pos < len(plain):
            take = min(self._left, len(plain) - pos)
            out = self._cbc.update(view[pos:pos + take])
            if out:
                self._last = out[-16:]
            self._left -= take
            self._fed += take
            pos += take
            if not self._left:
                self._close_chunk()
        self.total += len(plain)
        return plain

    def finish(self):
        """Raises Corrupt unless the whole file matches its MAC."""
        if self._fed:
            self._close_chunk()
        self._ctr.finalize()
        if not self.total:
            return
        m = struct.unpack('>4I', self._meta)
        if (m[0] ^ m[1], m[2] ^ m[3]) != self._want:
            raise Corrupt("the file from MEGA doesn't match its checksum — "
                          "the download went wrong")
