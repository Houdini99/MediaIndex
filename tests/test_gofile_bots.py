"""Both bots: GoFile links are read as folders, and never reach yt-dlp.

yt-dlp still "claims" every gofile.io link — with an extractor whose only
job is to refuse it as piracy — so a GoFile link handed on to the resolver
ends in that 🚫. The bots read it into its files themselves (test_gofile.py
covers the reading); here the downloader is a double that answers from a
table, and the resolver claims every link the way yt-dlp does GoFile's.
"""
import pytest

from bots_common import resolver
from bots_common.albums import Album
from telegram_bot import config as tg_config
from telegram_bot.bot import IndexBot as TelegramBot
from telegram_bot.pending import PendingStore
from test_mega_bots import _Downloader, discord_message, run
from test_telegram_ingest import (
    FakeContext,
    FakeIndex,
    FakeMessage,
    FakeRedis,
    FakeUpdate,
    FakeUser,
)
from test_telegram_links import FakeDownloader

LINK = 'https://gofile.io/d/Xy7AbCd9'
OTHER = 'https://gofile.io/d/Qr5StUv2'
CLIP_ID = 'a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d'
PHOTO_ID = 'b2c3d4e5-f6a7-4b8c-9d0e-1f2a3b4c5d6e'
FILES = [(f'{LINK}#{CLIP_ID}', 'beach day.mp4'),
         (f'{LINK}#{PHOTO_ID}', 'sunset.jpg')]


def _folder():
    return Album(LINK, 'Holiday', FILES, 2, noun='folder')


@pytest.fixture
def ytdlp(monkeypatch):
    """yt-dlp's piracy extractor matches gofile.io, so to the resolver a
    GoFile link looks like one it can take. Nothing may reach it."""
    calls = []

    def resolve(url, *a, **kw):
        calls.append(url)
        raise resolver.ResolveError('This website is no longer supported')

    def probe(url, *a, **kw):
        calls.append(url)
        raise resolver.ResolveError('This website is no longer supported')

    monkeypatch.setattr(resolver, 'available', lambda: True)
    monkeypatch.setattr(resolver, 'filter_resolvable', lambda urls: urls)
    monkeypatch.setattr(resolver, 'resolve', resolve)
    monkeypatch.setattr(resolver, 'probe', probe)
    return calls


# ── Discord ───────────────────────────────────────────────────────────────
@pytest.fixture
def discord_bot(monkeypatch, ytdlp):
    from discord_bot import bot as botmod
    from discord_bot import config as discord_config

    b = botmod.IndexBot.__new__(botmod.IndexBot)
    b._downloader = _Downloader()
    b._downloader.albums = {}
    b.reports, b.reactions = [], []

    async def report(message, text):
        b.reports.append(text)

    async def react(message, emoji):
        b.reactions.append(emoji)
    b._report, b._react = report, react
    monkeypatch.setattr(discord_config, 'EMBED_UNFURL_WAIT', 0)
    monkeypatch.setattr(discord_config, 'ALBUM_MAX_FILES', 20)
    monkeypatch.setattr(discord_config, 'YTDLP_ENABLED', True)
    b.botmod, b.config = botmod, discord_config
    return b


def test_discord_takes_a_gofile_folders_files(discord_bot):
    discord_bot._downloader.albums[LINK] = album = _folder()

    sources, tag_text, urls = run(discord_bot._gather_sources(
        discord_message(f'cats {LINK}')))

    assert [(s.url, s.filename) for s in sources] == FILES
    assert all(s.album is album for s in sources)
    assert tag_text == 'cats'
    assert urls == [], "a GoFile link never reaches yt-dlp"


def test_discord_a_gofile_link_it_did_not_read_still_skips_ytdlp(
        discord_bot):
    """Past the per-message cap the reader leaves a link alone; yt-dlp
    would only refuse it."""
    discord_bot._downloader.albums[LINK] = _folder()

    sources, _, urls = run(discord_bot._gather_sources(
        discord_message(f'cats {LINK} {OTHER}')))

    assert [s.url for s in sources] == [url for url, _ in FILES]
    assert urls == []


def test_discord_reads_gofile_with_albums_turned_off(discord_bot,
                                                     monkeypatch):
    monkeypatch.setattr(discord_bot.config, 'ALBUM_MAX_FILES', 0)

    run(discord_bot._gather_sources(discord_message(f'cats {LINK}')))

    assert discord_bot._downloader.reads == [[LINK]]


def test_discord_a_gofile_folder_nothing_comes_of_says_why(discord_bot):
    discord_bot._downloader.albums[LINK] = Album(
        LINK, reason="that GoFile folder doesn't exist any more",
        noun='folder')

    sources, _, urls = run(discord_bot._gather_sources(
        discord_message(f'cats {LINK}')))

    assert sources == [] and urls == []
    assert discord_bot.reports == [
        f"🚫 <{LINK}> — that GoFile folder doesn't exist any more"]
    assert discord_bot.reactions == [discord_bot.botmod.UNSUPPORTED]


# ── Telegram ──────────────────────────────────────────────────────────────
@pytest.fixture
def tg(monkeypatch, ytdlp):
    monkeypatch.setattr(tg_config, 'LINKS_ENABLED', True)
    monkeypatch.setattr(tg_config, 'YTDLP_ENABLED', True)
    monkeypatch.setattr(tg_config, 'ALBUM_MAX_FILES', 20)
    store = PendingStore(client=FakeRedis(), ttl=60, limit=50)
    return TelegramBot(index=FakeIndex(), store=store,
                       downloader=FakeDownloader())


@pytest.fixture
def ctx(tmp_path):
    return FakeContext(tmp_path)


def say(bot, ctx, text):
    message = FakeMessage(user=FakeUser(), text=text)
    run(bot.on_text(FakeUpdate(message), ctx))
    return message


def test_telegram_downloads_each_file_of_a_gofile_folder(tg, ctx, ytdlp):
    tg.downloads.albums[LINK] = _folder()

    say(tg, ctx, f'cats {LINK}')

    assert [c['url'] for c in tg.downloads.calls] == [u for u, _ in FILES]
    assert [u['filename'] for u in tg.index.uploads] == [
        'beach day.mp4', 'sunset.jpg']
    assert [u['source'] for u in tg.index.uploads] == [
        f'gofile:{CLIP_ID}', f'gofile:{PHOTO_ID}']
    assert ytdlp == []


def test_telegram_a_gofile_link_it_did_not_read_never_reaches_ytdlp(
        tg, ctx, ytdlp):
    say(tg, ctx, f'cats {LINK}')

    assert ytdlp == []
    assert tg.downloads.sniffed == []
    assert tg.downloads.calls == []


def test_telegram_a_gofile_folder_nothing_comes_of_says_why(tg, ctx, ytdlp):
    tg.downloads.albums[LINK] = Album(
        LINK, reason="that GoFile folder is password-protected",
        noun='folder')

    message = say(tg, ctx, f'cats {LINK}')

    assert f"🚫 {LINK} — that GoFile folder is password-protected." in \
        message.replies
    assert ytdlp == []
