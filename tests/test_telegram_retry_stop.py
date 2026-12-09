"""telegram_bot: retries of items that failed for a reason that may pass,
the per-sender turns updates are handled in, and /stop.

The complaints these pin: a Telegram download stopped by MEGA's quota or
a network error was lost until the sender sent it again, and nothing
could stop a running download short of stopping the bot — which, with
updates handled one at a time, wouldn't even have read the /stop.
"""
import asyncio
import types

import pytest
from telegram.error import NetworkError

from bots_common.download import TryLater
from bots_common.index_client import IndexUnavailable
from telegram_bot import bot as tgbot
from telegram_bot import config
from telegram_bot.bot import IndexBot
from telegram_bot.pending import PendingStore
from test_telegram_ingest import (
    FakeContext,
    FakeIndex,
    FakeMessage,
    FakeRedis,
    FakeUpdate,
    FakeUser,
    photo_message,
)
from test_telegram_links import VIDEO_PAGE, FakeDownloader
from test_telegram_links import ytdlp  # noqa: F401  (fixture)

LINK = 'https://cdn.example.com/clip.mp4'
OTHER = 'https://cdn.example.com/other.mp4'


def run(coro):
    return asyncio.run(coro)


class FakeQueue:
    def __init__(self, budget=5):
        self.budget = budget
        self.calls = []             # (channel_id, message_id, reason, attempts, state)
        self.dropped = []
        self.queued = 0             # what drop_all finds

    async def schedule(self, channel_id, message_id, reason, attempts=0,
                       state=None):
        self.calls.append((channel_id, message_id, reason, attempts, state))
        return None if attempts >= self.budget else 60.0 * 2 ** attempts

    async def drop_all(self, channel_id):
        self.dropped.append(channel_id)
        found, self.queued = self.queued, 0
        return found

    async def close(self):
        pass


class PerUrlDownloader(FakeDownloader):
    """Fails the links in `fail` with what they map to."""

    def __init__(self, fail=None):
        super().__init__()
        self.fail = dict(fail or {})

    async def download(self, url, dst, label, max_bytes):
        if url in self.fail:
            self.calls.append({'url': url})
            raise self.fail[url]
        await super().download(url, dst, label, max_bytes)


class FakeTgBot:
    """What a retry sends with: records each message it sends."""

    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))
        return FakeMessage(text=text)


@pytest.fixture()
def store():
    return PendingStore(client=FakeRedis(), ttl=60, limit=50)


@pytest.fixture()
def queue():
    return FakeQueue()


@pytest.fixture()
def bot(store, queue):
    return IndexBot(index=FakeIndex(), store=store,
                    downloader=PerUrlDownloader(), retry_queue=queue)


@pytest.fixture()
def ctx(tmp_path):
    return FakeContext(tmp_path)


def say(bot, ctx, text, user=None):
    message = FakeMessage(user=user or FakeUser(), text=text)
    run(bot.on_text(FakeUpdate(message), ctx))
    return message


# ── Retries ───────────────────────────────────────────────────────────────
def test_megas_quota_queues_the_link_for_later(bot, ctx, queue):
    bot.downloads.fail[LINK] = TryLater("MEGA's transfer quota is used up")
    message = say(bot, ctx, f'cats {LINK}')

    [(chat, mid, reason, attempts, state)] = queue.calls
    assert (chat, mid, attempts) == (42, message.message_id, 0)
    assert reason == "MEGA's transfer quota is used up"
    assert state['tags'] == ['cats'] and state['user_id'] == 42
    assert [e['url'] for e in state['items']] == [LINK]
    assert any('I\'ll try again on my own' in r for r in message.replies)
    assert message.replies[-1] == (
        "🔁 Trying it again in 1m (attempt 2/6) — MEGA's transfer quota is "
        "used up. /stop cancels it.")
    assert bot.index.uploads == []


def test_only_the_items_that_failed_are_queued(bot, ctx, queue):
    bot.downloads.fail[OTHER] = TryLater('busy')
    say(bot, ctx, f'cats {LINK} {OTHER}')
    [call] = queue.calls
    assert [e['url'] for e in call[4]['items']] == [OTHER]
    assert [u['filename'] for u in bot.index.uploads] == ['clip.mp4']


def test_a_server_error_is_retried_but_a_missing_file_is_not(bot, ctx, queue):
    import aiohttp

    def http(status):
        e = aiohttp.ClientResponseError()
        e.status = status
        return e
    bot.downloads.fail[LINK] = http(503)
    bot.downloads.fail[OTHER] = http(404)
    say(bot, ctx, f'cats {LINK} {OTHER}')
    [call] = queue.calls
    assert [e['url'] for e in call[4]['items']] == [LINK]
    assert call[2] == 'the site answered HTTP 503'


def test_a_telegram_network_error_queues_the_file(bot, ctx, queue):
    async def get_file(file_id):
        raise NetworkError('timed out')
    ctx.get_file = get_file
    run(bot.on_media(FakeUpdate(photo_message(caption='cats')), ctx))
    [call] = queue.calls
    assert call[4]['items'][0]['file_id'] == 'full'


def test_a_refusal_that_wont_change_is_not_queued(bot, ctx, queue):
    from telegram.error import TelegramError

    async def get_file(file_id):
        raise TelegramError('file is too big')
    ctx.get_file = get_file
    run(bot.on_media(FakeUpdate(photo_message(caption='cats')), ctx))
    assert queue.calls == []


def test_the_bot_gives_up_when_the_attempts_are_spent(bot, ctx, queue):
    queue.budget = 0
    bot.downloads.fail[LINK] = TryLater('busy')
    message = say(bot, ctx, f'cats {LINK}')
    assert message.replies[-1] == "❌ Giving up on it after 1 attempt(s) — busy."


def test_without_retries_the_sender_is_told_to_send_it_again(store, ctx):
    b = IndexBot(index=FakeIndex(), store=store,
                 downloader=PerUrlDownloader({LINK: TryLater('busy')}))
    assert b._retry is None       # TELEGRAM_INGEST_RETRY=false in tests
    message = say(b, ctx, f'cats {LINK}')
    assert any('Send the link again later' in r for r in message.replies)


def test_a_resolved_link_is_retried_from_the_link(bot, ctx, queue,
                                                  ytdlp):  # noqa: F811
    """yt-dlp renames the item after the file it made; a retry of a failed
    upload must start from the page again, not from that name."""
    import aiohttp

    async def upload(*a, **kw):
        raise aiohttp.ClientError()
    bot.index.upload = upload
    say(bot, ctx, f'cats {VIDEO_PAGE}')
    [call] = queue.calls
    [item] = call[4]['items']
    assert item['url'] == VIDEO_PAGE and item['ext'] == ''
    assert call[2] == ('network error during the upload to the index '
                       '(ClientError)')


def _entry(items, attempts=1, user_id=42):
    return {'channel_id': user_id, 'message_id': 900, 'attempts': attempts,
            'reason': 'busy', 'user_id': user_id, 'username': 'alice_tg',
            'tags': ['cats'], 'items': items}


def _link_entry(url=LINK):
    return {'file_id': None, 'filename': url.rsplit('/', 1)[1],
            'ext': 'mp4', 'size': 0, 'message_id': 900, 'url': url,
            'private': False}


def test_a_retry_downloads_the_items_and_replies_to_the_message(bot, queue):
    tg = FakeTgBot()
    run(bot._retry_one(_entry([_link_entry()]), tg))
    assert [u['filename'] for u in bot.index.uploads] == ['clip.mp4']
    assert bot.index.uploads[0]['tags'] == 'cats,telegram'
    chat, text, kw = tg.sent[-1]
    assert chat == 42 and text.startswith('✅')
    assert kw['reply_parameters'].message_id == 900
    assert kw['reply_parameters'].kwargs == {
        'allow_sending_without_reply': True}
    assert queue.calls == []


def test_a_retry_that_fails_again_counts_on(bot, queue):
    bot.downloads.fail[LINK] = TryLater('busy')
    run(bot._retry_one(_entry([_link_entry()], attempts=2), FakeTgBot()))
    [call] = queue.calls
    assert call[1] == 900 and call[3] == 2


def test_a_private_item_stays_private_on_retry(bot):
    item = dict(_link_entry(), private=True)
    run(bot._retry_one(_entry([item]), FakeTgBot()))
    assert bot.index.uploads[0]['private'] is True


def test_a_retry_for_a_sender_who_unlinked_downloads_nothing(bot, queue):
    bot.index.owner = None
    tg = FakeTgBot()
    run(bot._retry_one(_entry([_link_entry()]), tg))
    assert bot.downloads.calls == [] and bot.index.uploads == []
    assert 'no longer linked' in tg.sent[-1][1]


def test_a_retry_that_cannot_reach_the_index_is_queued_again(bot, queue):
    bot.index.raises = IndexUnavailable('down')
    run(bot._retry_one(_entry([_link_entry()], attempts=3), FakeTgBot()))
    [call] = queue.calls
    assert call[3] == 3 and call[4]['items'] == [_link_entry()]


# ── Turns ─────────────────────────────────────────────────────────────────
def _update(user, text=''):
    return FakeUpdate(FakeMessage(user=user, text=text))


def test_one_senders_updates_take_turns_others_and_commands_dont(bot):
    alice, bob = FakeUser(1), FakeUser(2)
    order, gate = [], asyncio.Event()

    async def work(name, wait=False):
        order.append(f'{name} start')
        if wait:
            await gate.wait()
        order.append(f'{name} end')

    async def main():
        first = asyncio.create_task(
            bot.take_turn(_update(alice), work('alice 1', wait=True)))
        await asyncio.sleep(0)
        second = asyncio.create_task(
            bot.take_turn(_update(alice), work('alice 2')))
        await bot.take_turn(_update(bob), work('bob'))
        await bot.take_turn(_update(alice, '/pending'), work('command'))
        gate.set()
        await asyncio.gather(first, second)
    run(main())

    assert order == ['alice 1 start', 'bob start', 'bob end',
                     'command start', 'command end', 'alice 1 end',
                     'alice 2 start', 'alice 2 end']
    assert bot._turns == {} and bot._running == {}


# ── /stop ─────────────────────────────────────────────────────────────────
class _Hang(FakeDownloader):
    """A download that runs until it is cancelled."""

    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.cancelled = False

    async def download(self, url, dst, label, max_bytes):
        self.calls.append({'url': url, 'dst': dst})
        with open(dst, 'wb') as fh:
            fh.write(b'partial')
        self.started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def test_stop_ends_the_running_download_and_whats_waiting(store, queue, ctx):
    import os
    hang = _Hang()
    bot = IndexBot(index=FakeIndex(), store=store, downloader=hang,
                   retry_queue=queue)
    user = FakeUser()
    queue.queued = 2
    later = FakeMessage(user=user, text=f'cats {OTHER}')
    stop = FakeMessage(user=user, text='/stop')

    async def main():
        running = asyncio.create_task(bot.take_turn(
            FakeUpdate(FakeMessage(user=user, text=f'cats {LINK}')),
            bot.on_text(FakeUpdate(FakeMessage(user=user,
                                               text=f'cats {LINK}')), ctx)))
        await hang.started.wait()
        waiting = asyncio.create_task(bot.take_turn(
            FakeUpdate(later), bot.on_text(FakeUpdate(later), ctx)))
        await asyncio.sleep(0)
        await bot.take_turn(FakeUpdate(stop),
                            bot.cmd_stop(FakeUpdate(stop), ctx))
        await asyncio.gather(running, waiting)
    run(main())

    assert hang.cancelled
    assert [c['url'] for c in hang.calls] == [LINK]    # OTHER never started
    assert not os.path.exists(hang.calls[0]['dst'])    # partial file gone
    assert bot.index.uploads == [] and queue.calls == []
    assert queue.dropped == [user.id]
    assert stop.replies == [
        "🛑 Stopped the download that was running, 1 message(s) waiting "
        "their turn, 2 queued retries. What's already in the index stays."]
    assert later.replies == []
    assert bot._running == {} and bot._turns == {}


def test_after_a_stop_new_messages_are_handled_again(bot, ctx):
    user = FakeUser()
    run(bot.stop(user.id))
    message = FakeMessage(user=user, text=f'cats {LINK}')
    run(bot.take_turn(FakeUpdate(message), bot.on_text(FakeUpdate(message),
                                                       ctx)))
    assert [u['filename'] for u in bot.index.uploads] == ['clip.mp4']


def test_stop_drops_an_album_still_arriving(bot, ctx, monkeypatch):
    monkeypatch.setattr(config, 'ALBUM_WAIT', 30)
    user = FakeUser()
    stop = FakeMessage(user=user, text='/stop')

    async def main():
        for _ in range(2):
            msg = photo_message(caption='cats', media_group_id='g1',
                                user=user)
            await bot.on_media(FakeUpdate(msg), ctx)
        await bot.cmd_stop(FakeUpdate(stop), ctx)
        await asyncio.sleep(0)
    run(main())

    assert bot._albums == {} and ctx.fetched == []
    assert stop.replies[0].startswith('🛑 Stopped 1 album(s) still arriving')


def test_stop_with_nothing_to_stop_says_so_and_points_at_cancel(bot, ctx,
                                                                store):
    user = FakeUser()
    say(bot, ctx, LINK, user=user)               # parked, waiting for tags
    stop = FakeMessage(user=user, text='/stop')
    run(bot.cmd_stop(FakeUpdate(stop), ctx))
    assert stop.replies == [
        "Nothing is downloading or waiting to be tried again.\n\n1 item(s) "
        "waiting for tags or a MEGA key are still waiting — /cancel forgets "
        "them."]
    assert run(store.count(user.id)) == 1


def test_stop_from_an_unlinked_sender_with_nothing_running_is_gated(bot, ctx):
    bot.index.owner = None
    stop = FakeMessage(text='/stop')
    run(bot.cmd_stop(FakeUpdate(stop), ctx))
    assert 'not linked' in stop.replies[0]


def test_the_application_takes_turns_and_knows_stop():
    app = tgbot.build_application(IndexBot(index=FakeIndex(),
                                           store=types.SimpleNamespace()))
    calls = dict(app.builder_calls)
    assert isinstance(calls['concurrent_updates'], tgbot.UserTurns)
    assert calls['post_init'] is tgbot._post_init
    commands = [h.args[0] for h in app.handlers if len(h.args) == 2
                and isinstance(h.args[0], str)]
    assert 'stop' in commands
