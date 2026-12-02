"""bots_common/filester.py: a Filester link is a page, so its file is asked for.

The bug this pins: `https://filester.gg/d/<slug>` names no file and no
yt-dlp extractor claims it, so the Discord bot answered "Unsupported URL".
The file is on Filester's CDN behind a half-hour token, and the way to it
is the one the page's Download button takes: Filester's API, asked with
the link's slug, names the CDN host, the file and a token.

The API answers below are cut down from the real ones (2026-12). Every
request is faked and so is DNS, so nothing here opens a socket — and every
hop is still put through require_public, because the CDN host comes from
an answer the bot can't vouch for.
"""
import asyncio
import json
import urllib.parse

import pytest

from bots_common import download, filester, sniff
from bots_common.parsing import ALLOWED_EXT
from test_download import FakeResponse, FakeSession

LINK = 'https://filester.gg/d/Ab3dE7x'
API = 'https://filester.gg/v2/api/public/download'
CDN = 'https://fsc1.cdn.cr'
TOKEN = '0123456789abcdef0123456789abcdef'

API_ANSWER = {'expires_in': 1800,
              'file': '0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e.mov',
              'name': 'holiday clip.mov', 'server': CDN, 'success': True,
              'token': TOKEN}
FILE_URL = (f'{CDN}/v2/0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e.mov?'
            + urllib.parse.urlencode({'token': TOKEN, 'download': 'true',
                                      'n': 'holiday clip.mov'}))
NOT_FOUND = {'success': False, 'error': 'E2001', 'message': 'File not found'}


def run(coro):
    return asyncio.run(coro)


def answer(payload, status=200):
    return FakeResponse(status, chunks=[json.dumps(payload).encode()],
                        headers={'Content-Type': 'application/json'})


def page(html, status=200):
    return FakeResponse(status, chunks=[html.encode()],
                        headers={'Content-Type': 'text/html'})


def video(data=b'\x00\x00\x00\x14ftypqt  '):
    return FakeResponse(chunks=[data],
                        headers={'Content-Type': 'video/quicktime'})


ADDRESSES = {'filester.gg': ['185.178.208.1'],
             'filester.me': ['185.178.208.2'],
             'www.filester.gg': ['185.178.208.1'],
             'fsc1.cdn.cr': ['95.216.1.9'], 'web': ['172.18.0.5'],
             'files.example': ['93.184.216.34']}


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    def getaddrinfo(host, port, **kw):
        return [(0, 0, 0, '', (address, port)) for address in ADDRESSES[host]]
    monkeypatch.setattr(sniff.socket, 'getaddrinfo', getaddrinfo)


# ── Which links are Filester files ────────────────────────────────────────
@pytest.mark.parametrize('url', [
    LINK,
    'https://filester.me/d/Ab3dE7x',
    'https://www.filester.gg/d/Ab3dE7x/',
    'http://FILESTER.GG/d/Ab3dE7x',
    'https://filester.gg/d/Ab3dE7x?ref=share',
])
def test_a_link_to_one_file_on_either_domain_is_one(url):
    assert filester.is_file_link(url)


@pytest.mark.parametrize('url', [
    'https://filester.gg/f/Ab3dE7x',          # a folder: many files
    'https://filester.gg/',
    'https://filester.gg/d/',
    'https://filester.gg/d/Ab3dE7x/extra',
    'https://filester.gg.evil.example/d/Ab3dE7x',
    'https://notfilester.gg/d/Ab3dE7x',
    'https://filester.net/d/Ab3dE7x',
    'ftp://filester.gg/d/Ab3dE7x',
    'https://cdn.filester.me/d/Ab3dE7x',
])
def test_anything_else_is_not(url):
    assert not filester.is_file_link(url)


# ── Reading the API's answer ──────────────────────────────────────────────
def test_the_answer_becomes_the_download_buttons_link():
    assert filester.api_file(API_ANSWER) == (FILE_URL, 'holiday clip.mov')


def test_a_name_with_a_path_in_it_keeps_only_its_last_part():
    payload = dict(API_ANSWER, name='../../etc\\cron.d/clip.mov')
    assert filester.api_file(payload)[1] == 'clip.mov'


def test_an_answer_without_a_name_is_named_by_its_file():
    payload = {k: v for k, v in API_ANSWER.items() if k != 'name'}
    assert filester.api_file(payload)[1] == API_ANSWER['file']


def test_a_refusal_says_filesters_own_reason():
    with pytest.raises(filester.Unreadable,
                       match='^Filester says: File not found$'):
        filester.api_file(NOT_FOUND)


@pytest.mark.parametrize('payload', [
    None, [], {}, dict(API_ANSWER, server='http://fsc1.cdn.cr'),
    dict(API_ANSWER, token=''), dict(API_ANSWER, file='/'),
    {k: v for k, v in API_ANSWER.items() if k != 'server'},
])
def test_an_answer_without_a_file_is_refused(payload):
    with pytest.raises(filester.Unreadable, match='download API'):
        filester.api_file(payload)


# ── The whole walk, as download.fetch takes it ────────────────────────────
def test_a_filester_link_is_fetched_as_its_tokened_file(tmp_path):
    """The API, then the file — never the page written to disk under the
    video's name."""
    dst = tmp_path / 'out.mov'
    session = FakeSession(get=[video(b'movie')], post=[answer(API_ANSWER)])

    run(download.fetch(session, LINK, str(dst), 'holiday clip.mov'))

    assert dst.read_bytes() == b'movie'
    assert session.posts == [(API, session.posts[0][1])]
    assert session.posts[0][1]['json'] == {'file_slug': 'Ab3dE7x'}
    assert session.gets == [FILE_URL]
    assert all(kw['allow_redirects'] is False for kw in session.get_kwargs)


def test_the_api_is_asked_on_the_links_own_domain(tmp_path):
    session = FakeSession(get=[video()], post=[answer(API_ANSWER)])

    run(download.fetch(session, 'http://filester.me/d/Ab3dE7x/',
                       str(tmp_path / 'out.mov'), 'clip.mov'))

    assert session.posts[0][0] == 'https://filester.me/v2/api/public/download'


def test_a_file_filester_no_longer_has_is_not_a_file(tmp_path):
    """Filester answers 404 with its reason as JSON: a settled answer for
    the sender, not an HTTP error to retry."""
    dst = tmp_path / 'out.mov'
    session = FakeSession(post=[answer(NOT_FOUND, status=404)])

    with pytest.raises(download.NotAFile, match='File not found'):
        run(download.fetch(session, LINK, str(dst), 'clip.mov'))

    assert session.gets == []
    assert not dst.exists()


def test_a_cdn_host_inside_the_stack_is_never_fetched(tmp_path):
    """The CDN host comes from the API's answer, so it is vetted too."""
    session = FakeSession(
        post=[answer(dict(API_ANSWER, server='https://web'))])

    with pytest.raises(sniff.Blocked):
        run(download.fetch(session, LINK, str(tmp_path / 'x'), 'clip.mov'))

    assert session.gets == []


def test_an_api_that_does_not_answer_json_is_not_a_file(tmp_path):
    session = FakeSession(post=[page('<html>Checking your browser…</html>')])

    with pytest.raises(download.NotAFile, match='did not answer with JSON'):
        run(download.fetch(session, LINK, str(tmp_path / 'x'), 'clip.mov'))


@pytest.mark.parametrize('status', [403, 503, 429])
def test_an_error_page_from_filester_is_an_http_error_like_any_other(
        tmp_path, status):
    """A 5xx or 429 is the site having a bad moment, which the Discord bot
    retries; a 4xx with no reason of Filester's is a plain HTTP error."""
    session = FakeSession(post=[page('<html>error</html>', status=status)])

    with pytest.raises(sniff.aiohttp.ClientResponseError) as exc:
        run(download.fetch(session, LINK, str(tmp_path / 'x'), 'clip.mov'))

    assert exc.value.status == status


def test_an_oversized_answer_is_not_read_to_the_end(tmp_path, monkeypatch):
    monkeypatch.setattr(filester, 'MAX_ANSWER_BYTES', 100)
    session = FakeSession(post=[FakeResponse(chunks=[b'x' * 60] * 50)])

    with pytest.raises(download.NotAFile, match='far more'):
        run(download.fetch(session, LINK, str(tmp_path / 'x'), 'clip.mov'))


# ── Naming the link at message time ───────────────────────────────────────
def test_a_link_is_named_by_the_api_and_kept_as_the_link():
    """The token in the answer is not kept: a parked or retried link would
    outlive it. download.fetch asks again when it actually downloads."""
    session = FakeSession(post=[answer(API_ANSWER)])

    assert run(filester.sniff_link(session, LINK, ALLOWED_EXT)) == (
        LINK, 'holiday clip.mov')
    assert session.gets == []


def test_a_filester_file_the_index_does_not_take_is_not_named():
    session = FakeSession(post=[answer(dict(API_ANSWER, name='notes.zip'))])
    assert run(filester.sniff_link(session, LINK, ALLOWED_EXT)) is None


@pytest.mark.parametrize('post', [
    answer(NOT_FOUND, status=404),
    page('', status=503),
    page('<html>not json</html>'),
    asyncio.TimeoutError(),
    sniff.aiohttp.ClientError(),
])
def test_a_failed_lookup_is_just_not_media(post):
    """Never raises — the bot's other paths still get their turn."""
    class Raising(FakeSession):
        def post(self, url, **kw):
            if isinstance(post, BaseException):
                raise post
            return super().post(url, **kw)
    session = Raising(post=[post])
    assert run(filester.sniff_link(session, LINK, ALLOWED_EXT)) is None


def test_the_shared_sniff_asks_filester_its_own_way_and_keeps_the_order():
    """One HEAD for an ordinary link, the API for a Filester one, the
    answers in the order the links were sent."""
    bare = 'https://files.example/ab/cd/abcdef0123456789abcdef0123456789'

    class Session(FakeSession):
        def head(self, url, **kw):
            self.heads = getattr(self, 'heads', []) + [url]
            return FakeResponse(headers={'Content-Type': 'video/mp4'})
    session = Session(post=[answer(API_ANSWER)])
    d = download.Downloader()
    d._session = session

    found = run(d.sniff_links([LINK, bare], ALLOWED_EXT))

    assert list(found) == [LINK, bare]
    assert found[LINK] == (LINK, 'holiday clip.mov')
    assert session.heads == [bare]
