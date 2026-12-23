"""Media routes — gallery, upload, feed, tags, and JSON APIs.

All persistence calls go through app.media.db; image/video processing
calls go through app.media.processing.
"""
import logging
import mimetypes
import os
import random
import re
import tempfile
import threading
import time
from flask import (
    render_template, request, redirect, url_for, flash,
    send_from_directory, jsonify, g, abort, Response
)
from . import media_bp
from .db import (
    get_media,
    get_media_count,
    get_media_ids,
    get_media_by_ids,
    get_media_by_id,
    get_media_by_hash,
    get_media_by_sources,
    get_privacy_for_file,
    get_usernames_for_media,
    get_username_by_id,
    get_user_id_by_username,
    get_tag_statistics,
    record_source,
    delete_media,
    update_media_tags,
    bulk_edit_tags,
)
from .processing import allowed_ext, save_stream_hashed
from .tagging import tag_list
from .crypto import ENC_SUFFIX, iter_decrypted, plaintext_size, strip_enc
from .ingest import ingest_file, set_media_privacy
from .naming import media_version
from ..auth.db import (
    check_app_password,
    get_user_enc_key,
    claim_discord_link_code,
    resolve_discord_user,
    resolve_telegram_user,
)
from ..auth.routes import login_required
from ..config import Config
from ..extensions import csrf, limiter
from ..request_parsing import MAX_IDS, form_flag, json_ids
from .. import site_logins
from ..security_log import failed_login


def _exclude_tags_arg():
    """`exclude_tags` from the query, plus the configured AI tags when
    `hide_ai=1`."""
    exclude_tags = request.args.get('exclude_tags', '')
    if request.args.get('hide_ai', '') != '1':
        return exclude_tags
    ai_tags = ','.join(Config.AI_TAGS)
    return (exclude_tags + ',' + ai_tags).strip(',') if exclude_tags else ai_tags


def _int_arg(name, default):
    try:
        return int(request.args.get(name, default))
    except (ValueError, TypeError):
        return default


def _gallery_filters():
    """The gallery's query arguments, read the same way by the page and
    /api/media. Returns (where, sort, sort_seed); `where` holds the
    keyword arguments get_media() and get_media_count() share."""
    where = {
        'ft': request.args.get('type', 'all'),
        'search': request.args.get('search', ''),
        'exclude_tags': _exclude_tags_arg(),
        'viewer_id': g.user['id'],
        'private_only': request.args.get('private_only', '') == '1',
    }
    return where, request.args.get('sort', 'newest'), _int_arg('sort_seed', 0)


# ── Pages ─────────────────────────────────────────────────────────────────
@media_bp.route('/')
@login_required
def index():
    where, sort, sort_seed = _gallery_filters()
    # Random sort needs a stable seed in the URL so the infinite-scroll API
    # pages continue the same ordering instead of reshuffling per request.
    if sort == 'random' and not request.args.get('sort_seed'):
        args = request.args.to_dict()
        args['sort_seed'] = str(random.randint(1, 2**31))
        return redirect(url_for('media.index', **args))
    media = get_media(**where, sort=sort, sort_seed=sort_seed)
    return render_template(
        'index.html',
        media=media,
        search=where['search'],
        # As typed: the form shows the AI tags through the hide_ai switch.
        exclude_tags=request.args.get('exclude_tags', ''),
        filter_type=where['ft'],
        hide_ai=request.args.get('hide_ai', ''),
        private_only=where['private_only'],
        sort=sort,
    )


def _owner_uid(uid, username, uploaded_for):
    """Resolve the index user an upload should be attributed to.

    Delegated attribution: trusted accounts (the Discord bot) may name the
    index user who owns the upload; unknown names keep the uploader as
    owner so ingestion never drops media over a mapping typo.
    """
    uploaded_for = (uploaded_for or '').strip()
    if uploaded_for and username in Config.DELEGATED_UPLOADERS:
        return get_user_id_by_username(uploaded_for) or uid
    return uid


def _upload_name(f, name=None):
    """The name an uploaded file is stored under: `name` when the client
    sent one as a form field, else the multipart filename.

    The form field exists for the bots. aiohttp percent-encodes the
    multipart filename (`My clip.mp4` arrives as `My%20clip.mp4`), and
    there is no telling that apart from a name with a real `%20` in it; a
    plain form field carries any UTF-8 text unchanged. Browsers send the
    filename as UTF-8 and Werkzeug undoes their few escapes, so the web
    form needs no field. Backslashes count as path separators: a few old
    clients send the whole Windows path.
    """
    if not (name or '').strip():
        name = f.filename or ''
    return name.replace('\\', '/').rsplit('/', 1)[-1]


def _store_upload(f, tags, uid, is_private, name=None):
    """Run one uploaded file through the ingest pipeline.

    Returns (status, filehash) with status 'ok' | 'duplicate' | 'error';
    'error' means the extension is not allowed and nothing was written.
    The file keeps the name it was uploaded with (see _upload_name and
    naming.claim_name, which makes any name safe to store).
    """
    name = _upload_name(f, name)
    ext = os.path.splitext(name)[1].lstrip('.').lower()
    if not ext or not allowed_ext(ext):
        return 'error', None
    with tempfile.NamedTemporaryFile(dir=Config.UPLOAD_FOLDER, delete=False,
                                     suffix=f'.{ext}') as tf:
        tmp = tf.name
    try:
        fh = save_stream_hashed(f.stream, tmp)
    except BaseException:
        # A client that disconnects mid-upload would otherwise leave the
        # partial temp file behind in UPLOAD_FOLDER for the orphan cleanup.
        os.remove(tmp)
        raise
    return ingest_file(tmp, ext, tags, uid, is_private, filehash=fh,
                       original_name=name)


#: One flash per _store_upload() status that occurred: (status, prefix,
#: flash category), in display order.
_UPLOAD_FLASHES = (
    ('ok', '✅ Successful', 'success'),
    ('duplicate', '⚠️ Duplicates', 'warning'),
    ('error', '❌ Error', 'danger'),
)


@media_bp.route('/upload', methods=['GET', 'POST'])
@login_required
def upload():
    if request.method == 'POST':
        files = request.files.getlist('files')
        results = {status: [] for status, _, _ in _UPLOAD_FLASHES}
        uid = _owner_uid(g.user['id'], g.user['username'],
                         request.form.get('uploaded_for'))
        for i, f in enumerate(files):
            tags = request.form.get(f'tags_{i}', '')
            is_private = form_flag(request.form.get(f'private_{i}'))
            status, _ = _store_upload(f, tags, uid, is_private)
            results[status].append(f.filename or '(unnamed)')
        messages = [
            (category, f"{prefix}: {', '.join(results[status])}")
            for status, prefix, category in _UPLOAD_FLASHES if results[status]
        ]
        # The upload page posts with XHR so it can show a progress bar, and
        # renders these itself: flashed, they would be eaten by the redirect
        # the XHR follows and never reach the page.
        if _wants_json():
            return jsonify({
                'messages': [{'category': c, 'text': t} for c, t in messages],
                'counts': {status: len(names) for status, names in results.items()},
            })
        for category, text in messages:
            flash(text, category)
        return redirect(url_for('media.upload'))
    return render_template('upload.html')


@media_bp.route('/feed')
@login_required
def feed():
    # The panel names the tags the toggle hides rather than making the reader
    # guess; same list the API filters on, so it cannot drift.
    return render_template('feed.html', ai_tags=Config.AI_TAGS)


@media_bp.route('/tags')
@login_required
def tags():
    """Show tag statistics page"""
    tag_stats = get_tag_statistics(viewer_id=g.user['id'])
    total_tags = len(tag_stats)
    total_usages = sum(count for _, count in tag_stats)
    return render_template(
        'tags.html',
        tag_stats=tag_stats,
        total_tags=total_tags,
        total_usages=total_usages
    )


# ── File serving ──────────────────────────────────────────────────────────
def _authorize_file(fname, kind):
    """Authorize access to a stored media/thumb file, failing CLOSED.

    Access is granted only when `fname` belongs to a known media row that is
    public or owned by the current user. A name with no matching row is
    refused — an orphan, or (crucially) a transient plaintext file that exists
    on disk mid-encrypt/decrypt before its row points at the '.enc' name. This
    is why the check must not fail open: those unindexed plaintext artifacts
    must never be served just because no row currently claims their name.
    `kind` ('media' or 'thumb') says which folder the name is looked up
    for. Returns (owner's user id, filehash).
    """
    row = get_privacy_for_file(fname, kind)
    if not row:
        abort(404)
    owner_uid, is_private, filehash = row[0], row[1], row[2]
    if is_private and owner_uid != g.user['id']:
        abort(404)
    return owner_uid, filehash


def _serve_encrypted(folder, fname, owner_uid):
    """Stream a `.enc` file decrypted on the fly, honoring HTTP Range requests.

    `owner_uid` comes from the media row (_authorize_file), not from the
    requesting session, so the correct key is used even if a future change
    ever allowed shared access.
    """
    path = os.path.join(folder, fname)
    if not os.path.isfile(path):
        abort(404)
    key = get_user_enc_key(owner_uid)
    if not key:
        abort(404)

    total = plaintext_size(path)
    start, end_inclusive = 0, total - 1
    status = 200
    headers = {'Accept-Ranges': 'bytes'}

    range_header = request.headers.get('Range', '')
    if range_header.startswith('bytes=') and total > 0:
        try:
            spec = range_header[6:].split(',', 1)[0].strip()
            s_part, e_part = spec.split('-', 1)
            if s_part:
                start = int(s_part)
                # An end past the last byte means "to the end" (RFC 9110).
                end_inclusive = min(int(e_part), total - 1) if e_part else total - 1
            else:                   # `-500`: the last 500 bytes
                start = max(0, total - int(e_part))
            if start < 0 or start > end_inclusive:
                raise ValueError
        except ValueError:
            return Response(
                status=416,
                headers={'Content-Range': f'bytes */{total}', 'Accept-Ranges': 'bytes'},
            )
        status = 206
        headers['Content-Range'] = f'bytes {start}-{end_inclusive}/{total}'

    headers['Content-Length'] = str(end_inclusive - start + 1)
    mime, _ = mimetypes.guess_type(strip_enc(fname))
    headers['Content-Type'] = mime or 'application/octet-stream'

    return Response(
        iter_decrypted(path, key, start, end_inclusive + 1),
        status=status,
        headers=headers,
    )


@media_bp.route('/thumbs/<fname>')
@login_required
def serve_thumb(fname):
    owner_uid, _ = _authorize_file(fname, 'thumb')
    if fname.endswith(ENC_SUFFIX):
        return _serve_encrypted(Config.THUMB_FOLDER, fname, owner_uid)
    return send_from_directory(Config.THUMB_FOLDER, fname)


@media_bp.route('/media/<fname>')
@login_required
def serve_media(fname):
    owner_uid, filehash = _authorize_file(fname, 'media')
    # Cached for good only when the URL names these very bytes (see
    # app.IMMUTABLE_ENDPOINTS); media_url() builds such URLs.
    g.immutable_media = bool(filehash) and \
        request.args.get('v') == media_version(filehash)
    if fname.endswith(ENC_SUFFIX):
        return _serve_encrypted(Config.UPLOAD_FOLDER, fname, owner_uid)
    return send_from_directory(Config.UPLOAD_FOLDER, fname)


def media_url(filepath, filehash):
    """`/media/<name>?v=<hash prefix>` for a media row: the URL every page
    of the app links media by, so the browser may cache it for good."""
    args = {'v': media_version(filehash)} if filehash else {}
    return url_for('media.serve_media', fname=os.path.basename(filepath),
                   **args)


# ── Mutations ─────────────────────────────────────────────────────────────
def _wants_json():
    """True when the caller is fetch()/XHR rather than a browser navigation.

    The delete route answers both: a plain form POST still wants the flash +
    redirect, but `fetch` follows that redirect and lands on a 200 gallery
    page, so `response.ok` says "deleted" even when the row was refused.
    Scripted callers get the real outcome as JSON instead.
    """
    return (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or request.accept_mimetypes.best == 'application/json'
    )


@media_bp.route('/delete/<int:media_id>', methods=['POST'])
@login_required
def delete(media_id):
    ok = delete_media(media_id, g.user['id'], is_admin=g.user['is_admin'])
    if _wants_json():
        # No flash: nothing renders it before the next real page load, so it
        # would surface later attached to an unrelated view.
        return jsonify({'deleted': ok}), (200 if ok else 403)
    if ok:
        flash("✅ File deleted.", "success")
    else:
        flash("❌ Error deleting file.", "danger")
    return redirect(url_for('media.index'))


def _bad_ids():
    """The bulk actions' answer to a body without a usable `ids` list."""
    return jsonify({'error': f'ids must be a non-empty list of at most '
                             f'{MAX_IDS} integers'}), 400


def _bulk_flash(data, ok, failed, ok_text, failed_text):
    """Flash a bulk action's outcome. The page sends a big selection in
    parts: all but the last carry `more`, and the last one carries the
    earlier parts' counts, so the user reads one message, not one a part."""
    if data.get('more'):
        return
    before = [data.get(k) for k in ('ok_before', 'failed_before')]
    ok, failed = (n + (b if isinstance(b, int) and 0 < b < 10**6 else 0)
                  for n, b in zip((ok, failed), before))
    if ok:
        flash(f"✅ {ok_text.format(_files(ok))}", "success")
    if failed:
        flash(f"❌ {failed_text.format(_files(failed))}", "danger")


def _files(n):
    """'1 file' / '3 files', for the bulk actions' flash messages."""
    return f"{n} file{'s' if n != 1 else ''}"


@media_bp.route('/delete-bulk', methods=['POST'])
@login_required
def delete_bulk():
    data = request.get_json(silent=True) or {}
    ids = json_ids(data, 'ids')
    if ids is None:
        return _bad_ids()
    deleted = sum(
        1 for mid in ids
        if delete_media(mid, g.user['id'], is_admin=g.user['is_admin'])
    )
    failed = len(ids) - deleted
    _bulk_flash(data, deleted, failed, '{} deleted.',
                '{} could not be deleted.')
    return jsonify({'deleted': deleted, 'failed': failed})


@media_bp.route('/privacy-bulk', methods=['POST'])
@login_required
def privacy_bulk():
    data = request.get_json(silent=True) or {}
    ids = json_ids(data, 'ids')
    if ids is None:
        return _bad_ids()
    private = data.get('private')
    if not isinstance(private, bool):
        return jsonify({'error': 'private must be a boolean'}), 400
    updated = sum(
        1 for mid in ids
        if set_media_privacy(mid, private, g.user['id'], is_admin=g.user['is_admin'])
    )
    failed = len(ids) - updated
    word = 'private' if private else 'public'
    _bulk_flash(data, updated, failed, f'{{}} made {word}.',
                f'{{}} could not be made {word}.')
    return jsonify({'updated': updated, 'failed': failed})


@media_bp.route('/edit-bulk', methods=['POST'])
@login_required
def edit_bulk():
    data = request.get_json(silent=True) or {}
    ids = json_ids(data, 'ids')
    if ids is None:
        return _bad_ids()

    def _tag_field(key):
        """Parsed tags from a JSON string field, or None if it isn't one."""
        raw = data.get(key, '')
        if not isinstance(raw, str):
            return None
        return tag_list(raw)

    add, remove = _tag_field('add'), _tag_field('remove')
    if add is None or remove is None:
        return jsonify({'error': 'add/remove must be comma-separated strings'}), 400
    if not add and not remove:
        return jsonify({'error': 'nothing to change'}), 400
    updated, failed = bulk_edit_tags(ids, add, remove, g.user['id'], is_admin=g.user['is_admin'])
    _bulk_flash(data, updated, failed, 'Tags updated on {}.',
                '{} could not be updated.')
    return jsonify({'updated': updated, 'failed': failed})


@media_bp.route('/edit/<int:media_id>', methods=['POST'])
@login_required
def edit_tags(media_id):
    new_tags = request.form.get('tags', '').strip()
    ok = update_media_tags(media_id, new_tags, g.user['id'], is_admin=g.user['is_admin'])
    if _wants_json():
        # The gallery edits in place, so it needs the tags as stored —
        # trimmed, empty entries dropped — to redraw the card, not a
        # redirect.
        m = get_media_by_id(media_id, viewer_id=g.user['id']) if ok else None
        return jsonify({'updated': ok, 'tags': m['tags'] if m else None}), (200 if ok else 403)
    if ok:
        flash("✅ Tags successfully updated.", "success")
    else:
        flash("❌ Error updating tags.", "danger")
    return redirect(url_for('media.index'))


# ── JSON APIs ─────────────────────────────────────────────────────────────
@media_bp.route('/mediadata/<int:media_id>')
@login_required
def media_meta(media_id):
    m = get_media_by_id(media_id, viewer_id=g.user['id'])
    if m:
        fp_base = os.path.basename(m['filepath'])
        orig_name = strip_enc(fp_base)
        return jsonify({
            'id': m['id'],
            'filepath': media_url(fp_base, m['filehash']),
            'download_name': orig_name,
            'thumb': url_for('media.serve_thumb',
                             fname=os.path.basename(m['thumb'])),
            'tags': m['tags'],
            'type': m['ftype'],
            'uploaded_by': get_username_by_id(m['uploaded_by']) or 'Unknown',
            # timestamptz comes back as datetime; keep the ISO string the
            # API always served (jsonify would render RFC-822 instead).
            'upload_date': m['upload_date'].isoformat() if m['upload_date'] else None,
            'is_private': bool(m['is_private']),
            # Edit and delete are the owner's or an admin's; the lightbox
            # offers them only to those, as the feed does with can_delete.
            'can_edit': bool(g.user['is_admin']) or m['uploaded_by'] == g.user['id'],
        })
    return jsonify({'error': 'Not found'}), 404


@media_bp.route('/api/media')
@login_required
def api_media():
    """A page of the gallery: the items after the one with id `after` (what
    infinite scroll sends), or page number `page`."""
    where, sort, sort_seed = _gallery_filters()
    after = _int_arg('after', None)
    page = max(1, min(_int_arg('page', 1), 9999))
    if after is not None:
        # One more than a page, to know whether another follows.
        media = get_media(**where, sort=sort, sort_seed=sort_seed,
                          after=max(0, min(after, 2**62)),
                          limit=Config.PAGE_SIZE + 1)
        has_more = len(media) > Config.PAGE_SIZE
        media = media[:Config.PAGE_SIZE]
    else:
        media = get_media(**where, page=page, sort=sort, sort_seed=sort_seed)
        has_more = (page * Config.PAGE_SIZE) < get_media_count(**where)
    result = [
        {
            'id': m['id'],
            'thumb': os.path.basename(m['thumb']),
            'tags': m['tags'] or '',
            'type': m['ftype'],
            'is_private': bool(m['is_private']),
        }
        for m in media
    ]
    return jsonify({'media': result, 'has_more': has_more})


# Shuffled-ID cache for the feed: without it every "load more" re-fetched all
# matching IDs and reshuffled the full list just to slice one page. Keyed by
# (seed + filters + viewer). The expiry slides: every page read keeps the
# entry alive, because a list rebuilt mid-walk (after an upload or a delete)
# moves every page boundary and the feed repeats or skips items. New uploads
# still arrive — at the feed's next reshuffle, which brings a new seed — and
# an entry nobody reads for the TTL is rebuilt.
_FEED_CACHE_TTL = 300
_FEED_CACHE_MAX = 64
_feed_cache = {}
_feed_cache_lock = threading.Lock()


def _shuffled_feed_ids(seed, ft, search, exclude_tags, include_tags, viewer_id):
    key = (seed, ft, search, exclude_tags, include_tags, viewer_id)
    now = time.monotonic()
    with _feed_cache_lock:
        hit = _feed_cache.get(key)
        if hit and now - hit[0] < _FEED_CACHE_TTL:
            _feed_cache[key] = (now, hit[1])
            return hit[1]
    ids = get_media_ids(ft, search, exclude_tags, include_tags=include_tags, viewer_id=viewer_id)
    random.Random(seed).shuffle(ids)
    with _feed_cache_lock:
        if len(_feed_cache) >= _FEED_CACHE_MAX:
            del _feed_cache[min(_feed_cache, key=lambda k: _feed_cache[k][0])]
        _feed_cache[key] = (now, ids)
    return ids


@media_bp.route('/api/feed')
@login_required
def api_feed():
    ft = request.args.get('types') or 'all'     # comma-separated
    search = request.args.get('search', '')
    include_tags = request.args.get('include_tags', '')
    exclude_tags = _exclude_tags_arg()
    seed = _int_arg('seed', 0)
    page = max(1, min(_int_arg('page', 1), 99999))

    ids = _shuffled_feed_ids(seed, ft, search, exclude_tags, include_tags, g.user['id'])

    start = (page - 1) * Config.PAGE_SIZE
    end = start + Config.PAGE_SIZE
    page_ids = ids[start:end]
    has_more = end < len(ids)

    rows = get_media_by_ids(page_ids, viewer_id=g.user['id'])
    umap = get_usernames_for_media(rows)
    # Mirrors delete_media's ownership rule (db.py) so the feed can hide a
    # delete button the server would only refuse. `uploaded_by` in the payload
    # is a display name, which is why the check reads the row's id instead.
    is_admin = bool(g.user['is_admin'])
    result = [
        {
            'id': m['id'],
            'filepath': os.path.basename(m['filepath']),
            'url': media_url(m['filepath'], m['filehash']),
            'download_name': strip_enc(os.path.basename(m['filepath'])),
            'thumb': os.path.basename(m['thumb']),
            'tags': m['tags'] or '',
            'type': m['ftype'],
            'uploaded_by': umap.get(m['uploaded_by'], 'Unknown'),
            'is_private': bool(m['is_private']),
            'can_delete': is_admin or m['uploaded_by'] == g.user['id'],
        }
        for m in rows
    ]
    return jsonify({'media': result, 'has_more': has_more, 'total': len(ids)})


@media_bp.route('/api/tags')
@login_required
def api_tags():
    tag_stats = get_tag_statistics(viewer_id=g.user['id'])
    return jsonify(sorted(tag for tag, _ in tag_stats))


# ── Upload API (Discord bot, scripts) ─────────────────────────────────────
# Authenticated with HTTP Basic against an index account's *app password*
# (the one generated for WebDAV on /queue) — never the login password, and
# never the browser session. Because it carries no ambient cookie
# authority, exempting it from CSRF is safe; and because it answers in
# JSON, a client never has to scrape CSRF tokens out of the upload form
# or results out of flash markup.
def _api_user():
    """Authenticate an API request from its Basic credentials; returns
    {'id', 'username'} or None.

    A bad credential feeds the same IP-ban counter as a failed web login
    (mirroring app.dav.dc), so brute-forcing the API is throttled exactly
    like brute-forcing /login or /dav.
    """
    auth = request.authorization
    if not auth or not auth.username or not auth.password:
        return None
    uid, known = check_app_password(auth.username, auth.password)
    if uid is None:
        failed_login(auth.username, 'api', known=known)
        return None
    return {'id': uid, 'username': auth.username}


def _duplicate_of(fh):
    """Describe the already-indexed item a rejected duplicate collided
    with, or None if it can't be found.

    Private items report only that they are private: the caller is a
    Discord channel, and it must not learn another user's private tags or
    ownership just by re-posting a file that happens to hash the same.
    """
    return _describe_media(get_media_by_hash(fh))


def _describe_media(row):
    """The duplicate_of description of a (id, filepath, thumb, tags,
    uploaded_by, is_private) row, or None for no row."""
    if not row:
        return None
    mid, filepath, _thumb, tags, owner, is_private = row
    if is_private:
        return {'id': mid, 'is_private': True}
    return {
        'id': mid,
        'is_private': False,
        'filepath': os.path.basename(filepath),
        'download_name': strip_enc(os.path.basename(filepath)),
        'tags': tags or '',
        'uploaded_by': get_username_by_id(owner) or 'Unknown',
    }


@media_bp.route('/api/upload', methods=['POST'])
@csrf.exempt
@limiter.limit("120 per minute")
def api_upload():
    """Multipart upload returning a per-file JSON result.

    Fields: `file` (repeatable; `files` also accepted), `tags` and
    `private` applied to every file, `tags_<i>` / `private_<i>` overriding
    them per file, and `uploaded_for` for delegated attribution (honored
    only for DELEGATED_UPLOADERS accounts, same rule as the web form).

    `filename_<i>` (or `filename`, for a request with one file) is the
    name to store the file under, when the multipart filename cannot carry
    it faithfully (see _upload_name).

    Each result carries `status` ('ok' | 'duplicate' | 'error'), the
    content hash, for a new item `filepath` (its stored name, which
    `/media/<filepath>` serves), and — for a duplicate — `duplicate_of`,
    describing the item already holding that hash.

    `source` / `source_<i>` name the link a file was fetched from (see
    _source_arg); the stored item remembers it, whether it was new or a
    duplicate, so /api/sources/known can answer for it next time. Honored
    for DELEGATED_UPLOADERS only, like `uploaded_for`.
    """
    user = _api_user()
    if user is None:
        return _unauthenticated()
    files = request.files.getlist('file') or request.files.getlist('files')
    if not files:
        return jsonify({'error': 'no file in the request'}), 400
    delegate = (request.form.get('uploaded_for') or '').strip()
    uid = _owner_uid(user['id'], user['username'], delegate)
    # _owner_uid keeps the uploader as owner when the named user does not
    # exist. A private item is encrypted for its owner alone, so that
    # fallback would file it, unreadable to the person it was meant for,
    # in the bot account's library — refuse it instead.
    unknown_owner = (delegate
                     and user['username'] in Config.DELEGATED_UPLOADERS
                     and get_user_id_by_username(delegate) is None)
    tags = request.form.get('tags', '')
    private = request.form.get('private', '')
    delegated = user['username'] in Config.DELEGATED_UPLOADERS
    source = request.form.get('source', '')
    results = []
    for i, f in enumerate(files):
        is_private = form_flag(request.form.get(f'private_{i}', private))
        if is_private and unknown_owner:
            results.append({
                'filename': f.filename or '', 'status': 'error',
                'filehash': None,
                'detail': f"no index user named {delegate!r} to own this "
                          f"private item"})
            continue
        name = request.form.get(f'filename_{i}') or (
            request.form.get('filename') if len(files) == 1 else None)
        status, fh = _store_upload(f, request.form.get(f'tags_{i}', tags),
                                   uid, is_private, name=name)
        entry = {'filename': _upload_name(f, name), 'status': status,
                 'filehash': fh}
        if status == 'ok':
            row = get_media_by_hash(fh)
            entry['filepath'] = os.path.basename(row[1]) if row else None
        elif status == 'error':
            entry['detail'] = 'unsupported file type'
        elif status == 'duplicate':
            entry['duplicate_of'] = _duplicate_of(fh)
        if status != 'error' and delegated:
            _remember_source(request.form.get(f'source_{i}', source), fh)
        results.append(entry)
    return jsonify({'results': results,
                    'uploaded_by': get_username_by_id(uid) or user['username']})


#: A source id as the bots build it: a short scheme, a colon, and an
#: plain identifier — `mega:<folder>/<node>`, `bunkr:<slug>`. Never a
#: full URL (no `//`, `#` or `?`): a MEGA link's key must not reach the
#: index.
_SOURCE_RE = re.compile(r'[a-z]{2,16}:(?!/)[A-Za-z0-9._~/-]{1,300}')

#: Most source ids one /api/sources/known call may ask about.
SOURCES_PER_CALL = 500


def _source_arg(raw):
    """A valid source id from a request value, or None."""
    raw = raw.strip() if isinstance(raw, str) else ''
    return raw if _SOURCE_RE.fullmatch(raw) else None


def _remember_source(raw, fh):
    """Record an upload's source; never fails the upload over it."""
    source = _source_arg(raw)
    if not source:
        return
    try:
        record_source(source, fh)
    except Exception:
        logging.exception("upload: could not record the source of %s", fh)


@media_bp.route('/api/sources/known', methods=['POST'])
@csrf.exempt
@limiter.limit("120 per minute")
def api_sources_known():
    """Which of these source ids already brought an item into the index.

    JSON `{"sources": [...]}`, at most SOURCES_PER_CALL of them; answers
    `{"known": {source: description}}` with the same description a
    duplicate upload gets (and the same silence about private items), so a
    bot can skip a link's files it fetched before without downloading them
    again. DELEGATED_UPLOADERS only: it says what the index holds.
    """
    refused = _refuse_non_delegated()
    if refused:
        return refused
    body = request.get_json(silent=True)
    raw = body.get('sources') if isinstance(body, dict) else None
    if not isinstance(raw, list):
        return jsonify({'error': 'sources must be a list'}), 400
    if len(raw) > SOURCES_PER_CALL:
        return jsonify({'error': f'at most {SOURCES_PER_CALL} sources '
                                 f'per call'}), 400
    sources = {s for s in map(_source_arg, raw) if s}
    rows = get_media_by_sources(sources)
    return jsonify({'known': {s: _describe_media(row)
                              for s, row in rows.items()}})


# ── Telegram identity lookup (Telegram bot) ───────────────────────────────
@media_bp.route('/api/telegram/user')
@csrf.exempt
@limiter.limit("120 per minute")
def api_telegram_user():
    """Resolve a Telegram sender to the index account that claimed it.

    The Telegram bot's ingest gate: it calls this before it downloads
    anything, and drops the message when the answer is 404. The bot holds
    no database credentials of its own — Postgres is deliberately confined
    to the `backend` network — so the resolve-and-pin logic runs here,
    where the connection already exists.

    Restricted to DELEGATED_UPLOADERS rather than to any valid app
    password: this maps Telegram identities onto index usernames, which is
    nobody's business but the bot's. An ordinary account with a WebDAV app
    password gets 403.
    """
    refused = _refuse_non_delegated()
    if refused:
        return refused
    raw_id = (request.args.get('telegram_id') or '').strip()
    try:
        telegram_id = int(raw_id) if raw_id else None
    except ValueError:
        return jsonify({'error': 'telegram_id must be an integer'}), 400
    if telegram_id is None:
        return jsonify({'error': 'telegram_id is required'}), 400
    match = resolve_telegram_user(telegram_id, request.args.get('username'))
    if not match:
        return jsonify({'error': 'not linked'}), 404
    username, pinned = match
    return jsonify({'username': username, 'pinned': pinned})


# ── Discord identity lookup (Discord bot) ─────────────────────────────────
@media_bp.route('/api/discord/user')
@csrf.exempt
@limiter.limit("120 per minute")
def api_discord_user():
    """Resolve a Discord user id to the index account that linked it on
    /settings — the Discord bot's equivalent of api_telegram_user, and
    restricted to DELEGATED_UPLOADERS for the same reason.

    The bot asks before every ingest: the answer decides who owns a channel
    upload, and whether a DM may be stored privately at all.
    """
    refused = _refuse_non_delegated()
    if refused:
        return refused
    discord_id = _discord_id_arg(request.args.get('discord_id'))
    if discord_id is None:
        return jsonify({'error': 'discord_id must be a Discord user id'}), 400
    username = resolve_discord_user(discord_id)
    if not username:
        return jsonify({'error': 'not linked'}), 404
    return jsonify({'username': username})


@media_bp.route('/api/discord/verify', methods=['POST'])
@csrf.exempt
@limiter.limit("30 per minute")
def api_discord_verify():
    """Redeem a link code the user DMed to the Discord bot.

    `discord_id` is the DM's sender as Discord reported it to the bot, and
    `code` is what /settings issued to one logged-in index user — so a
    success proves the same person controls both accounts. 404 for a
    wrong, used or expired code. The per-minute limit is the brute-force
    bound on top of the code's ~40 bits and ten-minute life.
    """
    refused = _refuse_non_delegated()
    if refused:
        return refused
    discord_id = _discord_id_arg(request.form.get('discord_id'))
    if discord_id is None:
        return jsonify({'error': 'discord_id must be a Discord user id'}), 400
    username = claim_discord_link_code(request.form.get('code'), discord_id)
    if not username:
        return jsonify({'error': 'invalid or expired code'}), 404
    return jsonify({'username': username})


# ── Site logins (both bots' yt-dlp) ───────────────────────────────────────
# The cookies an admin stored on /admin/site-logins, handed to the bots one
# login at a time. Same gate as the identity lookups: a stored login is a
# live account session, nobody's business but the bots'.
@media_bp.route('/api/site-logins')
@csrf.exempt
@limiter.limit("120 per minute")
def api_site_logins():
    """Which sites have a login stored — names only, never cookies. The
    Discord bot's startup line reports it."""
    refused = _refuse_non_delegated()
    if refused:
        return refused
    logins = []
    for pid, login in site_logins.all_logins().items():
        info = (site_logins.summary(login.platform, login.text)
                if login.readable else {})
        logins.append({'platform': pid, 'name': login.platform.name,
                       'readable': login.readable,
                       'logged_in': info.get('logged_in', False)})
    return jsonify({'logins': logins})


@media_bp.route('/api/site-logins/cookies')
@csrf.exempt
@limiter.limit("120 per minute")
def api_site_login_cookies():
    """The cookies.txt to download `url` with: its site's own login, else
    the `other` fallback. 404 when neither is stored. `revision` is what a
    write-back of rotated cookies has to name."""
    refused = _refuse_non_delegated()
    if refused:
        return refused
    url = (request.args.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'url is required'}), 400
    login = site_logins.login_for_url(url)
    if login is None:
        return jsonify({'error': 'no login stored for that site'}), 404
    # No-store like every non-media reply (_apply_cache_policy in
    # app/__init__.py):
    # a cached copy of this would be a copy of the session.
    return jsonify({'platform': login.platform.id,
                    'name': login.platform.name,
                    'revision': login.revision,
                    'cookies': login.text})


@media_bp.route('/api/site-logins/<platform_id>/cookies', methods=['PUT'])
@csrf.exempt
@limiter.limit("120 per minute")
def api_site_login_rotate(platform_id):
    """Save what a download rotated a login to.

    JSON `{"revision": …, "cookies": "…"}`. 409 when the login is no longer
    that revision — an admin replaced or removed it meanwhile, and their
    version wins. 422 when the new file would log the site out: a public
    video downloads fine without the session, and keeping that jar would
    throw the login away.
    """
    refused = _refuse_non_delegated()
    if refused:
        return refused
    plat = site_logins.platform(platform_id)
    if plat is None:
        return jsonify({'error': 'unknown site'}), 404
    data = request.get_json(silent=True) or {}
    revision, text = data.get('revision'), data.get('cookies')
    if not isinstance(revision, int) or isinstance(revision, bool) \
            or not isinstance(text, str):
        return jsonify({'error': 'revision and cookies are required'}), 400
    try:
        text, _kept, _dropped = site_logins.clean(plat, text)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    current = site_logins.get_login(plat.id)
    if current is None or current.revision != revision:
        return jsonify({'error': 'the login changed meanwhile'}), 409
    if plat.login_cookies and current.readable \
            and site_logins.summary(plat, current.text)['logged_in'] \
            and not site_logins.summary(plat, text)['logged_in']:
        return jsonify({'error': 'that would log the site out'}), 422
    if text == current.text:
        # Only cookies for other sites changed, and those are never kept.
        return jsonify({'revision': current.revision})
    new_revision = site_logins.save_rotation(plat.id, revision, text)
    if new_revision is None:
        return jsonify({'error': 'the login changed meanwhile'}), 409
    return jsonify({'revision': new_revision})


def _unauthenticated():
    """The 401 for an API request without valid Basic credentials."""
    return jsonify({'error': 'authentication required'}), 401, {
        'WWW-Authenticate': 'Basic realm="MediaIndex API"'}


def _refuse_non_delegated():
    """The error response for a caller that is not a DELEGATED_UPLOADERS
    account authenticated by app password, or None to go ahead."""
    user = _api_user()
    if user is None:
        return _unauthenticated()
    if user['username'] not in Config.DELEGATED_UPLOADERS:
        return jsonify({'error': 'not permitted'}), 403
    return None


def _discord_id_arg(raw):
    """A Discord user id from a request field, or None when it is not one
    (it must also fit the bigint column)."""
    raw = (raw or '').strip()
    if not raw.isdigit() or int(raw) >= 2 ** 63:
        return None
    return int(raw)

