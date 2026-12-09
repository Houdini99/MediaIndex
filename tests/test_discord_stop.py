"""Stopping a message's ingest from Discord: a 🛑 on it, or deleting it.

The complaint this pins: a 500-file MEGA folder was downloading again
after a retry, and the only way to stop it was to stop the bot. A 🛑
from the message's author (or from someone who may delete it anyway), or
deleting the message, now ends the downloads running for it, drops its
queued retry, and stops waiting for a MEGA key or a forward's tags. What
is already in the index stays.
"""
import asyncio
import types

import pytest

from discord_bot import bot as botmod
from discord_bot import config

INGEST = 10
AUTHOR, OTHER, MOD, BOT = 42, 43, 44, 1


def run(coro):
    return asyncio.run(coro)


class Queue:
    """The retry queue, as far as stopping goes."""

    def __init__(self, queued=()):
        self.queued_ids = set(queued)
        self.dropped = []

    async def queued(self, channel_id, message_id):
        return message_id in self.queued_ids

    async def drop(self, channel_id, message_id):
        self.dropped.append(message_id)
        if message_id in self.queued_ids:
            self.queued_ids.discard(message_id)
            return True
        return False


class Channel:
    def __init__(self, cid, messages, managers=()):
        self.id = cid
        self.messages = {m.id: m for m in messages}
        self.managers = set(managers)
        self.fetched = []

    async def fetch_message(self, message_id):
        self.fetched.append(message_id)
        return self.messages[message_id]

    def permissions_for(self, member):
        return types.SimpleNamespace(
            manage_messages=member.id in self.managers)


def person(uid, name):
    return types.SimpleNamespace(id=uid, display_name=name)


def message(mid=600, author=AUTHOR, channel_id=INGEST):
    return types.SimpleNamespace(
        id=mid, author=person(author, 'alice'),
        channel=types.SimpleNamespace(id=channel_id))


def stop_sign(mid=600, user=AUTHOR, channel_id=INGEST, guild_id=5,
              emoji='🛑', member=None):
    if member is None and guild_id is not None:
        member = person(user, {AUTHOR: 'alice', OTHER: 'bob',
                               MOD: 'mod'}.get(user, '?'))
    return types.SimpleNamespace(
        emoji=emoji, user_id=user, channel_id=channel_id, guild_id=guild_id,
        message_id=mid, member=member)


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr(config, 'INGEST_CHANNEL_ID', INGEST)
    b = botmod.IndexBot.__new__(botmod.IndexBot)
    b.user = person(BOT, 'MediaIndex')
    b._running, b._stopped, b._pending_keys = {}, {}, {}
    b._retry = Queue()
    b.reactions, b.removed, b.reports, b.logs = [], [], [], []
    b.channel = Channel(INGEST, [message()], managers={MOD})

    async def react(msg, emoji):
        b.reactions.append(emoji)

    async def unreact(msg, emoji):
        b.removed.append(emoji)

    async def report(msg, text):
        b.reports.append(text)

    async def log(text):
        b.logs.append(text)
    b._react, b._unreact, b._report, b._log = react, unreact, report, log
    b.get_channel = lambda cid: b.channel if cid == b.channel.id else None
    return b


class Download:
    """Work that runs until it is stopped, and says whether it was."""

    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = False

    async def __call__(self):
        self.started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def running(bot, work, msg=None):
    """Start `work` the way on_message does; returns the handler task."""
    handler = asyncio.create_task(bot._stoppable(msg or message(), work()))
    await work.started.wait()
    return handler


# ── 🛑 from the author ────────────────────────────────────────────────────
def test_the_authors_stop_sign_stops_the_download(bot):
    async def main():
        work = Download()
        handler = await running(bot, work)
        await bot.on_raw_reaction_add(stop_sign())
        await handler          # the event handler ends quietly: no error
        return work
    work = run(main())

    assert work.cancelled
    assert bot._running == {}
    assert bot.reports == ["🛑 Stopped by **alice** — nothing more is "
                           "downloaded. What's already in the index stays."]
    assert botmod.STOP in bot.reactions
    assert {botmod.DOWNLOADING, botmod.QUEUED} <= set(bot.removed)


def test_a_queued_retry_is_dropped_too(bot):
    bot._retry = Queue(queued={600})
    run(bot.on_raw_reaction_add(stop_sign()))
    assert bot._retry.dropped == [600]
    assert bot.reports == ["🛑 Stopped by **alice** — its retry is "
                           "cancelled. What's already in the index stays."]


def test_a_mega_link_waiting_for_its_key_stops_waiting(bot):
    async def main():
        pending = botmod._PendingKey(message(), 'https://mega.nz/file/x',
                                     [], None)
        pending.task = asyncio.create_task(asyncio.sleep(30))
        bot._pending_keys[(INGEST, AUTHOR)] = [pending]
        await bot.on_raw_reaction_add(stop_sign())
        await asyncio.sleep(0)
        return pending
    pending = run(main())
    assert bot._pending_keys == {} and pending.task.cancelled()
    assert 'no more waiting for the MEGA key' in bot.reports[0]
    assert botmod.KEY in bot.removed


def test_a_stopped_message_is_never_started_again(bot):
    """A retry the queue had already claimed, or a key that comes late."""
    bot._retry = Queue(queued={600})
    run(bot.on_raw_reaction_add(stop_sign()))
    work = Download()

    async def main():
        await bot._stoppable(message(), work())
    run(main())
    assert not work.started.is_set()


def test_a_stop_cancels_only_its_own_message(bot):
    async def main():
        mine, theirs = Download(), Download()
        handler = await running(bot, mine)
        other = await running(bot, theirs, message(601))
        await bot.on_raw_reaction_add(stop_sign())
        await handler
        assert not theirs.cancelled and 601 in bot._running
        other.cancel()
        with pytest.raises(asyncio.CancelledError):
            await other
    run(main())


def test_the_handler_itself_being_cancelled_is_not_a_stop(bot):
    """Shutdown cancels the event handler: that must propagate."""
    async def main():
        work = Download()
        handler = await running(bot, work)
        handler.cancel()
        with pytest.raises(asyncio.CancelledError):
            await handler
        return work
    assert run(main()).cancelled
    assert bot._running == {}


# ── Who may stop it, and where ────────────────────────────────────────────
def test_someone_elses_stop_sign_is_ignored(bot):
    async def main():
        work = Download()
        handler = await running(bot, work)
        await bot.on_raw_reaction_add(stop_sign(user=OTHER))
        assert not work.cancelled
        handler.cancel()
        with pytest.raises(asyncio.CancelledError):
            await handler
    run(main())
    assert bot.reports == []


def test_a_moderator_may_stop_it(bot):
    async def main():
        work = Download()
        handler = await running(bot, work)
        await bot.on_raw_reaction_add(stop_sign(user=MOD))
        await handler
        return work
    assert run(main()).cancelled
    assert bot.reports[0].startswith("🛑 Stopped by **mod**")


@pytest.mark.parametrize('sign', [
    stop_sign(emoji='❌'),                       # another emoji
    stop_sign(user=BOT),                         # the bot's own 🛑
    stop_sign(channel_id=99),                    # not the ingest channel
])
def test_other_reactions_do_nothing(bot, sign):
    bot._retry = Queue(queued={600})
    run(bot.on_raw_reaction_add(sign))
    assert bot._retry.dropped == [] and bot.reports == []


def test_a_stop_sign_on_a_finished_message_is_left_alone(bot):
    """Nothing running, queued or waiting: not even a fetch."""
    run(bot.on_raw_reaction_add(stop_sign()))
    assert bot.channel.fetched == [] and bot.reports == []


def test_a_stop_sign_in_a_dm_stops_it(bot):
    dm = Channel(700, [message(channel_id=700)])
    bot.get_channel = lambda cid: dm
    bot._retry = Queue(queued={600})
    run(bot.on_raw_reaction_add(stop_sign(channel_id=700, guild_id=None)))
    assert bot._retry.dropped == [600]
    assert bot.reports[0].startswith("🛑 Stopped by **alice**")


# ── Deleting the message ──────────────────────────────────────────────────
def test_deleting_the_message_stops_it(bot):
    async def main():
        work = Download()
        handler = await running(bot, work)
        await bot.on_raw_message_delete(types.SimpleNamespace(
            message_id=600, channel_id=INGEST, guild_id=5))
        await handler
        return work
    assert run(main()).cancelled
    assert bot.logs == [f"🛑 A message in <#{INGEST}> was deleted while I "
                        f"was on it — nothing more is downloaded."]


def test_a_deleted_dm_is_stopped_without_a_log_line(bot):
    bot._retry = Queue(queued={600})
    run(bot.on_raw_message_delete(types.SimpleNamespace(
        message_id=600, channel_id=700, guild_id=None)))
    assert bot._retry.dropped == [600] and bot.logs == []


def test_a_bulk_delete_stops_each_message(bot):
    bot._retry = Queue(queued={600, 601})
    run(bot.on_raw_bulk_message_delete(types.SimpleNamespace(
        message_ids={600, 601, 602}, channel_id=INGEST, guild_id=5)))
    assert sorted(bot._retry.dropped) == [600, 601]


# ── A forward waiting for its tags ────────────────────────────────────────
def test_a_forward_waiting_for_its_tags_is_retired(bot, monkeypatch):
    monkeypatch.setattr(config, 'FORWARD_TAG_WAIT', 30)
    bot._pending_forwards, bot._forward_tasks = {}, set()

    async def main():
        bot.loop = asyncio.get_running_loop()
        bot._schedule_forward_ingest(message(), [], 0)
        await asyncio.sleep(0)
        assert bot._pending_forwards
        await bot.on_raw_reaction_add(stop_sign())
    run(main())
    assert bot._pending_forwards == {} and bot._running == {}
    assert 'nothing more is downloaded' in bot.reports[0]
