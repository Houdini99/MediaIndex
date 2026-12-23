"""One link that stands for several files: a Bunkr album, a MEGA folder,
a GoFile folder.

Each is read once, when the message arrives, into the files the index
takes (bots_common/bunkr.py, bots_common/mega.py, bots_common/gofile.py);
each file then downloads through download.fetch as if its own link had
been sent. The bots only need to know what came of the link, and that is
an Album.

A MEGA *file* link comes back as an Album too, of one file and not
`grouped`: like an album, it has to be read before the bot knows its
name, and when it can't be read the reason is said the same way.
"""


class Album:
    """What one album or folder link holds for the index.

    `files` is (file link, filename) for the images and videos the index
    takes, in album order and at most the caller's limit; `over_limit` is
    how many more there were, and `unsupported` how many files were of a
    type the index doesn't take. When the link couldn't be read, or holds
    nothing the index takes, `files` is empty and `reason` says why.

    `noun` is what the sender calls it ("album", "folder"). `grouped`
    says whether its files report together — the Discord bot gives a
    grouped link one status message (discord_bot/album_status.py) — which
    a single MEGA file is not.
    """
    __slots__ = ('url', 'title', 'files', 'total', 'unsupported',
                 'over_limit', 'reason', 'noun', 'grouped')

    def __init__(self, url, title='', files=(), total=0, unsupported=0,
                 over_limit=0, reason=None, noun='album', grouped=True):
        self.url = url
        self.title = title
        self.files = list(files)
        self.total = total
        self.unsupported = unsupported
        self.over_limit = over_limit
        self.reason = reason
        self.noun = noun
        self.grouped = grouped

    def note(self):
        """One line for the sender: why nothing comes of the link, or
        what was left out of it. None when every file is taken."""
        if self.reason:
            return self.reason
        name = f'“{self.title}”' if self.title else f'the {self.noun}'
        left = []
        if self.over_limit:
            media = len(self.files) + self.over_limit
            left.append(f"taking the first {len(self.files)} of the {media} "
                        f"images and videos in {name} (the {self.noun} "
                        f"limit)")
        if self.unsupported:
            what = 'file' if self.unsupported == 1 else 'files'
            left.append(f"skipping {self.unsupported} {what} in {name} that "
                        f"the index doesn't take")
        return '; '.join(left) or None
