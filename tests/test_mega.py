"""bots_common/mega.py: MEGA files and folders, opened with the link's key.

A MEGA link is a page that names an encrypted file or folder; the key
after its `#` decrypts both the names and the bytes. The bots read a link
through MEGA's own API, walk a folder's sub-folders, and download each
file through Real-Debrid when they can, else straight from MEGA,
decrypting (AES-CTR) and checking it (MEGA's chunk MAC) on the way.

Nothing here talks to MEGA. The "MEGA" these tests talk to is built
below: files encrypted the way MEGA encrypts them, with handles and keys
made up for the test, and a reference MAC written as plainly as possible
(whole file in memory) — the same arithmetic the bots' streaming
Decryptor was checked against on real MEGA files. Every request is faked
and so is DNS, so nothing opens a socket; every hop still goes through
require_public.
"""
import asyncio
import base64
import json
import os
import struct

import aiohttp
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from bots_common import download, mega, realdebrid, sniff
from bots_common.parsing import ALLOWED_EXT
from test_download import FakeContent, FakeResponse, FakeSession

API_HOST = 'g.api.mega.co.nz'
CDN = 'https://gfs100n1.userstorage.mega.co.nz/dl/test-file'
RD_LINK = 'https://rd1.download.real-debrid.com/d/TESTID/clip.mp4'
RD_MOVED = 'https://rd2.download.real-debrid.com/d/TESTID/clip.mp4'
PROXY = 'http://warp:8080'

ADDRESSES = {API_HOST: ['66.203.125.11'],
             'gfs100n1.userstorage.mega.co.nz': ['66.203.124.20'],
             'rd1.download.real-debrid.com': ['45.86.211.10'],
             'rd2.download.real-debrid.com': ['45.86.211.11'],
             'web': ['172.18.0.5']}


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    def getaddrinfo(host, port, **kw):
        return [(0, 0, 0, '', (address, port)) for address in ADDRESSES[host]]
    monkeypatch.setattr(sniff.socket, 'getaddrinfo', getaddrinfo)


# ── A MEGA of our own ─────────────────────────────────────────────────────
def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def _aes(key, mode):
    return Cipher(algorithms.AES(key), mode)


def attributes(key16, attrs):
    data = b'MEGA' + json.dumps(attrs).encode()
    data += bytes(-len(data) % 16)
    enc = _aes(key16, modes.CBC(bytes(16))).encryptor()
    return b64(enc.update(data) + enc.finalize())


def reference_mac(aes_key, nonce, plain):
    """MEGA's MAC of a whole file, the plain way: per-chunk CBC-MACs
    (128 KiB growing to 1 MiB), CBC-MACed together, folded to 8 bytes."""
    bounds, pos, size = [], 0, 0x20000
    while pos < len(plain):
        bounds.append((pos, min(pos + size, len(plain))))
        pos += size
        size = min(size + 0x20000, 0x100000)
    meta = bytes(16)
    for start, end in bounds:
        chunk = plain[start:end]
        chunk += bytes(-len(chunk) % 16)
        enc = _aes(aes_key, modes.CBC(nonce * 2)).encryptor()
        last = (enc.update(chunk) + enc.finalize())[-16:]
        ecb = _aes(aes_key, modes.ECB()).encryptor()
        meta = ecb.update(bytes(a ^ b for a, b in zip(meta, last)))
    m = struct.unpack('>4I', meta)
    return struct.pack('>2I', m[0] ^ m[1], m[2] ^ m[3])


class MegaFile:
    """One file as MEGA keeps it: its 32-byte key, the encrypted bytes and
    the encrypted name."""

    def __init__(self, plain, name, mac=None):
        aes_key, nonce = os.urandom(16), os.urandom(8)
        tail = nonce + (mac or reference_mac(aes_key, nonce, plain))
        self.key = bytes(a ^ b for a, b in zip(aes_key, tail)) + tail
        self.plain = plain
        enc = _aes(aes_key, modes.CTR(nonce + bytes(8))).encryptor()
        self.data = enc.update(plain) + enc.finalize()
        self.at = attributes(aes_key, {'n': name, 'c': 'x'})

    def answer(self, g=None):
        found = {'s': len(self.plain), 'at': self.at}
        if g:
            found['g'] = g
        return found


def api(payload, status=200):
    return FakeResponse(status=status, chunks=[json.dumps(payload).encode()])


FILE_HANDLE = 'TstFile1'
FOLDER_HANDLE = 'TstFoldr'


def file_link(f, handle=FILE_HANDLE):
    return f'https://mega.nz/file/{handle}#{b64(f.key)}'


class MegaFolder:
    """A shared folder: a top folder with files and sub-folders, every
    node's key encrypted under the folder key."""

    def __init__(self):
        self.key = os.urandom(16)
        self.nodes = []
        self.files = {}
        self.root = self.folder('TstRoot0', 'Holiday', parent='OwnerXyz')

    def _enc(self, raw):
        enc = _aes(self.key, modes.ECB()).encryptor()
        return b64(enc.update(raw) + enc.finalize())

    def folder(self, handle, name, parent=None):
        key = os.urandom(16)
        self.nodes.append({'h': handle, 'p': parent or self.root, 't': 1,
                           'a': attributes(key, {'n': name}),
                           'k': f'TstRoot0:{self._enc(key)}'})
        return handle

    def file(self, handle, name, parent=None, plain=b'x' * 40):
        f = MegaFile(plain, name)
        self.nodes.append({'h': handle, 'p': parent or self.root, 't': 0,
                           's': len(plain), 'a': f.at,
                           'k': f'TstRoot0:{self._enc(f.key)}'})
        self.files[handle] = f
        return f

    def answer(self):
        return {'f': self.nodes, 'ok': [], 's': [], 'noc': 1}

    @property
    def link(self):
        return f'https://mega.nz/folder/{FOLDER_HANDLE}#{b64(self.key)}'

    def file_link(self, handle):
        return (f'https://mega.co.nz/#!{handle}!{b64(self.files[handle].key)}'
                f'!{FOLDER_HANDLE}')


def sent(session, n=0):
    """(command, folder) of the n-th API request."""
    url, kw = session.posts[n]
    folder = url.split('&n=')[1] if '&n=' in url else None
    return kw['json'][0], folder


# ── Links ─────────────────────────────────────────────────────────────────
KEY43 = 'A' * 42 + 'w'
KEY22 = 'B' * 21 + 'g'


@pytest.mark.parametrize('url, expected', [
    (f'https://mega.nz/file/AbCd1234#{KEY43}', ('file', 'AbCd1234', KEY43)),
    ('https://mega.nz/file/AbCd1234', ('file', 'AbCd1234', '')),
    (f'https://www.mega.nz/embed/AbCd1234#{KEY43}',
     ('file', 'AbCd1234', KEY43)),
    (f'https://mega.co.nz/#!AbCd1234!{KEY43}', ('file', 'AbCd1234', KEY43)),
    ('https://mega.nz/#!AbCd1234', ('file', 'AbCd1234', '')),
    (f'https://mega.nz/folder/FoLd1234#{KEY22}',
     ('folder', 'FoLd1234', KEY22)),
    ('https://mega.nz/folder/FoLd1234', ('folder', 'FoLd1234', '')),
    (f'https://mega.nz/#F!FoLd1234!{KEY22}', ('folder', 'FoLd1234', KEY22)),
    ('https://mega.nz/#F!FoLd1234', ('folder', 'FoLd1234', '')),
])
def test_every_form_of_a_link_names_its_kind_handle_and_key(url, expected):
    link = mega.parse(url)
    assert (link.kind, link.handle, link.key) == expected
    assert mega.needs_key(url) is not expected[2]


def test_a_link_into_a_folder_names_what_it_points_at():
    sub = mega.parse(f'https://mega.nz/folder/FoLd1234#{KEY22}/folder/SuB12345')
    assert (sub.node, sub.node_kind, sub.is_file) == ('SuB12345', 'folder',
                                                     False)
    one = mega.parse(f'https://mega.nz/folder/FoLd1234#{KEY22}/file/FiLe1234')
    assert (one.node, one.node_kind, one.is_file) == ('FiLe1234', 'file',
                                                     True)
    old = mega.parse(f'https://mega.nz/#F!FoLd1234!{KEY22}!SuB12345')
    assert (old.node, old.node_kind) == ('SuB12345', 'folder')


def test_a_file_in_a_folder_with_its_own_key_needs_no_folder_key():
    """The form read() hands out for a folder's files, and Real-Debrid's
    own /unrestrict/folder answers with."""
    link = mega.parse(f'https://mega.co.nz/#!FiLe1234!{KEY43}!FoLd1234')
    assert (link.kind, link.handle, link.node, link.node_key) == (
        'folder', 'FoLd1234', 'FiLe1234', KEY43)
    assert link.is_file and link.has_key
    assert link.url == f'https://mega.co.nz/#!FiLe1234!{KEY43}!FoLd1234'


@pytest.mark.parametrize('url', [
    'https://example.com/file/AbCd1234#key',
    'https://mega.nz/',
    'https://mega.nz/help',
    'https://notmega.nz/file/AbCd1234',
    'https://mega.nz.evil.example/file/AbCd1234',
    'ftp://mega.nz/file/AbCd1234',
])
def test_anything_else_is_not_a_mega_link(url):
    assert mega.parse(url) is None and not mega.needs_key(url)


def test_the_log_names_a_link_without_its_key():
    link = mega.parse(f'https://mega.nz/folder/FoLd1234#{KEY22}/file/FiLe1234')
    assert KEY22 not in link.shown and 'FoLd1234' in link.shown


@pytest.mark.parametrize('text, key', [
    (KEY43, KEY43), (f'  #{KEY43} ', KEY43), (f'!{KEY22}', KEY22),
    (KEY22, KEY22), ('cats', None), ('A' * 30, None),
    (f'{KEY43} please', None), ('', None), (None, None),
])
def test_a_key_is_a_file_or_folder_keys_length_of_link_characters(text, key):
    assert mega.parse_key(text) == key


def test_a_key_fits_the_link_its_length_belongs_to():
    assert mega.key_fits('https://mega.nz/file/AbCd1234', KEY43)
    assert not mega.key_fits('https://mega.nz/file/AbCd1234', KEY22)
    assert mega.key_fits('https://mega.nz/folder/FoLd1234', KEY22)
    assert not mega.key_fits('https://example.com/x', KEY22)


def test_a_key_is_filled_into_its_link():
    assert mega.with_key('https://mega.nz/#!AbCd1234', KEY43) == \
        f'https://mega.nz/file/AbCd1234#{KEY43}'
    keys = {'FoLd1234': KEY22}
    assert mega.complete('https://mega.nz/folder/FoLd1234', keys) == \
        f'https://mega.nz/folder/FoLd1234#{KEY22}'
    other = 'https://mega.nz/folder/Other123'
    assert mega.complete(other, keys) == other
    assert mega.complete(other, None) == other


# ── Reading a file ────────────────────────────────────────────────────────
def test_a_file_link_is_named_by_its_decrypted_attributes():
    f = MegaFile(b'video', 'clip.mp4')
    session = FakeSession(post=[api([f.answer()])])

    album = run(mega.read(session, file_link(f), ALLOWED_EXT, 20))

    assert album.files == [(file_link(f), 'clip.mp4')]
    assert not album.grouped and album.note() is None
    assert sent(session) == ({'a': 'g', 'p': FILE_HANDLE}, None)
    assert session.posts[0][0].startswith(f'https://{API_HOST}/cs?id=')


def test_a_wrong_key_is_said_to_be_wrong():
    f = MegaFile(b'video', 'clip.mp4')
    wrong = mega.with_key(f'https://mega.nz/file/{FILE_HANDLE}',
                          b64(MegaFile(b'other', 'x.mp4').key))
    album = run(mega.read(FakeSession(post=[api([f.answer()])]), wrong,
                          ALLOWED_EXT, 20))
    assert album.files == [] and "key doesn't open" in album.note()


def test_a_short_key_is_wrong_without_asking_mega():
    session = FakeSession()
    album = run(mega.read(session, f'https://mega.nz/file/{FILE_HANDLE}#abc',
                          ALLOWED_EXT, 20))
    assert "not complete" in album.note() and session.posts == []


def test_a_file_the_index_does_not_take_is_refused_by_name():
    f = MegaFile(b'zip', 'backup.zip')
    album = run(mega.read(FakeSession(post=[api([f.answer()])]),
                          file_link(f), ALLOWED_EXT, 20))
    assert album.files == [] and 'backup.zip' in album.note()


@pytest.mark.parametrize('answer, says', [
    ([-9], "doesn't exist"),
    (-9, "doesn't exist"),
    ([-16], "blocked"),
    ([-11], "refuses access"),
    ([-17], "quota"),
    ([-18], "temporarily unavailable"),
    ([{'e': -9}], "doesn't exist"),
    (['what'], "don't understand"),
])
def test_megas_error_codes_are_put_into_words(answer, says):
    album = run(mega.read(FakeSession(post=[api(answer)]),
                          f'https://mega.nz/file/{FILE_HANDLE}#{KEY43}',
                          ALLOWED_EXT, 20))
    assert says in album.note()


def test_busy_is_asked_again_before_giving_up(monkeypatch):
    async def no_wait(_):
        return None
    monkeypatch.setattr(mega.asyncio, 'sleep', no_wait)
    f = MegaFile(b'video', 'clip.mp4')
    session = FakeSession(post=[api([-3]), api(-3), api([f.answer()])])
    album = run(mega.read(session, file_link(f), ALLOWED_EXT, 20))
    assert album.files and len(session.posts) == 3


def test_an_api_that_is_down_never_raises_out_of_read():
    album = run(mega.read(FakeSession(post=[api({}, status=503)]),
                          f'https://mega.nz/file/{FILE_HANDLE}#{KEY43}',
                          ALLOWED_EXT, 20))
    assert 'HTTP 503' in album.note()


# ── Reading a folder ──────────────────────────────────────────────────────
@pytest.fixture
def folder():
    """Holiday/ — b.jpg, a.mp4, notes.txt
       Holiday/beach/ — c.jpg
       Holiday/beach/night/ — d.mp4
       Holiday/Album 2/ — e.png"""
    tree = MegaFolder()
    tree.file('FileB001', 'b.jpg')
    tree.file('FileA001', 'a.mp4')
    tree.file('FileTxt1', 'notes.txt')
    beach = tree.folder('Beach001', 'beach')
    tree.file('FileC001', 'c.jpg', beach)
    night = tree.folder('Night001', 'night', beach)
    tree.file('FileD001', 'd.mp4', night)
    second = tree.folder('Album002', 'Album 2')
    tree.file('FileE001', 'e.png', second)
    return tree


def test_a_folder_is_every_image_and_video_at_every_depth(folder):
    session = FakeSession(post=[api([folder.answer()])])

    album = run(mega.read(session, folder.link, ALLOWED_EXT, 20))

    assert [name for _, name in album.files] == [
        'a.mp4', 'b.jpg', 'e.png', 'c.jpg', 'd.mp4']
    assert album.files[0][0] == folder.file_link('FileA001')
    assert (album.title, album.total, album.unsupported) == ('Holiday', 6, 1)
    assert album.grouped and album.noun == 'folder'
    assert album.note() == ("skipping 1 file in “Holiday” that the index "
                            "doesn't take")
    command, asked_in = sent(session)
    assert command == {'a': 'f', 'c': 1, 'r': 1, 'ca': 1}
    assert asked_in == FOLDER_HANDLE


def test_a_folder_link_with_the_old_hash_form_reads_the_same(folder):
    old = f'https://mega.nz/#F!{FOLDER_HANDLE}!{b64(folder.key)}'
    album = run(mega.read(FakeSession(post=[api([folder.answer()])]), old,
                          ALLOWED_EXT, 20))
    assert len(album.files) == 5


def test_only_the_first_files_up_to_the_limit_are_taken(folder):
    album = run(mega.read(FakeSession(post=[api([folder.answer()])]),
                          folder.link, ALLOWED_EXT, 2))
    assert [name for _, name in album.files] == ['a.mp4', 'b.jpg']
    assert album.over_limit == 3
    assert ("taking the first 2 of the 5 images and videos in “Holiday” "
            "(the folder limit)") in album.note()


def test_a_sub_folder_link_reads_only_that_sub_folder(folder):
    album = run(mega.read(FakeSession(post=[api([folder.answer()])]),
                          f'{folder.link}/folder/Beach001', ALLOWED_EXT, 20))
    assert album.title == 'beach'
    assert [name for _, name in album.files] == ['c.jpg', 'd.mp4']


def test_a_file_link_into_a_folder_is_one_file_with_its_own_key(folder):
    album = run(mega.read(FakeSession(post=[api([folder.answer()]),
                                            api([folder.files['FileC001']
                                                 .answer()])]),
                          f'{folder.link}/file/FileC001', ALLOWED_EXT, 20))
    assert album.files == [(folder.file_link('FileC001'), 'c.jpg')]
    assert not album.grouped


def test_a_wrong_folder_key_opens_nothing(folder):
    wrong = f'https://mega.nz/folder/{FOLDER_HANDLE}#{b64(os.urandom(16))}'
    album = run(mega.read(FakeSession(post=[api([folder.answer()])]), wrong,
                          ALLOWED_EXT, 20))
    assert album.files == [] and "key doesn't open the MEGA folder" in \
        album.note()


def test_folders_turned_off_are_refused_without_a_request(folder):
    session = FakeSession()
    album = run(mega.read(session, folder.link, ALLOWED_EXT, 0))
    assert 'turned off' in album.note() and session.posts == []


def test_a_folder_of_nothing_the_index_takes_says_so():
    tree = MegaFolder()
    tree.file('FileTxt1', 'notes.txt')
    album = run(mega.read(FakeSession(post=[api([tree.answer()])]),
                          tree.link, ALLOWED_EXT, 20))
    assert album.note() == "“Holiday” has no images or videos the index takes"


def test_a_name_cannot_smuggle_a_path_into_the_filename():
    tree = MegaFolder()
    tree.file('FileSly1', '../../etc/x.jpg')
    album = run(mega.read(FakeSession(post=[api([tree.answer()])]),
                          tree.link, ALLOWED_EXT, 20))
    assert album.files[0][1] == '.._.._etc_x.jpg'


def test_a_key_is_checked_without_reading_more_than_the_link(folder):
    f = MegaFile(b'video', 'clip.mp4')
    good = FakeSession(post=[api([f.answer()])])
    assert run(mega.opens(good, file_link(f))) is True
    bad = FakeSession(post=[api([f.answer()])])
    assert run(mega.opens(bad, mega.with_key(
        f'https://mega.nz/file/{FILE_HANDLE}', b64(os.urandom(32))))) is False
    assert run(mega.opens(FakeSession(post=[api([folder.answer()])]),
                          folder.link)) is True
    gone = FakeSession(post=[api([-9])])
    assert run(mega.opens(gone, file_link(f))) is None


# ── The Downloader ────────────────────────────────────────────────────────
def test_the_downloader_reads_mega_links_with_their_key_only(monkeypatch):
    asked = []

    async def fake(session, url, allowed_ext, limit):
        asked.append(url)
        return mega.Album(url)
    monkeypatch.setattr(mega, 'read', fake)
    d = download.Downloader()
    d._session = FakeSession()
    with_key = f'https://mega.nz/file/AbCd1234#{KEY43}'
    links = [with_key, 'https://mega.nz/file/NoKey123',
             'https://example.com/a.jpg']
    assert list(run(d.read_albums(links, ALLOWED_EXT, 20))) == [with_key]
    assert asked == [with_key]


def test_with_albums_off_mega_links_are_still_read(monkeypatch):
    """mega.read itself refuses a folder then (with a reason the bot
    says), while a single file is still taken."""
    asked = []

    async def fake(session, url, allowed_ext, limit):
        asked.append((url, limit))
        return mega.Album(url)
    monkeypatch.setattr(mega, 'read', fake)
    d = download.Downloader()
    d._session = FakeSession()
    link = f'https://mega.nz/file/AbCd1234#{KEY43}'
    assert list(run(d.read_albums([link, 'https://bunkr.cr/a/x'],
                                  ALLOWED_EXT, 0))) == [link]
    assert asked == [(link, 0)]


# ── Downloading straight from MEGA ────────────────────────────────────────
def _chunks(data, sizes):
    out, pos = [], 0
    for size in sizes:
        out.append(data[pos:pos + size])
        pos += size
    if pos < len(data):
        out.append(data[pos:])
    return [c for c in out if c]


@pytest.mark.parametrize('size, pieces', [
    (37, [37]),
    (0x20000, [0x20000]),
    (0x20000 + 1, [5, 0x20000 - 5, 1]),
    (1_700_003, [1000, 333_333, 65_536, 1 << 20]),
])
def test_a_file_is_decrypted_and_checked_as_it_streams(tmp_path, size, pieces):
    """Chunk boundaries of the transfer never line up with MEGA's MAC
    chunks; the result must not depend on them."""
    f = MegaFile(os.urandom(size), 'clip.mp4')
    session = FakeSession(post=[api([f.answer(g=CDN)])],
                          get=[FakeResponse(chunks=_chunks(f.data, pieces))])
    dst = tmp_path / 'out.mp4'

    run(download.fetch(session, file_link(f), str(dst), 'clip.mp4'))

    assert dst.read_bytes() == f.plain
    command, _ = sent(session)
    assert command == {'a': 'g', 'p': FILE_HANDLE, 'g': 1, 'ssl': 1}
    assert session.gets == [CDN]


def test_a_file_from_a_folder_is_asked_for_in_its_folder(tmp_path, folder):
    f = folder.files['FileD001']
    session = FakeSession(post=[api([f.answer(g=CDN)])],
                          get=[FakeResponse(chunks=[f.data])])
    dst = tmp_path / 'd.mp4'
    run(download.fetch(session, folder.file_link('FileD001'), str(dst), 'd'))
    assert dst.read_bytes() == f.plain
    assert sent(session) == ({'a': 'g', 'n': 'FileD001', 'g': 1, 'ssl': 1},
                             FOLDER_HANDLE)


def test_a_file_that_does_not_match_its_mac_is_not_kept(tmp_path):
    f = MegaFile(os.urandom(5000), 'clip.mp4', mac=bytes(8))
    session = FakeSession(post=[api([f.answer(g=CDN)])],
                          get=[FakeResponse(chunks=[f.data])])
    with pytest.raises(download.TryLater, match="checksum"):
        run(download.fetch(session, file_link(f), str(tmp_path / 'x'), 'x'))


def test_a_truncated_transfer_does_not_match_either(tmp_path):
    f = MegaFile(os.urandom(5000), 'clip.mp4')
    session = FakeSession(post=[api([f.answer(g=CDN)])],
                          get=[FakeResponse(chunks=[f.data[:4000]])])
    with pytest.raises(download.TryLater):
        run(download.fetch(session, file_link(f), str(tmp_path / 'x'), 'x'))


def test_megas_quota_answer_is_try_later(tmp_path):
    f = MegaFile(b'video', 'clip.mp4')
    session = FakeSession(post=[api([f.answer(g=CDN)])],
                          get=[FakeResponse(status=509)])
    with pytest.raises(download.TryLater, match='quota'):
        run(download.fetch(session, file_link(f), str(tmp_path / 'x'), 'x'))


def test_a_file_over_the_cap_is_refused_before_a_byte_moves(tmp_path):
    f = MegaFile(b'v' * 1000, 'clip.mp4')
    session = FakeSession(post=[api([f.answer(g=CDN)])])
    with pytest.raises(download.TooLarge) as e:
        run(download.fetch(session, file_link(f), str(tmp_path / 'x'), 'x',
                           max_bytes=999))
    assert e.value.size == 1000 and session.gets == []


def test_a_gone_file_is_not_a_file(tmp_path):
    session = FakeSession(post=[api([-9])])
    with pytest.raises(download.NotAFile, match="doesn't exist"):
        run(download.fetch(session, f'https://mega.nz/file/AbCd1234#{KEY43}',
                           str(tmp_path / 'x'), 'x'))


def test_a_download_address_inside_the_stack_is_never_fetched(tmp_path):
    f = MegaFile(b'video', 'clip.mp4')
    session = FakeSession(post=[api([f.answer(g='http://web:5001/x')])])
    with pytest.raises(sniff.Blocked):
        run(download.fetch(session, file_link(f), str(tmp_path / 'x'), 'x'))
    assert session.gets == []


# ── Through Real-Debrid ───────────────────────────────────────────────────
class FakeDebrid:
    """Stands in for realdebrid.RealDebrid: hands out `link`, or raises
    `refuse`; records what it was asked."""
    proxy = PROXY

    def __init__(self, link=RD_LINK, size=0, refuse=None):
        self.link, self.size, self.refuse = link, size, refuse
        self.asked = []

    async def unrestrict(self, session, link):
        self.asked.append(link)
        if self.refuse:
            raise self.refuse
        return realdebrid.Unrestricted(self.link, 'clip.mp4', self.size)


def test_real_debrid_serves_the_file_already_decrypted(tmp_path):
    f = MegaFile(b'video', 'clip.mp4')
    debrid = FakeDebrid()
    session = FakeSession(get=[FakeResponse(chunks=[f.plain])])
    dst = tmp_path / 'x'

    run(download.fetch(session, file_link(f), str(dst), 'x', debrid=debrid))

    assert dst.read_bytes() == f.plain
    assert debrid.asked == [file_link(f)]
    assert session.gets == [RD_LINK] and session.posts == []
    assert session.get_kwargs[0]['proxy'] == PROXY     # through WARP


def test_every_hop_of_real_debrids_link_goes_through_warp(tmp_path):
    f = MegaFile(b'video', 'clip.mp4')
    session = FakeSession(get=[
        FakeResponse(status=302, headers={'Location': RD_MOVED}),
        FakeResponse(chunks=[f.plain])])
    run(download.fetch(session, file_link(f), str(tmp_path / 'x'), 'x',
                       debrid=FakeDebrid()))
    assert session.gets == [RD_LINK, RD_MOVED]
    assert [kw.get('proxy') for kw in session.get_kwargs] == [PROXY, PROXY]


def test_real_debrid_gets_a_folder_file_in_its_own_form(tmp_path, folder):
    debrid = FakeDebrid()
    session = FakeSession(get=[FakeResponse(chunks=[b'v'])])
    run(download.fetch(session, folder.file_link('FileA001'),
                       str(tmp_path / 'x'), 'x', debrid=debrid))
    assert debrid.asked == [folder.file_link('FileA001')]


def test_a_real_debrid_refusal_falls_back_to_mega(tmp_path):
    f = MegaFile(b'video', 'clip.mp4')
    debrid = FakeDebrid(refuse=realdebrid.Refused('no remote traffic', 23))
    session = FakeSession(post=[api([f.answer(g=CDN)])],
                          get=[FakeResponse(chunks=[f.data])])
    dst = tmp_path / 'x'
    run(download.fetch(session, file_link(f), str(dst), 'x', debrid=debrid))
    assert dst.read_bytes() == f.plain and session.gets == [CDN]


def test_a_real_debrid_link_that_fails_falls_back_to_mega(tmp_path):
    f = MegaFile(b'video', 'clip.mp4')
    session = FakeSession(post=[api([f.answer(g=CDN)])],
                          get=[FakeResponse(status=403),
                               FakeResponse(chunks=[f.data])])
    dst = tmp_path / 'x'
    run(download.fetch(session, file_link(f), str(dst), 'x',
                       debrid=FakeDebrid()))
    assert dst.read_bytes() == f.plain
    assert session.gets == [RD_LINK, CDN]
    # MEGA itself is not Real-Debrid: no proxy for it.
    assert [kw.get('proxy') for kw in session.get_kwargs] == [PROXY, None]


def test_warp_dropping_mid_transfer_falls_back_to_mega(tmp_path):
    class Dropping(FakeContent):
        async def iter_chunked(self, size):
            yield b'partial'
            raise aiohttp.ClientError('the proxy went away')
    f = MegaFile(b'video', 'clip.mp4')
    dropped = FakeResponse(chunks=[b'x'], length=100)
    dropped.content = Dropping([])
    session = FakeSession(post=[api([f.answer(g=CDN)])],
                          get=[dropped, FakeResponse(chunks=[f.data])])
    dst = tmp_path / 'x'
    run(download.fetch(session, file_link(f), str(dst), 'x',
                       debrid=FakeDebrid()))
    assert dst.read_bytes() == f.plain       # rewritten, nothing left over
    assert session.gets == [RD_LINK, CDN]


def test_real_debrid_s_size_is_held_to_the_cap_too(tmp_path):
    f = MegaFile(b'video', 'clip.mp4')
    session = FakeSession()
    with pytest.raises(download.TooLarge):
        run(download.fetch(session, file_link(f), str(tmp_path / 'x'), 'x',
                           max_bytes=10, debrid=FakeDebrid(size=11)))
    assert session.gets == []


def test_a_real_debrid_link_inside_the_stack_is_never_fetched(tmp_path):
    f = MegaFile(b'video', 'clip.mp4')
    with pytest.raises(sniff.Blocked):
        run(download.fetch(FakeSession(), file_link(f), str(tmp_path / 'x'),
                           'x', debrid=FakeDebrid(link='http://web:5001/x')))


def test_the_bots_hand_their_real_debrid_account_to_every_download(
        tmp_path, monkeypatch):
    from discord_bot import download as discord_download
    from telegram_bot import download as telegram_download
    seen = []

    async def fake_fetch(session, url, dst, label, max_bytes=None,
                         debrid=None):
        seen.append(debrid)
    monkeypatch.setattr(discord_download, 'fetch', fake_fetch)
    monkeypatch.setattr(telegram_download, 'fetch', fake_fetch)
    account = object()
    d = discord_download.CdnDownloader(debrid=account)
    d._session = FakeSession()
    run(d.stream('https://example.com/a.mp4', str(tmp_path / 'x'), 'a'))
    t = telegram_download.LinkDownloader(debrid=account)
    t._session = FakeSession()
    run(t.download('https://example.com/a.mp4', str(tmp_path / 'y'), 'a', 1))
    assert seen == [account, account]


def test_aiohttp_errors_from_mega_stay_aiohttp_errors(tmp_path):
    """A network failure is the retry queue's business, not a verdict."""
    class Broken(FakeSession):
        def post(self, url, **kw):
            raise aiohttp.ClientError()
    with pytest.raises(aiohttp.ClientError):
        run(download.fetch(Broken(), f'https://mega.nz/file/AbCd1234#{KEY43}',
                           str(tmp_path / 'x'), 'x'))
