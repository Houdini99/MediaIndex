"""bots_common/realdebrid.py: MEGA files through a Real-Debrid account.

What these pin, from how Real-Debrid really answered from this server
(2026-12): `/unrestrict/link` refused the server's own address
("ip_not_allowed", 22), the same with `remote=1` answered
"traffic_exhausted" (23) for an account without remote traffic, and
through Cloudflare WARP it answered with the file. So:

  * every request goes through the WARP proxy, and only after Cloudflare
    confirmed (through that proxy) that it leads out through WARP; a
    proxy that doesn't, or doesn't answer, pauses Real-Debrid, and there
    is no Real-Debrid at all without a proxy;
  * a refusal for the address is asked once more with `remote=1`;
  * a refusal about the account or the server pauses Real-Debrid, so a
    folder of hundreds of files is refused once, not once a file;
  * a refusal about one file (or Real-Debrid being down) only skips it
    for that file;
  * the token goes to Real-Debrid's API and is never carried along a
    redirect.
"""
import asyncio
import json

import aiohttp
import pytest

from bots_common import realdebrid
from test_download import FakeResponse, FakeSession

LINK = 'https://mega.nz/file/AbCd1234#' + 'A' * 43
DOWNLOAD = 'https://rd1.download.real-debrid.com/d/TESTID/clip.mp4'
PROXY = 'http://warp:8080'
TRACE = realdebrid.WARP_TRACE
USER = 'https://api.real-debrid.com/rest/1.0/user'


def run(coro):
    return asyncio.run(coro)


def answer(payload, status=200):
    return FakeResponse(status=status, chunks=[json.dumps(payload).encode()])


def refusal(code, error='some_error', status=403):
    return answer({'error': error, 'error_code': code}, status)


def trace(warp='on', status=200):
    """Cloudflare's trace page, as it reads through the proxy."""
    return FakeResponse(status=status, chunks=[
        f'fl=1f2\nh=www.cloudflare.com\nip=2a09:bac5::1\nloc=DE\n'
        f'warp={warp}\n'.encode()])


def through_warp(post=(), get=()):
    """A session whose first GET is the WARP check, passed."""
    return FakeSession(post=post, get=[trace(), *get])


OK = {'id': 'TESTID', 'filename': 'clip.mp4', 'filesize': 1234,
      'link': LINK, 'host': 'mega.nz', 'download': DOWNLOAD}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


def account(clock, token='tok3n'):
    return realdebrid.RealDebrid(token, PROXY, pause=900, warp_pause=300,
                                 clock=clock)


def every_request(session):
    """(url, kwargs) of every request a FakeSession saw."""
    return [*zip(session.gets, session.get_kwargs), *session.posts]


def test_a_link_comes_back_as_real_debrids_download(clock):
    session = through_warp(post=[answer(OK)])

    found = run(account(clock).unrestrict(session, LINK))

    assert (found.url, found.filename, found.size) == (DOWNLOAD, 'clip.mp4',
                                                       1234)
    url, kw = session.posts[0]
    assert url == 'https://api.real-debrid.com/rest/1.0/unrestrict/link'
    assert kw['data'] == {'link': LINK}
    assert kw['headers'] == {'Authorization': 'Bearer tok3n'}
    assert kw['allow_redirects'] is False


# ── Only ever through Cloudflare WARP ─────────────────────────────────────
def test_warp_is_checked_and_every_request_goes_through_the_proxy(clock):
    session = through_warp(post=[refusal(22, 'ip_not_allowed'), answer(OK)])
    rd = account(clock)
    run(rd.unrestrict(session, LINK))
    run(rd.account(FakeSession(get=[answer({'type': 'premium'})])))

    assert session.gets == [TRACE]
    assert len(every_request(session)) == 3
    assert all(kw.get('proxy') == PROXY for _, kw in every_request(session))


def test_there_is_no_real_debrid_without_a_proxy(caplog):
    assert realdebrid.build('', PROXY) is None
    assert realdebrid.build('tok3n', '') is None
    assert "Real-Debrid stays off" in caplog.text
    with pytest.raises(ValueError):
        realdebrid.RealDebrid('tok3n', '')
    rd = realdebrid.build('tok3n', PROXY)
    assert rd.proxy == PROXY
    assert realdebrid.off_reason('') == "no Real-Debrid key"
    assert 'no WARP proxy' in realdebrid.off_reason('tok3n')


@pytest.mark.parametrize('response, says', [
    (trace('off'), r"doesn't lead out through Cloudflare WARP .*warp=off"),
    (trace(status=502), r"doesn't lead out .*HTTP 502"),
    (FakeResponse(chunks=[b'<html>a proxy of its own</html>']),
     r"doesn't lead out .*warp=\?"),
])
def test_a_proxy_that_is_not_warp_pauses_real_debrid(clock, response, says):
    session = FakeSession(get=[response])
    rd = account(clock)

    with pytest.raises(realdebrid.Refused, match=says):
        run(rd.unrestrict(session, LINK))

    assert session.posts == []          # Real-Debrid was never asked
    assert rd.paused() == 300
    with pytest.raises(realdebrid.Refused, match='paused for 5 more min'):
        run(rd.unrestrict(session, LINK))
    assert session.gets == [TRACE]


def test_warp_plus_is_warp_too(clock):
    session = FakeSession(get=[trace('plus')], post=[answer(OK)])
    assert run(account(clock).unrestrict(session, LINK)).url == DOWNLOAD


def test_a_proxy_that_does_not_answer_pauses_real_debrid(clock):
    class Down(FakeSession):
        def get(self, url, **kw):
            self.gets.append(url)
            self.get_kwargs.append(kw)
            raise asyncio.TimeoutError()
    session = Down()
    rd = account(clock)
    with pytest.raises(realdebrid.Refused, match="didn't get through"):
        run(rd.unrestrict(session, LINK))
    assert session.posts == [] and rd.paused() == 300


def test_a_passed_warp_check_holds_for_a_while(clock):
    rd = account(clock)
    session = through_warp(post=[answer(OK), answer(OK)])
    run(rd.unrestrict(session, LINK))
    clock.now += realdebrid.WARP_CHECK_EVERY - 1
    run(rd.unrestrict(session, LINK))
    assert session.gets == [TRACE]

    clock.now += 2
    session = through_warp(post=[answer(OK)])
    run(rd.unrestrict(session, LINK))
    assert session.gets == [TRACE]       # asked again


def test_the_startup_check_pauses_nothing(clock):
    """WARP may still be connecting when a bot starts."""
    rd = account(clock)
    with pytest.raises(realdebrid.Refused):
        run(rd.account(FakeSession(get=[trace('off')])))
    assert rd.paused() == 0


def test_a_refused_address_is_asked_again_with_remote_traffic(clock):
    session = through_warp(post=[refusal(22, 'ip_not_allowed'), answer(OK)])
    rd = account(clock)
    assert run(rd.unrestrict(session, LINK)).url == DOWNLOAD
    assert [kw['data'] for _, kw in session.posts] == [
        {'link': LINK}, {'link': LINK, 'remote': '1'}]
    assert rd.paused() == 0


def test_no_remote_traffic_either_pauses_real_debrid(clock):
    session = through_warp(post=[refusal(22, 'ip_not_allowed'),
                                 refusal(23, 'traffic_exhausted')])
    rd = account(clock)

    with pytest.raises(realdebrid.Refused) as e:
        run(rd.unrestrict(session, LINK))

    assert e.value.code == 23
    assert str(e.value) == ("Real-Debrid doesn't accept downloads from this "
                            "server's address, and the account has no remote "
                            "traffic left")
    assert rd.paused() == 900
    # The next file is not even asked about…
    with pytest.raises(realdebrid.Refused, match='paused for 15 more min'):
        run(rd.unrestrict(session, LINK))
    assert len(session.posts) == 2
    # …until the pause is over.
    clock.now += 901
    session = through_warp(post=[answer(OK)])
    assert run(rd.unrestrict(session, LINK)).url == DOWNLOAD


@pytest.mark.parametrize('code, says', [
    (8, 'token was refused'),
    (14, 'account is locked'),
    (36, 'fair-usage'),
])
def test_account_refusals_pause_it(clock, code, says):
    rd = account(clock)
    with pytest.raises(realdebrid.Refused, match=says):
        run(rd.unrestrict(through_warp(post=[refusal(code)]), LINK))
    assert rd.paused() and says in rd.last_refusal


@pytest.mark.parametrize('response, says', [
    (refusal(24, 'unavailable_file', 503), 'file is unavailable'),
    (refusal(19, 'hoster_unavailable', 503), 'temporarily unavailable'),
    (refusal(99, 'brand_new_error'), "'brand_new_error'"),
    (answer({}, 503), 'HTTP 503'),
    (FakeResponse(status=200, chunks=[b'<html>']), 'HTTP 200'),
    (answer({'id': 'x'}), 'without a download link'),
    (answer({'download': 'ftp://x'}), 'without a download link'),
])
def test_a_refusal_about_the_file_only_skips_this_file(clock, response, says):
    rd = account(clock)
    with pytest.raises(realdebrid.Refused, match=says):
        run(rd.unrestrict(through_warp(post=[response]), LINK))
    assert rd.paused() == 0


def test_an_unreachable_real_debrid_is_a_refusal_not_a_crash(clock):
    """WARP dropped after its check: Real-Debrid is left alone for a while
    and WARP is checked again before it is next asked — never retried any
    other way."""
    class Down(FakeSession):
        def post(self, url, **kw):
            self.posts.append((url, kw))
            raise aiohttp.ClientError()
    rd = account(clock)
    session = Down(get=[trace()])
    with pytest.raises(realdebrid.Refused, match="couldn't reach .* WARP"):
        run(rd.unrestrict(session, LINK))
    assert rd.paused() == 300 and len(session.posts) == 1

    clock.now += 301
    session = through_warp(post=[answer(OK)])
    assert run(rd.unrestrict(session, LINK)).url == DOWNLOAD
    assert session.gets == [TRACE]


def test_the_account_is_read_for_the_startup_line(clock):
    session = through_warp(get=[answer({
        'type': 'premium', 'expiration': '2027-01-01T00:00:00Z'})])
    user = run(account(clock).account(session))
    assert user['type'] == 'premium'
    assert session.gets == [TRACE, USER]
    assert session.get_kwargs[1]['headers'] == {
        'Authorization': 'Bearer tok3n'}
    assert 'headers' not in session.get_kwargs[0]   # no token to Cloudflare
