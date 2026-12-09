"""Redis-backed retry queue for ingests that failed for a transient reason,
shared by both bots.

Without it, a ⏳ (index login backing off) or ❌ (network hiccup, source
5xx, MEGA's quota) was terminal: the media was dropped and the only
recovery was for a human to notice and send it again. With the index's
auth backoff defaulting to 15 minutes, one expired password quietly lost
every upload in that window.

One entry per chat message. What its state holds is up to the bot: the
Discord bot stores the message reference and re-reads the message
(discord_bot/retry.py), the Telegram bot the items that failed, since a
Telegram bot can't fetch a message again.

Redis holds two keys, so a restart resumes the queue:

* a sorted set (member ``"<channel_id>:<message_id>"``, score = the unix
  time the next attempt is due) — ZADD re-scores an existing member, so a
  message can never be queued twice;
* a hash of the same members to their JSON state (attempt count, the
  reason last time, and the bot's own fields).

Every method is best-effort: Redis being down must never break ingestion,
so failures are logged and reported as "nothing queued" / "nothing due".
"""
import json
import logging
import time

import redis.asyncio as aioredis


class RetryQueue:
    def __init__(self, url, key, max_attempts=5, base_delay=60.0,
                 max_delay=3600.0):
        self._url = url
        self._key = key
        self._meta_key = f'{key}:state'
        self._max_attempts = max_attempts
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._redis = None

    def _r(self):
        if self._redis is None:
            self._redis = aioredis.from_url(self._url)
        return self._redis

    async def close(self):
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None

    @staticmethod
    def _member(channel_id, message_id):
        return f'{channel_id}:{message_id}'

    def delay_for(self, attempts):
        """Exponential backoff, capped: 60s, 2m, 4m, 8m, … up to max_delay.
        `attempts` is how many have already been made."""
        return min(self._base_delay * (2 ** max(0, attempts)), self._max_delay)

    async def schedule(self, channel_id, message_id, reason, attempts=0,
                       state=None):
        """Queue (or re-queue) a message for another attempt, with the
        bot's own `state` fields (JSON-able) alongside.

        Returns the delay in seconds before it comes due, or None when the
        attempt budget is spent (or Redis is unreachable) — the caller
        should then report a final failure.
        """
        if attempts >= self._max_attempts:
            return None
        delay = self.delay_for(attempts)
        member = self._member(channel_id, message_id)
        payload = json.dumps({**(state or {}),
                              'channel_id': channel_id,
                              'message_id': message_id,
                              'attempts': attempts,
                              'reason': reason})
        try:
            pipe = self._r().pipeline()
            pipe.zadd(self._key, {member: time.time() + delay})
            pipe.hset(self._meta_key, member, payload)
            await pipe.execute()
        except Exception:
            logging.exception("retry: could not queue %s", member)
            return None
        return delay

    async def due(self, limit=10):
        """Claim up to `limit` entries whose next attempt is due.

        Claiming removes an entry from Redis before returning it, so a
        poison entry can never be redelivered in a loop; the caller is
        expected to re-schedule it if the attempt itself fails. Returns a
        list of state dicts, with 'attempts' already incremented to count
        the attempt about to be made.
        """
        try:
            members = await self._r().zrangebyscore(
                self._key, '-inf', time.time(), start=0, num=limit)
        except Exception:
            logging.exception("retry: could not read the queue")
            return []
        entries = []
        for raw in members:
            member = raw.decode() if isinstance(raw, bytes) else raw
            try:
                pipe = self._r().pipeline()
                pipe.hget(self._meta_key, member)
                pipe.zrem(self._key, member)
                pipe.hdel(self._meta_key, member)
                state, _, _ = await pipe.execute()
            except Exception:
                logging.exception("retry: could not claim %s", member)
                continue
            if not state:
                continue
            try:
                entry = json.loads(state)
            except ValueError:
                logging.warning("retry: dropping unreadable state for %s",
                                member)
                continue
            entry['attempts'] = entry.get('attempts', 0) + 1
            entries.append(entry)
        return entries

    async def queued(self, channel_id, message_id):
        """Whether a retry is queued for the message (False when Redis is
        unreachable)."""
        try:
            score = await self._r().zscore(
                self._key, self._member(channel_id, message_id))
        except Exception:
            logging.exception("retry: could not look up %s:%s", channel_id,
                              message_id)
            return False
        return score is not None

    async def drop(self, channel_id, message_id):
        """Forget the message's queued retry, if it has one: it was stopped.
        True when one was queued."""
        member = self._member(channel_id, message_id)
        try:
            pipe = self._r().pipeline()
            pipe.zrem(self._key, member)
            pipe.hdel(self._meta_key, member)
            removed, _ = await pipe.execute()
        except Exception:
            logging.exception("retry: could not drop %s", member)
            return False
        return bool(removed)

    async def drop_all(self, channel_id):
        """Forget every queued retry in the chat: it was stopped. Returns
        how many there were (0 when Redis is unreachable)."""
        prefix = f'{channel_id}:'
        try:
            members = await self._r().zrange(self._key, 0, -1)
            mine = [m for m in (raw.decode() if isinstance(raw, bytes)
                                else raw for raw in members)
                    if m.startswith(prefix)]
            if not mine:
                return 0
            pipe = self._r().pipeline()
            for member in mine:
                pipe.zrem(self._key, member)
                pipe.hdel(self._meta_key, member)
            removed = await pipe.execute()
        except Exception:
            logging.exception("retry: could not drop the retries of %s",
                              channel_id)
            return 0
        return sum(1 for n in removed[::2] if n)

    async def pending(self):
        """How many messages are waiting (0 when Redis is unreachable)."""
        try:
            return await self._r().zcard(self._key)
        except Exception:
            logging.exception("retry: could not size the queue")
            return 0
