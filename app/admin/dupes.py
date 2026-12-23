"""Near-duplicate finder — the engine behind the admin Duplicates tab.

Two halves:

  1. **The scan.** Fingerprints every public media row (app.media.phash)
     from its original file and stores the frame hashes. Only items without
     a current fingerprint are scanned, so after the first run a scan takes
     seconds. A few worker threads fingerprint in parallel — stills first,
     because they take milliseconds, then videos — while a coordinator
     thread writes the results in batches and publishes progress to the
     media.dupe_job table, where both gunicorn workers can read it.

  2. **The grouping.** Loads the fingerprint index, finds every pair of items
     within the requested distance, and builds groups around the copy worth
     keeping: every other member of a group matches *that* copy directly.
     Cheap enough (well under a second at this library's size) to run per
     request behind a short-lived cache.

Private media is out of scope by construction: nothing here ever selects a
private row, so no encrypted file is read and no private thumbnail is
exposed.

Resolving is deliberately two-step. "Resolve" only *quarantines* the losers —
it tags them and records them in media.dupe_quarantine, keeping a copy of
their original tags — and a separate, explicit purge deletes them. Every step
before the purge is reversible.
"""
import json
import logging
import os
import queue
import threading
import time
from collections import Counter, deque
from datetime import timedelta

import numpy as np

from ..config import Config
from ..db_utils import db_now
from ..media import dupes_db
from ..media.ffmpeg import Cancelled
from ..media.db import (
    delete_media,
    get_media_by_id,
    media_path,
    update_media_tags,
)
from ..media.phash import (
    ALGO_VER,
    DEFAULT_VIDEO_FRAMES,
    hash_image_file,
    hash_video_frames,
    seq_directed,
    similarity_pct,
)
from ..media.tagging import tag_list, tag_str
from ..request_parsing import form_flag

# Tags applied to a quarantined item so it is also findable in the gallery.
DUPE_TAG = 'dupe'
DUPE_OF_PREFIX = 'dupe-of:'

# Parallel fingerprinting. Each video worker drives its own ffmpeg process,
# so a few workers cut a video pass roughly by their number; past four the
# gain is small and the box has other work to do.
SCAN_WORKERS = max(1, min(4, (os.cpu_count() or 2) - 1))

# The coordinator writes results and a heartbeat this often (seconds).
_BEAT = 1.0

# A running job whose coordinator stopped heartbeating for this long is
# assumed dead (its process was killed) and its slot is released. The
# heartbeat does not depend on how long any one item takes, so this can be
# short: a restarted server frees the slot within a minute and a half.
STALE_JOB_AGE = timedelta(seconds=90)

# How long a job may go without a heartbeat before an explicit cancel gives
# up on the worker and closes the job out itself.
UNRESPONSIVE_AFTER = timedelta(seconds=15)

# The status payload flags a running job as stalled after this many seconds
# without a heartbeat, so the page can say so instead of freezing.
STALLED_AFTER = 10

# An item still running this long past its own deadline is written off as
# failed and the scan moves on without it (seconds).
_STUCK_GRACE = 30

# After a cancel, how long to wait for in-flight items before closing the
# job out anyway. Videos stop within half a second; a still mid-decode
# cannot be interrupted but takes milliseconds.
_CANCEL_GRACE = 5.0

# Seconds of wall time one worker spends per item before the first few
# have finished and real rates exist — only the opening ETA uses these.
_DEFAULT_ITEM_SECS = {'still': 0.03, 'video': 1.2}

# Frame-pair search safety valves. A library of visually flat videos (black
# intros, solid-colour screens) can produce a combinatorial explosion of
# candidate pairs; past this many the search stops and the UI says so.
# Featureless video frames are no longer hashed at all, so this is rare.
MAX_CANDIDATE_PAIRS = 250_000
# Bytes per pairwise block — sizes the chunking of the distance matrix.
_BLOCK_BYTES = 32 * 1024 * 1024

_log = logging.getLogger(__name__)

ALGOS = ('phash', 'dhash', 'ahash', 'strict')
TYPES = ('image', 'gif', 'video')
MAX_THRESHOLD = 16
DEFAULT_THRESHOLD = 8

# A match on the chosen fingerprint also needs a second fingerprint within
# the threshold plus this many bits. Real copies are close on every
# fingerprint; two unrelated pictures with a similar layout can share a pHash
# by chance (12 bits apart) while their dHash and aHash look unrelated (26
# and 29). On the live library this dropped 25 of 534 Loose matches, none of
# them copies, and no video match. 'strict' already asks both for the full
# threshold.
CONFIRM_MARGIN = 8
# chosen fingerprint -> (the one asked for the second opinion, its margin);
# indexes into the (phash, dhash, ahash) frame tuple.
_SECOND_OPINION = {'phash': (1, CONFIRM_MARGIN), 'dhash': (0, CONFIRM_MARGIN),
                   'ahash': (0, CONFIRM_MARGIN), 'strict': (1, 0)}

# The sensitivity choices the page offers, as (label, max distance in bits).
PRESETS = (
    ('Exact copies', 2),
    ('Strict', 5),
    ('Balanced', DEFAULT_THRESHOLD),
    ('Loose', 12),
)

_GROUP_CACHE_TTL = 120
_group_cache = {}
_group_cache_lock = threading.Lock()


# ── Parameters ─────────────────────────────────────────────────────────────
def normalize_params(raw):
    """Coerce untrusted query input into a valid set of match settings.

    Every value is clamped to a known-good choice rather than rejected, so a
    hand-edited request can never put the matcher into an undefined state.
    These only decide how the existing fingerprints are grouped and shown;
    changing them never needs a scan.
    """
    def _one_of(value, choices, default):
        value = (value or '').strip().lower()
        return value if value in choices else default

    def _int(key, default):
        try:
            return int(raw.get(key, default))
        except (TypeError, ValueError):
            return default

    types = [t for t in (raw.get('types') or '').split(',') if t in TYPES]
    threshold = _int('threshold', DEFAULT_THRESHOLD)
    min_group = _int('min_group', 2)
    return {
        'algo': _one_of(raw.get('algo'), ALGOS, 'phash'),
        'threshold': max(0, min(MAX_THRESHOLD, threshold)),
        'types': types or list(TYPES),
        'min_group': max(2, min(50, min_group)),
        'cross_uploader_only': form_flag(raw.get('cross_uploader_only')),
        'sort': _one_of(raw.get('sort'),
                        ('similarity', 'wasted', 'size', 'newest'), 'similarity'),
    }


def scan_options(raw):
    """What a scan should cover, from untrusted form or JSON input.

    By default only items without a current fingerprint. `rehash` redoes
    every item (each keeps its old fingerprint until its new one is
    written, so a cancelled rescan loses nothing); `retry_failed` also
    retries the items recorded as unreadable.
    """
    return {
        'rehash': form_flag(raw.get('rehash')),
        'retry_failed': form_flag(raw.get('retry_failed')),
    }


# ── The scan ───────────────────────────────────────────────────────────────
def _kind(ftype):
    return 'video' if ftype == 'video' else 'still'


def _fingerprint(row, keepalive=None):
    """Fingerprint one media row from its original file.

    Returns (frames, width, height, bytes). Stills are decoded at reduced
    scale (app.media.phash); videos are sampled frame by frame through
    ffmpeg subprocesses that die at the deadline or on cancel — the
    thumbnail worker and the staging scanner decode the same untrusted
    video with the same hazard.
    """
    path = media_path(row.filepath)
    if not os.path.isfile(path):
        raise FileNotFoundError('media file missing')
    if row.ftype == 'video':
        frames, width, height = hash_video_frames(
            path, DEFAULT_VIDEO_FRAMES, Config.DUPE_ITEM_TIMEOUT, keepalive)
    else:
        frames, width, height = hash_image_file(path)
    return frames, width, height, os.path.getsize(path)


def _file_bytes(filepath):
    try:
        return os.path.getsize(media_path(filepath))
    except OSError:
        return None


def plan_scan(options):
    """(todo, up_to_date): the rows to fingerprint, stills first, and how
    many public rows already have a current fingerprint and are left be."""
    rows = dupes_db.fetch_public_media()
    if options['rehash']:
        todo = list(rows)
    else:
        ok, failed = dupes_db.fetch_index_state(ALGO_VER)
        todo = [r for r in rows if r.id not in ok
                and (options['retry_failed'] or r.id not in failed)]
    # Stills take milliseconds: doing them first makes most of a library
    # comparable within the first minute, while the videos carry on.
    todo.sort(key=lambda r: (r.ftype == 'video', r.id))
    return todo, len(rows) - len(todo)


def start_scan(options, user_id):
    """Claim the single scan slot and start the scan in the background.

    Returns {'started': bool, 'reason': None|'busy'|'nothing',
    'job_id': int|None, 'message': str}.
    """
    dupes_db.reap_stale_jobs(STALE_JOB_AGE)
    if dupes_db.fetch_running_job():
        return {'started': False, 'reason': 'busy', 'job_id': None,
                'message': 'A scan is already running.'}
    todo, up_to_date = plan_scan(options)
    if not todo:
        return {'started': False, 'reason': 'nothing', 'job_id': None,
                'message': 'Nothing to scan: every item is already fingerprinted.'}

    scan = _Scan(todo, up_to_date)
    job_id = dupes_db.claim_job(json.dumps(options), len(todo), user_id,
                                up_to_date, json.dumps(scan.detail()))
    if job_id is None:
        return {'started': False, 'reason': 'busy', 'job_id': None,
                'message': 'A scan is already running.'}
    scan.job_id = job_id
    threading.Thread(target=scan.run, name='dupe-scan', daemon=True).start()
    return {'started': True, 'reason': None, 'job_id': job_id,
            'message': f'Scanning {len(todo)} item(s).'}


class _Scan:
    """One scan: a coordinator (the thread that calls `run`) and
    SCAN_WORKERS daemon worker threads.

    Workers take rows off a shared queue, fingerprint them and hand the
    outcome back on a result queue. Only the coordinator touches the
    database: it writes results in batches and, once a second, the job's
    counters, live detail and heartbeat — whatever a single item is doing,
    so a slow video can neither freeze the progress bar nor get the job
    reaped as dead. The workers are daemon threads, so a server shutdown
    never waits for them.

    The job row MUST reach a terminal state on every exit path. When it
    doesn't, the single-runner slot stays occupied by a job whose worker no
    longer exists, the progress bar freezes, and Cancel has nothing left to
    talk to. So finalisation lives in `finally` and is itself guarded.
    """

    def __init__(self, todo, up_to_date, workers=None):
        self.job_id = None
        self.queue = deque(todo)
        self.up_to_date = up_to_date
        self.workers = workers or SCAN_WORKERS
        self.todo = Counter(_kind(r.ftype) for r in todo)
        self.done = Counter()
        self.first_start = {}           # kind -> monotonic start of its first item
        self.running = {}               # media id -> (row, monotonic start)
        self.abandoned = set()          # ids written off as stuck
        self.results = queue.Queue()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.taken = self.settled = 0
        self.hashed = self.failed = 0
        self.ok_batch, self.err_batch = [], []
        self.started = time.monotonic()
        self.state, self.error = 'done', None

    # ── worker side ────────────────────────────────────────────────────
    def _take(self):
        with self.lock:
            if self.stop.is_set() or not self.queue:
                return None
            self.taken += 1
            return self.queue.popleft()

    def _keepalive(self):
        return not self.stop.is_set()

    def _work(self):
        while True:
            row = self._take()
            if row is None:
                return
            now = time.monotonic()
            self.first_start.setdefault(_kind(row.ftype), now)
            self.running[row.id] = (row, now)
            try:
                outcome = (_fingerprint(row, self._keepalive), None)
            except Exception as exc:
                outcome = (None, exc)
            finally:
                self.running.pop(row.id, None)
            self.results.put((row, *outcome))

    # ── coordinator side ───────────────────────────────────────────────
    def _collect(self, row, result, exc):
        if row.id in self.abandoned:
            return                      # already written off as failed
        with self.lock:
            self.settled += 1
        if isinstance(exc, Cancelled):
            return                      # cut short by the cancel: not done
        if exc is not None:
            # One unreadable file must never end the run: record it against
            # the row so incremental scans skip it, and move on.
            _log.warning("dupes: fingerprint failed for media %s: %s",
                         row.id, exc)
            # Decoder messages quote the file's full server path; the
            # table on the page already shows the file name.
            message = str(exc).replace(Config.UPLOAD_FOLDER.rstrip(os.sep) + os.sep, '')
            self.err_batch.append((row.id, row.ftype,
                                   f"{type(exc).__name__}: {message}"))
            self.failed += 1
        else:
            frames, width, height, size = result
            self.ok_batch.append((row.id, frames, width, height, size,
                                  row.ftype))
            self.hashed += 1
        self.done[_kind(row.ftype)] += 1

    def _drain(self, timeout):
        try:
            self._collect(*self.results.get(timeout=timeout))
            while True:
                self._collect(*self.results.get_nowait())
        except queue.Empty:
            pass

    def _abandon_stuck(self, now):
        limit = Config.DUPE_ITEM_TIMEOUT + _STUCK_GRACE
        for mid, (row, since) in list(self.running.items()):
            if now - since > limit and mid not in self.abandoned:
                self.abandoned.add(mid)
                self.running.pop(mid, None)
                with self.lock:
                    self.settled += 1
                self.err_batch.append((mid, row.ftype,
                                       'TimeoutError: the decoder stopped responding'))
                self.failed += 1
                self.done[_kind(row.ftype)] += 1

    def _eta(self, now):
        eta = 0.0
        for kind in ('still', 'video'):
            left = self.todo[kind] - self.done[kind]
            if left <= 0:
                continue
            done = self.done[kind]
            if done >= 3 and kind in self.first_start:
                per_item = (now - self.first_start[kind]) / done
            else:
                per_item = _DEFAULT_ITEM_SECS[kind] / self.workers
            eta += left * per_item
        return round(eta)

    def detail(self):
        """The live JSON the progress panel shows."""
        now = time.monotonic()
        stills_left = self.todo['still'] - self.done['still']
        current = sorted(self.running.values(), key=lambda rs: rs[1])
        elapsed = now - self.started
        processed = self.hashed + self.failed
        return {
            'phase': 'stills' if stills_left > 0 else 'videos',
            'todo': dict(still=self.todo['still'], video=self.todo['video']),
            'done': dict(still=self.done['still'], video=self.done['video']),
            'current': [{'id': row.id, 'ftype': row.ftype,
                         'secs': round(now - since)}
                        for row, since in current],
            'workers': self.workers,
            'eta': self._eta(now),
            'rate': round(processed / elapsed, 2) if elapsed > 0 else None,
        }

    def _flush(self):
        ok, err = self.ok_batch, self.err_batch
        self.ok_batch, self.err_batch = [], []
        dupes_db.store_results(ok, err, ALGO_VER)

    def _beat(self):
        """Write results and progress; False once a cancel is requested."""
        self._flush()
        return dupes_db.update_job_progress(
            self.job_id, self.hashed + self.failed, self.hashed,
            self.up_to_date, self.failed, json.dumps(self.detail()))

    def run(self):
        stop_at = None
        saved = False
        try:
            for i in range(self.workers):
                threading.Thread(target=self._work, name=f'dupe-scan-{i}',
                                 daemon=True).start()
            last_beat = time.monotonic()
            while True:
                self._drain(0.25)
                now = time.monotonic()
                self._abandon_stuck(now)
                if now - last_beat >= _BEAT:
                    last_beat = now
                    if not self._beat():
                        self.state = 'cancelled'
                        self.stop.set()
                with self.lock:
                    idle = self.settled == self.taken and (
                        not self.queue or self.stop.is_set())
                if idle:
                    break
                if self.stop.is_set():
                    stop_at = stop_at or now
                    if now - stop_at > _CANCEL_GRACE:
                        break
            self._drain(0)
            self.running.clear()
            # The last batch is written here, inside the try: results that
            # cannot be saved make the scan an error, not a "done".
            self._beat()
            saved = True
        except Exception as exc:
            self.state, self.error = 'error', exc
        finally:
            self.stop.set()
            self.running.clear()
            if not saved:
                try:
                    self._beat()
                except Exception:
                    _log.exception("dupes: could not save the last results "
                                   "of scan job %s", self.job_id)
            try:
                dupes_db.finish_job(self.job_id, self.state, self.error)
            except Exception:
                _log.exception("dupes: could not finalise scan job %s",
                               self.job_id)
            if self.error is not None:
                _log.error("dupes: scan job %s failed: %s", self.job_id,
                           self.error, exc_info=self.error)
            invalidate_groups()


def cancel_scan():
    """Ask the scan to stop — and stop it ourselves if it can't answer.

    Normally the coordinator notices `cancel_requested` at its next
    heartbeat (within a second) and exits cleanly. If it has already died,
    nothing would ever read the flag and the job would sit 'running' until
    the stale-job reaper caught it, with Cancel appearing to do nothing. So
    a cancel against a scan that has gone quiet closes the job out directly.
    """
    if not dupes_db.request_cancel():
        return False
    dupes_db.finish_unresponsive_job(
        UNRESPONSIVE_AFTER, 'cancelled',
        'cancelled after the scan stopped responding')
    return True


def _iso(value):
    return value.isoformat() if value else None


def scan_status():
    """Progress payload for the poller."""
    dupes_db.reap_stale_jobs(STALE_JOB_AGE)
    job = dupes_db.fetch_running_job() or dupes_db.fetch_last_job()
    coverage = dupes_db.coverage_stats(ALGO_VER)
    payload = {
        'running': False,
        'state': 'idle',
        'coverage': {**coverage,
                     'last_hashed_at': _iso(coverage['last_hashed_at'])},
    }
    if not job:
        return payload

    now = db_now()
    running = job['state'] == 'running'
    try:
        detail = json.loads(job['detail']) if job['detail'] else {}
    except ValueError:
        detail = {}
    beat_age = ((now - job['heartbeat']).total_seconds()
                if job['heartbeat'] else None)
    lag = max(0.0, beat_age or 0.0) if running else 0.0

    total = job['total'] or 0
    processed = job['processed'] or 0
    elapsed = None
    if job['started_at']:
        end = now if running else (job['finished_at'] or job['heartbeat']
                                   or job['started_at'])
        elapsed = max(0.0, (end - job['started_at']).total_seconds())
    eta = detail.get('eta')
    if running and eta is not None:
        eta = max(0, round(eta - lag))
    current = [{**c, 'secs': round(c.get('secs', 0) + lag)}
               for c in (detail.get('current') or [])] if running else []
    payload.update({
        'running': running,
        'state': job['state'],
        'job_id': job['id'],
        'total': total,
        'processed': processed,
        'hashed': job['hashed'],
        'skipped': job['skipped'],
        'failed': job['failed'],
        'percent': round(min(100.0, processed / total * 100), 1) if total else 100.0,
        'cancel_requested': bool(job['cancel_requested']),
        'stalled': running and beat_age is not None and beat_age > STALLED_AFTER,
        'error': job['error'],
        'elapsed': round(elapsed) if elapsed is not None else None,
        'eta': eta if running else None,
        'phase': detail.get('phase') if running else None,
        'todo': detail.get('todo'),
        'done': detail.get('done'),
        'current': current,
        'workers': detail.get('workers'),
        'rate': detail.get('rate'),
        'options': json.loads(job['params']) if job['params'] else None,
        'started_at': _iso(job['started_at']),
        'finished_at': _iso(job['finished_at']),
    })
    return payload


# ── Matching ───────────────────────────────────────────────────────────────
def _hash_columns(frames, algo):
    """The hash column(s) the requested algorithm compares on."""
    if algo == 'dhash':
        return [np.array([f[2] for f in frames], dtype=np.uint64)]
    if algo == 'ahash':
        return [np.array([f[3] for f in frames], dtype=np.uint64)]
    if algo == 'strict':
        # Both pHash and dHash must agree — the pair distance is the worse
        # of the two, so a coincidental match on one hash is not enough.
        return [np.array([f[1] for f in frames], dtype=np.uint64),
                np.array([f[2] for f in frames], dtype=np.uint64)]
    return [np.array([f[1] for f in frames], dtype=np.uint64)]


def _candidate_pairs(frames, algo, threshold):
    """Media-id pairs with at least one frame pair within `threshold`.

    Exact, not approximate: the frame array is scanned pairwise in blocks
    sized to a fixed memory budget. At this library's size (~10k frames,
    50M comparisons) numpy does it in well under a second, which is why no
    LSH banding is needed.

    Returns (pairs, truncated).
    """
    n = len(frames)
    if n < 2:
        return set(), False
    owners = np.array([f[0] for f in frames], dtype=np.int64)
    columns = _hash_columns(frames, algo)

    block = max(1, min(n, _BLOCK_BYTES // (n * 8)))
    pairs = set()
    truncated = False
    for start in range(0, n, block):
        stop = min(n, start + block)
        dist = None
        for col in columns:
            d = np.bitwise_count(col[start:stop, None] ^ col[None, :])
            dist = d if dist is None else np.maximum(dist, d)
        # Upper triangle only, and never a frame against another frame of
        # the same item.
        rows = np.arange(start, stop)[:, None]
        cols = np.arange(n)[None, :]
        hit = (dist <= threshold) & (cols > rows) & \
              (owners[start:stop, None] != owners[None, :])
        rows_i, cols_j = np.nonzero(hit)
        # Bound the work per block too: a wall of visually identical frames
        # can hit millions of times, and only the pair budget matters.
        budget = MAX_CANDIDATE_PAIRS - len(pairs) + 1
        if len(rows_i) > budget:
            rows_i, cols_j = rows_i[:budget], cols_j[:budget]
            truncated = True
        left, right = owners[start + rows_i], owners[cols_j]
        pairs.update(zip(np.minimum(left, right).tolist(),
                         np.maximum(left, right).tolist()))
        if truncated or len(pairs) > MAX_CANDIDATE_PAIRS:
            truncated = True
            break
    return pairs, truncated


class _UnionFind:
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:      # path compression
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def suggest_keeper(items):
    """The item a group should keep: most pixels, then largest file, then
    most tags, then oldest (lowest id)."""
    return min(items, key=lambda it: (
        -((it['width'] or 0) * (it['height'] or 0)),
        -(it['bytes'] or 0),
        -len(tag_list(it['tags'])),
        it['id'],
    ))


def keeper_groups(ids, neighbours, items, parts=None):
    """Split one connected cluster into groups built around a keeper.

    Matching is not transitive: A can look like B and B like C while A and
    C look nothing alike. Grouping whole clusters let such a chain grow
    into one group whose "duplicates" were never compared with the copy
    being kept — and resolving it would have quarantined them anyway. Here
    each group is the best copy of what is left plus the items that match
    *it* directly; the rest of the cluster is grouped again on its own.

    `parts` maps an item to the longer items it is only a part of (a short
    clip inside a longer video). Such an item is never the keeper while one
    of those is left: it may have more pixels, but keeping it would put the
    whole video in quarantine.

    Yields (member_ids, keeper_id).
    """
    parts = parts or {}
    remaining = set(ids)
    while len(remaining) >= 2:
        whole = [m for m in remaining if not parts.get(m, set()) & remaining]
        keeper = suggest_keeper([items[m] for m in whole or remaining])['id']
        members = {keeper} | (neighbours.get(keeper, set()) & remaining)
        if len(members) < 2:
            remaining.discard(keeper)
            continue
        yield sorted(members), keeper
        remaining -= members


def _index_fingerprint(coverage, dismissed, quarantined):
    last = coverage['last_hashed_at']
    return (coverage['hashed'], coverage['failed'],
            last.isoformat() if last else None,
            len(dismissed), len(quarantined))


def invalidate_groups():
    with _group_cache_lock:
        _group_cache.clear()


def find_groups(params):
    """Group near-duplicates under `params`.

    Returns a dict with `groups`, `stats` and `truncated`. Cached briefly and
    keyed on the parameters plus a fingerprint of the index, so a finished
    scan, a dismissal or a quarantine change is picked up immediately.
    """
    coverage = dupes_db.coverage_stats(ALGO_VER)
    dismissed = dupes_db.fetch_dismissed_pairs()
    quarantined = dupes_db.quarantined_ids()
    key = (params['algo'], params['threshold'], tuple(sorted(params['types'])),
           params['min_group'], params['cross_uploader_only'], params['sort'],
           _index_fingerprint(coverage, dismissed, quarantined))

    now = time.monotonic()
    with _group_cache_lock:
        hit = _group_cache.get(key)
        if hit and now - hit[0] < _GROUP_CACHE_TTL:
            return hit[1]

    result = _compute_groups(params, dismissed, quarantined)
    with _group_cache_lock:
        if len(_group_cache) > 8:
            _group_cache.clear()
        _group_cache[key] = (now, result)
    return result


def _compute_groups(params, dismissed, quarantined):
    from ..auth.db import fetch_all_users

    threshold = params['threshold']
    frames, meta = dupes_db.fetch_index(ALGO_VER)
    media_rows = {r[0]: r for r in dupes_db.fetch_public_media()}
    usernames = {uid: name for uid, name, _admin in fetch_all_users()}

    # Quarantined items are already resolved — keep them out of the grid so
    # a group does not reappear the moment it is dealt with.
    ftype = {mid: meta[mid][5] or 'image' for mid in meta}
    keep = {mid for mid in meta
            if mid not in quarantined
            and mid in media_rows
            and ftype[mid] in params['types']}
    frames = [f for f in frames if f[0] in keep]

    pairs, truncated = _candidate_pairs(frames, params['algo'], threshold)

    by_media = {}
    for mid, ph, dh, ah in frames:
        by_media.setdefault(mid, []).append((ph, dh, ah))

    # Which hash the sequence distance is measured on (index into the frame
    # tuple); 'strict' reports on pHash, having already required both.
    hash_idx = {'dhash': 1, 'ahash': 2}.get(params['algo'], 0)
    second_idx, margin = _SECOND_OPINION[params['algo']]

    # (a, b) -> (distance it matched at, the id that is only a part of the
    # other, or None for a full match)
    scored = {}
    parts = {}      # id -> the longer items it is a part of
    neighbours = {}
    uf = _UnionFind()
    for a, b in pairs:
        if (a, b) in dismissed:
            continue
        # A photo is never a copy of a video. A frame grab matches one of
        # the clip's frames closely, but neither can stand in for the other.
        if {ftype[a], ftype[b]} == {'image', 'video'}:
            continue
        seq_a = [f[hash_idx] for f in by_media.get(a, ())]
        seq_b = [f[hash_idx] for f in by_media.get(b, ())]
        a_in_b, b_in_a = seq_directed(seq_a, seq_b)
        d_sym = (a_in_b + b_in_a) / 2
        if d_sym <= threshold:
            distance, part = d_sym, None
        elif min(a_in_b, b_in_a) <= threshold:
            # One is a segment of the other (a short clip, or a GIF, inside
            # a longer video): the overall distance is large, the overlap is
            # not.
            distance = min(a_in_b, b_in_a)
            part = a if a_in_b < b_in_a else b
        else:
            continue
        # Second opinion, measured the same way (whole, or part-in-whole).
        a_in_b, b_in_a = seq_directed(
            [f[second_idx] for f in by_media.get(a, ())],
            [f[second_idx] for f in by_media.get(b, ())])
        second = ((a_in_b + b_in_a) / 2 if part is None
                  else a_in_b if part == a else b_in_a)
        if second > threshold + margin:
            continue
        scored[(a, b)] = (distance, part)
        if part is not None:
            parts.setdefault(part, set()).add(b if part == a else a)
        neighbours.setdefault(a, set()).add(b)
        neighbours.setdefault(b, set()).add(a)
        uf.union(a, b)

    clusters = {}
    for mid in neighbours:
        clusters.setdefault(uf.find(mid), []).append(mid)
    items_by_id = {mid: _item(mid, meta, media_rows, usernames)
                   for mid in neighbours}

    groups = []
    for ids in clusters.values():
        for members, keeper_id in keeper_groups(ids, neighbours, items_by_id, parts):
            if len(members) < params['min_group']:
                continue
            items = [items_by_id[m] for m in members]
            uploaders = {it['uploader'] for it in items}
            if params['cross_uploader_only'] and len(uploaders) < 2:
                continue
            groups.append(_group(items, keeper_id, scored, uploaders))

    if params['sort'] == 'newest':
        groups.sort(key=lambda g: g['newest'], reverse=True)
    else:
        groups.sort(key={
            'similarity': lambda g: (-g['similarity'], -g['wasted']),
            'wasted': lambda g: (-g['wasted'], -g['similarity']),
            'size': lambda g: (-g['size'], -g['similarity']),
        }[params['sort']])

    return {
        'groups': groups,
        'truncated': truncated,
        'stats': {
            'groups': len(groups),
            'items': sum(g['size'] for g in groups),
            'redundant': sum(g['size'] - 1 for g in groups),
            'wasted': sum(g['wasted'] for g in groups),
            'compared': len(keep),
            'cross_uploader': sum(1 for g in groups if g['cross_uploader']),
        },
    }


def _group(items, keeper_id, scored, uploaders):
    """The payload for one group; each item carries how closely it matches
    the keeper."""
    worst = 0.0
    for it in items:
        it['suggested'] = it['id'] == keeper_id
        if it['suggested']:
            it['similarity'], it['subset'] = 100.0, False
            continue
        pair = (min(keeper_id, it['id']), max(keeper_id, it['id']))
        distance, part = scored[pair]
        it['similarity'] = similarity_pct(distance)
        it['subset'] = part == it['id']
        worst = max(worst, distance)
    ids = [it['id'] for it in items]
    wasted = sum(it['bytes'] or 0 for it in items if it['id'] != keeper_id)
    return {
        'key': f"g{min(ids)}",
        'ids': ids,
        'items': items,
        'keeper_id': keeper_id,
        'similarity': similarity_pct(worst),
        'distance': round(worst, 2),
        'wasted': wasted,
        'size': len(items),
        'types': sorted({it['ftype'] for it in items}),
        'uploaders': sorted(uploaders),
        'cross_uploader': len(uploaders) > 1,
        'has_subset': any(it['subset'] for it in items),
        'newest': max((it['upload_date'] or '' for it in items), default=''),
    }


def _item(mid, meta, media_rows, usernames):
    _source, frames, width, height, bytes_, ftype, _hashed_at = meta[mid]
    _id, filepath, thumb, uploaded_by, upload_date, tags, _ftype = media_rows[mid]
    return {
        'id': mid,
        'filepath': os.path.basename(filepath or ''),
        'thumb': os.path.basename(thumb or ''),
        'tags': tags or '',
        'uploader': usernames.get(uploaded_by, 'Unknown'),
        'uploader_id': uploaded_by,
        'upload_date': upload_date.isoformat() if upload_date else None,
        'width': width,
        'height': height,
        'bytes': bytes_,
        'ftype': ftype or 'image',
        'frames': frames,
        'suggested': False,
        'similarity': 100.0,
        'subset': False,
    }


# ── Resolving: quarantine, restore, purge ──────────────────────────────────
def _is_marker(tag):
    return tag == DUPE_TAG or tag.startswith(DUPE_OF_PREFIX)


def quarantine_group(keep_id, loser_ids, merge_tags, user_id, distance=None):
    """Step one of the resolve: mark the losers, never delete them.

    Each loser keeps its files and its row; it gains the `dupe` and
    `dupe-of:<keeper>` tags (so it is also findable in the gallery) and a
    quarantine record holding its exact previous tag string. With
    `merge_tags` the losers' tags are unioned onto the keeper first, so
    purging later cannot lose tagging work.

    A keeper that is itself in the quarantine (a page left open while the
    group was resolved the other way round) is refused: a purge would then
    delete every copy.

    Returns (quarantined, failed).
    """
    keeper = get_media_by_id(keep_id)
    if not keeper or keep_id in dupes_db.quarantined_ids():
        return 0, len(loser_ids)

    merged = tag_list(keeper['tags'])
    quarantined = failed = 0
    for mid in loser_ids:
        if mid == keep_id:
            continue
        row = get_media_by_id(mid)
        if not row:
            failed += 1
            continue
        original = row['tags'] or ''
        if merge_tags:
            for tag in tag_list(original):
                if not _is_marker(tag) and tag not in merged:
                    merged.append(tag)
        marked = [t for t in tag_list(original) if not _is_marker(t)]
        marked += [DUPE_TAG, f'{DUPE_OF_PREFIX}{keep_id}']
        if not update_media_tags(mid, tag_str(marked), user_id, is_admin=True):
            failed += 1
            continue
        dupes_db.add_quarantine(mid, keep_id, distance, user_id, original)
        quarantined += 1

    if merge_tags and quarantined:
        update_media_tags(keep_id, tag_str(merged), user_id, is_admin=True)
    if quarantined:
        invalidate_groups()
    return quarantined, failed


def restore_quarantine(ids, user_id):
    """Undo a quarantine: the original tag string is written back verbatim."""
    rows = dupes_db.fetch_quarantine_rows(ids)
    restored = 0
    for mid, tags_backup, _keeper in rows:
        if get_media_by_id(mid) and update_media_tags(
                mid, tags_backup or '', user_id, is_admin=True):
            restored += 1
    dupes_db.remove_quarantine([r[0] for r in rows])
    if rows:
        invalidate_groups()
    return restored


def unmerge_tags(keeper_id, tags, user_id):
    """Take back tags a resolve copied onto its keeper — the other half of
    an immediate Undo. Only the named tags go: anything else on the keeper,
    including tags added since, stays."""
    keeper = get_media_by_id(keeper_id)
    drop = set(tags or ())
    if not keeper or not drop:
        return False
    kept = [t for t in tag_list(keeper['tags']) if t not in drop]
    return update_media_tags(keeper_id, tag_str(kept), user_id, is_admin=True)


def _kept_copy_exists(mid, keeper_of):
    """Whether the copy kept instead of the quarantined item `mid` is still
    there, file included. `keeper_of` maps every quarantined id to its
    keeper; a keeper that was quarantined later in favour of a third copy
    is followed to that one."""
    seen = set()
    while mid in keeper_of and mid not in seen:
        seen.add(mid)
        mid = keeper_of[mid]
    if mid is None or mid in keeper_of:     # deleted, or a circle
        return False
    row = get_media_by_id(mid)
    return bool(row) and os.path.isfile(media_path(row['filepath']))


def purge_quarantine(ids, user_id):
    """Step two: permanently delete quarantined items, files and all.

    Deletion goes through media.db.delete_media, which removes the media
    file and the thumbnail as well as the row — so a purge leaves no orphans
    behind for the integrity check to find.

    An item whose kept copy is gone is not a duplicate any more but the
    last one, so it stays and counts as failed.

    Returns (deleted, failed, freed_bytes).
    """
    rows = dupes_db.fetch_quarantine_rows(ids)
    # Decided before anything is deleted: a deleted keeper clears the
    # keeper_id of the rows that name it.
    keeper_of = {m: k for m, _tags, k in dupes_db.fetch_quarantine_rows()}
    safe = {m for m, _tags, _k in rows if _kept_copy_exists(m, keeper_of)}
    deleted = failed = freed = 0
    for mid, _tags, _keeper in rows:
        if mid not in safe:
            failed += 1
            continue
        row = get_media_by_id(mid)
        size = _file_bytes(row['filepath']) if row else 0
        if delete_media(mid, user_id, is_admin=True):
            deleted += 1
            freed += size or 0
        else:
            failed += 1
    # Rows for deleted media cascade away; clean up any that survived a
    # failed delete only if their media row is really gone.
    leftovers = [mid for mid, _t, _k in rows if not get_media_by_id(mid)]
    dupes_db.remove_quarantine(leftovers)
    if deleted:
        invalidate_groups()
    return deleted, failed, freed


def dismiss_group(ids, user_id):
    """Mark every pair inside a group as "not duplicates"."""
    ids = sorted(set(int(i) for i in ids))
    pairs = [(a, b) for i, a in enumerate(ids) for b in ids[i + 1:]]
    added = dupes_db.dismiss_pairs(pairs, user_id)
    if added:
        invalidate_groups()
    return added


def undismiss(pairs):
    removed = dupes_db.undismiss_pairs(pairs)
    if removed:
        invalidate_groups()
    return removed


def resolve_all(groups, user_id, merge_tags=False, dry_run=True):
    """Apply the suggested keeper to every group in `groups`.

    The UI always previews first: `dry_run` reports what would happen
    without touching a single row.
    """
    would_quarantine = sum(g['size'] - 1 for g in groups)
    would_free = sum(g['wasted'] for g in groups)
    if dry_run:
        return {'groups': len(groups), 'quarantined': would_quarantine,
                'failed': 0, 'bytes': would_free, 'dry_run': True}
    quarantined = failed = 0
    for group in groups:
        losers = [i for i in group['ids'] if i != group['keeper_id']]
        q, f = quarantine_group(group['keeper_id'], losers, merge_tags,
                                user_id, group['distance'])
        quarantined += q
        failed += f
    return {'groups': len(groups), 'quarantined': quarantined, 'failed': failed,
            'bytes': would_free, 'dry_run': False}


# ── Misc helpers for the routes ────────────────────────────────────────────
# Kept because it binds ALGO_VER: the route asking for the error list has no
# business knowing which fingerprint version is current.
def hash_errors():
    return dupes_db.fetch_hash_errors(ALGO_VER)


def library_scale():
    """Rough item counts per type, so the scan form can warn about how long
    a video pass will take before it is started."""
    stored = dupes_db.count_public_media_by_type()
    return {t: stored.get(t, 0) for t in TYPES}
