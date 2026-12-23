"""Source ids: what the index remembers a link-fetched file by.

A bot sends one with each upload, and before downloading a link's files
asks the index which of them it has seen already (see
index_client.known_sources). That is what lets a MEGA folder pasted a
second time skip the files that came in the first time, instead of
downloading them all again only for the index to discard each one as a
duplicate.

Only hosts whose links name one fixed file get an id: a MEGA file, a
Bunkr file page, a Filester file, a file of a GoFile folder. A platform
page yt-dlp resolves, or a plain media link, is fetched every time as
before.
"""
from . import bunkr, filester, gofile, mega


def source_id(url):
    """The source id of a link, or None for a link without one."""
    if not isinstance(url, str):
        return None
    for module in (mega, bunkr, filester, gofile):
        found = module.source_id(url)
        if found:
            return found
    return None
