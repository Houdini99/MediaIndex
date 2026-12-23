"""Rewriting an item's files under another name or key, interrupted or twice
at once: the row must name complete files its owner's key opens, always.

Private files are AES-CTR without an auth tag, so a mix-up here never raises:
it shows up as a photo that no longer opens. Each test therefore compares the
decrypted bytes with what was uploaded.
"""
import io
import os
import tempfile
import threading

import pytest
from PIL import Image
from werkzeug.security import generate_password_hash

from app.auth.db import (
    fetch_user_by_id, get_or_create_user_enc_key, get_user_enc_key,
    insert_user, set_user_admin,
)
from app.config import Config
from app.db_utils import db_conn
from app.media import ingest
from app.media.crypto import decrypt_file, encrypt_file, iter_decrypted, new_key
from app.media.db import (
    get_media_by_hash, get_media_by_id, get_user_id_by_username, media_path,
    thumb_path,
)


def _account(name):
    insert_user(name, generate_password_hash('password123'), new_key())
    return get_user_id_by_username(name)


def _image(uid, seed, private, name=None, padding=0):
    """Index one image; returns (media id, its bytes)."""
    buf = io.BytesIO()
    Image.new('RGB', (16, 16), (seed, 40, 90)).save(buf, format='PNG')
    data = buf.getvalue() + os.urandom(padding)
    os.makedirs(Config.UPLOAD_FOLDER, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=Config.UPLOAD_FOLDER, suffix='.png')
    with os.fdopen(fd, 'wb') as fh:
        fh.write(data)
    status, digest = ingest.ingest_file(tmp, 'png', 't', uid, private,
                                        original_name=name)
    assert status == 'ok'
    return get_media_by_hash(digest)[0], data


def _read(path, private, uid):
    if private:
        return b''.join(iter_decrypted(path, get_user_enc_key(uid)))
    with open(path, 'rb') as fh:
        return fh.read()


def _assert_intact(mid, data):
    """The item opens for its owner, thumbnail included."""
    row = get_media_by_id(mid)
    args = row['is_private'], row['uploaded_by']
    assert _read(media_path(row['filepath']), *args) == data
    assert _read(thumb_path(row['thumb']), *args).startswith(b'\x89PNG')
    return row


def _files():
    return sorted(e.name for folder in (Config.UPLOAD_FOLDER, Config.THUMB_FOLDER)
                  for e in os.scandir(folder) if e.is_file())


def _at_once(*jobs):
    barrier, errors = threading.Barrier(len(jobs)), []

    def run(job):
        barrier.wait()
        try:
            job()
        except Exception as exc:
            errors.append(exc)
    threads = [threading.Thread(target=run, args=(j,)) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors


# ── Privacy flip ───────────────────────────────────────────────────────────
@pytest.mark.parametrize('private', [True, False])
def test_two_flips_at_once_never_corrupt_the_file(app, private):
    uid = _account('flipper')
    for i in range(12):
        mid, data = _image(uid, i, not private, padding=3_000_000)
        results = []
        _at_once(*[lambda: results.append(
            ingest.set_media_privacy(mid, private, uid))] * 2)
        assert results == [True, True]
        row = _assert_intact(mid, data)
        assert row['is_private'] is private
        assert len(_files()) == 2 * (i + 1)     # media file, thumbnail


def test_opposite_flips_at_once_leave_a_readable_file(app):
    uid = _account('undecided')
    mid, data = _image(uid, 1, False, padding=3_000_000)
    for _ in range(8):
        _at_once(lambda: ingest.set_media_privacy(mid, True, uid),
                 lambda: ingest.set_media_privacy(mid, False, uid))
        _assert_intact(mid, data)
        assert len(_files()) == 2


def test_the_loser_of_a_flip_waits_and_changes_nothing(app, monkeypatch):
    """Deterministic version of the race: the second flip starts while the
    first is converting, and must not convert anything itself."""
    uid = _account('waiter')
    mid, data = _image(uid, 2, False)
    real, calls = ingest.encrypt_file, []
    second = threading.Thread(
        target=lambda: ingest.set_media_privacy(mid, True, uid))

    def slow(src, dst, key):
        calls.append(dst)
        if len(calls) == 1:
            second.start()
            second.join(timeout=0.5)
            assert second.is_alive(), 'the second flip did not wait'
        real(src, dst, key)
    monkeypatch.setattr(ingest, 'encrypt_file', slow)
    assert ingest.set_media_privacy(mid, True, uid)
    second.join(timeout=30)
    assert len(calls) == 2                  # one media file, one thumbnail
    _assert_intact(mid, data)


# ── Whole files only ───────────────────────────────────────────────────────
@pytest.mark.parametrize('convert', [encrypt_file, decrypt_file])
def test_a_failed_conversion_leaves_the_target_alone(tmp_path, convert):
    dst = tmp_path / 'dst'
    dst.write_bytes(b'what was there')
    with pytest.raises(OSError):
        convert(str(tmp_path / 'missing'), str(dst), new_key())
    assert dst.read_bytes() == b'what was there'
    assert os.listdir(tmp_path) == ['dst']


# ── The per-user key ───────────────────────────────────────────────────────
def test_first_private_uploads_at_once_share_one_key(app):
    uid = _account('keyless')
    for _ in range(15):
        with db_conn() as conn:
            conn.execute('UPDATE users.users SET enc_key=NULL WHERE id=%s', (uid,))
        keys = []
        _at_once(*[lambda: keys.append(get_or_create_user_enc_key(uid))] * 3)
        assert set(keys) == {get_user_enc_key(uid)}


# ── Handing a user's media over ────────────────────────────────────────────
@pytest.fixture()
def handover(app, client):
    """(old user, new user, {media id: bytes}, delete-user request)."""
    boss = _account('boss')
    set_user_admin(boss, True)
    client.post('/login', data={'username': 'boss', 'password': 'password123'})
    old, new = _account('carol'), _account('dave')
    items = dict([_image(old, 10, True, 'Holiday #1.png'),
                  _image(old, 11, True, 'IMG_1.png'),
                  _image(old, 12, False, 'public.png'),
                  _image(old, 13, True, 'IMG_1.png')])

    def delete():
        return client.post(f'/admin/users/{old}/delete',
                           data={'media_action': f'reassign:{new}'},
                           follow_redirects=True).get_data(as_text=True)
    return old, new, items, delete


def test_handed_over_media_keeps_its_names_and_leaves_no_files(handover):
    old, new, items, delete = handover
    names = {mid: get_media_by_id(mid)['filepath'] for mid in items}
    assert '4 media item(s) reassigned' in delete()
    assert fetch_user_by_id(old) is None
    for mid, data in items.items():
        row = _assert_intact(mid, data)
        assert row['uploaded_by'] == new and row['filepath'] == names[mid]
    rows = [get_media_by_id(mid) for mid in items]
    assert _files() == sorted(r[k] for r in rows for k in ('filepath', 'thumb'))


@pytest.mark.parametrize('fail_at', range(1, 7))
def test_an_interrupted_handover_loses_nothing_and_can_be_repeated(
        handover, monkeypatch, fail_at):
    """The disk fills up at any one of the six conversions (three private
    files and their thumbnails)."""
    old, new, items, delete = handover
    real, calls = ingest.encrypt_file, []

    def full(src, dst, key):
        calls.append(dst)
        if len(calls) >= fail_at:
            raise OSError(28, 'No space left on device')
        real(src, dst, key)
    with monkeypatch.context() as m:
        m.setattr(ingest, 'encrypt_file', full)
        assert 'User not deleted' in delete()
    assert fetch_user_by_id(old) is not None
    for mid, data in items.items():
        _assert_intact(mid, data)
    assert len(_files()) == 2 * len(items)

    assert 'User deleted' in delete()
    for mid, data in items.items():
        assert _assert_intact(mid, data)['uploaded_by'] == new


@pytest.mark.parametrize('step', ['switch_media_owner', '_take_back_name',
                                  'rename_media_file'])
def test_a_handover_killed_at_a_switch_stays_readable(
        handover, monkeypatch, step):
    """As if the process died right there: no cleanup of any kind runs."""
    old, new, items, delete = handover
    mid = next(iter(items))

    class Killed(BaseException):
        pass

    def die(*a):
        raise Killed
    with monkeypatch.context() as m:
        m.setattr(ingest, step, die)
        with pytest.raises(Killed):
            ingest.hand_over_private_media(mid, old, new)
    _assert_intact(mid, items[mid])
    assert 'User deleted' in delete()
    for mid, data in items.items():
        assert _assert_intact(mid, data)['uploaded_by'] == new


def test_without_hard_links_a_handed_over_file_gets_a_number(
        handover, monkeypatch):
    old, new, items, _delete = handover
    mid = next(iter(items))

    def unsupported(*a, **k):
        raise OSError(95, 'Operation not supported')
    monkeypatch.setattr(ingest.os, 'link', unsupported)
    assert ingest.hand_over_private_media(mid, old, new)
    row = _assert_intact(mid, items[mid])
    assert row['filepath'] == 'Holiday #1 (2).png.enc'
    assert 'Holiday #1.png.enc' not in _files()


def test_a_flip_during_a_handover_is_safe(handover):
    old, new, items, _delete = handover
    mid = next(iter(items))
    _at_once(lambda: ingest.hand_over_private_media(mid, old, new),
             lambda: ingest.set_media_privacy(mid, False, old, is_admin=True))
    _assert_intact(mid, items[mid])
