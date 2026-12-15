"""Stored names for media files: the uploader's own filename, made safe.

A file used to be stored as `<sha256>.<ext>`, which looks random to anyone
browsing the media folder or downloading it. It now keeps the name it
arrived with: the browser's file name, the WebDAV file name, or the name the
bots got from Discord, Telegram or the site a link pointed at.

That name comes from someone else, so it is cleaned before it touches the
disk (see safe_stem), and it is claimed atomically (see claim_name): two
uploads called `IMG_0001.jpg` become `IMG_0001.jpg` and `IMG_0001 (2).jpg`,
and neither can ever overwrite the other.

One invariant the rest of the app leans on, and which content-addressed
names gave for free: **a name belongs to one row in both privacy forms.**
A claim for `x.jpg` fails when `x.jpg.enc` exists and the other way round,
so the privacy flip (`x.jpg` <-> `x.jpg.enc`, ingest.set_media_privacy) can
never land on another item's file, and scratch files named after the plain
name (`thumb-src-x.jpg`, …) never clash between two items either.
"""
import os
import unicodedata

from ..config import Config
from .crypto import enc_name

#: Cap on the cleaned stem, in UTF-8 bytes. Linux allows 255 bytes per
#: name; the stored name adds ` (N)`, `.<ext>` and `.enc`, and the scratch
#: copies add a prefix such as `thumb-out-` and a suffix such as `.png`.
#: 150 leaves room for all of it.
MAX_STEM_BYTES = 150

#: Stem for a name that cleans down to nothing (`.jpg`, `???.png`, or a
#: Telegram photo, which arrives without one).
FALLBACK_STEM = 'media'

#: Characters Windows (and SMB shares, and most sync tools) refuse in a
#: file name. Linux takes them, but the media folder gets backed up,
#: rsynced and opened from other machines, so they are replaced on the way
#: in rather than turning up as a failed copy years later. `/` and `\` are
#: path separators and must go anyway.
_REPLACED = set('<>:"/\\|?*')

#: Invisible characters that reorder or hide text. U+202E (right-to-left
#: override) makes `photo\u202egpj.exe` *display* as `photoexe.jpg`, so
#: they are dropped outright. Zero-width joiners are not here: they hold
#: emoji sequences together.
_DROPPED = set('\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e'
               '\u2066\u2067\u2068\u2069\ufeff')

#: Device names Windows will not open as files, with or without extension.
_RESERVED = {'con', 'prn', 'aux', 'nul',
             *(f'com{i}' for i in range(10)), *(f'lpt{i}' for i in range(10))}

#: How many ` (N)` variants to try before giving up. Thousands of uploads
#: all called `image.jpg` are plausible; a million are not.
MAX_ATTEMPTS = 100_000


def _clean_char(ch):
    if ch in _DROPPED:
        return ''
    if ch in _REPLACED:
        return '_'
    cat = unicodedata.category(ch)
    if cat == 'Cs':
        # A lone surrogate: what os.fsdecode makes of bytes that are not
        # UTF-8. It cannot be encoded back, so it cannot be a file name.
        return ''
    if cat in ('Cc', 'Zl', 'Zp') or ch.isspace():
        # Tabs, newlines, NUL and the like become a plain space.
        return ' '
    return ch


def _truncate_utf8(text, limit):
    """`text` cut to at most `limit` UTF-8 bytes, on a character boundary,
    without leaving a combining mark or joiner dangling at the end."""
    if len(text.encode('utf-8')) <= limit:
        return text
    cut = text.encode('utf-8')[:limit].decode('utf-8', 'ignore')
    while cut and (unicodedata.combining(cut[-1])
                   or cut[-1] in '\u200c\u200d'
                   or unicodedata.category(cut[-1]) == 'Mn'):
        cut = cut[:-1]
    return cut


def safe_stem(original_name, ext):
    """The part of `original_name` before `.<ext>`, safe to store.

    - only the last path component counts (`C:\\x\\a.jpg`, `../../a.jpg`);
    - Unicode is NFC-normalized, so a name typed on a Mac (which sends
      decomposed `u` + `\u0308`) and the same name typed elsewhere match;
    - control characters become spaces, text-direction tricks are dropped,
      characters Windows refuses become `_`;
    - leading dots (hidden files), and leading/trailing spaces and dots
      (which Windows strips silently) are trimmed;
    - Windows device names (`CON`, `nul`, `COM1`) get a `_` appended;
    - the result is capped at MAX_STEM_BYTES; nothing left → FALLBACK_STEM.

    The extension is not part of the stem: the caller decided it (lowercase,
    checked against the allow-list), and the stored name ends in it.
    """
    name = (original_name or '').replace('\\', '/').rsplit('/', 1)[-1]
    name = unicodedata.normalize('NFC', name)
    suffix = f'.{ext}'.lower()
    if ext and name.lower().endswith(suffix):
        name = name[:-len(suffix)]
    stem = ''.join(_clean_char(ch) for ch in name)
    stem = stem.strip(' .').lstrip('.').strip(' ')
    stem = _truncate_utf8(stem, MAX_STEM_BYTES).rstrip(' .')
    head, dot, tail = stem.partition('.')
    if head.rstrip(' ').lower() in _RESERVED:
        # `CON.backup.jpg` is as unopenable as `CON.jpg`: the `_` goes
        # right after the device name, not at the end.
        stem = f'{head}_{dot}{tail}'
    return stem or FALLBACK_STEM


def media_version(filehash):
    """The `v` query value of a media URL: a prefix of the file's hash.

    A stored name is no longer tied to its bytes: delete `cat.jpg` and the
    next upload called `cat.jpg` takes the name over. So `/media/cat.jpg`
    alone may not be cached for good — `/media/cat.jpg?v=<this>` may, since
    a different file under that name gets a different `v`. 16 hex digits
    (64 bits) is plenty to tell two files of one name apart."""
    return (filehash or '')[:16]


def _candidates(stem, ext):
    yield f'{stem}.{ext}'
    for n in range(2, MAX_ATTEMPTS + 1):
        yield f'{stem} ({n}).{ext}'


def _taken_in_db(plain):
    """Whether a media row already names `plain` in either privacy form —
    a row whose file went missing still owns its name."""
    from .db import filepath_taken
    return filepath_taken((plain, enc_name(plain)))


def claim_name(original_name, ext, private):
    """Reserve a free name in UPLOAD_FOLDER for an upload and return its
    absolute path. The file exists (empty) when this returns; the caller
    fills it (rename over it, or write into it) or removes it.

    The name is free in *both* privacy forms, on disk and in the database
    (see the module docstring). Taking the own form first with O_EXCL and
    only then checking the other one means two concurrent claims of
    `x.jpg` and `x.jpg.enc` cannot both succeed: whichever checks second
    sees the other's file and moves on to ` (2)`.
    """
    stem = safe_stem(original_name, ext)
    for plain in _candidates(stem, ext):
        mine = enc_name(plain) if private else plain
        other = plain if private else enc_name(plain)
        path = os.path.join(Config.UPLOAD_FOLDER, mine)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        os.close(fd)
        if (os.path.lexists(os.path.join(Config.UPLOAD_FOLDER, other))
                or _taken_in_db(plain)):
            os.remove(path)
            continue
        return path
    raise RuntimeError(f'no free name left for {stem}.{ext}')

