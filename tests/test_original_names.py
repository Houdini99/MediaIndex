"""Uploads keep their original file name.

Every entrance — the upload page, the bots' /api/upload and the WebDAV
staging queue — stores the file under the name it arrived with, cleaned by
naming.safe_stem and made unique by naming.claim_name. Names come from
strangers, so this file throws the awkward ones at the whole pipeline:
storing, serving, downloading, the privacy flip both ways, the integrity
scan and deletion, plus the races two uploads of one name can run.
"""
import hashlib
import io
import os
import threading
import urllib.parse

import pytest
from PIL import Image
from werkzeug.security import generate_password_hash

from app.auth.db import (
    get_user_enc_key, hash_dav_password, insert_user, set_dav_password_hash,
)
from app.config import Config
from app.media import naming
from app.media.crypto import iter_decrypted, new_key
from app.media.db import get_user_id_by_username
from app.media.ingest import ingest_file
from app.media.naming import MAX_STEM_BYTES, claim_name, safe_stem


def _png(seed):
    """A distinct, valid PNG per seed (the index refuses duplicates)."""
    buf = io.BytesIO()
    img = Image.new('RGB', (8, 8), (seed % 256, (seed * 7) % 256, (seed * 13) % 256))
    img.putpixel((0, 0), (seed // 256 % 256, 1, 2))
    img.save(buf, format='PNG')
    return buf.getvalue()


def _api_auth(uid, username):
    """Basic auth for /api/upload with a fresh app password."""
    import base64
    set_dav_password_hash(uid, hash_dav_password('app-token'))
    raw = base64.b64encode(f'{username}:app-token'.encode()).decode()
    return {'Authorization': f'Basic {raw}'}


def _media_names():
    return sorted(n for n in os.listdir(Config.UPLOAD_FOLDER)
                  if os.path.isfile(os.path.join(Config.UPLOAD_FOLDER, n)))


# ── The cleaning rules ─────────────────────────────────────────────────────
#: (name as sent, extension, stem stored). The stored name is `<stem>.<ext>`.
CASES = [
    ('Holiday 2024.png', 'png', 'Holiday 2024'),
    ('IMG_0001.PNG', 'png', 'IMG_0001'),
    ('Ünïcödé café.png', 'png', 'Ünïcödé café'),
    # macOS sends decomposed accents; stored composed, so it matches.
    ('Cafe\u0301 decomposed.png', 'png', 'Café decomposed'),
    ('日本語のファイル.png', 'png', '日本語のファイル'),
    ('Привет мир.png', 'png', 'Привет мир'),
    ('שלום עולם.png', 'png', 'שלום עולם'),
    ('👨\u200d👩\u200d👧 party 🎉.png', 'png', '👨\u200d👩\u200d👧 party 🎉'),
    ('100% legit #1 ?.png', 'png', '100% legit #1 _'),
    ('a&b=c+d;e,f@g$h!.png', 'png', 'a&b=c+d;e,f@g$h!'),
    ("it's \"quoted\".png", 'png', "it's _quoted_"),
    # `/` always separates folders, wherever it appears.
    ('<script>alert(1)</script>.png', 'png', 'script_'),
    ('<b>bold</b> & <i>x</i>.png', 'png', 'i_'),
    ('<img src=x onerror=alert(1)>.png', 'png', '_img src=x onerror=alert(1)_'),
    ('[brackets] (parens) {braces} ~tilde~.png', 'png',
     '[brackets] (parens) {braces} ~tilde~'),
    ('%20already%2Fencoded%3F.png', 'png', '%20already%2Fencoded%3F'),
    ('../../etc/passwd.png', 'png', 'passwd'),
    ('C:\\Users\\me\\Desktop\\windows path.png', 'png', 'windows path'),
    ('dir/sub dir/nested.png', 'png', 'nested'),
    ('tab\there\nnew\rline.png', 'png', 'tab here new line'),
    ('nul\x00byte\x7fdel.png', 'png', 'nul byte del'),
    ('line\u2028sep.png', 'png', 'line sep'),
    # Right-to-left override: would *display* as `bidiexe.png`.
    ('bidi\u202egnp.exe.png', 'png', 'bidignp.exe'),
    ('zero\ufeffwidth bom.png', 'png', 'zerowidth bom'),
    ('.hidden.png', 'png', 'hidden'),
    ('...png', 'png', 'media'),
    ('.png', 'png', 'media'),
    ('???.png', 'png', '___'),
    ('', 'png', 'media'),
    ('   spaced   out   .png', 'png', 'spaced   out'),
    ('trailing dots... .png', 'png', 'trailing dots'),
    ('-leading-dash.png', 'png', '-leading-dash'),
    ('name.with.many.dots.png', 'png', 'name.with.many.dots'),
    ('archive.tar.gz.png', 'png', 'archive.tar.gz'),
    ('looks private.png.enc.png', 'png', 'looks private.png.enc'),
    ('CON.png', 'png', 'CON_'),
    ('nul.backup.png', 'png', 'nul_.backup'),
    ('com1.png', 'png', 'com1_'),
    ('console.png', 'png', 'console'),
    # A name a stored thumbnail could have.
    (f'{"ab" * 32}.png', 'png', 'ab' * 32),
    # Extension missing from the name (a Telegram photo, a sniffed link).
    ('no extension', 'png', 'no extension'),
    ('clip.webm', 'mp4', 'clip.webm'),
]


@pytest.mark.parametrize('sent, ext, stem', CASES)
def test_safe_stem(sent, ext, stem):
    assert safe_stem(sent, ext) == stem


def test_a_long_name_is_cut_to_the_byte_budget():
    stem = safe_stem('x' * 400 + '.png', 'png')
    assert stem == 'x' * MAX_STEM_BYTES


def test_a_long_name_is_cut_on_a_character_boundary():
    # 3-byte characters: 150 bytes is exactly 50 of them.
    assert safe_stem('€' * 200 + '.png', 'png') == '€' * 50
    # 4-byte emoji: 150 bytes holds 37 whole ones; no half character.
    assert safe_stem('🎉' * 100 + '.png', 'png') == '🎉' * 37


def test_a_cut_does_not_leave_a_dangling_accent():
    # 'e' + combining acute, repeated: a cut may not end on the bare accent.
    stem = safe_stem('e\u0301' * 100 + '.png', 'png')
    assert len(stem.encode()) <= MAX_STEM_BYTES
    assert stem.endswith('é')


def test_an_undecodable_byte_is_dropped():
    """os.fsdecode turns a non-UTF-8 byte into a lone surrogate, which no
    file system call or database column can take."""
    stem = safe_stem('bad\udcffbyte.png', 'png')
    assert stem == 'badbyte'
    stem.encode('utf-8')


@pytest.mark.parametrize('sent, ext, stem', CASES)
def test_every_cleaned_name_is_a_usable_file_name(tmp_path, sent, ext, stem):
    """The stem plus the longest suffixes the app adds still makes a name
    the file system takes, including the scratch copies."""
    name = f'{stem} (99999).{ext}.enc'
    assert '/' not in name and '\x00' not in name
    for scratch in (name, f'thumb-out-{name}.png', f'thumb-src-{name}',
                    f'rethumb-123-{name}', f'{name}.reenc'):
        (tmp_path / scratch).write_bytes(b'x')


def test_the_longest_name_still_fits_every_scratch_copy(tmp_path):
    stem = safe_stem('🎉' * 300 + '.webm', 'webm')
    name = f'{stem} (99999).webm.enc'
    for scratch in (f'thumb-out-{name}.png', f'thumb-src-{name}',
                    f'rethumb-2147483647-{name}', f'{name}.reenc'):
        assert len(scratch.encode()) <= 255
        (tmp_path / scratch).write_bytes(b'x')


# ── Claiming a name ────────────────────────────────────────────────────────
def test_a_taken_name_gets_a_number(app):
    os.makedirs(Config.UPLOAD_FOLDER, exist_ok=True)
    paths = [claim_name('cat.png', 'png', False) for _ in range(3)]
    assert [os.path.basename(p) for p in paths] == [
        'cat.png', 'cat (2).png', 'cat (3).png']
    assert all(os.path.isfile(p) for p in paths)


def test_a_name_is_taken_in_both_privacy_forms(app):
    """`x.png` blocks `x.png.enc` and the other way round, so flipping
    one item's privacy never lands on another item's file."""
    os.makedirs(Config.UPLOAD_FOLDER, exist_ok=True)
    assert os.path.basename(claim_name('x.png', 'png', False)) == 'x.png'
    assert os.path.basename(claim_name('x.png', 'png', True)) == 'x (2).png.enc'
    assert os.path.basename(claim_name('y.png', 'png', True)) == 'y.png.enc'
    assert os.path.basename(claim_name('y.png', 'png', False)) == 'y (2).png'


def test_a_row_whose_file_is_missing_keeps_its_name(app):
    """The integrity page offers to drop such a row; until then the name
    is its own, or two rows would end up naming one file."""
    from app.db_utils import db_conn
    os.makedirs(Config.UPLOAD_FOLDER, exist_ok=True)
    with db_conn() as conn:
        conn.execute("INSERT INTO media.media (filepath, thumb, filehash) "
                     "VALUES ('ghost.png.enc', 'g.png.enc', 'g')")
    assert os.path.basename(claim_name('ghost.png', 'png', False)) == \
        'ghost (2).png'


def test_names_differing_only_in_case_stay_apart(app):
    """On a case-insensitive disk (a NAS share) `A.png` is `a.png`; the
    exclusive create notices and numbers the second one. On Linux both
    names are simply free."""
    os.makedirs(Config.UPLOAD_FOLDER, exist_ok=True)
    a = claim_name('Photo.png', 'png', False)
    b = claim_name('photo.png', 'png', False)
    assert a != b and os.path.isfile(a) and os.path.isfile(b)


# ── Every entrance, every awkward name ─────────────────────────────────────
def _flip(client, mid, private):
    resp = client.post('/privacy-bulk', json={'ids': [mid], 'private': private})
    assert resp.get_json() == {'updated': 1, 'failed': 0}


def _check_served(client, mid, data, expected_name):
    meta = client.get(f'/mediadata/{mid}').get_json()
    assert meta['download_name'] == expected_name
    pinned = client.get(meta['filepath'])
    assert pinned.status_code == 200, meta['filepath']
    assert pinned.data == data
    # A hand-built link (what the bots post) works as well.
    stored = os.path.basename(urllib.parse.unquote(
        urllib.parse.urlsplit(meta['filepath']).path))
    loose = client.get('/media/' + urllib.parse.quote(stored, safe=''))
    assert loose.status_code == 200 and loose.data == data
    assert client.get(meta['thumb']).status_code == 200
    return stored


def _feed_item(client, mid):
    items = client.get('/api/feed?seed=7').get_json()['media']
    return next(i for i in items if i['id'] == mid)


def _round_trip(client, mid, data, stem):
    """Serve, flip private, serve, flip back, serve — the stored name
    must survive all of it."""
    plain = f'{stem}.png'
    stored = _check_served(client, mid, data, plain)
    assert stored == plain
    assert _media_names().count(plain) == 1
    item = _feed_item(client, mid)
    assert item['filepath'] == plain and item['download_name'] == plain
    assert client.get(item['url']).data == data

    _flip(client, mid, True)
    assert _check_served(client, mid, data, plain) == plain + '.enc'
    _flip(client, mid, False)
    assert _check_served(client, mid, data, plain) == plain


#: Names an upload can carry: the type comes from the extension in the
#: name, and `.png` / `...png` have none (a leading dot is a hidden file).
UPLOAD_CASES = [c for c in CASES
                if c[0].lower().endswith('.png') and c[0] not in ('.png', '...png')]


@pytest.mark.parametrize('sent, ext, stem', UPLOAD_CASES)
def test_api_upload_keeps_the_name(client, logged_in, user, sent, ext, stem):
    """The bots' route, with the exact name in the `filename` field."""
    data = _png(hash(sent) % 60000)
    resp = client.post('/api/upload', data={
        'file': (io.BytesIO(data), 'ignored.png'), 'filename': sent,
        'tags': 'names'}, headers=_api_auth(logged_in, user[1]),
        content_type='multipart/form-data')
    result = resp.get_json()['results'][0]
    assert result['status'] == 'ok', result
    assert result['filepath'] == f'{stem}.png'
    assert result['filename'] == sent.replace('\\', '/').rsplit('/', 1)[-1]
    mid = client.get('/api/feed?seed=1').get_json()['media'][0]['id']
    _round_trip(client, mid, data, stem)


#: Names Werkzeug's test client sends as a browser would. A browser
#: escapes `"`, CR and LF in a multipart filename (as %22, %0D, %0A); the
#: test client does not, so those are sent by hand in
#: test_a_browser_escaped_name_is_unescaped.
WEB_CASES = [c for c in UPLOAD_CASES
             if not any(ch in c[0] for ch in '"\n\r\x00')]


@pytest.mark.parametrize('sent, ext, stem', WEB_CASES)
def test_web_upload_keeps_the_name(client, logged_in, sent, ext, stem):
    data = _png(hash(sent) % 60000)
    resp = client.post('/upload', data={
        'files': (io.BytesIO(data), sent), 'tags_0': 'names'},
        content_type='multipart/form-data', follow_redirects=True)
    assert 'Successful'.encode() in resp.data, sent
    mid = client.get('/api/feed?seed=1').get_json()['media'][0]['id']
    _round_trip(client, mid, data, stem)


def test_a_browser_escaped_name_is_unescaped(client, logged_in):
    """What Chrome and Firefox put on the wire for `it's "quoted".png`;
    Werkzeug turns the %22 back into a quote, which is then stored as `_`
    like every other character Windows refuses."""
    body = (b'--XyZ\r\nContent-Disposition: form-data; name="files"; '
            b'filename="it\'s %22quoted%22 \xc3\xbc.png"\r\n'
            b'Content-Type: image/png\r\n\r\n' + _png(3) + b'\r\n--XyZ--\r\n')
    resp = client.post('/upload', data=body,
                       content_type='multipart/form-data; boundary=XyZ',
                       follow_redirects=True)
    assert 'Successful'.encode() in resp.data
    assert _media_names() == ["it's _quoted_ ü.png"]


def test_a_percent_encoded_multipart_name_is_not_what_is_stored(
        client, logged_in, user):
    """aiohttp sends `My clip (1).png` as `My%20clip%20%281%29.png`. The
    bots therefore also send the name as a form field, which wins."""
    resp = client.post('/api/upload', data={
        'file': (io.BytesIO(_png(1)), 'My%20clip%20%281%29.png'),
        'filename': 'My clip (1).png'},
        headers=_api_auth(logged_in, user[1]),
        content_type='multipart/form-data')
    assert resp.get_json()['results'][0]['filepath'] == 'My clip (1).png'


def test_the_name_field_cannot_smuggle_another_extension(
        client, logged_in, user):
    """The type comes from the name stored, so a `.exe` name is refused
    however the multipart part is called."""
    resp = client.post('/api/upload', data={
        'file': (io.BytesIO(_png(2)), 'fine.png'), 'filename': 'evil.exe'},
        headers=_api_auth(logged_in, user[1]),
        content_type='multipart/form-data')
    assert resp.get_json()['results'][0]['status'] == 'error'
    assert _media_names() == []


def test_same_name_twice_through_the_upload_page(client, logged_in):
    for seed in (10, 11, 12):
        client.post('/upload', data={
            'files': (io.BytesIO(_png(seed)), 'IMG_0001.PNG')},
            content_type='multipart/form-data')
    assert _media_names() == ['IMG_0001 (2).png', 'IMG_0001 (3).png',
                              'IMG_0001.png']


def test_a_deleted_items_name_is_free_again(client, logged_in):
    client.post('/upload', data={'files': (io.BytesIO(_png(20)), 'cat.png')},
                content_type='multipart/form-data')
    mid = client.get('/api/feed?seed=1').get_json()['media'][0]['id']
    client.post(f'/delete/{mid}')
    assert _media_names() == []
    client.post('/upload', data={'files': (io.BytesIO(_png(21)), 'cat.png')},
                content_type='multipart/form-data')
    assert _media_names() == ['cat.png']


def test_webdav_promote_keeps_the_file_name(client, logged_in):
    """The WebDAV file's own name, not the folder it was dropped in."""
    from app.media.staging import scan_once
    from app.media.staging_db import list_staging
    folder = os.path.join(Config.STAGING_DIR, str(logged_in), 'Trip #2 (2024)')
    os.makedirs(folder, exist_ok=True)
    data = _png(30)
    with open(os.path.join(folder, 'Strand & Meer 🌊 100%.png'), 'wb') as f:
        f.write(data)
    scan_once()
    scan_once()
    row = list_staging(logged_in)[0]
    assert row['status'] == 'ready'
    resp = client.post(f"/api/staging/{row['id']}/promote", data={'tags': 'x'})
    assert resp.get_json()['status'] == 'ok'
    assert _media_names() == ['Strand & Meer 🌊 100%.png']
    mid = client.get('/api/feed?seed=1').get_json()['media'][0]['id']
    _round_trip(client, mid, data, 'Strand & Meer 🌊 100%')


def test_a_private_upload_keeps_the_name_too(client, logged_in):
    data = _png(40)
    client.post('/upload', data={'files': (io.BytesIO(data), 'Geheim #1.png'),
                                 'private_0': '1'},
                content_type='multipart/form-data')
    assert _media_names() == ['Geheim #1.png.enc']
    mid = client.get('/api/feed?seed=1').get_json()['media'][0]['id']
    assert _check_served(client, mid, data, 'Geheim #1.png') == \
        'Geheim #1.png.enc'


def test_integrity_scan_is_clean_after_awkward_names(client, logged_in):
    from app.admin.integrity import scan
    for seed, name in enumerate(('a b.png', '#?%.png', 'ü.png', 'CON.png')):
        client.post('/upload', data={'files': (io.BytesIO(_png(50 + seed)), name),
                                     'private_0': '1' if seed % 2 else ''},
                    content_type='multipart/form-data')
    result = scan()
    assert result['missing_rows'] == []
    assert result['orphan_files'] == [] and result['orphan_thumbs'] == []


# ── Media and thumbnail names cannot be mistaken for each other ────────────
def _account(name):
    # With a key, as sign-up and the admin panel create accounts.
    insert_user(name, generate_password_hash('password123'), new_key())
    return get_user_id_by_username(name)


def _deliver(data, ext='png'):
    import tempfile
    os.makedirs(Config.UPLOAD_FOLDER, exist_ok=True)
    fd, path = tempfile.mkstemp(dir=Config.UPLOAD_FOLDER, suffix=f'.{ext}')
    with os.fdopen(fd, 'wb') as fh:
        fh.write(data)
    return path


def test_a_media_file_named_like_anothers_thumbnail(app, client):
    """Alice's private thumbnail is `<hash>.png.enc` in the thumbnail
    folder; Bob uploads a private file he called `<hash>.png`, stored as
    `<hash>.png.enc` in the media folder. Each request must be checked
    against the row that owns that folder's file."""
    alice, bob = _account('alice2'), _account('bob2')
    status, fh = ingest_file(_deliver(_png(60)), 'png', 't', alice, True,
                             original_name='alice.png')
    assert status == 'ok'
    clash = f'{fh}.png.enc'
    bob_data = _png(61)
    ingest_file(_deliver(bob_data), 'png', 't', bob, True,
                original_name=f'{fh}.png')
    assert os.path.isfile(os.path.join(Config.THUMB_FOLDER, clash))
    assert os.path.isfile(os.path.join(Config.UPLOAD_FOLDER, clash))

    client.post('/login', data={'username': 'bob2', 'password': 'password123'})
    assert client.get(f'/media/{clash}').data == bob_data
    assert client.get(f'/thumbs/{clash}').status_code == 404

    other = app.test_client()
    other.post('/login', data={'username': 'alice2', 'password': 'password123'})
    assert other.get(f'/thumbs/{clash}').status_code == 200
    assert other.get(f'/media/{clash}').status_code == 404


# ── Races and failures ─────────────────────────────────────────────────────
def test_concurrent_uploads_of_one_name_never_overwrite(app):
    """Eight uploads called `same.png`, different bytes, public and private
    mixed, all at once: eight names, and every file holds its own bytes."""
    uid = _account('racer')
    datas = [_png(100 + i) for i in range(8)]
    paths = [_deliver(d) for d in datas]
    barrier = threading.Barrier(len(datas))
    results = {}

    def run(i):
        barrier.wait()
        results[i] = ingest_file(paths[i], 'png', 'race', uid, bool(i % 2),
                                 original_name='same.png')

    threads = [threading.Thread(target=run, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert [results[i][0] for i in range(8)] == ['ok'] * 8

    from app.db_utils import db_conn
    with db_conn() as conn:
        rows = conn.execute("SELECT filepath, filehash, is_private "
                            "FROM media.media").fetchall()
    plain_names = [fp.removesuffix('.enc') for fp, _, _ in rows]
    assert len(set(plain_names)) == 8, plain_names
    assert sorted(plain_names)[-1] == 'same.png'
    key = get_user_enc_key(uid)
    for fp, fh, private in rows:
        path = os.path.join(Config.UPLOAD_FOLDER, fp)
        body = b''.join(iter_decrypted(path, key)) if private \
            else open(path, 'rb').read()
        assert hashlib.sha256(body).hexdigest() == fh, fp
    assert sorted(_media_names()) == sorted(fp for fp, _, _ in rows)


def test_a_failed_ingest_gives_the_name_back(app, monkeypatch):
    uid = _account('failer')
    import app.media.ingest as ingest

    def boom(*a, **k):
        raise OSError('disk full')
    tmp = _deliver(_png(70))
    # Not monkeypatch.undo(): that would also undo the app fixture's temp
    # folders, and the rest of the test would write into the real ones.
    with monkeypatch.context() as m:
        m.setattr(ingest, 'encrypt_file', boom)
        with pytest.raises(OSError):
            ingest_file(tmp, 'png', 't', uid, True, original_name='keep.png')
    assert 'keep.png.enc' not in _media_names()
    status, _ = ingest_file(_deliver(_png(71)), 'png', 't', uid, False,
                            original_name='keep.png')
    assert status == 'ok' and 'keep.png' in _media_names()


def test_losing_the_dedup_race_removes_the_claimed_name(app, monkeypatch):
    uid = _account('loser')
    import app.media.ingest as ingest
    monkeypatch.setattr(ingest, 'insert_media', lambda *a, **k: False)
    status, _ = ingest_file(_deliver(_png(80)), 'png', 't', uid, False,
                            original_name='lost.png')
    assert status == 'duplicate'
    assert 'lost.png' not in _media_names()


def test_an_upload_without_a_name_is_named_after_its_hash(app):
    uid = _account('nameless')
    data = _png(90)
    status, fh = ingest_file(_deliver(data), 'png', 't', uid, False)
    assert status == 'ok'
    assert _media_names() == [f'{fh}.png']


def test_claim_gives_up_eventually(app, monkeypatch):
    os.makedirs(Config.UPLOAD_FOLDER, exist_ok=True)
    monkeypatch.setattr(naming, 'MAX_ATTEMPTS', 3)
    for _ in range(3):
        claim_name('full.png', 'png', False)
    with pytest.raises(RuntimeError):
        claim_name('full.png', 'png', False)
