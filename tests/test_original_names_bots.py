"""The bots' side of keeping original file names.

The index stores a file under the name it arrived with, so the bots must
send that name intact and link to whatever name the index chose. See
test_original_names.py for the index side.
"""
import asyncio
import urllib.parse

import pytest

from bots_common.index_client import UploadResult
from discord_bot import notifier
from discord_bot import parsing as dparsing
from discord_bot.index_client import IndexClient
from telegram_bot import parsing as tparsing

AWKWARD = ['My clip (1).mp4', '100% #1 ?.png', 'Ünï 日本 🎉.jpg',
           'a&b=c+d.gif', 'paren) [x](y).webm', 'x.png.enc']


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize('name', AWKWARD)
def test_media_link_round_trips_any_name(name):
    for mod in (dparsing, tparsing):
        link = mod.media_link('https://idx.example', name)
        path = urllib.parse.urlsplit(link).path
        assert path.startswith('/media/') and path.count('/') == 2
        assert urllib.parse.unquote(path[len('/media/'):]) == name
        # Nothing that ends a URL or a Markdown link early.
        assert not set(' #?()[]<>"') & set(link.split('/media/', 1)[1])


@pytest.mark.parametrize('name, shown', [
    ('cat.png', 'cat.png'),
    ('My clip (1).mp4', 'My_clip_1.mp4'),
    ('Ünï 日本 🎉.jpg', 'Uni.jpg'),
    ('日本 🎉.jpg', 'media.jpg'),
    ('Ünï cat.jpg', 'Uni_cat.jpg'),
    ('x.png.enc', 'x_png.enc'),
    ('noext', 'noext'),
    ('', 'media'),
    ('a' * 300 + '.gif', 'a' * 100 + '.gif'),
])
def test_attachment_name_is_one_discord_keeps(name, shown):
    assert dparsing.attachment_name(name) == shown


class _Rec:
    """Records what the announcement does with an embed or a file."""
    def __init__(self, *a, **kw):
        self.args, self.kw, self.calls = a, kw, {}

    def __getattr__(self, name):
        return lambda *a, **kw: self.calls.setdefault(name, (a, kw))


class _Channel:
    def __init__(self):
        self.sent = []

    async def send(self, **kw):
        self.sent.append(kw)


def test_an_item_hidden_while_its_event_waited_is_not_announced(
        tmp_path, monkeypatch):
    """The bot was offline; meanwhile the owner made the item private, which
    renames its file."""
    monkeypatch.setattr(notifier.config, 'MEDIA_DIR', str(tmp_path))
    (tmp_path / 'secret.png.enc').write_bytes(b'x')

    class Channel:
        guild = None

        async def send(self, **kw):
            raise AssertionError('announced')
    run(notifier._announce(Channel(), {
        'filepath': 'secret.png', 'thumb': None, 'tags': 'a', 'type': 'image',
        'uploaded_by': 'alice'}))


def test_announcement_links_and_attaches_an_awkward_name(tmp_path, monkeypatch):
    name = 'Holiday #3 (50%) 🎉.png'
    (tmp_path / name).write_bytes(b'png')
    monkeypatch.setattr(notifier.config, 'MEDIA_DIR', str(tmp_path))
    monkeypatch.setattr(notifier.config, 'THUMB_DIR', str(tmp_path))
    monkeypatch.setattr(notifier.config, 'NOTIFY_THUMBNAIL_ONLY', False)
    monkeypatch.setattr(notifier.discord, 'Embed', _Rec, raising=False)
    monkeypatch.setattr(notifier.discord, 'Colour', _Rec, raising=False)
    monkeypatch.setattr(notifier.discord, 'File', _Rec, raising=False)
    channel = _Channel()
    run(notifier._announce(channel, {
        'filepath': name, 'thumb': None, 'type': 'image', 'tags': 'x',
        'uploaded_by': 'alice'}))
    sent = channel.sent[0]
    embed = sent['embed']
    url = embed.kw['url']
    assert urllib.parse.unquote(url.rsplit('/media/', 1)[1]) == name
    (attached,) = sent['files']
    assert attached.args[0] == str(tmp_path / name)
    shown = attached.kw['filename']
    assert shown == 'Holiday_3_50.png'
    assert embed.calls['set_image'][1]['url'] == f'attachment://{shown}'


# ── The index client ───────────────────────────────────────────────────────
class _Resp:
    status = 200

    def __init__(self, payload):
        self.payload = payload

    async def json(self, content_type=None):
        return self.payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    closed = False

    def __init__(self, payload):
        self.payload, self.seen = payload, {}

    def post(self, url, **kw):
        self.seen.update(kw)
        return _Resp(self.payload)

    async def close(self):
        pass


def test_upload_sends_the_exact_name_and_reads_the_stored_one(tmp_path):
    f = tmp_path / 'tmp-123.mp4'
    f.write_bytes(b'x')
    client = IndexClient('http://web:5001', 'Bot', 'token')
    client._session = _Session({'results': [{
        'status': 'ok', 'filehash': 'ab' * 32,
        'filepath': 'My clip (1) (2).mp4'}]})
    result = run(client.upload(str(f), 'My clip (1).mp4', 'cats'))
    fields = {n: v for n, v, _ in client._session.seen['data'].fields}
    assert fields['filename'] == 'My clip (1).mp4'
    assert result.filepath == 'My clip (1) (2).mp4'


def test_an_old_index_reply_has_no_stored_name(tmp_path):
    f = tmp_path / 'a.png'
    f.write_bytes(b'x')
    client = IndexClient('http://web:5001', 'Bot', 'token')
    client._session = _Session({'results': [{'status': 'ok', 'filehash': 'h'}]})
    assert run(client.upload(str(f), 'a.png', '')).filepath is None
    assert UploadResult('ok').filepath is None
