"""The Discord bot waiting for a page link's embed.

Discord unfurls a link (an image host's page, Tenor) after the message
arrives, with a MESSAGE_UPDATE that discord.py applies to the cached
message object in place. The media of such a page is only reachable
through that embed, so a bot that looks too early, or only once, sees
nothing and reacts 🚫 — and the same link posted again works, because by
then Discord has the embed cached. Pinned here:

  * the bot keeps looking until every page link has its embed, then goes
    on at once;
  * it waits even when the message has other media already;
  * links a yt-dlp extractor claims, or that are direct files, cost no
    wait;
  * an embed that never comes costs the full wait and one API look.
"""
import asyncio
import types

import pytest

from discord_bot import bot as botmod
from discord_bot import download

PAGE = 'https://www.imagepond.net/i/TestPg01'
PAGE_2 = 'https://www.imagepond.net/i/TestPg02'
MEDIA = 'https://media.imagepond.net/media/videos/clip_test01.mp4'
MEDIA_2 = 'https://media.imagepond.net/media/videos/clip_test02.mp4'


def run(coro):
    return asyncio.run(coro)


def _embed(url, video=None, kind='video'):
    return types.SimpleNamespace(
        url=url, type=kind,
        video=types.SimpleNamespace(url=video) if video else None,
        image=None, thumbnail=None)


class FakeChannel:
    def __init__(self, fetched_embeds=()):
        self.fetched_embeds = list(fetched_embeds)
        self.fetches = 0

    async def fetch_message(self, message_id):
        self.fetches += 1
        return types.SimpleNamespace(embeds=self.fetched_embeds)


def _message(content, embeds=(), attachments=(), channel=None):
    return types.SimpleNamespace(
        content=content, attachments=list(attachments), embeds=list(embeds),
        message_snapshots=[], id=200, channel=channel or FakeChannel())


def _unfurl_later(message, embeds, after=0.05):
    """What discord.py does on MESSAGE_UPDATE: the cached object changes."""
    async def update():
        await asyncio.sleep(after)
        message.embeds = list(embeds)
    return update()


@pytest.fixture
def bot(monkeypatch):
    b = botmod.IndexBot.__new__(botmod.IndexBot)
    b._downloader = download.CdnDownloader()
    b._downloader._session = 'session'      # never opened: sniff is faked

    async def no_sniff(session, url, allowed_ext):
        return None

    monkeypatch.setattr(botmod.sniff, 'sniff', no_sniff)
    monkeypatch.setattr(botmod.config, 'EMBED_UNFURL_WAIT', 2.0)
    monkeypatch.setattr(botmod, 'EMBED_POLL_SECONDS', 0.01)
    monkeypatch.setattr(botmod.IndexBot, '_resolver_enabled',
                        staticmethod(lambda: False))
    return b


def _gather(bot, message, *updates):
    async def go():
        tasks = [asyncio.create_task(u) for u in updates]
        loop = asyncio.get_running_loop()
        started = loop.time()
        result = await bot._gather_sources(message)
        await asyncio.gather(*tasks)
        return result, loop.time() - started
    return run(go())


def test_an_embed_that_arrives_late_is_still_ingested(bot):
    message = _message(PAGE)
    (sources, _, _), took = _gather(
        bot, message, _unfurl_later(message, [_embed(PAGE, MEDIA)]))

    assert [s.url for s in sources] == [MEDIA]
    assert took < 1, "goes on as soon as the embed is there"
    assert message.channel.fetches == 0


def test_every_page_link_gets_its_embed_before_going_on(bot):
    """Discord unfurls several links one update at a time; looking after
    the first would leave the others behind."""
    message = _message(f'{PAGE} {PAGE_2}')

    async def one_by_one():
        await asyncio.sleep(0.05)
        message.embeds = [_embed(PAGE, MEDIA)]
        await asyncio.sleep(0.1)
        message.embeds = [_embed(PAGE, MEDIA), _embed(PAGE_2, MEDIA_2)]

    (sources, _, _), _ = _gather(bot, message, one_by_one())
    assert [s.url for s in sources] == [MEDIA, MEDIA_2]


def test_a_message_with_other_media_still_waits_for_its_page_links(bot):
    attachment = types.SimpleNamespace(url='https://cdn.discordapp.com/a.png',
                                       filename='a.png', size=1)
    message = _message(PAGE, attachments=[attachment])
    (sources, _, _), _ = _gather(
        bot, message, _unfurl_later(message, [_embed(PAGE, MEDIA)]))

    assert [s.url for s in sources] == [attachment.url, MEDIA]


def test_an_embed_spelled_differently_still_counts(bot):
    message = _message(PAGE + '/')
    (sources, _, _), took = _gather(bot, message, _unfurl_later(
        message, [_embed('http://imagepond.net/i/TestPg01', MEDIA)]))
    assert [s.url for s in sources] == [MEDIA]
    assert took < 1


def test_another_links_embed_does_not_end_the_wait(bot, monkeypatch):
    """A YouTube link in the same message unfurls too; its embed is no
    sign the image host's page has been."""
    youtube = 'https://www.youtube.com/watch?v=x'
    monkeypatch.setattr(botmod.IndexBot, '_resolver_enabled',
                        staticmethod(lambda: True))
    monkeypatch.setattr(botmod.resolver, 'filter_resolvable',
                        lambda urls: [u for u in urls if 'youtube' in u])
    message = _message(f'{youtube} {PAGE}',
                       embeds=[_embed(youtube, kind='video')])
    (sources, _, _), _ = _gather(bot, message, _unfurl_later(
        message, [_embed(youtube), _embed(PAGE, MEDIA)], after=0.2))
    assert [s.url for s in sources] == [MEDIA]


@pytest.mark.parametrize('content', [
    'https://www.youtube.com/watch?v=x',
    'https://cdn.example/a.mp4',
])
def test_links_that_need_no_embed_cost_no_wait(bot, monkeypatch, content):
    monkeypatch.setattr(botmod.IndexBot, '_resolver_enabled',
                        staticmethod(lambda: True))
    monkeypatch.setattr(botmod.resolver, 'filter_resolvable',
                        lambda urls: [u for u in urls if 'youtube' in u])
    message = _message(content)
    _, took = _gather(bot, message)
    assert took < 0.5
    assert message.channel.fetches == 0


def test_an_embed_that_never_comes_costs_the_wait_and_one_api_look(
        bot, monkeypatch):
    monkeypatch.setattr(botmod.config, 'EMBED_UNFURL_WAIT', 0.1)
    channel = FakeChannel(fetched_embeds=[_embed(PAGE, MEDIA)])
    message = _message(PAGE, channel=channel)

    (sources, _, urls), took = _gather(bot, message)

    assert took >= 0.1
    assert channel.fetches == 1
    assert [s.url for s in sources] == [MEDIA], \
        "a message not updated in place still gets the API's embeds"
    assert urls == [PAGE]
