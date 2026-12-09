"""The Discord bot's retry queue (the shared one in bots_common/retry.py).

What is stored is the *message reference*, not the media: re-fetching the
message re-derives its attachments, links and embeds, and hands back
freshly signed Discord CDN URLs for free. Alongside it go the tags, the
keys a sender sent for the message's keyless MEGA links, and a short hash
of every source that already settled for good (indexed, a duplicate, or
refused for a reason that won't change), so a retry downloads only what
failed for a reason that may pass: one file of a 500-file MEGA folder,
not all 500 again (IndexBot._ingest_all).
"""
from bots_common import retry


class RetryQueue(retry.RetryQueue):
    def __init__(self, url, key='discord:ingest_retry', **kw):
        super().__init__(url, key, **kw)

    async def schedule(self, channel_id, message_id, reason, attempts=0,
                       tags=None, keys=None, done=None):
        """Queue (or re-queue) a message for another attempt.

        `tags` is the tag list that was in effect for this message; it
        rides along so a forward's tags — which arrived as a separate
        follow-up message that will not be sent again — survive across
        attempts instead of being re-derived from a message that no longer
        has them. `keys` ({handle: key}) ride along for the same reason: a
        key sent for a keyless MEGA link arrived as its own message too.
        `done` is the hashes of the sources that already settled for good,
        which the next attempt skips.

        Returns the delay in seconds before it comes due, or None when the
        attempt budget is spent (or Redis is unreachable).
        """
        return await super().schedule(
            channel_id, message_id, reason, attempts,
            state={'tags': list(tags or []), 'keys': dict(keys or {}),
                   'done': sorted(done or ())})
