"""Both bots: MEGA links, and the key a MEGA link came without.

MEGA encrypts names as well as files, so a link without its key can't
even be read. Instead of a 🚫, the bot asks the sender for the key, and
the sender's next message that is a key (or a reply to the question)
opens the link — then it is ingested under the tags its own message
carried, exactly as if the full link had been sent. A key is a single
word, so it has to be caught before it is taken for a one-word tag list.

The MEGA side (reading, downloading) is test_mega.py's; here the
downloader is a double that answers from a table.
"""
import asyncio
import types

import pytest

from bots_common import mega
from bots_common.albums import Album

FILE = 'https://mega.nz/file/AbCd1234'
FOLDER = 'https://mega.nz/folder/FoLd1234'
FILE_KEY = 'K' * 42 + 'w'
FOLDER_KEY = 'F' * 21 + 'g'
FULL_FILE = f'{FILE}#{FILE_KEY}'
FULL_FOLDER = f'{FOLDER}#{FOLDER_KEY}'
FOLDER_FILES = [(f'https://mega.co.nz/#!Node0001!{"N" * 43}!FoLd1234',
                 'a.jpg'),
                (f'https://mega.co.nz/#!Node0002!{"M" * 43}!FoLd1234',
                 'b.mp4')]


def run(coro):
    return asyncio.run(coro)


def _albums():
    return {FULL_FILE: Album(FULL_FILE, 'clip.mp4',
                             [(FULL_FILE, 'clip.mp4')], 1, noun='file',
                             grouped=False),
            FULL_FOLDER: Album(FULL_FOLDER, 'Holiday', FOLDER_FILES, 2,
                               noun='folder')}


# ── Discord ───────────────────────────────────────────────────────────────
class _Channel:
    def __init__(self, cid=100):
        self.id = cid
        self.sent = []

    async def send(self, text, **kw):
        reply = types.SimpleNamespace(id=9000 + len(self.sent), content=text)
        self.sent.append(text)
        return reply

    async def fetch_message(self, message_id):
        return types.SimpleNamespace(embeds=[])


def discord_message(content, author=42, mid=200, channel=None, reply_to=None):
    return types.SimpleNamespace(
        id=mid, content=content, attachments=[], embeds=[],
        message_snapshots=[], channel=channel or _Channel(),
        author=types.SimpleNamespace(id=author, display_name='alice'),
        jump_url='https://discord.test/m',
        reference=types.SimpleNamespace(message_id=reply_to)
        if reply_to else None,
        to_reference=lambda **kw: None)


class _Downloader:
    def __init__(self, opens=True):
        self.albums = _albums()
        self.reads, self.checked = [], []
        self.opens = opens
        self.debrid = None

    async def read_albums(self, urls, allowed_ext, limit):
        self.reads.append(list(urls))
        return {u: self.albums[u] for u in urls if u in self.albums}

    async def key_opens(self, url):
        self.checked.append(url)
        return self.opens(url) if callable(self.opens) else self.opens

    async def sniff_links(self, urls, allowed_ext):
        return {}


@pytest.fixture
def discord_bot(monkeypatch):
    from discord_bot import bot as botmod
    from discord_bot import config as discord_config

    b = botmod.IndexBot.__new__(botmod.IndexBot)
    b._downloader = _Downloader()
    b._pending_keys, b._key_tasks = {}, set()
    b._running, b._stopped = {}, {}
    b.index = types.SimpleNamespace(blocked=lambda: 0)
    b.reports, b.reactions, b.removed, b.ingested = [], [], [], []

    async def report(message, text):
        b.reports.append(text)

    async def react(message, emoji):
        b.reactions.append((message.id, emoji))

    async def unreact(message, emoji):
        b.removed.append((message.id, emoji))

    async def ingest_all(message, sources, tags, attempts, keys=None,
                         done=None):
        b.ingested.append({'message': message.id,
                           'sources': [(s.url, s.filename, s.album)
                                       for s in sources],
                           'tags': tags, 'keys': keys})
    b._report, b._react, b._unreact = report, react, unreact
    b._ingest_all = ingest_all
    monkeypatch.setattr(discord_config, 'EMBED_UNFURL_WAIT', 0)
    monkeypatch.setattr(discord_config, 'ALBUM_MAX_FILES', 20)
    monkeypatch.setattr(botmod.IndexBot, '_resolver_enabled',
                        staticmethod(lambda: False))
    b.botmod = botmod
    return b


def test_discord_ingests_a_mega_file_and_folder_with_their_keys(discord_bot):
    sources, tag_text, urls = run(discord_bot._gather_sources(
        discord_message(f'cats {FULL_FILE} {FULL_FOLDER}')))

    assert [(s.url, s.filename) for s in sources] == [
        (FULL_FILE, 'clip.mp4'), *FOLDER_FILES]
    assert sources[0].album is None, "one file reports on its own line"
    assert sources[1].album is discord_bot._downloader.albums[FULL_FOLDER]
    assert tag_text == 'cats'
    assert urls == [], "MEGA links never reach yt-dlp or a sniff"


def test_discord_asks_for_the_key_of_a_keyless_link(discord_bot):
    message = discord_message(f'cats,beach {FILE}')

    run(discord_bot._handle_message(message))

    [prompt] = message.channel.sent
    assert f'<{FILE}>' in prompt and 'part after `#`' in prompt
    assert discord_bot.reactions == [(200, discord_bot.botmod.KEY)]
    assert discord_bot.ingested == [] and discord_bot._downloader.reads == []
    [pending] = discord_bot._pending_keys[(100, 42)]
    assert (pending.url, pending.tags) == (FILE, ['cats', 'beach'])


def test_discord_opens_the_link_with_the_key_that_follows(discord_bot):
    channel = _Channel()
    run(discord_bot._handle_message(discord_message(f'cats,beach {FILE}',
                                                    channel=channel)))
    key = discord_message(FILE_KEY, mid=201, channel=channel)

    assert run(discord_bot._take_mega_key(key)) is True

    assert discord_bot._downloader.checked == [FULL_FILE]
    assert discord_bot.ingested == [{
        'message': 200, 'sources': [(FULL_FILE, 'clip.mp4', None)],
        'tags': ['cats', 'beach'], 'keys': {'AbCd1234': FILE_KEY}}]
    assert (201, discord_bot.botmod.KEY) in discord_bot.reactions
    assert (200, discord_bot.botmod.KEY) in discord_bot.removed
    assert discord_bot._pending_keys == {}


def test_discord_a_folder_key_opens_the_folder(discord_bot):
    channel = _Channel()
    run(discord_bot._handle_message(discord_message(FOLDER, channel=channel)))
    run(discord_bot._take_mega_key(
        discord_message(f'#{FOLDER_KEY}', mid=201, channel=channel)))
    [ingest] = discord_bot.ingested
    assert [s[:2] for s in ingest['sources']] == FOLDER_FILES


def test_discord_a_wrong_key_keeps_the_link_waiting(discord_bot):
    discord_bot._downloader.opens = False
    channel = _Channel()
    run(discord_bot._handle_message(discord_message(FILE, channel=channel)))

    assert run(discord_bot._take_mega_key(
        discord_message(FILE_KEY, mid=201, channel=channel))) is True

    assert "doesn't open that MEGA link" in channel.sent[-1]
    assert (201, discord_bot.botmod.ERROR) in discord_bot.reactions
    assert discord_bot.ingested == []
    assert len(discord_bot._pending_keys[(100, 42)]) == 1


def test_discord_a_reply_picks_the_link_it_answers(discord_bot):
    """Two folders wait; the key replies to the second question."""
    channel = _Channel()
    other = 'https://mega.nz/folder/Other123'
    run(discord_bot._handle_message(discord_message(f'{FOLDER} {other}',
                                                    channel=channel)))
    second_prompt = 9001
    run(discord_bot._take_mega_key(discord_message(
        FOLDER_KEY, mid=201, channel=channel, reply_to=second_prompt)))
    assert discord_bot._downloader.checked == [f'{other}#{FOLDER_KEY}']


@pytest.mark.parametrize('content, author', [
    ('cats', 42),                  # a tag list
    (FOLDER_KEY, 42),              # a folder key, but a file link waits
    (FILE_KEY, 7),                 # someone else's message
])
def test_discord_anything_but_the_senders_key_is_left_alone(discord_bot,
                                                            content, author):
    channel = _Channel()
    run(discord_bot._handle_message(discord_message(FILE, channel=channel)))
    assert run(discord_bot._take_mega_key(discord_message(
        content, author=author, mid=201, channel=channel))) is False
    assert discord_bot._downloader.checked == []


def test_discord_gives_up_waiting_after_a_while(discord_bot, monkeypatch):
    monkeypatch.setattr(discord_bot.botmod, 'MEGA_KEY_WAIT', 0)
    run(discord_bot._handle_message(discord_message(FILE)))
    [pending] = discord_bot._pending_keys[(100, 42)]

    run(discord_bot._expire_key(pending))

    assert discord_bot._pending_keys == {}
    assert 'no key arrived' in discord_bot.reports[-1]
    assert (200, discord_bot.botmod.UNSUPPORTED) in discord_bot.reactions


def test_discord_a_retry_reuses_the_key_and_asks_nothing(discord_bot):
    message = discord_message(f'cats {FILE}')
    run(discord_bot._handle_message(message, attempts=1, tags=['cats'],
                                    keys={'AbCd1234': FILE_KEY}))
    assert message.channel.sent == [], "no question on a retry"
    assert discord_bot.ingested[0]['sources'] == [
        (FULL_FILE, 'clip.mp4', None)]
    assert discord_bot.ingested[0]['keys'] == {'AbCd1234': FILE_KEY}


def test_discord_a_retry_hands_on_what_already_settled(monkeypatch):
    """_retry_one gives the next attempt the settled sources' hashes the
    queue kept, so it doesn't download them again."""
    from discord_bot import bot as botmod
    b = botmod.IndexBot.__new__(botmod.IndexBot)
    message = types.SimpleNamespace(id=200)
    seen = {}

    class Channel:
        async def fetch_message(self, message_id):
            return message

    async def handle(msg, **kw):
        seen.update(kw)

    async def noop(*a, **kw):
        return None
    b.get_channel = lambda channel_id: Channel()
    b._handle_message, b._unreact = handle, noop
    b._running, b._stopped = {}, {}
    run(b._retry_one({'channel_id': 100, 'message_id': 200, 'attempts': 1,
                      'reason': 'x', 'tags': ['cats'], 'keys': {},
                      'done': ['a0a0', 'b1b1']}))
    assert seen['done'] == ['a0a0', 'b1b1'] and seen['attempts'] == 1


def test_discord_settle_hands_the_keys_to_the_retry_queue():
    from discord_bot import bot as botmod
    b = botmod.IndexBot.__new__(botmod.IndexBot)
    calls = []

    class Queue:
        async def schedule(self, *args):
            calls.append(args)
            return 60

    async def noop(*a, **kw):
        return None
    b._retry, b._react, b._unreact, b._report = Queue(), noop, noop, noop
    message = types.SimpleNamespace(id=200, channel=types.SimpleNamespace(
        id=100))
    run(b._settle(message, [botmod._Outcome(botmod.ERROR, True, 'x')], 0,
                  ['cats'], {'AbCd1234': FILE_KEY}))
    assert calls == [(100, 200, 'x', 0, ['cats'], {'AbCd1234': FILE_KEY},
                      None)]


# ── Telegram ──────────────────────────────────────────────────────────────
from telegram_bot import config as tg_config  # noqa: E402
from telegram_bot.bot import IndexBot as TelegramBot  # noqa: E402
from telegram_bot.pending import PendingStore  # noqa: E402
from test_telegram_ingest import (  # noqa: E402
    FakeContext,
    FakeIndex,
    FakeMessage,
    FakeRedis,
    FakeUpdate,
    FakeUser,
)
from test_telegram_links import FakeDownloader  # noqa: E402


class _TgDownloader(FakeDownloader):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.albums = _albums()
        self.opens = True
        self.checked = []

    async def key_opens(self, url):
        self.checked.append(url)
        return self.opens


@pytest.fixture
def tg(monkeypatch):
    monkeypatch.setattr(tg_config, 'LINKS_ENABLED', True)
    monkeypatch.setattr(tg_config, 'ALBUM_MAX_FILES', 20)
    store = PendingStore(client=FakeRedis(), ttl=60, limit=50)
    return TelegramBot(index=FakeIndex(), store=store,
                       downloader=_TgDownloader())


@pytest.fixture
def ctx(tmp_path):
    return FakeContext(tmp_path)


def say(bot, ctx, text, user=None, **kw):
    message = FakeMessage(user=user or FakeUser(), text=text, **kw)
    run(bot.on_text(FakeUpdate(message), ctx))
    return message


def test_telegram_downloads_a_tagged_mega_file_straight_away(tg, ctx):
    say(tg, ctx, f'cats {FULL_FILE}')
    assert [c['url'] for c in tg.downloads.calls] == [FULL_FILE]
    assert tg.index.uploads[0]['filename'] == 'clip.mp4'
    assert tg.index.uploads[0]['tags'] == 'cats,telegram'
    assert tg.downloads.sniffed == []


def test_telegram_a_folder_becomes_one_waiting_item_per_file(tg, ctx):
    user = FakeUser()
    say(tg, ctx, FULL_FOLDER, user=user)
    entries = run(tg.store.list(user.id))
    assert sorted(e['url'] for e in entries) == sorted(
        url for url, _ in FOLDER_FILES)


def test_telegram_asks_for_the_key_of_a_keyless_link(tg, ctx):
    user = FakeUser()
    message = say(tg, ctx, f'cats {FILE}', user=user)
    assert '🔑' in message.replies[0] and FILE in message.replies[0]
    assert len(message.replies) == 1, "no 'can't download anything'"
    [entry] = run(tg.store.list(user.id, tg_config.KEYLESS_KEY))
    assert (entry['url'], entry['tag_text']) == (FILE, 'cats')
    assert run(tg.store.count(user.id)) == 0, "it waits for a key, not tags"
    assert tg.downloads.album_reads == []


def test_telegram_opens_the_link_with_the_key_that_follows(tg, ctx):
    user = FakeUser()
    say(tg, ctx, f'cats {FILE}', user=user)
    say(tg, ctx, FILE_KEY, user=user)
    assert tg.downloads.checked == [FULL_FILE]
    assert [c['url'] for c in tg.downloads.calls] == [FULL_FILE]
    assert tg.index.uploads[0]['tags'] == 'cats,telegram'
    assert run(tg.store.count(user.id, tg_config.KEYLESS_KEY)) == 0


def test_telegram_an_untagged_link_then_asks_for_tags(tg, ctx):
    user = FakeUser()
    say(tg, ctx, FOLDER, user=user)
    key = say(tg, ctx, FOLDER_KEY, user=user)
    assert '🏷️' in key.replies[-1]
    assert run(tg.store.count(user.id)) == 2
    say(tg, ctx, 'holiday', user=user)
    assert [u['filename'] for u in tg.index.uploads] == ['a.jpg', 'b.mp4']


def test_telegram_a_wrong_key_keeps_the_link_waiting(tg, ctx):
    tg.downloads.opens = False
    user = FakeUser()
    say(tg, ctx, FILE, user=user)
    reply = say(tg, ctx, FILE_KEY, user=user)
    assert "doesn't open that MEGA link" in reply.replies[0]
    assert run(tg.store.count(user.id, tg_config.KEYLESS_KEY)) == 1
    assert tg.index.uploads == []


def test_telegram_a_key_nobody_asked_for_is_just_text(tg, ctx):
    reply = say(tg, ctx, FILE_KEY)
    assert tg.downloads.checked == []
    assert reply.replies == ["Nothing is waiting for tags."]


def test_telegram_pending_and_cancel_know_the_keyless_links(tg, ctx):
    user = FakeUser()
    say(tg, ctx, FILE, user=user)
    pending = FakeMessage(user=user, text='/pending')
    run(tg.cmd_pending(FakeUpdate(pending), ctx))
    assert 'waiting for their key' in pending.replies[0]
    cancel = FakeMessage(user=user, text='/cancel')
    run(tg.cmd_cancel(FakeUpdate(cancel), ctx))
    assert cancel.replies == ["Forgot 1 MEGA link(s) waiting for a key."]
    assert run(tg.store.count(user.id, tg_config.KEYLESS_KEY)) == 0


def test_telegram_megas_quota_is_try_again_later(tg, ctx):
    from telegram_bot import download as tg_download
    tg.downloads.raises = tg_download.TryLater(
        "MEGA's free transfer quota for this server is used up for now")
    message = say(tg, ctx, f'cats {FULL_FILE}')
    assert any(r.startswith('⏳') and 'quota' in r and 'again later' in r
               for r in message.replies)
    assert tg.index.uploads == []


KNOWN = {'id': 7, 'is_private': False, 'filepath': 'abc.jpg',
         'tags': 'beach', 'uploaded_by': 'alice'}


def test_telegram_a_folder_pasted_again_downloads_only_whats_new(tg, ctx):
    tg.index.known = {'mega:FoLd1234/Node0001': KNOWN}
    message = say(tg, ctx, f'cats {FULL_FOLDER}')
    assert tg.index.asked == [['mega:FoLd1234/Node0001',
                               'mega:FoLd1234/Node0002']]
    assert [c['url'] for c in tg.downloads.calls] == [FOLDER_FILES[1][0]]
    assert [u['source'] for u in tg.index.uploads] == [
        'mega:FoLd1234/Node0002']
    assert any(r.startswith('♻️ <code>a.jpg</code> — not downloaded, '
                            'already in the index, uploaded by alice')
               for r in message.replies)


def test_telegram_a_folder_it_holds_all_of_asks_for_nothing(tg, ctx):
    tg.index.known = {'mega:FoLd1234/Node0001': KNOWN,
                      'mega:FoLd1234/Node0002': {'id': 8, 'is_private': True}}
    user = FakeUser()
    message = say(tg, ctx, FULL_FOLDER, user=user)     # untagged
    assert message.replies[-1] == ('♻️ All files are already in the index '
                                   'from an earlier time — not downloaded '
                                   'again.')
    assert run(tg.store.list(user.id)) == []      # nothing parked, no prompt
    assert tg.downloads.calls == []


def test_telegram_an_untagged_folder_parks_only_whats_new(tg, ctx):
    tg.index.known = {'mega:FoLd1234/Node0002': KNOWN}
    user = FakeUser()
    say(tg, ctx, FULL_FOLDER, user=user)
    assert [e['url'] for e in run(tg.store.list(user.id))] == [
        FOLDER_FILES[0][0]]


def test_telegram_without_an_answer_from_the_index_fetches_everything(
        tg, ctx):
    from bots_common.index_client import IndexUnavailable
    tg.index.known = {'mega:FoLd1234/Node0001': KNOWN}
    tg.index.known_error = IndexUnavailable('down')
    say(tg, ctx, f'cats {FULL_FOLDER}')
    assert len(tg.downloads.calls) == 2


def test_mega_links_are_keyless_only_without_a_key():
    assert mega.needs_key(FILE) and not mega.needs_key(FULL_FILE)
