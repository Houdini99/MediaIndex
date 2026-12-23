"""Admin near-duplicate finder: hashing, matching, the scan job, and the
two-step (quarantine → purge) resolve flow."""
import io
import json
import os
import subprocess
import threading
import time

import pytest
from PIL import Image
from werkzeug.security import generate_password_hash

from app.admin import dupes
from app.admin.format import human_size
from app.config import Config
from app.media import dupes_db, ffmpeg
from app.media.db import insert_media, get_media_by_id
from app.media.phash import (
    ALGO_VER, hamming, hash_frame, hash_image_file, hash_video_frames,
    is_flat, seq_directed, seq_distance, similarity_pct,
)


# ── Fixtures & helpers ─────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def _clear_group_cache():
    dupes.invalidate_groups()
    yield
    dupes.invalidate_groups()


@pytest.fixture()
def admin(app):
    """An admin account; returns (id, username, password)."""
    from app.auth.db import insert_user, fetch_user_for_login, set_user_admin
    username, password = 'root', 'password123'
    insert_user(username, generate_password_hash(password))
    uid = fetch_user_for_login(username)[0]
    set_user_admin(uid, True)
    return uid, username, password


@pytest.fixture()
def admin_client(client, admin):
    _uid, username, password = admin
    assert client.post('/login',
                       data={'username': username, 'password': password}
                       ).status_code == 302
    return client


def _gradient(size=(320, 240), shift=0):
    """A structured image — flat colours hash identically and prove nothing."""
    img = Image.new('RGB', size)
    px = img.load()
    for y in range(size[1]):
        for x in range(size[0]):
            px[x, y] = ((x * 7 + shift) % 256, (y * 5) % 256, ((x + y) * 3) % 256)
    return img


def _checkers(size=(320, 240), box=16):
    img = Image.new('RGB', size)
    px = img.load()
    for y in range(size[1]):
        for x in range(size[0]):
            px[x, y] = (255, 255, 255) if ((x // box) + (y // box)) % 2 else (0, 0, 0)
    return img


def _add_media(uid, name, image, tags='', private=False, thumb_image=None):
    """Write a real media file + thumbnail and index them. Returns the id."""
    os.makedirs(Config.UPLOAD_FOLDER, exist_ok=True)
    os.makedirs(Config.THUMB_FOLDER, exist_ok=True)
    fname, tname = f'{name}.png', f'{name}_t.png'
    image.save(os.path.join(Config.UPLOAD_FOLDER, fname), format='PNG')
    (thumb_image or image).copy().resize((150, 113)).save(
        os.path.join(Config.THUMB_FOLDER, tname), format='PNG')
    assert insert_media(fname, tname, tags, f'hash-{name}', uid, private)
    from app.db_utils import db_conn
    with db_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM media.media WHERE filepath=%s", (fname,))
        return cur.fetchone()[0]


def _wait_for_scan(timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = dupes.scan_status()
        if not status['running']:
            return status
        time.sleep(0.05)
    raise AssertionError('scan did not finish in time')


def _run_scan(uid, **options):
    """Start a scan and wait for it to finish."""
    result = dupes.start_scan(dupes.scan_options(options), uid)
    assert result['started'], result['message']
    return _wait_for_scan()


def _set_fingerprint(mid, phash, width=100, height=100, bytes_=100,
                     ftype='image'):
    """Overwrite one item's fingerprint with a hand-made single frame."""
    dupes_db.store_results([(mid, [(phash, phash, phash)], width, height,
                             bytes_, ftype)], [], ALGO_VER)


def _set_frames(mid, hashes, ftype, width=100, height=100, bytes_=100):
    """Overwrite one item's fingerprint with hand-made frames."""
    dupes_db.store_results([(mid, [(h, h, h) for h in hashes], width, height,
                             bytes_, ftype)], [], ALGO_VER)


def _bits(n, shift=0):
    """A 64-bit value with `n` low bits set, shifted left by `shift`."""
    return ((1 << n) - 1) << shift


# Four frames of a clip, 32 bits apart from each other.
CLIP = [_bits(16, 0), _bits(16, 16), _bits(16, 32), _bits(16, 48)]


# ── Hashing ────────────────────────────────────────────────────────────────
def test_hashes_are_deterministic_and_64_bit():
    img = _gradient()
    first, second = hash_frame(img), hash_frame(img)
    assert first == second
    for value in first:
        assert 0 <= value < 1 << 64


def test_recompressed_copy_stays_close_but_a_different_image_does_not():
    original = _gradient()
    buf = io.BytesIO()
    original.resize((192, 144)).save(buf, format='JPEG', quality=40)
    buf.seek(0)
    recompressed = Image.open(buf).convert('RGB')

    close = hamming(hash_frame(original)[0], hash_frame(recompressed)[0])
    far = hamming(hash_frame(original)[0], hash_frame(_checkers())[0])
    assert close <= dupes.DEFAULT_THRESHOLD
    assert far > dupes.DEFAULT_THRESHOLD


def test_hash_image_file_reports_dimensions(tmp_path):
    path = tmp_path / 'pic.png'
    _gradient((200, 100)).save(path, format='PNG')
    frames, width, height = hash_image_file(str(path))
    assert len(frames) == 1 and (width, height) == (200, 100)


def test_hash_image_file_reads_the_original_upright(tmp_path):
    """A phone photo stored sideways with an EXIF rotation flag hashes like
    the same photo saved upright, and reports its upright size."""
    upright = _gradient((240, 320))
    sideways = upright.transpose(Image.Transpose.ROTATE_90)   # 320x240 pixels
    exif = Image.Exif()
    exif[0x0112] = 6                                           # "rotate 90 CW"
    flagged = tmp_path / 'flagged.jpg'
    plain = tmp_path / 'plain.jpg'
    sideways.save(flagged, format='JPEG', quality=92, exif=exif)
    upright.save(plain, format='JPEG', quality=92)

    frames_f, w, h = hash_image_file(str(flagged))
    frames_p, _w, _h = hash_image_file(str(plain))
    assert (w, h) == (240, 320)
    assert hamming(frames_f[0][0], frames_p[0][0]) <= 4


def test_large_jpeg_is_decoded_at_reduced_scale(tmp_path):
    """Hashing only needs 32x32 pixels: a big JPEG must not be decoded at
    full size, and the result must match a full decode."""
    # Upscaled from a small picture, like a photo: smooth at full size.
    # (_gradient at 2400px is a fine sawtooth that aliases on any shrink.)
    big = _gradient((240, 180)).resize((2400, 1800), Image.Resampling.BICUBIC)
    path = tmp_path / 'big.jpg'
    big.save(path, format='JPEG', quality=90)
    frames, w, h = hash_image_file(str(path))
    assert (w, h) == (2400, 1800)
    assert hamming(frames[0][0], hash_frame(big)[0]) <= 4


def test_flat_frames_are_recognised():
    assert is_flat(Image.new('RGB', (64, 64), (0, 0, 0)))
    assert is_flat(Image.new('RGB', (64, 64), (32, 48, 32)))   # a placeholder
    assert not is_flat(_gradient())
    assert not is_flat(_checkers())


def test_seq_distance_symmetric_and_containment():
    a, b, c = 0b1010, 0b1011, (1 << 63) | 0xFFFF

    # Two single-frame items reduce to plain Hamming distance.
    assert seq_distance([a], [b]) == (1.0, 1.0)

    # A one-frame item that matches one frame of a three-frame item: the
    # symmetric distance is dragged up by the unmatched frames, while the
    # containment distance stays at the good match.
    sym, contain = seq_distance([a], [b, c, c])
    assert contain == 1.0
    assert sym > contain


def test_seq_directed_tells_which_one_is_the_part():
    short, long_ = CLIP[1:3], CLIP
    short_in_long, long_in_short = seq_directed(short, long_)
    assert short_in_long == 0.0
    assert long_in_short == 16.0          # two of four frames are 32 bits off
    assert seq_distance(short, long_) == (8.0, 0.0)


def test_similarity_pct_endpoints():
    assert similarity_pct(0) == 100.0
    assert similarity_pct(64) == 0.0


# ── Parameters ─────────────────────────────────────────────────────────────
def test_normalize_params_clamps_hostile_input():
    params = dupes.normalize_params({
        'algo': 'sha256', 'threshold': '9999', 'types': 'image,exe',
        'min_group': '-3', 'sort': 'drop table',
    })
    assert params['algo'] == 'phash'
    assert params['threshold'] == dupes.MAX_THRESHOLD
    assert params['types'] == ['image']
    assert params['min_group'] == 2
    assert params['sort'] == 'similarity'


def test_normalize_params_empty_types_means_all():
    assert dupes.normalize_params({})['types'] == list(dupes.TYPES)


def test_scan_options_default_to_new_items_only():
    assert dupes.scan_options({}) == {'rehash': False, 'retry_failed': False}
    assert dupes.scan_options({'rehash': True, 'retry_failed': 'on'}) == {
        'rehash': True, 'retry_failed': True}


def test_presets_stay_inside_the_slider_range():
    bits = [b for _label, b in dupes.PRESETS]
    assert bits == sorted(bits)
    assert all(0 <= b <= dupes.MAX_THRESHOLD for b in bits)
    assert dupes.DEFAULT_THRESHOLD in bits


# ── Keeper heuristic ───────────────────────────────────────────────────────
def _item(mid, width=100, height=100, bytes_=100, tags=''):
    return {'id': mid, 'width': width, 'height': height, 'bytes': bytes_,
            'tags': tags}


def test_suggest_keeper_prefers_resolution_then_size_then_tags_then_age():
    assert dupes.suggest_keeper([_item(1), _item(2, width=200)])['id'] == 2
    assert dupes.suggest_keeper([_item(1), _item(2, bytes_=999)])['id'] == 2
    assert dupes.suggest_keeper([_item(1), _item(2, tags='a,b')])['id'] == 2
    # All else equal, the oldest (lowest id) wins.
    assert dupes.suggest_keeper([_item(7), _item(3)])['id'] == 3


# ── Scanning ───────────────────────────────────────────────────────────────
def test_scan_fingerprints_public_media(app, admin):
    uid = admin[0]
    _add_media(uid, 'one', _gradient())
    _add_media(uid, 'two', _checkers())

    status = _run_scan(uid)
    assert status['state'] == 'done'
    assert (status['hashed'], status['failed'], status['total']) == (2, 0, 2)
    assert status['percent'] == 100.0
    assert dupes_db.coverage_stats(ALGO_VER)['hashed'] == 2


def test_scan_reads_the_original_not_the_thumbnail(app, admin):
    """Two different pictures whose thumbnails are both the placeholder
    must not match: the old thumbnail source grouped every placeholder."""
    uid = admin[0]
    placeholder = Image.new('RGB', (150, 150), (32, 48, 32))
    a = _add_media(uid, 'a', _gradient(), thumb_image=placeholder)
    b = _add_media(uid, 'b', _checkers(), thumb_image=placeholder)
    _run_scan(uid)
    groups = dupes.find_groups(dupes.normalize_params({}))['groups']
    assert not any({a, b} <= set(g['ids']) for g in groups)


def test_scan_skips_private_media_entirely(app, admin):
    uid = admin[0]
    _add_media(uid, 'public', _gradient())
    private_id = _add_media(uid, 'secret', _gradient(), private=True)

    status = _run_scan(uid)
    assert status['hashed'] == 1

    _frames, meta = dupes_db.fetch_index(ALGO_VER)
    assert private_id not in meta


def test_a_second_scan_has_nothing_to_do(app, admin):
    uid = admin[0]
    _add_media(uid, 'one', _gradient())
    assert _run_scan(uid)['hashed'] == 1

    again = dupes.start_scan(dupes.scan_options({}), uid)
    assert (again['started'], again['reason']) == (False, 'nothing')


def test_progress_counts_only_the_items_still_to_do(app, admin):
    """Items fingerprinted earlier are not part of the bar: counting them
    made it leap to 90% and then crawl, with a wrong ETA."""
    uid = admin[0]
    for i in range(3):
        _add_media(uid, f'old{i}', _gradient(shift=i * 40))
    _run_scan(uid)
    _add_media(uid, 'new', _checkers())

    status = _run_scan(uid)
    assert (status['total'], status['processed'], status['hashed']) == (1, 1, 1)
    assert status['skipped'] == 3


def test_stills_are_fingerprinted_before_videos(app, admin):
    uid = admin[0]
    video = _add_media(uid, 'clip', _gradient())
    from app.db_utils import db_conn
    with db_conn() as conn:
        conn.execute("UPDATE media.media SET ftype='video' WHERE id=%s", (video,))
    still = _add_media(uid, 'still', _checkers())
    todo, up_to_date = dupes.plan_scan(dupes.scan_options({}))
    assert [r.id for r in todo] == [still, video]
    assert up_to_date == 0


def test_rehash_redoes_everything(app, admin):
    uid = admin[0]
    _add_media(uid, 'one', _gradient())
    _run_scan(uid)
    status = _run_scan(uid, rehash='1')
    assert (status['hashed'], status['skipped']) == (1, 0)


def test_a_cancelled_rehash_keeps_the_index(app, admin, monkeypatch):
    """"Rescan everything" used to wipe the index before it started, so
    stopping it — or starting it while another scan ran — left most of
    the library unfingerprinted. Now each item keeps its fingerprint until
    its new one is written."""
    uid = admin[0]
    for i in range(3):
        _add_media(uid, f'pic{i}', _gradient(shift=i * 40))
    _run_scan(uid)

    entered, release = threading.Event(), threading.Event()

    def slow(row, keepalive=None):
        entered.set()
        while keepalive is None or keepalive():
            if release.wait(0.05):
                break
        raise ffmpeg.Cancelled()

    monkeypatch.setattr(dupes, '_fingerprint', slow)
    assert dupes.start_scan(dupes.scan_options({'rehash': '1'}), uid)['started']
    assert entered.wait(5)
    assert dupes.cancel_scan()
    status = _wait_for_scan()
    release.set()
    assert status['state'] == 'cancelled'
    assert dupes_db.coverage_stats(ALGO_VER)['hashed'] == 3


def test_missing_file_is_recorded_as_an_error_not_a_crash(app, admin):
    uid = admin[0]
    mid = _add_media(uid, 'gone', _gradient())
    os.remove(os.path.join(Config.UPLOAD_FOLDER, 'gone.png'))

    status = _run_scan(uid)
    assert status['state'] == 'done'
    assert status['failed'] == 1
    assert [row[0] for row in dupes_db.fetch_hash_errors(ALGO_VER)] == [mid]


def test_failed_items_are_skipped_until_retried(app, admin):
    uid = admin[0]
    mid = _add_media(uid, 'flaky', _gradient())
    path = os.path.join(Config.UPLOAD_FOLDER, 'flaky.png')
    os.rename(path, path + '.away')
    _run_scan(uid)
    os.rename(path + '.away', path)

    assert dupes.start_scan(dupes.scan_options({}), uid)['reason'] == 'nothing'
    status = _run_scan(uid, retry_failed='1')
    assert (status['hashed'], status['failed']) == (1, 0)
    assert dupes_db.fetch_hash_errors(ALGO_VER) == []
    assert mid in dupes_db.fetch_index_state(ALGO_VER)[0]


def test_only_one_scan_runs_at_a_time(app, admin):
    uid = admin[0]
    first = dupes_db.claim_job('{}', 1, uid)
    assert first is not None
    assert dupes_db.claim_job('{}', 1, uid) is None
    _add_media(uid, 'one', _gradient())
    busy = dupes.start_scan(dupes.scan_options({}), uid)
    assert (busy['started'], busy['reason']) == (False, 'busy')
    dupes_db.finish_job(first, 'done')
    assert dupes_db.claim_job('{}', 1, uid) is not None


def test_cancel_stops_a_running_scan(app, admin):
    uid = admin[0]
    job_id = dupes_db.claim_job('{}', 10, uid)
    assert dupes.cancel_scan() is True
    # The worker learns of the cancel through its progress update.
    assert dupes_db.update_job_progress(job_id, 1, 1, 0, 0) is False


def test_status_shows_what_a_running_scan_is_doing(app, admin, monkeypatch):
    uid = admin[0]
    mid = _add_media(uid, 'busy', _gradient())
    entered, release = threading.Event(), threading.Event()
    real = dupes._fingerprint

    def held(row, keepalive=None):
        entered.set()
        release.wait(10)
        return real(row, keepalive)

    monkeypatch.setattr(dupes, '_fingerprint', held)
    assert dupes.start_scan(dupes.scan_options({}), uid)['started']
    assert entered.wait(5)
    time.sleep(dupes._BEAT * 1.5)         # let a heartbeat publish it
    try:
        status = dupes.scan_status()
        assert status['running'] and not status['stalled']
        assert status['phase'] == 'stills'
        assert status['todo'] == {'still': 1, 'video': 0}
        assert [c['id'] for c in status['current']] == [mid]
        assert status['eta'] is not None
    finally:
        release.set()
    assert _wait_for_scan()['hashed'] == 1


def test_a_broken_item_does_not_end_the_run(app, admin, monkeypatch):
    """One unreadable file must be recorded and stepped over — the failure
    that wedged the first production scan."""
    uid = admin[0]
    _add_media(uid, 'good', _gradient())
    bad = _add_media(uid, 'bad', _checkers())

    real = dupes._fingerprint

    def explode(row, keepalive=None):
        if row.id == bad:
            raise RuntimeError('decoder error: failed to read the first frame')
        return real(row, keepalive)

    monkeypatch.setattr(dupes, '_fingerprint', explode)
    status = _run_scan(uid)
    assert status['state'] == 'done'
    assert (status['hashed'], status['failed']) == (1, 1)
    assert [row[0] for row in dupes_db.fetch_hash_errors(ALGO_VER)] == [bad]


def test_a_stuck_item_is_written_off_and_the_scan_finishes(app, admin, monkeypatch):
    uid = admin[0]
    _add_media(uid, 'good', _gradient())
    stuck = _add_media(uid, 'stuck', _checkers())
    release = threading.Event()
    real = dupes._fingerprint

    def hang(row, keepalive=None):
        if row.id == stuck:
            release.wait(30)              # a decode that ignores its deadline
        return real(row, keepalive)

    monkeypatch.setattr(dupes, '_fingerprint', hang)
    monkeypatch.setattr(Config, 'DUPE_ITEM_TIMEOUT', 0.5)
    monkeypatch.setattr(dupes, '_STUCK_GRACE', 0.5)
    try:
        status = _run_scan(uid)
    finally:
        release.set()
    assert status['state'] == 'done'
    assert (status['hashed'], status['failed']) == (1, 1)
    errors = dupes_db.fetch_hash_errors(ALGO_VER)
    assert [row[0] for row in errors] == [stuck]
    assert 'stopped responding' in errors[0][3]


def test_a_crashing_scan_still_closes_out_its_job(app, admin, monkeypatch):
    """However the scan dies, the job must not be left 'running' — that
    holds the single-runner slot and freezes the UI forever."""
    uid = admin[0]
    _add_media(uid, 'one', _gradient())

    def boom(*_a, **_kw):
        raise RuntimeError('database went away')

    monkeypatch.setattr(dupes_db, 'store_results', boom)
    status = _run_scan(uid)
    assert status['state'] == 'error'
    assert 'database went away' in (status['error'] or '')
    assert dupes_db.fetch_running_job() is None


def test_results_for_an_item_deleted_mid_scan_do_not_sink_the_batch(app, admin):
    uid = admin[0]
    keep = _add_media(uid, 'keep', _gradient())
    dupes_db.store_results(
        [(keep, [(1, 2, 3)], 10, 10, 100, 'image'),
         (999_999, [(4, 5, 6)], 10, 10, 100, 'image')],
        [(999_998, 'image', 'gone')], ALGO_VER)
    ok, failed = dupes_db.fetch_index_state(ALGO_VER)
    assert ok == {keep} and failed == set()


def test_cancel_closes_out_a_worker_that_has_stopped_responding(app, admin):
    uid = admin[0]
    job_id = dupes_db.claim_job('{}', 10, uid)
    # Backdate the heartbeat: the worker's process is gone, so nothing will
    # ever read the cancel flag.
    from app.db_utils import db_conn, db_now
    from datetime import timedelta
    with db_conn() as conn:
        conn.cursor().execute(
            "UPDATE media.dupe_job SET heartbeat=%s WHERE id=%s",
            (db_now() - timedelta(minutes=1), job_id))
        conn.commit()

    assert dupes.cancel_scan() is True
    assert dupes_db.fetch_running_job() is None
    assert dupes_db.fetch_last_job()['state'] == 'cancelled'


def test_a_quiet_scan_is_flagged_as_stalled(app, admin):
    from app.db_utils import db_conn, db_now
    from datetime import timedelta
    uid = admin[0]
    job_id = dupes_db.claim_job('{}', 10, uid)
    with db_conn() as conn:
        conn.execute("UPDATE media.dupe_job SET heartbeat=%s WHERE id=%s",
                     (db_now() - timedelta(seconds=30), job_id))
    status = dupes.scan_status()
    assert status['running'] and status['stalled']


def test_stale_job_is_reaped(app, admin):
    from datetime import timedelta
    uid = admin[0]
    dupes_db.claim_job('{}', 10, uid)
    assert dupes_db.reap_stale_jobs(timedelta(seconds=-1)) == 1
    assert dupes_db.fetch_running_job() is None
    last = dupes_db.fetch_last_job()
    assert (last['state'], last['error']) == ('error', 'scan worker stopped responding')
    assert last['finished_at'] is not None


# ── Video decoding ─────────────────────────────────────────────────────────
# Videos are fingerprinted through ffmpeg subprocesses that are killed at a
# deadline or on cancel, so a wedged decoder can never hang a scan worker.
def test_a_hung_decoder_is_killed(app, hanging_ffmpeg):
    started = time.time()
    with pytest.raises(TimeoutError):
        hash_video_frames('x.mp4', 2, timeout=1)
    assert time.time() - started < 15


def test_cancel_interrupts_a_slow_video(app, hanging_ffmpeg):
    started = time.time()
    with pytest.raises(ffmpeg.Cancelled):
        hash_video_frames('x.mp4', 2, timeout=60, keepalive=lambda: False)
    assert time.time() - started < 15


def test_a_real_video_is_fingerprinted(app, sample_video):
    frames, width, height = hash_video_frames(sample_video, 3, timeout=60)
    assert len(frames) == 3 and (width, height) == (320, 240)
    assert all(len(f) == 3 for f in frames)


def test_probe_reports_the_displayed_size(monkeypatch):
    """A clip stored landscape with a 90° rotation flag is portrait."""
    out = {'streams': [{'width': 1920, 'height': 1080,
                        'side_data_list': [{'rotation': -90}]}],
           'format': {'duration': '12.5'}}
    monkeypatch.setattr(ffmpeg, 'run', lambda *a, **kw: json.dumps(out).encode())
    assert ffmpeg.probe('x.mp4', 5) == {'duration': 12.5, 'width': 1080,
                                        'height': 1920}

    out = {'streams': [{'width': 640, 'height': 480}], 'format': {'duration': 'N/A'}}
    assert ffmpeg.probe('x.mp4', 5) == {'duration': None, 'width': 640,
                                        'height': 480}


def test_black_video_frames_are_dropped(app, sample_video, tmp_path):
    """A fade to black hashes like every other fade to black: those frames
    matched unrelated clips, so they are not fingerprinted."""
    path = tmp_path / 'fade.mp4'
    subprocess.run(
        ['ffmpeg', '-v', 'error', '-f', 'lavfi',
         '-i', 'testsrc=duration=2:size=320x240:rate=25',
         '-f', 'lavfi', '-i', 'color=black:duration=2:size=320x240:rate=25',
         '-filter_complex', '[0:v][1:v]concat=n=2:v=1[v]', '-map', '[v]',
         '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(path)],
        check=True, timeout=60)
    frames, _w, _h = hash_video_frames(str(path), 4, timeout=60)
    assert len(frames) == 2               # 0.8s and 1.6s; 2.4s and 3.2s are black

    blank = tmp_path / 'blank.mp4'
    subprocess.run(
        ['ffmpeg', '-v', 'error', '-f', 'lavfi',
         '-i', 'color=black:duration=2:size=320x240:rate=25',
         '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(blank)],
        check=True, timeout=60)
    frames, _w, _h = hash_video_frames(str(blank), 3, timeout=60)
    assert len(frames) == 3               # a blank clip is still fingerprinted


# ── Grouping ───────────────────────────────────────────────────────────────
def _scan_and_group(uid, **params):
    if dupes.start_scan(dupes.scan_options({}), uid)['started']:
        _wait_for_scan()
    return dupes.find_groups(dupes.normalize_params(params))


def test_near_duplicates_are_grouped_and_dissimilar_media_is_not(app, admin):
    uid = admin[0]
    original = _gradient()
    buf = io.BytesIO()
    original.resize((192, 144)).save(buf, format='JPEG', quality=40)
    buf.seek(0)

    a = _add_media(uid, 'a', original)
    b = _add_media(uid, 'b', Image.open(buf).convert('RGB'))
    c = _add_media(uid, 'c', _checkers())

    result = _scan_and_group(uid)
    assert len(result['groups']) == 1
    group = result['groups'][0]
    assert group['ids'] == sorted([a, b])
    assert c not in group['ids']
    assert group['similarity'] >= 90
    assert result['stats']['redundant'] == 1


def test_items_carry_their_match_against_the_keeper(app, admin):
    uid = admin[0]
    a = _add_media(uid, 'a', _gradient())
    b = _add_media(uid, 'b', _gradient())
    _run_scan(uid)
    _set_fingerprint(a, 0, width=200)
    _set_fingerprint(b, _bits(3))
    group = dupes.find_groups(dupes.normalize_params({}))['groups'][0]
    by_id = {it['id']: it for it in group['items']}
    assert group['keeper_id'] == a and by_id[a]['suggested']
    assert by_id[b]['similarity'] == similarity_pct(3)
    assert group['similarity'] == similarity_pct(3)


def test_a_chain_of_matches_is_not_one_group(app, admin):
    """A looks like B and B like C, but A and C are 14 bits apart. Grouping
    whole chains would have offered C as a duplicate of A, and resolving
    would have quarantined it."""
    uid = admin[0]
    a = _add_media(uid, 'a', _gradient())
    b = _add_media(uid, 'b', _gradient())
    c = _add_media(uid, 'c', _gradient())
    _run_scan(uid)
    _set_fingerprint(a, 0, width=400)                      # the best copy
    _set_fingerprint(b, _bits(7))                          # 7 from A
    _set_fingerprint(c, _bits(7) | _bits(7, shift=7))      # 7 from B, 14 from A
    groups = dupes.find_groups(dupes.normalize_params({}))['groups']
    assert [g['ids'] for g in groups] == [sorted([a, b])]

    # With B as the best copy, both A and C match it directly.
    _set_fingerprint(b, _bits(7), width=800)
    groups = dupes.find_groups(dupes.normalize_params({}))['groups']
    assert [(g['ids'], g['keeper_id']) for g in groups] == [(sorted([a, b, c]), b)]


def _set_hashes(mid, phash, dhash, ahash, width=100):
    dupes_db.store_results([(mid, [(phash, dhash, ahash)], width, 100, 100,
                             'image')], [], ALGO_VER)


def test_a_phash_match_that_no_other_fingerprint_backs_is_dropped(app, admin):
    """Live case: two unrelated pictures 12 pHash bits apart (Loose) while
    dHash and aHash, 26 and 29 bits apart, saw nothing alike."""
    uid = admin[0]
    a = _add_media(uid, 'a', _gradient())
    b = _add_media(uid, 'b', _checkers())
    _run_scan(uid)
    _set_hashes(a, 0, 0, 0, width=200)
    _set_hashes(b, _bits(12), _bits(26), _bits(29))
    loose = dupes.normalize_params({'threshold': '12'})
    assert dupes.find_groups(loose)['groups'] == []

    # A copy whose dHash drifted a little past the threshold still counts.
    _set_hashes(b, _bits(12), _bits(19), _bits(29))
    assert [g['ids'] for g in dupes.find_groups(loose)['groups']] == [sorted([a, b])]


def test_a_photo_taken_from_a_video_is_not_its_duplicate(app, admin):
    """A frame grab matches one frame of its clip almost exactly. Grouped,
    the photo (more pixels) was the keeper and resolving quarantined the
    video."""
    uid = admin[0]
    video = _add_media(uid, 'video', _gradient())
    photo = _add_media(uid, 'photo', _checkers())
    _run_scan(uid)
    _set_frames(video, CLIP, 'video', 1280, 720, 3_600_000)
    _set_frames(photo, [CLIP[1] ^ 1], 'image', 1334, 750, 380_000)
    assert dupes.find_groups(dupes.normalize_params({}))['groups'] == []


def test_a_short_clip_never_puts_the_longer_video_in_quarantine(app, admin):
    """The short clip is sharper and bigger, which used to make it the
    keeper — and the full video the duplicate."""
    uid = admin[0]
    full = _add_media(uid, 'full', _gradient())
    cut = _add_media(uid, 'cut', _checkers())
    _run_scan(uid)
    _set_frames(full, CLIP, 'video', 640, 360, 2_000_000)
    _set_frames(cut, CLIP[1:3], 'video', 1920, 1080, 9_000_000)
    group = dupes.find_groups(dupes.normalize_params({'threshold': '5'}))['groups'][0]
    by_id = {it['id']: it for it in group['items']}
    assert group['keeper_id'] == full
    assert by_id[cut]['subset'] and not by_id[full]['subset']
    assert group['wasted'] == 9_000_000


def test_a_gif_from_a_video_groups_with_the_video_kept(app, admin):
    uid = admin[0]
    video = _add_media(uid, 'video', _gradient())
    gif = _add_media(uid, 'gif', _checkers())
    _run_scan(uid)
    _set_frames(video, CLIP, 'video', 640, 360, 2_000_000)
    _set_frames(gif, [CLIP[1] ^ 1], 'gif', 800, 800, 5_000_000)
    group = dupes.find_groups(dupes.normalize_params({}))['groups'][0]
    by_id = {it['id']: it for it in group['items']}
    assert group['ids'] == sorted([video, gif])
    assert group['keeper_id'] == video
    assert by_id[gif]['subset'] and not by_id[video]['subset']


def test_dismissed_pair_disappears_from_the_grouping(app, admin):
    uid = admin[0]
    original = _gradient()
    a = _add_media(uid, 'a', original)
    b = _add_media(uid, 'b', original.copy())

    assert len(_scan_and_group(uid)['groups']) == 1

    dupes.dismiss_group([a, b], uid)
    assert _scan_and_group(uid)['groups'] == []
    assert dupes.undismiss([(a, b)]) == 1
    assert len(_scan_and_group(uid)['groups']) == 1


def test_min_group_size_filters_pairs(app, admin):
    uid = admin[0]
    original = _gradient()
    _add_media(uid, 'a', original)
    _add_media(uid, 'b', original.copy())
    assert _scan_and_group(uid, min_group='3')['groups'] == []


def test_cross_uploader_filter(app, admin):
    from app.auth.db import insert_user, fetch_user_for_login
    uid = admin[0]
    insert_user('bob', generate_password_hash('password123'))
    other = fetch_user_for_login('bob')[0]

    original = _gradient()
    _add_media(uid, 'a', original)
    _add_media(uid, 'b', original.copy())
    assert _scan_and_group(uid, cross_uploader_only='1')['groups'] == []

    _add_media(other, 'c', original.copy())
    groups = _scan_and_group(uid, cross_uploader_only='1')['groups']
    assert len(groups) == 1 and groups[0]['cross_uploader']


def test_type_filter_excludes_other_types(app, admin):
    uid = admin[0]
    original = _gradient()
    _add_media(uid, 'a', original)
    _add_media(uid, 'b', original.copy())
    assert _scan_and_group(uid, types='video')['groups'] == []


# ── Two-step resolve ───────────────────────────────────────────────────────
def test_resolve_quarantines_losers_and_merges_tags(app, admin):
    uid = admin[0]
    original = _gradient()
    keeper = _add_media(uid, 'a', original, tags='keeper,shared')
    loser = _add_media(uid, 'b', original.copy(), tags='loser,shared')
    _run_scan(uid)

    quarantined, failed = dupes.quarantine_group(keeper, [loser], True, uid)
    assert (quarantined, failed) == (1, 0)

    # The loser is tagged, not deleted.
    loser_row = get_media_by_id(loser)
    assert loser_row is not None
    loser_tags = loser_row['tags'].split(',')
    assert dupes.DUPE_TAG in loser_tags
    assert f'{dupes.DUPE_OF_PREFIX}{keeper}' in loser_tags
    assert os.path.exists(os.path.join(Config.UPLOAD_FOLDER, 'b.png'))

    # The keeper absorbed the loser's tags.
    keeper_tags = get_media_by_id(keeper)['tags'].split(',')
    assert 'loser' in keeper_tags and 'keeper' in keeper_tags
    assert keeper_tags.count('shared') == 1

    assert dupes_db.quarantined_ids() == {loser}


def test_quarantined_items_drop_out_of_the_grid(app, admin):
    uid = admin[0]
    original = _gradient()
    keeper = _add_media(uid, 'a', original)
    loser = _add_media(uid, 'b', original.copy())
    _run_scan(uid)
    assert len(dupes.find_groups(dupes.normalize_params({}))['groups']) == 1

    dupes.quarantine_group(keeper, [loser], False, uid)
    assert dupes.find_groups(dupes.normalize_params({}))['groups'] == []


def test_restore_puts_the_original_tags_back_verbatim(app, admin):
    uid = admin[0]
    original = _gradient()
    keeper = _add_media(uid, 'a', original, tags='keeper')
    loser = _add_media(uid, 'b', original.copy(), tags='one,two')
    _run_scan(uid)
    # insert_media appends the `user:<name>` tag, so compare against what is
    # actually stored rather than what was passed in.
    before = get_media_by_id(loser)['tags']

    dupes.quarantine_group(keeper, [loser], False, uid)
    assert dupes.restore_quarantine([loser], uid) == 1
    assert get_media_by_id(loser)['tags'] == before
    assert dupes_db.quarantined_ids() == set()


def test_purge_deletes_rows_and_files(app, admin):
    uid = admin[0]
    original = _gradient()
    keeper = _add_media(uid, 'a', original)
    loser = _add_media(uid, 'b', original.copy())
    _run_scan(uid)
    dupes.quarantine_group(keeper, [loser], False, uid)

    deleted, failed, freed = dupes.purge_quarantine(None, uid)
    assert (deleted, failed) == (1, 0)
    assert freed > 0
    assert get_media_by_id(loser) is None
    assert get_media_by_id(keeper) is not None
    assert not os.path.exists(os.path.join(Config.UPLOAD_FOLDER, 'b.png'))
    assert not os.path.exists(os.path.join(Config.THUMB_FOLDER, 'b_t.png'))
    assert os.path.exists(os.path.join(Config.UPLOAD_FOLDER, 'a.png'))
    assert dupes_db.quarantined_ids() == set()


def _quarantined_pair(uid):
    original = _gradient()
    keeper = _add_media(uid, 'a', original)
    loser = _add_media(uid, 'b', original.copy())
    assert dupes.quarantine_group(keeper, [loser], False, uid) == (1, 0)
    return keeper, loser


@pytest.mark.parametrize('gone', ['row', 'file'])
def test_purge_spares_an_item_whose_kept_copy_is_gone(app, admin, gone):
    """With the keeper deleted, the quarantined copy is the last one."""
    from app.media.db import delete_media
    uid = admin[0]
    keeper, loser = _quarantined_pair(uid)
    if gone == 'row':
        assert delete_media(keeper, uid)
    else:
        os.remove(os.path.join(Config.UPLOAD_FOLDER, 'a.png'))

    assert dupes.purge_quarantine(None, uid) == (0, 1, 0)
    assert get_media_by_id(loser) is not None
    assert os.path.exists(os.path.join(Config.UPLOAD_FOLDER, 'b.png'))
    assert dupes_db.quarantined_ids() == {loser}, 'no longer restorable'


def test_a_group_cannot_be_quarantined_from_both_sides(app, admin, client):
    """A page left open still offers the copy that was quarantined since."""
    uid, username, password = admin
    keeper, loser = _quarantined_pair(uid)
    assert dupes.quarantine_group(loser, [keeper], False, uid) == (0, 1)
    client.post('/login', data={'username': username, 'password': password})
    resp = client.post('/admin/duplicates/resolve',
                       json={'ids': [keeper, loser], 'keep_id': loser})
    assert resp.status_code == 409 and 'quarantine' in resp.get_json()['error']
    assert dupes_db.quarantined_ids() == {loser}


def test_purge_follows_a_keeper_that_was_quarantined_later(app, admin):
    """b was replaced by a, then a by c: c is kept, so both may go."""
    uid = admin[0]
    keeper, loser = _quarantined_pair(uid)
    last = _add_media(uid, 'c', _gradient())
    assert dupes.quarantine_group(last, [keeper], False, uid) == (1, 0)
    assert dupes.purge_quarantine(None, uid)[:2] == (2, 0)
    assert get_media_by_id(last) is not None


def test_resolve_all_dry_run_changes_nothing(app, admin):
    uid = admin[0]
    original = _gradient()
    _add_media(uid, 'a', original)
    _add_media(uid, 'b', original.copy())
    groups = _scan_and_group(uid)['groups']

    preview = dupes.resolve_all(groups, uid, dry_run=True)
    assert preview['quarantined'] == 1 and preview['dry_run'] is True
    assert dupes_db.quarantined_ids() == set()

    applied = dupes.resolve_all(groups, uid, dry_run=False)
    assert applied['quarantined'] == 1
    assert len(dupes_db.quarantined_ids()) == 1


# ── Routes ─────────────────────────────────────────────────────────────────
_JSON_GET = ('/admin/duplicates', '/admin/duplicates/status',
             '/admin/duplicates/groups', '/admin/duplicates/panels',
             '/admin/duplicates/export.csv')
_POSTS = ('/admin/duplicates/scan', '/admin/duplicates/cancel',
          '/admin/duplicates/resolve', '/admin/duplicates/resolve-all',
          '/admin/duplicates/dismiss', '/admin/duplicates/undismiss',
          '/admin/duplicates/quarantine/restore',
          '/admin/duplicates/quarantine/purge')


def test_every_route_is_admin_only(client, logged_in):
    for path in _JSON_GET:
        assert client.get(path).status_code == 403, path
    for path in _POSTS:
        assert client.post(path).status_code == 403, path


def test_routes_redirect_anonymous_visitors(client):
    resp = client.get('/admin/duplicates')
    assert resp.status_code == 302 and '/login' in resp.headers['Location']


def test_page_renders_and_groups_endpoint_answers(admin_client, admin):
    uid = admin[0]
    original = _gradient()
    _add_media(uid, 'a', original)
    _add_media(uid, 'b', original.copy())
    _run_scan(uid)

    page = admin_client.get('/admin/duplicates')
    assert page.status_code == 200
    assert b'Near Duplicates' in page.data

    payload = admin_client.get('/admin/duplicates/groups').get_json()
    assert payload['stats']['groups'] == 1
    group = payload['groups'][0]
    item = group['items'][0]
    assert item['thumb_url'].startswith('/thumbs/')
    assert 'size_h' in item
    # Every human-readable size on this page is formatted server-side, so
    # the card cannot show two different renderings of the same unit next
    # to each other. admin-duplicates.js used to re-implement the formatter
    # in JS and read `group.wasted`; it now reads this.
    assert 'wasted_h' in group
    assert group['wasted_h'] == human_size(group['wasted'])


def test_scan_route_starts_a_job_and_status_reports_it(admin_client, admin):
    _add_media(admin[0], 'a', _gradient())
    resp = admin_client.post('/admin/duplicates/scan', data={})
    assert resp.status_code == 302
    _wait_for_scan()
    status = admin_client.get('/admin/duplicates/status').get_json()
    assert status['state'] == 'done' and status['coverage']['hashed'] == 1


def test_scan_route_answers_the_page_in_json(admin_client, admin):
    _add_media(admin[0], 'a', _gradient())
    payload = admin_client.post('/admin/duplicates/scan', json={}).get_json()
    assert payload['started'] is True and payload['status']['running'] in (True, False)
    _wait_for_scan()

    again = admin_client.post('/admin/duplicates/scan', json={})
    assert again.status_code == 200
    assert again.get_json()['reason'] == 'nothing'


def test_scan_route_passes_the_options_through(admin_client, monkeypatch):
    started = []
    monkeypatch.setattr(dupes, 'start_scan', lambda options, uid: started.append(options) or {
        'started': False, 'reason': 'busy', 'job_id': None, 'message': 'busy'})
    resp = admin_client.post('/admin/duplicates/scan',
                             data={'rehash': '1', 'retry_failed': '1'})
    assert started == [{'rehash': True, 'retry_failed': True}]
    assert resp.status_code == 302
    assert admin_client.post('/admin/duplicates/scan', json={}).status_code == 409


def test_the_groups_view_reads_the_query_string_as_is(admin_client, monkeypatch):
    seen = []
    real = dupes.find_groups
    monkeypatch.setattr(dupes, 'find_groups',
                        lambda params: seen.append(params) or real(params))
    admin_client.get('/admin/duplicates/groups?threshold=3&types=gif,video'
                     '&cross_uploader_only=on&page=2')
    assert seen[0]['threshold'] == 3 and seen[0]['types'] == ['gif', 'video']
    assert seen[0]['cross_uploader_only'] is True


def test_panels_render_the_side_sections(admin_client, admin):
    uid = admin[0]
    keeper = _add_media(uid, 'a', _gradient())
    loser = _add_media(uid, 'b', _gradient())
    _run_scan(uid)
    dupes.quarantine_group(keeper, [loser], False, uid)
    data = admin_client.get('/admin/duplicates/panels').get_json()
    assert data['quarantine_count'] == 1
    assert f'#{loser}' in data['quarantine']
    assert 'Not duplicates' in data['dismissed']
    assert data['errors'].strip() == '' and data['failed'] == 0


def test_undo_restores_a_resolved_group_in_json(admin_client, admin):
    uid = admin[0]
    keeper = _add_media(uid, 'a', _gradient())
    loser = _add_media(uid, 'b', _gradient())
    _run_scan(uid)
    resp = admin_client.post('/admin/duplicates/resolve',
                             json={'keep_id': keeper, 'ids': [keeper, loser]})
    assert resp.get_json()['quarantined'] == 1
    undo = admin_client.post('/admin/duplicates/quarantine/restore',
                             json={'ids': [loser]})
    assert undo.get_json() == {'restored': 1}
    assert dupes_db.quarantined_ids() == set()
    assert admin_client.post('/admin/duplicates/quarantine/restore',
                             json={'ids': []}).status_code == 400


def test_undo_also_takes_back_the_merged_tags(admin_client, admin):
    uid = admin[0]
    keeper = _add_media(uid, 'a', _gradient(), tags='keeper')
    loser = _add_media(uid, 'b', _gradient(), tags='extra')
    _run_scan(uid)
    keeper_before = get_media_by_id(keeper)['tags']
    resp = admin_client.post('/admin/duplicates/resolve', json={
        'keep_id': keeper, 'ids': [keeper, loser], 'merge_tags': True}).get_json()
    assert 'extra' in resp['merged_tags']
    assert 'extra' in get_media_by_id(keeper)['tags'].split(',')

    admin_client.post('/admin/duplicates/quarantine/restore', json={
        'ids': [loser], 'keep_id': keeper, 'merged_tags': resp['merged_tags']})
    assert get_media_by_id(keeper)['tags'] == keeper_before
    assert 'extra' in get_media_by_id(loser)['tags'].split(',')


def test_undo_brings_back_a_dismissed_group_in_json(admin_client, admin):
    uid = admin[0]
    a = _add_media(uid, 'a', _gradient())
    b = _add_media(uid, 'b', _gradient())
    c = _add_media(uid, 'c', _gradient())
    admin_client.post('/admin/duplicates/dismiss', json={'ids': [a, b, c]})
    assert len(dupes_db.fetch_dismissed_pairs()) == 3
    undo = admin_client.post('/admin/duplicates/undismiss', json={'ids': [a, b, c]})
    assert undo.get_json() == {'restored': 3}
    assert dupes_db.fetch_dismissed_pairs() == set()


def test_resolve_route_validates_its_body(admin_client):
    assert admin_client.post('/admin/duplicates/resolve',
                             json={'ids': []}).status_code == 400
    assert admin_client.post('/admin/duplicates/resolve',
                             json={'ids': [1, 2], 'keep_id': 9}).status_code == 400
    assert admin_client.post('/admin/duplicates/dismiss',
                             json={'ids': [1]}).status_code == 400


def test_export_csv_lists_every_group_member(admin_client, admin):
    uid = admin[0]
    original = _gradient()
    _add_media(uid, 'a', original)
    _add_media(uid, 'b', original.copy())
    _run_scan(uid)

    resp = admin_client.get('/admin/duplicates/export.csv')
    assert resp.status_code == 200
    assert resp.mimetype == 'text/csv'
    body = resp.get_data(as_text=True)
    assert 'keep' in body and 'duplicate' in body
    assert len(body.strip().splitlines()) == 3  # header + two members


def test_quarantine_routes_act_on_the_ticked_items_only(admin_client, admin):
    """Restore and purge take either 'all' or the ticked ids, and a form
    with nothing ticked changes nothing."""
    uid = admin[0]
    original = _gradient()
    keeper = _add_media(uid, 'a', original)
    one = _add_media(uid, 'b', original.copy())
    two = _add_media(uid, 'c', original.copy())
    _run_scan(uid)
    dupes.quarantine_group(keeper, [one, two], False, uid)

    def quarantined():
        return {row[0] for row in dupes_db.fetch_quarantine()}

    for action in ('restore', 'purge'):
        resp = admin_client.post(f'/admin/duplicates/quarantine/{action}',
                                 data={}, follow_redirects=True)
        assert b'Nothing selected.' in resp.data
    assert quarantined() == {one, two}

    admin_client.post('/admin/duplicates/quarantine/restore',
                      data={'media_id': str(one)})
    assert quarantined() == {two}
    admin_client.post('/admin/duplicates/quarantine/purge',
                      data={'media_id': str(two)})
    assert quarantined() == set()
    assert get_media_by_id(one) is not None and get_media_by_id(two) is None


def test_purge_route_deletes_quarantined_items(admin_client, admin):
    uid = admin[0]
    original = _gradient()
    keeper = _add_media(uid, 'a', original)
    loser = _add_media(uid, 'b', original.copy())
    _run_scan(uid)
    dupes.quarantine_group(keeper, [loser], False, uid)

    resp = admin_client.post('/admin/duplicates/quarantine/purge',
                             data={'all': '1'}, follow_redirects=True)
    assert resp.status_code == 200
    assert get_media_by_id(loser) is None
