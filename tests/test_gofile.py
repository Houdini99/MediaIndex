"""bots_common/gofile.py: a GoFile link is a folder, read through GoFile's API.

The bug this pins: yt-dlp 2026.12 dropped GoFile and answers every
`gofile.io` link with "This website is no longer supported since it has
been determined to be primarily used for piracy", so the bots stopped
downloading them. They now read the folder themselves, the way GoFile's
own page does: a guest account, then the folder's listing with that
account's token and the page's website token, then each file from its
store server with the token as a cookie.

The answers below are shaped like GoFile's (2026-12), with made-up codes
and ids. Every request is faked and so is DNS, so nothing here opens a
socket — and every hop is still put through require_public, because the
store server comes from an answer the bot can't vouch for.
"""
import asyncio
import hashlib
import json
import urllib.parse

import pytest

from bots_common import download, gofile, sniff, sources
from bots_common.parsing import ALLOWED_EXT
from test_download import FakeResponse, FakeSession

CODE = 'Xy7AbCd9'
LINK = f'https://gofile.io/d/{CODE}'
FOLDER_ID = '0b5e8c1d-2f3a-4b6c-8d7e-9f0a1b2c3d4e'
SUB_ID = '1c6f9d2e-3a4b-4c7d-9e8f-0a1b2c3d4e5f'
CLIP_ID = 'a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d'
PHOTO_ID = 'b2c3d4e5-f6a7-4b8c-9d0e-1f2a3b4c5d6e'
NOTES_ID = 'c3d4e5f6-a7b8-4c9d-8e0f-2a3b4c5d6e7f'
DEEP_ID = 'd4e5f6a7-b8c9-4d0e-9f1a-3b4c5d6e7f80'
TOKEN = 'GuestTokenAbCdEfGhIjKlMnOpQrStUv'
TOKEN2 = 'GuestTokenZyXwVuTsRqPoNmLkJiHgFe'
STORE = 'store-eu-par-3.gofile.io'
ACCOUNTS = 'https://api.gofile.io/accounts'


def run(coro):
    return asyncio.run(coro)


def answer(payload, status=200):
    return FakeResponse(status, chunks=[json.dumps(payload).encode()],
                        headers={'Content-Type': 'application/json'})


def page(html, status=200):
    return FakeResponse(status, chunks=[html.encode()],
                        headers={'Content-Type': 'text/html'})


def video(data=b'\x00\x00\x00\x18ftypmp42'):
    return FakeResponse(chunks=[data], headers={'Content-Type': 'video/mp4'})


def account(token=TOKEN):
    return answer({'status': 'ok', 'data': {
        'id': 'e5f6a7b8-c9d0-4e1f-8a2b-4c5d6e7f8091', 'rootFolder':
        'f6a7b8c9-d0e1-4f2a-9b3c-5d6e7f809102', 'tier': 'guest',
        'token': token}})


def entry(eid, name, size=1234, store=STORE, parent=FOLDER_ID):
    return {'canAccess': True, 'id': eid, 'parentFolder': parent,
            'type': 'file', 'name': name, 'createTime': 1765900000,
            'size': size, 'downloadCount': 3,
            'md5': '0123456789abcdef0123456789abcdef',
            'mimetype': 'application/octet-stream', 'servers': ['store3'],
            'serverSelected': 'store3',
            'link': f'https://{store}/download/web/{eid}/'
                    f'{urllib.parse.quote(name)}'}


def subfolder(fid=SUB_ID, name='extras'):
    return {'canAccess': True, 'id': fid, 'type': 'folder', 'name': name,
            'code': 'SubC0de1', 'parentFolder': FOLDER_ID,
            'childrenCount': 1}


def folder(*children, name=CODE, fid=FOLDER_ID, code=CODE, can_access=True):
    return answer({'status': 'ok', 'data': {
        'canAccess': can_access, 'id': fid, 'type': 'folder', 'name': name,
        'code': code, 'public': True, 'createTime': 1765900000,
        'childrenCount': len(children),
        'children': {c['id']: c for c in children}}})


def refusal(status, http=200):
    return answer({'status': status, 'data': {}}, status=http)


CLIP = entry(CLIP_ID, 'beach day.mp4', size=5000)
PHOTO = entry(PHOTO_ID, 'sunset.jpg')
NOTES = entry(NOTES_ID, 'notes.txt')
CLIP_LINK = f'{LINK}#{CLIP_ID}'
PHOTO_LINK = f'{LINK}#{PHOTO_ID}'

ADDRESSES = {'api.gofile.io': ['51.38.1.10'], STORE: ['51.38.1.20'],
             'files.example': ['93.184.216.34'], 'web': ['172.18.0.5']}


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    def getaddrinfo(host, port, **kw):
        return [(0, 0, 0, '', (address, port)) for address in ADDRESSES[host]]
    monkeypatch.setattr(sniff.socket, 'getaddrinfo', getaddrinfo)


@pytest.fixture(autouse=True)
def fresh_state():
    """The guest account and the listings live for the bot's lifetime."""
    gofile.forget()
    yield
    gofile.forget()


def listing_url(content_id):
    return (f'https://api.gofile.io/contents/{content_id}?contentFilter=&'
            f'page=1&pageSize=1000&sortField=name&sortDirection=1')


# ── Which links are GoFile's ──────────────────────────────────────────────
@pytest.mark.parametrize('url', [
    LINK, f'{LINK}/', f'http://GOFILE.IO/d/{CODE}',
    f'https://www.gofile.io/d/{CODE}', f'https://gofile.io/d/{FOLDER_ID}',
    f'{LINK}?ref=share', f'{LINK}#top',
])
def test_a_folder_link_is_one(url):
    assert gofile.is_link(url)
    assert not gofile.is_file_link(url)
    assert gofile.source_id(url) is None
    assert sources.source_id(url) is None


@pytest.mark.parametrize('url', [
    'https://gofile.io/', 'https://gofile.io/d/', 'https://gofile.io/myfiles',
    f'https://gofile.io/d/{CODE}/extra', f'https://notgofile.io/d/{CODE}',
    f'https://gofile.io.example/d/{CODE}', f'ftp://gofile.io/d/{CODE}',
    'https://filester.gg/d/Ab3dE7x', None, 'not a link',
])
def test_anything_else_is_not(url):
    assert not gofile.is_link(url)
    assert not gofile.is_file_link(url)


def test_a_file_in_a_folder_is_a_file_link_with_a_source_id():
    assert gofile.file_link(CODE, CLIP_ID) == CLIP_LINK
    assert gofile.is_link(CLIP_LINK) and gofile.is_file_link(CLIP_LINK)
    assert gofile.source_id(CLIP_LINK) == f'gofile:{CLIP_ID}'
    assert sources.source_id(CLIP_LINK) == f'gofile:{CLIP_ID}'


def test_the_website_token_is_the_pages_hash():
    """sha256 of User-Agent::language::token::four-hour window::salt."""
    now = 14400 * 122633 + 100                  # inside window 122633
    expected = hashlib.sha256(
        f'{gofile.USER_AGENT}::en-US::{TOKEN}::122633::12af056dacea0b'
        .encode()).hexdigest()
    assert gofile.website_token(TOKEN, now) == expected
    assert gofile.website_token(TOKEN, now + 14400) != expected


# ── Reading a folder ──────────────────────────────────────────────────────
def test_a_folder_is_read_into_its_media_files():
    session = FakeSession(post=[account()],
                          get=[folder(CLIP, NOTES, PHOTO)])

    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))

    assert album.files == [(CLIP_LINK, 'beach day.mp4'),
                           (PHOTO_LINK, 'sunset.jpg')]
    assert (album.total, album.unsupported, album.over_limit) == (3, 1, 0)
    assert album.noun == 'folder' and album.grouped
    assert album.title == '', "a folder named after its code has no title"
    assert album.reason is None
    assert album.note() == ("skipping 1 file in the folder that the index "
                            "doesn't take")


def test_the_api_is_asked_the_way_the_page_asks_it():
    session = FakeSession(post=[account()], get=[folder(CLIP)])

    run(gofile.read(session, LINK, ALLOWED_EXT, 20))

    assert [url for url, _ in session.posts] == [ACCOUNTS]
    assert session.gets == [listing_url(CODE)]
    headers = session.get_kwargs[0]['headers']
    assert headers['Authorization'] == f'Bearer {TOKEN}'
    assert headers['X-Website-Token'] == gofile.website_token(TOKEN)
    assert headers['X-BL'] == 'en-US'
    assert headers['User-Agent'] == gofile.USER_AGENT


def test_the_guest_account_is_made_once():
    session = FakeSession(post=[account()],
                          get=[folder(CLIP), folder(PHOTO, code='Other123',
                                                    name='Other123')])

    run(gofile.read(session, LINK, ALLOWED_EXT, 20))
    run(gofile.read(session, 'https://gofile.io/d/Other123', ALLOWED_EXT, 20))

    assert len(session.posts) == 1
    assert len(session.gets) == 2


def test_links_read_side_by_side_share_one_new_guest_account():
    """The links of one message are read in parallel; the first one
    asks for the account and the others wait for it."""
    session = FakeSession(post=[account()], get=[folder(CLIP), folder(CLIP)])

    async def both():
        return await asyncio.gather(
            gofile.read(session, LINK, ALLOWED_EXT, 20),
            gofile.read(session, 'https://gofile.io/d/Other123', ALLOWED_EXT,
                        20))

    albums = run(both())

    assert [len(a.files) for a in albums] == [1, 1]
    assert len(session.posts) == 1
    assert {kw['headers']['Authorization'] for kw in session.get_kwargs} == {
        f'Bearer {TOKEN}'}


def test_a_folder_of_one_file_is_not_grouped():
    """Most GoFile links are one video: it reports like a single file."""
    session = FakeSession(post=[account()], get=[folder(CLIP, NOTES)])

    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))

    assert album.files == [(CLIP_LINK, 'beach day.mp4')]
    assert not album.grouped


def test_a_named_folder_has_its_name_as_title():
    session = FakeSession(post=[account()],
                          get=[folder(CLIP, PHOTO, name='Holiday 2026')])
    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))
    assert album.title == 'Holiday 2026'


def test_sub_folders_are_read_after_the_folders_own_files():
    deep = entry(DEEP_ID, 'deep.webm', parent=SUB_ID)
    session = FakeSession(post=[account()], get=[
        folder(subfolder(), CLIP),
        folder(deep, fid=SUB_ID, code='SubC0de1', name='extras')])

    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))

    assert album.files == [(CLIP_LINK, 'beach day.mp4'),
                           (f'https://gofile.io/d/{SUB_ID}#{DEEP_ID}',
                            'deep.webm')]
    assert session.gets == [listing_url(CODE), listing_url(SUB_ID)]


def test_a_locked_sub_folder_is_left_out_not_the_whole_folder():
    session = FakeSession(post=[account()], get=[
        folder(subfolder(), CLIP),
        refusal('error-passwordRequired', http=401)])

    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))

    assert album.files == [(CLIP_LINK, 'beach day.mp4')]


def test_sub_folders_past_the_cap_are_not_read(monkeypatch):
    monkeypatch.setattr(gofile, 'MAX_FOLDERS', 1)
    session = FakeSession(post=[account()],
                          get=[folder(subfolder(), CLIP)])

    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))

    assert album.files == [(CLIP_LINK, 'beach day.mp4')]
    assert len(session.gets) == 1


def test_the_limit_caps_the_files_and_says_so():
    session = FakeSession(post=[account()], get=[folder(CLIP, PHOTO)])

    album = run(gofile.read(session, LINK, ALLOWED_EXT, 1))

    assert album.files == [(CLIP_LINK, 'beach day.mp4')]
    assert album.over_limit == 1
    assert 'taking the first 1 of the 2' in album.note()


def test_with_albums_off_a_folder_of_one_is_still_taken():
    session = FakeSession(post=[account()], get=[folder(CLIP, NOTES)])

    album = run(gofile.read(session, LINK, ALLOWED_EXT, 0))

    assert album.files == [(CLIP_LINK, 'beach day.mp4')]
    assert not album.grouped


def test_with_albums_off_a_folder_of_several_is_refused():
    session = FakeSession(post=[account()],
                          get=[folder(subfolder(), CLIP, PHOTO)])

    album = run(gofile.read(session, LINK, ALLOWED_EXT, 0))

    assert album.files == []
    assert album.reason == ('that GoFile folder holds 2 images and videos, '
                            'and folders are turned off on this bot')
    assert len(session.gets) == 1, "sub-folders aren't read with albums off"


@pytest.mark.parametrize('children, reason', [
    ((NOTES,), "that GoFile folder has no images or videos the index takes"),
    ((), "that GoFile folder is empty"),
])
def test_a_folder_with_nothing_to_take_says_so(children, reason):
    session = FakeSession(post=[account()], get=[folder(*children)])
    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))
    assert album.files == [] and album.reason == reason


def test_a_link_to_one_file_of_a_folder_is_that_file():
    session = FakeSession(post=[account()], get=[folder(CLIP, PHOTO)])

    album = run(gofile.read(session, PHOTO_LINK, ALLOWED_EXT, 20))

    assert album.files == [(PHOTO_LINK, 'sunset.jpg')]
    assert album.noun == 'file' and not album.grouped


# ── What GoFile says no with ──────────────────────────────────────────────
@pytest.mark.parametrize('get, reason', [
    (refusal('error-notFound', http=404),
     "that GoFile folder doesn't exist any more"),
    (refusal('error-passwordRequired', http=401),
     "that GoFile folder is password-protected"),
    (folder(CLIP, can_access=False),
     "that GoFile folder is password-protected or private"),
    (refusal('error-rateLimit', http=429),
     "GoFile is limiting how often I can ask right now — try again in a "
     "while"),
    (page('<html>busy</html>', status=503), "GoFile answered HTTP 503"),
    (page('<html>Just a moment…</html>'),
     "GoFile's API did not answer with JSON — the site may have changed"),
])
def test_a_refusal_is_said_with_its_reason(get, reason):
    session = FakeSession(post=[account()], get=[get])
    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))
    assert album.files == [] and album.reason == reason
    assert album.note() == reason


def test_an_unknown_refusal_is_asked_again_with_a_new_guest_account():
    """An expired token, or a website token GoFile stopped taking, looks
    like this; a brand-new account is worth one more try."""
    session = FakeSession(post=[account(), account(TOKEN2)],
                          get=[refusal('error-notPremium', http=401),
                               folder(CLIP)])

    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))

    assert album.files == [(CLIP_LINK, 'beach day.mp4')]
    assert len(session.posts) == 2
    assert session.get_kwargs[1]['headers']['Authorization'] == \
        f'Bearer {TOKEN2}'


def test_a_second_unknown_refusal_says_the_site_may_have_changed():
    session = FakeSession(post=[account(), account(TOKEN2)],
                          get=[refusal('error-notPremium', http=401),
                               refusal('error-notPremium', http=401)])

    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))

    assert album.reason == ("GoFile won't list that folder for me "
                            "(error-notPremium) — the site may have changed")


def test_a_guest_account_without_a_token_is_unreadable():
    session = FakeSession(post=[answer({'status': 'ok', 'data': {}})])
    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))
    assert 'came without a token' in album.reason
    assert session.gets == []


def test_an_api_address_inside_the_stack_is_never_asked(monkeypatch):
    monkeypatch.setitem(ADDRESSES, 'api.gofile.io', ['172.18.0.5'])
    session = FakeSession()
    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))
    assert 'not a public address' in album.reason
    assert session.posts == [] and session.gets == []


def test_an_oversized_answer_is_not_read_to_the_end(monkeypatch):
    monkeypatch.setattr(gofile, 'MAX_ANSWER_BYTES', 100)
    session = FakeSession(post=[account()],
                          get=[FakeResponse(chunks=[b'x' * 60] * 50)])
    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))
    assert 'far more than a folder listing' in album.reason


# ── Downloading a file, as download.fetch takes it ────────────────────────
def test_a_file_is_fetched_from_its_store_server_with_the_cookie(tmp_path):
    """Read at message time, fetched later: the listing is reused, and
    the store server gets the same guest token as a cookie."""
    session = FakeSession(post=[account()], get=[folder(CLIP, PHOTO),
                                                 video()])
    album = run(gofile.read(session, LINK, ALLOWED_EXT, 20))
    dst = tmp_path / 'clip.mp4'

    run(download.fetch(session, album.files[0][0], str(dst), 'clip'))

    assert dst.read_bytes() == b'\x00\x00\x00\x18ftypmp42'
    assert session.gets[-1] == (f'https://{STORE}/download/web/{CLIP_ID}/'
                                f'beach%20day.mp4')
    headers = session.get_kwargs[-1]['headers']
    assert headers['Cookie'] == f'accountToken={TOKEN}'
    assert headers['User-Agent'] == gofile.USER_AGENT
    assert len(session.gets) == 2, "the listing was reused"


def test_a_parked_link_is_looked_up_again(tmp_path):
    """A Telegram link waiting for tags, or a retry after a restart:
    nothing of the first read is left, so it is all asked again."""
    session = FakeSession(post=[account()], get=[folder(CLIP), video()])
    dst = tmp_path / 'clip.mp4'

    run(download.fetch(session, CLIP_LINK, str(dst), 'clip'))

    assert session.gets[0] == listing_url(CODE)
    assert dst.exists()


def test_a_store_server_that_turns_the_token_down_gets_a_new_one(tmp_path):
    session = FakeSession(
        post=[account(), account(TOKEN2)],
        get=[folder(CLIP), page('<html>no</html>', status=403),
             folder(CLIP), video()])
    dst = tmp_path / 'clip.mp4'

    run(download.fetch(session, CLIP_LINK, str(dst), 'clip'))

    assert dst.exists()
    assert session.get_kwargs[-1]['headers']['Cookie'] == \
        f'accountToken={TOKEN2}'


def test_a_store_server_that_still_says_no_is_an_http_error(tmp_path):
    session = FakeSession(
        post=[account(), account(TOKEN2)],
        get=[folder(CLIP), page('<html>no</html>', status=403),
             folder(CLIP), page('<html>no</html>', status=403)])

    with pytest.raises(sniff.aiohttp.ClientResponseError) as exc:
        run(download.fetch(session, CLIP_LINK, str(tmp_path / 'x'), 'clip'))

    assert exc.value.status == 403


def test_a_file_gone_from_its_folder_is_not_a_file(tmp_path):
    """A cached listing without it is asked for again before it is
    called gone."""
    session = FakeSession(post=[account()], get=[folder(PHOTO),
                                                 folder(PHOTO)])

    with pytest.raises(download.NotAFile,
                       match='no longer in the GoFile folder'):
        run(download.fetch(session, CLIP_LINK, str(tmp_path / 'x'), 'clip'))

    assert len(session.gets) == 2


def test_a_folder_gone_is_not_a_file(tmp_path):
    session = FakeSession(post=[account()],
                          get=[refusal('error-notFound', http=404)])
    with pytest.raises(download.NotAFile, match="doesn't exist any more"):
        run(download.fetch(session, CLIP_LINK, str(tmp_path / 'x'), 'clip'))


def test_gofiles_rate_limit_is_try_again_later(tmp_path):
    session = FakeSession(post=[account()],
                          get=[refusal('error-rateLimit', http=429)])
    with pytest.raises(download.TryLater, match='try again in a while'):
        run(download.fetch(session, CLIP_LINK, str(tmp_path / 'x'), 'clip'))


def test_a_file_over_the_cap_is_refused_before_a_byte(tmp_path):
    session = FakeSession(post=[account()], get=[folder(CLIP)])

    with pytest.raises(download.TooLarge) as exc:
        run(download.fetch(session, CLIP_LINK, str(tmp_path / 'x'), 'clip',
                           max_bytes=4000))

    assert exc.value.size == 5000
    assert len(session.gets) == 1, "the store server is never asked"


def test_a_web_page_from_the_store_is_not_a_file(tmp_path):
    session = FakeSession(post=[account()],
                          get=[folder(CLIP), page('<html>login</html>')])
    with pytest.raises(download.NotAFile, match='web page'):
        run(download.fetch(session, CLIP_LINK, str(tmp_path / 'x'), 'clip'))


def test_a_store_server_inside_the_stack_is_never_fetched(tmp_path,
                                                         monkeypatch):
    monkeypatch.setitem(ADDRESSES, STORE, ['172.18.0.5'])
    session = FakeSession(post=[account()], get=[folder(CLIP)])
    with pytest.raises(sniff.Blocked):
        run(download.fetch(session, CLIP_LINK, str(tmp_path / 'x'), 'clip'))
    assert len(session.gets) == 1


def test_the_token_goes_to_gofiles_own_servers_only(tmp_path):
    elsewhere = entry(CLIP_ID, 'beach day.mp4', store='files.example')
    session = FakeSession(post=[account()], get=[folder(elsewhere), video()])

    run(download.fetch(session, CLIP_LINK, str(tmp_path / 'x'), 'clip'))

    assert 'Cookie' not in session.get_kwargs[-1]['headers']


def test_a_file_without_a_download_link_is_not_a_file(tmp_path):
    hidden = dict(CLIP, link=None)
    session = FakeSession(post=[account()], get=[folder(hidden)])
    with pytest.raises(download.NotAFile, match="didn't hand out"):
        run(download.fetch(session, CLIP_LINK, str(tmp_path / 'x'), 'clip'))


# ── The shared reader ─────────────────────────────────────────────────────
def test_the_shared_reader_reads_gofile_links_even_with_albums_off():
    session = FakeSession(post=[account()], get=[folder(CLIP)])
    d = download.Downloader()
    d._session = session
    other = 'https://example.com/page'

    found = run(d.read_albums([other, LINK], ALLOWED_EXT, 0))

    assert list(found) == [LINK]
    assert found[LINK].files == [(CLIP_LINK, 'beach day.mp4')]


def test_the_shared_reader_reads_at_most_its_share_per_message(monkeypatch):
    monkeypatch.setattr(gofile, 'MAX_PER_MESSAGE', 1)
    session = FakeSession(post=[account()], get=[folder(CLIP)])
    d = download.Downloader()
    d._session = session

    found = run(d.read_albums([LINK, 'https://gofile.io/d/Other123'],
                              ALLOWED_EXT, 20))

    assert list(found) == [LINK]
