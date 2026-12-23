"""Admin → Near Duplicates: the scan, the result grid, and resolving.

Split out of app/admin/routes.py, which had grown to hold user management,
IP bans, tag operations, the integrity check, the log viewer *and* these
endpoints. Every route registers on the same `admin_bp`.

The engine lives in app/admin/dupes.py; this module is the HTTP surface
over it — parameter parsing, pagination, and JSON/CSV shaping.
"""
import csv
import io

from flask import (
    render_template, request, redirect, url_for, flash, g, jsonify, Response
)

from . import admin_bp
from . import dupes
from .format import human_size
from ..auth.routes import admin_required
from ..media.db import get_media_by_id
from ..media.tagging import tag_list
from ..media.dupes_db import (
    fetch_dismissed_detail,
    fetch_quarantine,
    quarantine_summary,
    quarantined_ids,
)
from ..request_parsing import json_ids


# The page renders the shell; the scan progress, the result grid and the
# side panels are driven by the JSON endpoints below, because a scan
# outlives any single request and resolving should not cost a reload.
_GROUPS_PER_PAGE = 20


@admin_bp.app_template_filter('human_size')
def _human_size_filter(n):
    return human_size(n or 0)


def _dupe_params():
    """Match settings from the query string, normalized. Keys
    normalize_params does not know (`page`) are ignored."""
    return dupes.normalize_params(request.args)


def _wants_json():
    """True for the page's own fetch() calls, which post JSON; a plain form
    post (no JavaScript) gets a redirect and a flash instead."""
    return request.is_json


def _quarantine_selection():
    """The media ids a quarantine request names: None for "all", otherwise
    the ticked ids (an empty list when nothing was ticked)."""
    if _wants_json():
        data = request.get_json(silent=True) or {}
        if data.get('all') is True:
            return None
        return json_ids(data, 'ids') or []
    if request.form.get('all') == '1':
        return None
    return [int(i) for i in request.form.getlist('media_id') if i.isdigit()]


def _panel_context():
    q_count, q_bytes = quarantine_summary()
    return {
        'quarantine': fetch_quarantine(),
        'quarantine_count': q_count,
        'quarantine_size': human_size(q_bytes or 0),
        'dismissed': fetch_dismissed_detail(),
        'errors': dupes.hash_errors(),
    }


@admin_bp.route('/duplicates')
@admin_required
def duplicates():
    return render_template(
        'admin_duplicates.html',
        params=_dupe_params(),
        # The page leaves these out of its URL while they hold the default.
        defaults={k: str(v) for k, v in dupes.normalize_params({}).items()
                  if k in ('threshold', 'sort', 'algo', 'min_group')},
        status=dupes.scan_status(),
        scale=dupes.library_scale(),
        types=dupes.TYPES,
        presets=dupes.PRESETS,
        max_threshold=dupes.MAX_THRESHOLD,
        **_panel_context(),
    )


@admin_bp.route('/duplicates/panels')
@admin_required
def duplicates_panels():
    """The quarantine, dismissed-pairs and failures panels, re-rendered, so
    the page can refresh them after a resolve, an undo or a scan."""
    ctx = _panel_context()
    return jsonify({
        'quarantine': render_template('_dupes_quarantine.html', **ctx),
        'dismissed': render_template('_dupes_dismissed.html', **ctx),
        'errors': render_template('_dupes_errors.html', **ctx),
        'quarantine_count': ctx['quarantine_count'],
        'quarantine_size': ctx['quarantine_size'],
        'failed': len(ctx['errors']),
    })


@admin_bp.route('/duplicates/scan', methods=('POST',))
@admin_required
def duplicates_scan():
    raw = (request.get_json(silent=True) or {}) if _wants_json() else request.form
    result = dupes.start_scan(dupes.scan_options(raw), g.user['id'])
    if _wants_json():
        return jsonify({**result, 'status': dupes.scan_status()}), (
            409 if result['reason'] == 'busy' else 200)
    flash(result['message'], 'success' if result['started'] else 'warning')
    return redirect(url_for('admin.duplicates'))


@admin_bp.route('/duplicates/cancel', methods=('POST',))
@admin_required
def duplicates_cancel():
    if dupes.cancel_scan():
        return jsonify({'cancelled': True})
    return jsonify({'cancelled': False, 'error': 'no scan is running'}), 409


@admin_bp.route('/duplicates/status')
@admin_required
def duplicates_status():
    return jsonify(dupes.scan_status())


@admin_bp.route('/duplicates/groups')
@admin_required
def duplicates_groups():
    params = _dupe_params()
    result = dupes.find_groups(params)
    groups = result['groups']
    try:
        page = max(1, int(request.args.get('page', 1)))
    except (TypeError, ValueError):
        page = 1
    pages = max(1, -(-len(groups) // _GROUPS_PER_PAGE))
    page = min(page, pages)
    start = (page - 1) * _GROUPS_PER_PAGE
    window = []
    for group in groups[start:start + _GROUPS_PER_PAGE]:
        # Copies, not the cached dicts: the URLs and sizes below belong to
        # this response only.
        # Formatted here rather than in the browser: the card shows this
        # figure directly beside the server-formatted item['size_h'], and a
        # second implementation in JS could only ever drift away from this
        # one.
        group = {**group, 'wasted_h': human_size(group['wasted'])}
        group['items'] = [{
            **item,
            'thumb_url': (url_for('media.serve_thumb', fname=item['thumb'])
                          if item['thumb'] else None),
            'media_url': url_for('media.serve_media', fname=item['filepath']),
            'size_h': human_size(item['bytes'] or 0),
        } for item in group['items']]
        window.append(group)
    return jsonify({
        'groups': window,
        'page': page,
        'pages': pages,
        'has_more': start + _GROUPS_PER_PAGE < len(groups),
        'stats': {**result['stats'],
                  'wasted_h': human_size(result['stats']['wasted'])},
        'truncated': result['truncated'],
        'params': params,
    })


@admin_bp.route('/duplicates/resolve', methods=('POST',))
@admin_required
def duplicates_resolve():
    data = request.get_json(silent=True) or {}
    ids = json_ids(data, 'ids')
    try:
        keep_id = int(data.get('keep_id'))
    except (TypeError, ValueError):
        keep_id = None
    if not ids or keep_id is None:
        return jsonify({'error': 'keep_id and a non-empty ids list are required'}), 400
    if keep_id not in ids:
        return jsonify({'error': 'keep_id must be one of ids'}), 400
    if keep_id in quarantined_ids():
        return jsonify({'error': f'#{keep_id} is itself in the quarantine. '
                                 'Reload the page.'}), 409
    before = set(tag_list((get_media_by_id(keep_id) or {}).get('tags')))
    quarantined, failed = dupes.quarantine_group(
        keep_id, [i for i in ids if i != keep_id],
        bool(data.get('merge_tags')), g.user['id'], data.get('distance'))
    after = tag_list((get_media_by_id(keep_id) or {}).get('tags'))
    # The tags the merge copied onto the keeper, so Undo can take them back.
    merged = [t for t in after if t not in before]
    return jsonify({'quarantined': quarantined, 'failed': failed,
                    'keep_id': keep_id, 'merged_tags': merged})


@admin_bp.route('/duplicates/resolve-all', methods=('POST',))
@admin_required
def duplicates_resolve_all():
    """Apply the suggested keeper to every group matching the current view.

    Always previewed first: the UI sends dry_run=true, shows the count, and
    only re-sends with dry_run=false once the admin confirms.
    """
    data = request.get_json(silent=True) or {}
    params = dupes.normalize_params(data.get('params') or {})
    groups = dupes.find_groups(params)['groups']
    result = dupes.resolve_all(groups, g.user['id'],
                               merge_tags=bool(data.get('merge_tags')),
                               dry_run=data.get('dry_run', True) is not False)
    result['bytes_h'] = human_size(result['bytes'])
    return jsonify(result)


@admin_bp.route('/duplicates/dismiss', methods=('POST',))
@admin_required
def duplicates_dismiss():
    data = request.get_json(silent=True) or {}
    ids = json_ids(data, 'ids')
    if not ids or len(ids) < 2:
        return jsonify({'error': 'at least two ids are required'}), 400
    return jsonify({'dismissed': dupes.dismiss_group(ids, g.user['id'])})


@admin_bp.route('/duplicates/undismiss', methods=('POST',))
@admin_required
def duplicates_undismiss():
    if _wants_json():
        # The page's Undo after "Not duplicates": every pair in the group.
        ids = sorted(set(json_ids(request.get_json(silent=True) or {}, 'ids')
                         or []))
        pairs = [(a, b) for i, a in enumerate(ids) for b in ids[i + 1:]]
        return jsonify({'restored': dupes.undismiss(pairs) if pairs else 0})
    pairs = []
    for raw in request.form.getlist('pair'):
        try:
            a, b = raw.split(':', 1)
            pairs.append((int(a), int(b)))
        except ValueError:
            continue
    n = dupes.undismiss(pairs) if pairs else 0
    flash(f'{n} pair(s) restored — they can match again.'
          if n else 'No pairs were restored.',
          'success' if n else 'warning')
    return redirect(url_for('admin.duplicates'))


@admin_bp.route('/duplicates/quarantine/restore', methods=('POST',))
@admin_required
def duplicates_quarantine_restore():
    ids = _quarantine_selection()
    if ids == []:
        if _wants_json():
            return jsonify({'error': 'nothing selected'}), 400
        flash('Nothing selected.', 'warning')
        return redirect(url_for('admin.duplicates'))
    n = dupes.restore_quarantine(ids, g.user['id'])
    if _wants_json():
        # An Undo right after a resolve also takes back the tags that
        # resolve merged onto the keeper.
        data = request.get_json(silent=True) or {}
        merged = data.get('merged_tags')
        if isinstance(data.get('keep_id'), int) and isinstance(merged, list):
            dupes.unmerge_tags(data['keep_id'],
                               [t for t in merged if isinstance(t, str)],
                               g.user['id'])
        return jsonify({'restored': n})
    flash(f'{n} item(s) restored; their original tags are back.', 'success')
    return redirect(url_for('admin.duplicates'))


@admin_bp.route('/duplicates/quarantine/purge', methods=('POST',))
@admin_required
def duplicates_quarantine_purge():
    """Step two of the resolve — this is the only destructive action here."""
    ids = _quarantine_selection()
    if ids == []:
        flash('Nothing selected.', 'warning')
        return redirect(url_for('admin.duplicates'))
    deleted, failed, freed = dupes.purge_quarantine(ids, g.user['id'])
    if deleted:
        flash(f'{deleted} item(s) permanently deleted — {human_size(freed)} freed.',
              'success')
    if failed:
        flash(f'{failed} item(s) were not deleted, because the copy kept '
              'instead no longer exists or the delete failed. Restore them '
              'to keep them.', 'danger')
    return redirect(url_for('admin.duplicates'))


@admin_bp.route('/duplicates/export.csv')
@admin_required
def duplicates_export():
    params = _dupe_params()
    groups = dupes.find_groups(params)['groups']
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['group', 'media_id', 'keeper', 'similarity', 'type',
                     'width', 'height', 'bytes', 'uploader', 'upload_date',
                     'filename', 'tags'])
    for group in groups:
        for item in group['items']:
            writer.writerow([
                group['key'], item['id'],
                'keep' if item['id'] == group['keeper_id'] else 'duplicate',
                item['similarity'], item['ftype'], item['width'], item['height'],
                item['bytes'], item['uploader'], item['upload_date'],
                item['filepath'], item['tags'],
            ])
    return Response(
        buf.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': 'attachment; filename=near-duplicates.csv'},
    )
