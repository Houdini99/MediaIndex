"""All raw SQL for the near-duplicate finder.

Five tables, all in the media schema (see the DDL in app/db_utils.py):

    media_hash       one row per sampled frame — the fingerprint index
    media_hash_meta  per-media bookkeeping: source, algo version, size
    dupe_dismissed   pairs an admin marked "not duplicates"
    dupe_quarantine  step one of the two-step resolve
    dupe_job         scan progress, shared across gunicorn workers

Private media is never hashed and never returned by anything here: every
read joins media.media and filters `NOT is_private`.

Perceptual hashes are 64-bit unsigned; Postgres bigint is signed, so they
round-trip through to_signed/to_unsigned at the boundary.
"""
import logging

from psycopg.rows import dict_row, namedtuple_row

from ..db_utils import db_conn, db_now

_log = logging.getLogger(__name__)

_OFFSET = 1 << 63
_MASK64 = (1 << 64) - 1


# ── 64-bit unsigned ↔ signed bigint ────────────────────────────────────────
def to_signed(value):
    return (value & _MASK64) - _OFFSET


def to_unsigned(value):
    return (value + _OFFSET) & _MASK64


# ── Hash index: writes ─────────────────────────────────────────────────────
_UPSERT_META = (
    "INSERT INTO media.media_hash_meta "
    "(media_id, source, algo_ver, frames, width, height, bytes, ftype, hashed_at, error) "
    "SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s,%s "
    "WHERE EXISTS (SELECT 1 FROM media.media WHERE id=%s) "
    "ON CONFLICT (media_id) DO UPDATE SET "
    "source=EXCLUDED.source, algo_ver=EXCLUDED.algo_ver, "
    "frames=EXCLUDED.frames, width=EXCLUDED.width, height=EXCLUDED.height, "
    "bytes=EXCLUDED.bytes, ftype=EXCLUDED.ftype, "
    "hashed_at=EXCLUDED.hashed_at, error=EXCLUDED.error")
_INSERT_FRAME = (
    "INSERT INTO media.media_hash (media_id, frame_idx, phash, dhash, ahash) "
    "SELECT %s,%s,%s,%s,%s WHERE EXISTS (SELECT 1 FROM media.media WHERE id=%s)")

# Every fingerprint is computed from the original file now; the column is
# kept for the rows written before that, when the thumbnail was an option.
SOURCE = 'file'


def _write_results(conn, hashed, failed, algo_ver):
    now = db_now()
    ids = [r[0] for r in hashed] + [r[0] for r in failed]
    conn.execute("DELETE FROM media.media_hash WHERE media_id = ANY(%s)", (ids,))
    cur = conn.cursor()
    frames = [(mid, idx, to_signed(p), to_signed(d), to_signed(a), mid)
              for mid, rows, *_rest in hashed
              for idx, (p, d, a) in enumerate(rows)]
    if frames:
        cur.executemany(_INSERT_FRAME, frames)
    meta = [(mid, SOURCE, algo_ver, len(rows), width, height, bytes_, ftype,
             now, None, mid)
            for mid, rows, width, height, bytes_, ftype in hashed]
    meta += [(mid, SOURCE, algo_ver, 0, None, None, None, ftype, now,
              (error or '')[:500], mid)
             for mid, ftype, error in failed]
    if meta:
        cur.executemany(_UPSERT_META, meta)


def store_results(hashed, failed, algo_ver):
    """Write a batch of scan results in one transaction.

    `hashed` holds (media_id, frames, width, height, bytes, ftype) with
    `frames` a list of (phash, dhash, ahash) unsigned 64-bit tuples in
    sample order; `failed` holds (media_id, ftype, error). Each item's
    previous fingerprint is replaced. A failure keeps a meta row (frames=0,
    `error` set) so incremental scans do not retry a broken file on every
    run, and drops the item's stale frames so it cannot keep matching under
    an old fingerprint.

    An item deleted while the scan was running is skipped rather than
    failing the batch on its foreign key. Should the batch fail anyway, it
    is retried item by item so one bad row cannot lose the others.
    """
    if not hashed and not failed:
        return
    try:
        with db_conn() as conn:
            _write_results(conn, hashed, failed, algo_ver)
        return
    except Exception:
        _log.warning("dupes: batch write of %d result(s) failed; retrying one "
                     "by one", len(hashed) + len(failed), exc_info=True)
    for one_hashed, one_failed in ([([r], []) for r in hashed]
                                   + [([], [r]) for r in failed]):
        try:
            with db_conn() as conn:
                _write_results(conn, one_hashed, one_failed, algo_ver)
        except Exception:
            mid = (one_hashed or one_failed)[0][0]
            _log.warning("dupes: could not store the result for media %s",
                         mid, exc_info=True)


# ── Hash index: reads ──────────────────────────────────────────────────────
def fetch_public_media():
    """(id, filepath, thumb, uploaded_by, upload_date, tags, ftype) for
    every public media row — the candidate set for a scan. Named tuples, so
    the type reads as `row.ftype`."""
    with db_conn() as conn:
        cur = conn.cursor(row_factory=namedtuple_row)
        cur.execute(
            "SELECT id, filepath, thumb, uploaded_by, upload_date, tags, ftype "
            "FROM media.media WHERE NOT is_private ORDER BY id")
        return cur.fetchall()


def count_public_media_by_type():
    """{ftype: count} over the public media rows."""
    with db_conn() as conn:
        return dict(conn.execute(
            "SELECT ftype, count(*) FROM media.media WHERE NOT is_private "
            "GROUP BY ftype").fetchall())


def fetch_index_state(algo_ver):
    """(fingerprinted, failed): the ids with a usable fingerprint at this
    algorithm version, and the ids recorded as unreadable at it. A scan
    skips both unless told to retry the failures."""
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT media_id, error IS NOT NULL FROM media.media_hash_meta "
            "WHERE algo_ver=%s", (algo_ver,)).fetchall()
    ok = {mid for mid, failed in rows if not failed}
    return ok, {mid for mid, failed in rows if failed}


def fetch_index(algo_ver):
    """The comparable fingerprint index.

    Returns (frames, meta):
      frames — [(media_id, phash, dhash, ahash)] one row per sampled frame,
               unsigned, ordered by media then frame index
      meta   — {media_id: (source, frames, width, height, bytes, ftype,
                           hashed_at)}

    Private media, and anything fingerprinted under a different algorithm
    version, is excluded.
    """
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT h.media_id, h.phash, h.dhash, h.ahash "
            "FROM media.media_hash h "
            "JOIN media.media_hash_meta mm ON mm.media_id = h.media_id "
            "JOIN media.media m ON m.id = h.media_id "
            "WHERE NOT m.is_private AND mm.algo_ver = %s AND mm.error IS NULL "
            "ORDER BY h.media_id, h.frame_idx", (algo_ver,)).fetchall()
        frames = [(mid, to_unsigned(p), to_unsigned(d), to_unsigned(a))
                  for mid, p, d, a in rows]
        rows = conn.execute(
            "SELECT mm.media_id, mm.source, mm.frames, mm.width, mm.height, "
            "       mm.bytes, mm.ftype, mm.hashed_at "
            "FROM media.media_hash_meta mm "
            "JOIN media.media m ON m.id = mm.media_id "
            "WHERE NOT m.is_private AND mm.algo_ver = %s AND mm.error IS NULL",
            (algo_ver,)).fetchall()
    meta = {r[0]: tuple(r[1:]) for r in rows}
    return frames, meta


def coverage_stats(algo_ver):
    """Headline numbers for the page header: how much of the public library
    is fingerprinted, and when it was last touched."""
    with db_conn() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM media.media WHERE NOT is_private").fetchone()[0]
        hashed, failed, last = conn.execute(
            "SELECT COUNT(*) FILTER (WHERE mm.error IS NULL), "
            "       COUNT(*) FILTER (WHERE mm.error IS NOT NULL), "
            "       MAX(mm.hashed_at) "
            "FROM media.media_hash_meta mm "
            "JOIN media.media m ON m.id = mm.media_id "
            "WHERE NOT m.is_private AND mm.algo_ver = %s", (algo_ver,)).fetchone()
    return {
        'total': total,
        'hashed': hashed or 0,
        'failed': failed or 0,
        'pending': max(0, total - (hashed or 0) - (failed or 0)),
        'last_hashed_at': last,
    }


def fetch_hash_errors(algo_ver, limit=200):
    """Media that could not be fingerprinted, for the diagnostics table."""
    with db_conn() as conn:
        return conn.execute(
            "SELECT mm.media_id, m.filepath, mm.ftype, mm.error, mm.hashed_at "
            "FROM media.media_hash_meta mm "
            "JOIN media.media m ON m.id = mm.media_id "
            "WHERE mm.error IS NOT NULL AND mm.algo_ver = %s AND NOT m.is_private "
            "ORDER BY mm.media_id LIMIT %s", (algo_ver, limit)).fetchall()


# ── Dismissed pairs ────────────────────────────────────────────────────────
def _ordered(a, b):
    return (a, b) if a < b else (b, a)


def dismiss_pairs(pairs, user_id):
    """Mark (a, b) pairs as "not duplicates". Returns rows newly added."""
    rows = {_ordered(int(a), int(b)) for a, b in pairs if int(a) != int(b)}
    if not rows:
        return 0
    added = 0
    with db_conn() as conn:
        for a, b in sorted(rows):
            added += conn.execute(
                "INSERT INTO media.dupe_dismissed (a_id, b_id, dismissed_by, dismissed_at) "
                "VALUES (%s,%s,%s,%s) ON CONFLICT (a_id, b_id) DO NOTHING",
                (a, b, user_id, db_now())).rowcount
    return added


def undismiss_pairs(pairs):
    rows = {_ordered(int(a), int(b)) for a, b in pairs}
    if not rows:
        return 0
    removed = 0
    with db_conn() as conn:
        for a, b in rows:
            removed += conn.execute(
                "DELETE FROM media.dupe_dismissed WHERE a_id=%s AND b_id=%s",
                (a, b)).rowcount
    return removed


def fetch_dismissed_pairs():
    """{(a_id, b_id)} with a_id < b_id — consulted by every grouping run."""
    with db_conn() as conn:
        rows = conn.execute("SELECT a_id, b_id FROM media.dupe_dismissed").fetchall()
    return {(a, b) for a, b in rows}


def fetch_dismissed_detail(limit=500):
    """Dismissed pairs with both filenames, for the review table."""
    with db_conn() as conn:
        return conn.execute(
            "SELECT d.a_id, d.b_id, ma.filepath, mb.filepath, "
            "       d.dismissed_at, u.username "
            "FROM media.dupe_dismissed d "
            "LEFT JOIN media.media ma ON ma.id = d.a_id "
            "LEFT JOIN media.media mb ON mb.id = d.b_id "
            "LEFT JOIN users.users u ON u.id = d.dismissed_by "
            "ORDER BY d.dismissed_at DESC NULLS LAST LIMIT %s", (limit,)).fetchall()


# ── Quarantine (step one of the two-step resolve) ──────────────────────────
def add_quarantine(media_id, keeper_id, distance, user_id, tags_backup):
    with db_conn() as conn:
        cur = conn.execute(
            "INSERT INTO media.dupe_quarantine "
            "(media_id, keeper_id, distance, marked_by, marked_at, tags_backup) "
            "VALUES (%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (media_id) DO UPDATE SET "
            "keeper_id=EXCLUDED.keeper_id, distance=EXCLUDED.distance, "
            "marked_by=EXCLUDED.marked_by, marked_at=EXCLUDED.marked_at",
            (media_id, keeper_id, distance, user_id, db_now(), tags_backup))
        return cur.rowcount > 0


def quarantined_ids():
    with db_conn() as conn:
        rows = conn.execute("SELECT media_id FROM media.dupe_quarantine").fetchall()
    return {r[0] for r in rows}


def fetch_quarantine():
    """Full review list: (media_id, filepath, thumb, tags, uploader,
    keeper_id, distance, marked_at, marked_by_name, bytes)."""
    with db_conn() as conn:
        return conn.execute(
            "SELECT q.media_id, m.filepath, m.thumb, m.tags, "
            "       owner.username, q.keeper_id, q.distance, q.marked_at, "
            "       marker.username, mm.bytes "
            "FROM media.dupe_quarantine q "
            "JOIN media.media m ON m.id = q.media_id "
            "LEFT JOIN users.users owner ON owner.id = m.uploaded_by "
            "LEFT JOIN users.users marker ON marker.id = q.marked_by "
            "LEFT JOIN media.media_hash_meta mm ON mm.media_id = q.media_id "
            "ORDER BY q.marked_at DESC, q.media_id").fetchall()


def fetch_quarantine_rows(ids=None):
    """(media_id, tags_backup, keeper_id) for the given ids, or all."""
    if ids is not None and not ids:
        return []
    sql = "SELECT media_id, tags_backup, keeper_id FROM media.dupe_quarantine"
    with db_conn() as conn:
        if ids is None:
            return conn.execute(sql).fetchall()
        return conn.execute(sql + " WHERE media_id = ANY(%s)",
                            (list(ids),)).fetchall()


def remove_quarantine(ids):
    if not ids:
        return 0
    with db_conn() as conn:
        return conn.execute(
            "DELETE FROM media.dupe_quarantine WHERE media_id = ANY(%s)",
            (list(ids),)).rowcount


def quarantine_summary():
    """(count, total bytes) for the purge confirmation."""
    with db_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(mm.bytes), 0) "
            "FROM media.dupe_quarantine q "
            "LEFT JOIN media.media_hash_meta mm ON mm.media_id = q.media_id").fetchone()


# ── Scan job ───────────────────────────────────────────────────────────────
_JOB_COLUMNS = (
    "id, state, params, total, processed, hashed, skipped, failed, "
    "cancel_requested, error, started_by, started_at, heartbeat, finished_at, "
    "detail"
)


def claim_job(params, total, user_id, skipped=0, detail=None):
    """Insert a running job unless one is already running.

    `total` is the number of items the scan will fingerprint and `skipped`
    the number already up to date, which the scan leaves alone.

    Returns the job id, or None when another worker holds the slot. The
    WHERE NOT EXISTS guard covers the common case without raising; the
    partial unique index is the hard backstop for two workers inserting at
    the same instant, and its violation is caught here so the pooled
    connection is never handed back mid-abort.
    """
    from psycopg import errors
    try:
        with db_conn() as conn:
            row = conn.execute(
                "INSERT INTO media.dupe_job "
                "(state, params, total, skipped, detail, started_by, started_at, heartbeat) "
                "SELECT 'running', %s, %s, %s, %s, %s, %s, %s "
                "WHERE NOT EXISTS (SELECT 1 FROM media.dupe_job WHERE state='running') "
                "RETURNING id",
                (params, total, skipped, detail, user_id, db_now(),
                 db_now())).fetchone()
            return row[0] if row else None
    except errors.UniqueViolation:
        return None


def update_job_progress(job_id, processed, hashed, skipped, failed,
                        detail=None):
    """Write counters, live detail (JSON) and heartbeat; returns True while
    the job should keep running (i.e. no cancel was requested and the row
    is still 'running')."""
    with db_conn() as conn:
        row = conn.execute(
            "UPDATE media.dupe_job SET processed=%s, hashed=%s, skipped=%s, "
            "failed=%s, detail=COALESCE(%s, detail), heartbeat=%s WHERE id=%s "
            "RETURNING cancel_requested, state",
            (processed, hashed, skipped, failed, detail, db_now(),
             job_id)).fetchone()
    return bool(row) and not row[0] and row[1] == 'running'


def finish_job(job_id, state, error=None):
    with db_conn() as conn:
        cur = conn.execute(
            "UPDATE media.dupe_job SET state=%s, error=%s, finished_at=%s, "
            "heartbeat=%s WHERE id=%s",
            (state, (error or None) and str(error)[:500], db_now(), db_now(),
             job_id))
        return cur.rowcount > 0


def request_cancel():
    with db_conn() as conn:
        cur = conn.execute(
            "UPDATE media.dupe_job SET cancel_requested=true WHERE state='running'")
        return cur.rowcount > 0


def finish_unresponsive_job(max_age, state, error):
    """Close out a running job whose worker has not heartbeated recently.

    The escape hatch behind Cancel: if the worker thread is gone (crashed
    process, killed container) the cancel flag will never be read, so the
    request itself ends the job rather than leaving the slot held.
    """
    with db_conn() as conn:
        return conn.execute(
            "UPDATE media.dupe_job SET state=%s, error=%s, finished_at=%s "
            "WHERE state='running' AND (heartbeat IS NULL OR heartbeat < %s)",
            (state, error, db_now(), db_now() - max_age)).rowcount


def fetch_running_job():
    with db_conn() as conn:
        cur = conn.cursor(row_factory=dict_row)
        cur.execute(
            f"SELECT {_JOB_COLUMNS} FROM media.dupe_job WHERE state='running' LIMIT 1")
        return cur.fetchone()


def fetch_last_job():
    with db_conn() as conn:
        cur = conn.cursor(row_factory=dict_row)
        cur.execute(
            f"SELECT {_JOB_COLUMNS} FROM media.dupe_job ORDER BY id DESC LIMIT 1")
        return cur.fetchone()


def reap_stale_jobs(max_age):
    """Fail jobs whose worker stopped heartbeating (its process died), so
    the single-runner slot is not held forever. Returns rows reaped."""
    reaped = finish_unresponsive_job(max_age, 'error',
                                     'scan worker stopped responding')
    if reaped:
        _log.warning("dupes: reaped %s stale scan job(s)", reaped)
    return reaped
