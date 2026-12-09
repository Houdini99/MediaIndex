"""Real-Debrid: a premium download account the bots fetch MEGA files through.

MEGA caps what a free downloader may transfer from one address in a few
hours. Real-Debrid fetches the file with its own premium access and hands
back a plain, already-decrypted link for it
(`POST /unrestrict/link {link}`, https://api.real-debrid.com/). The bots
use it when REAL_DEBRID_API_KEY is set, one variable for both bots, and
download straight from MEGA (bots_common/mega.py) whenever it can't help.

**Only ever through Cloudflare WARP.** Real-Debrid refuses requests from
datacenter addresses like this server's ("ip_not_allowed", error 22) and
accepts Cloudflare WARP's. So every request that reaches Real-Debrid —
its API, and the download links it hands out (mega.Source.proxy) — goes
through the WARP proxy in REAL_DEBRID_PROXY (the stack's `warp` service,
warp/entrypoint.sh), and none ever leaves from this server's own address:

  * There is no RealDebrid without a proxy (build() returns None), and
    every request it makes names the proxy. aiohttp never falls back to a
    direct connection when a proxy fails.
  * The proxy's only way out is the WARP tunnel, so when WARP is down a
    request through it fails instead of leaving directly.
  * Before Real-Debrid is used, and again every WARP_CHECK_EVERY seconds,
    Cloudflare's trace page is asked through the proxy whether the
    request arrived through WARP (`warp=on`). A proxy that doesn't answer
    or isn't WARP pauses Real-Debrid for WARP_PAUSE seconds, and MEGA
    files come straight from MEGA meanwhile — MEGA, never Real-Debrid.

Should Real-Debrid refuse WARP's address too, the request is asked once
more with `remote=1`, which spends the account's *remote traffic* to
lift that protection; an account without any answers
"traffic_exhausted" (23).

A refusal that is about the account or the address rather than the file
(a bad token, the address, no traffic left, a locked account) pauses
Real-Debrid for PAUSE seconds, so a folder of 300 files asks once and
then goes straight to MEGA instead of being refused 300 times. Any other
failure (the file, Real-Debrid having a bad moment) only skips it for
that one file.

The token is sent to api.real-debrid.com only, and redirects are not
followed, so it can't be carried anywhere else. The link Real-Debrid
answers with is an ordinary download, fetched through
sniff.follow_public like any other — through the same proxy.
"""
import asyncio
import json
import logging
import time

import aiohttp

API = 'https://api.real-debrid.com/rest/1.0'

#: Seconds for one API request.
TIMEOUT = 30

#: Seconds Real-Debrid is left alone after it refused the account or
#: this server (see _ACCOUNT_CODES).
PAUSE = 15 * 60

#: The most read from an answer, which is a few hundred bytes.
MAX_ANSWER_BYTES = 1024 * 1024

#: Cloudflare's trace page. Among its `key=value` lines, `warp=on` (or
#: `plus`) says the request arrived through Cloudflare WARP.
WARP_TRACE = 'https://www.cloudflare.com/cdn-cgi/trace'

#: Seconds for the WARP check. A proxy whose tunnel is down holds the
#: connection open rather than refusing it, so this is what notices.
WARP_CHECK_TIMEOUT = 15

#: Seconds a passed WARP check is trusted before it is made again.
WARP_CHECK_EVERY = 5 * 60

#: Seconds Real-Debrid is left alone after the proxy failed the WARP check
#: or Real-Debrid couldn't be reached through it.
WARP_PAUSE = 5 * 60

#: Real-Debrid's error codes that are about the account or this server,
#: not the file — asking again for the next file would only be refused
#: the same way. What each means, in the sender's words.
_ACCOUNT_CODES = {
    8: "the API token was refused (wrong or expired)",
    9: "permission denied for this account",
    14: "the account is locked",
    15: "the account is not activated",
    20: "MEGA needs a premium account",
    22: "Real-Debrid doesn't accept downloads from this server's address",
    23: "the account has no remote traffic left",
    36: "the account reached its fair-usage limit",
}
#: Error codes about the file or the moment, worded for the log.
_FILE_CODES = {
    5: "slow down (too many requests)",
    16: "MEGA isn't supported right now",
    17: "MEGA is in maintenance at Real-Debrid",
    18: "the account's MEGA limit is reached",
    19: "MEGA is temporarily unavailable at Real-Debrid",
    21: "too many active downloads",
    24: "the file is unavailable",
    25: "the service is unavailable",
    28: "the file is not allowed",
    34: "too many requests",
    35: "the file was reported as infringing",
}
_IP_NOT_ALLOWED = 22
_NO_REMOTE_TRAFFIC = 23


class Refused(Exception):
    """Real-Debrid did not hand out a link. `code` is its numeric error
    code, when it gave one."""

    def __init__(self, reason, code=None):
        super().__init__(reason)
        self.code = code


class Unrestricted:
    """A file Real-Debrid will serve: its link, name and size (0 when
    Real-Debrid doesn't know it)."""
    __slots__ = ('url', 'filename', 'size')

    def __init__(self, url, filename, size):
        self.url, self.filename, self.size = url, filename, size


def build(token, proxy):
    """The RealDebrid for a bot's settings, or None — with the reason
    logged — when there is no token, or no WARP proxy to reach it
    through. A token alone never makes one: Real-Debrid is only ever asked
    through WARP."""
    if not token:
        return None
    if not proxy:
        logging.warning("real-debrid: REAL_DEBRID_API_KEY is set but "
                        "REAL_DEBRID_PROXY isn't — Real-Debrid stays off, "
                        "since it is only ever reached through Cloudflare "
                        "WARP; MEGA files come straight from MEGA")
        return None
    return RealDebrid(token, proxy)


def off_reason(token):
    """Why build() gave no RealDebrid, for a startup line."""
    return ("no Real-Debrid key" if not token else
            "Real-Debrid key set, but no WARP proxy (REAL_DEBRID_PROXY)")


class RealDebrid:
    """The account behind REAL_DEBRID_API_KEY, shared by every download
    of one bot, reached only through the WARP proxy at `proxy`."""

    def __init__(self, token, proxy, pause=PAUSE, warp_pause=WARP_PAUSE,
                 clock=time.monotonic):
        if not proxy:
            raise ValueError("Real-Debrid is only ever reached through the "
                             "WARP proxy")
        self._token = token
        self.proxy = proxy
        self._pause = pause
        self._warp_pause = warp_pause
        self._clock = clock
        self._paused_until = 0.0
        self._warp_until = 0.0     # when the last passed WARP check expires
        self.last_refusal = None   # why it is paused, for the startup line

    def paused(self):
        """Seconds left in a pause after a refusal, else 0."""
        return max(0.0, self._paused_until - self._clock())

    async def account(self, session):
        """The account's /user answer (its `type`, `expiration`, …),
        through WARP. Raises Refused. Being the startup check, a failure
        here pauses nothing: WARP may still be connecting."""
        await self._check_warp(session, pause=False)
        return await self._call(session, 'GET', '/user', pause=False)

    async def unrestrict(self, session, link):
        """The plain link Real-Debrid serves `link`'s file from, asked
        through WARP. Raises Refused, including while paused."""
        left = self.paused()
        if left:
            raise Refused(f"paused for {left / 60:.0f} more min — "
                          f"{self.last_refusal}")
        await self._check_warp(session)
        try:
            try:
                answer = await self._call(session, 'POST', '/unrestrict/link',
                                          {'link': link})
            except Refused as e:
                if e.code != _IP_NOT_ALLOWED:
                    raise
                answer = await self._call(session, 'POST', '/unrestrict/link',
                                          {'link': link, 'remote': '1'})
        except Refused as e:
            if e.code == _NO_REMOTE_TRAFFIC:
                e = Refused(f"{_ACCOUNT_CODES[_IP_NOT_ALLOWED]}, and "
                            f"{_ACCOUNT_CODES[_NO_REMOTE_TRAFFIC]}", e.code)
            if e.code in _ACCOUNT_CODES:
                self._pause_for(self._pause, str(e))
            raise e
        return _unrestricted(answer)

    def _pause_for(self, seconds, reason):
        """Leave Real-Debrid alone for `seconds`, saying why."""
        self._paused_until = self._clock() + seconds
        self.last_refusal = reason
        logging.warning("real-debrid: %s — MEGA files are downloaded "
                        "straight from MEGA for the next %.0f min",
                        reason, seconds / 60)

    def _warp_failed(self, reason, pause):
        """Refused for a proxy that isn't (or no longer is) a way through
        WARP; it is checked again before the next use."""
        self._warp_until = 0.0
        if pause:
            self._pause_for(self._warp_pause, reason)
        return Refused(reason)

    async def _check_warp(self, session, pause=True):
        """Make sure the proxy still leads out through Cloudflare WARP:
        Cloudflare's trace page, asked through it, has to say `warp=on`.
        A passed check holds for WARP_CHECK_EVERY seconds. Raises
        Refused."""
        if self._clock() < self._warp_until:
            return
        try:
            async with session.get(
                    WARP_TRACE, proxy=self.proxy, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(
                        total=WARP_CHECK_TIMEOUT)) as resp:
                body = bytearray()
                async for chunk in resp.content.iter_chunked(4096):
                    body += chunk
                    if len(body) > 64 * 1024:
                        break
                status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise self._warp_failed(
                f"the WARP proxy didn't get through to Cloudflare "
                f"({type(e).__name__})", pause) from None
        trace = dict(line.split('=', 1) for line in
                     bytes(body).decode('ascii', 'replace').splitlines()
                     if '=' in line)
        if status != 200 or trace.get('warp') not in ('on', 'plus'):
            raise self._warp_failed(
                "the proxy doesn't lead out through Cloudflare WARP "
                f"(HTTP {status}, warp={trace.get('warp', '?')})", pause)
        self._warp_until = self._clock() + WARP_CHECK_EVERY

    async def _call(self, session, method, path, data=None, pause=True):
        """One API request through the WARP proxy; the JSON answer, or
        Refused with Real-Debrid's reason."""
        send = session.get if method == 'GET' else session.post
        try:
            async with send(
                    f'{API}{path}', data=data,
                    headers={'Authorization': f'Bearer {self._token}'},
                    proxy=self.proxy, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as resp:
                body = bytearray()
                async for chunk in resp.content.iter_chunked(16 * 1024):
                    body += chunk
                    if len(body) > MAX_ANSWER_BYTES:
                        raise Refused("Real-Debrid answered far more than a "
                                      "link")
                status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            # Most likely WARP dropped since the last check: never retried
            # any other way.
            raise self._warp_failed(f"couldn't reach Real-Debrid through "
                                    f"WARP ({type(e).__name__})",
                                    pause) from None
        try:
            payload = json.loads(bytes(body))
        except ValueError:
            payload = None
        if status >= 400 or not isinstance(payload, dict):
            code = payload.get('error_code') if isinstance(payload, dict) \
                else None
            raise Refused(_reason(code, payload, status), code)
        return payload


def _reason(code, payload, status):
    """Real-Debrid's refusal, in words."""
    if code in _ACCOUNT_CODES:
        return _ACCOUNT_CODES[code]
    if code in _FILE_CODES:
        return f"Real-Debrid: {_FILE_CODES[code]}"
    error = payload.get('error') if isinstance(payload, dict) else None
    if isinstance(error, str) and error:
        return f"Real-Debrid answered {error!r} (HTTP {status})"
    return f"Real-Debrid answered HTTP {status}"


def _unrestricted(answer):
    """The Unrestricted in a /unrestrict/link answer."""
    url = answer.get('download')
    if not (isinstance(url, str) and url.startswith(('https://', 'http://'))):
        raise Refused("Real-Debrid answered without a download link")
    name = answer.get('filename')
    size = answer.get('filesize')
    return Unrestricted(url, name if isinstance(name, str) else '',
                        size if isinstance(size, int) and size > 0 else 0)
