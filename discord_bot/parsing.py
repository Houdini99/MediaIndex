"""Message parsing and human-readable formatting for the bot.

Discord message text in (links, tag lists, link commands), strings for
logs and embeds out. Pure stdlib so it stays unit-testable without discord.py
installed. The link and tag-list parsing shared with the Telegram bot lives
in bots_common/parsing.py and is re-exported below.

Nothing here scrapes HTML: the bot uploads through /api/upload.
"""
import re
import unicodedata
import urllib.parse

# Shared with the other bot — see bots_common/parsing.py. Re-exported so
# callers keep using `parsing.<name>`.
from bots_common.parsing import (  # noqa: F401
    extract_urls, file_ext, format_duration, format_progress, media_link,
    media_url_info, merge_tags, parse_message_tags, split_tags, strip_urls,
)


# Discord serves attachments from these hosts behind short-lived signed
# query params (ex/is/hm); an expired link 404s and must be re-signed.
_DISCORD_CDN_HOSTS = frozenset(('cdn.discordapp.com', 'media.discordapp.net'))


def is_discord_cdn(url):
    """True for Discord's signed, expiring attachment CDN hosts."""
    try:
        return urllib.parse.urlsplit(url).hostname in _DISCORD_CDN_HOSTS
    except ValueError:
        return False


# `link K7QX-M2PA` — the account-link code from the index's /settings page.
# The command word may carry a ! or / prefix out of habit; the code may be
# typed without its dash. Validated properly by the index, not here.
_LINK_COMMAND = re.compile(r'\s*[!/]?link(?:\s+(\S+))?\s*', re.I)
_LINK_CODE = re.compile(r'[A-Za-z0-9]{4}-?[A-Za-z0-9]{4}')


def parse_link_command(text):
    """The code from a link-command DM.

    None when the message is not a link command at all — including "link"
    followed by anything that is not shaped like a code, so a DM such as
    "link https://…" still reaches ingest. '' for a bare "link", which
    deserves an explanation rather than silence.
    """
    m = _LINK_COMMAND.fullmatch(text or '')
    if not m:
        return None
    code = m.group(1) or ''
    if code and not _LINK_CODE.fullmatch(code):
        return None
    return code


def attachment_name(name, limit=100):
    """`name` as an attachment filename an embed can point at.

    An embed shows an attached image through `attachment://<filename>`,
    which only works when the name matches the one Discord stores — and
    Discord rewrites names it does not like (spaces, most punctuation,
    non-ASCII). Stored names are the uploader's own, so they are reduced to
    the characters Discord keeps as they are (accents fold to their base
    letter first: `Ünï` → `Uni`); the extension survives.
    """
    name = unicodedata.normalize('NFKD', name or '')
    name = name.encode('ascii', 'ignore').decode('ascii')
    stem, dot, ext = name.rpartition('.')
    if not dot:
        stem, ext = ext, ''
    stem = re.sub(r'[^A-Za-z0-9_-]+', '_', stem).strip('_')[:limit] or 'media'
    ext = re.sub(r'[^A-Za-z0-9]+', '', ext)
    return f"{stem}.{ext}" if ext else stem


def format_tag_links(tags, base_url, limit=1024):
    """Comma-separated tag string → Discord-markdown links into the
    gallery's tag search, ' · '-separated ('[cats](…/?search=cats) · …').

    user:* tags are dropped — announcements already name the uploader.
    Output stays under `limit` chars (a huge tag list must not blow the
    4096-char embed description); truncation appends an ellipsis.
    """
    parts, total = [], 0
    for tag in dict.fromkeys(split_tags(tags)):
        if tag.startswith('user:'):
            continue
        label = tag.replace('[', '').replace(']', '') or tag
        link = (f"[{label}]({base_url}/?search="
                f"{urllib.parse.quote(tag, safe='')})")
        if total + len(link) + 4 > limit:
            parts.append('…')
            break
        parts.append(link)
        total += len(link) + 3
    return ' · '.join(parts)
