/* Admin → Near Duplicates.
 *
 * The page shell is server-rendered; this drives the live parts:
 *   - the scan: started with fetch() and followed by polling
 *     /admin/duplicates/status, because a scan outlives the request that
 *     started it (and may be running in the other gunicorn worker);
 *   - the result grid, fetched from /admin/duplicates/groups whenever the
 *     match settings change, so re-grouping never costs a page reload;
 *   - a Compare overlay per group with every copy side by side;
 *   - resolving and dismissing in place, each with an Undo, and the
 *     quarantine / dismissed / failures panels refreshed from
 *     /admin/duplicates/panels afterwards.
 *
 * Every node carrying user-controlled text (tags, filenames, usernames) is
 * built with textContent — never innerHTML. The panels are server-rendered
 * HTML from our own templates, which escape everything they print.
 */
document.addEventListener('DOMContentLoaded', () => {
    const $ = id => document.getElementById(id);
    const groupsEl   = $('groups');
    const emptyEl    = $('groupsEmpty');
    const noteEl     = $('groupsNote');
    const countEl    = $('groupCount');
    const pagerEl    = $('pager');
    const matchForm  = $('matchForm');
    const scanForm   = $('scanForm');
    const scanBtn    = $('scanBtn');
    const cancelBtn  = $('cancelBtn');
    const refreshBtn = $('refreshBtn');
    const mergeTags  = $('mergeTags');
    const exportBtn  = $('exportBtn');
    const thresholdValue = $('thresholdValue');
    const thresholdRange = $('thresholdRange');
    const thresholdNote  = $('thresholdNote');

    const TYPE_LABEL = { image: 'photo', gif: 'GIF', video: 'video' };

    let page = 1;
    let pollTimer = null;
    let wasRunning = false;
    let lastStatus = null;
    let loadedAtHashed = null;   // coverage.hashed when the grid was loaded
    let groupsRequest = 0;       // drops responses that arrive out of order
    let pending = parseInt($('coverageLine').dataset.pending || '0', 10);  // not fingerprinted yet

    // ── helpers ───────────────────────────────────────────────────────────
    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    /* Every call site here destructures { ok, data }, so the envelope stays
     * even though the request itself is shared. */
    function postJSON(url, body) {
        return MI.postJSON(url, body)
            .then(r => r.json().catch(() => ({})).then(data => ({ ok: r.ok, data })));
    }

    const nf = new Intl.NumberFormat();
    const num = n => nf.format(n || 0);

    function fmtDuration(seconds) {
        if (seconds === null || seconds === undefined) return '—';
        const s = Math.max(0, Math.round(seconds));
        if (s < 60) return `${s}s`;
        const m = Math.floor(s / 60);
        return m < 60 ? `${m}m ${s % 60}s` : `${Math.floor(m / 60)}h ${m % 60}m`;
    }

    function fmtEta(seconds) {
        if (seconds === null || seconds === undefined) return '';
        if (seconds < 10) return 'almost done';
        if (seconds < 60) return `about ${Math.ceil(seconds / 5) * 5}s left`;
        const m = Math.round(seconds / 60);
        return m < 60 ? `about ${m} min left` : `about ${fmtDuration(seconds)} left`;
    }

    function fmtAgo(iso) {
        if (!iso) return '';
        const s = (Date.now() - new Date(iso).getTime()) / 1000;
        if (s < 60) return 'just now';
        if (s < 3600) return `${Math.round(s / 60)} min ago`;
        if (s < 86400) return `${Math.round(s / 3600)} h ago`;
        return new Date(iso).toLocaleDateString();
    }

    /* Match settings live in the query string, so a reload — or a shared
     * link — reproduces exactly the view being looked at. */
    const DEFAULTS = JSON.parse(matchForm.dataset.defaults || '{}');

    function currentParams() {
        const params = new URLSearchParams();
        const data = new FormData(matchForm);
        Object.keys(DEFAULTS).forEach(key => {
            const value = data.get(key);
            if (value !== null && String(value) !== DEFAULTS[key]) params.set(key, value);
        });
        const types = data.getAll('type');
        if (types.length && types.length < 3) params.set('types', types.join(','));
        if (matchForm.cross_uploader_only.checked) params.set('cross_uploader_only', '1');
        return params;
    }

    function syncUrl(params) {
        const query = params.toString();
        window.history.replaceState({}, '', query ? `?${query}` : window.location.pathname);
        exportBtn.href = `/admin/duplicates/export.csv${query ? `?${query}` : ''}`;
    }

    function setThreshold(bits, fromPreset) {
        thresholdValue.value = bits;
        thresholdRange.value = bits;
        thresholdNote.textContent = `${bits} of 64 bits`;
        if (!fromPreset) {
            matchForm.querySelectorAll('input[name="preset"]').forEach(r => {
                r.checked = String(r.value) === String(bits);
            });
        }
    }

    // ── stats & side panels ───────────────────────────────────────────────
    function renderStats(stats) {
        countEl.textContent = num(stats.groups);
        countEl.classList.toggle('ok', stats.groups === 0);
        $('statGroups').textContent = num(stats.groups);
        $('statRedundant').textContent = num(stats.redundant);
        $('statWasted').textContent = stats.wasted_h;
    }

    /* After a resolve/dismiss/undo: fresh totals without re-drawing the grid
     * (that would throw away the Undo links). */
    function refreshStats() {
        const params = currentParams();
        fetch(`/admin/duplicates/groups?${params.toString()}`)
            .then(r => r.json())
            .then(payload => renderStats(payload.stats))
            .catch(() => {});
    }

    function refreshPanels() {
        fetch('/admin/duplicates/panels')
            .then(r => r.json())
            .then(data => {
                $('quarantinePanel').innerHTML = data.quarantine;
                $('dismissedPanel').innerHTML = data.dismissed;
                $('errorsPanel').innerHTML = data.errors;
                $('statQuarantined').textContent = num(data.quarantine_count);
                $('statQuarantinedLabel').textContent = `In quarantine · ${data.quarantine_size}`;
            })
            .catch(() => {});
    }

    // ── result grid ───────────────────────────────────────────────────────
    function best(items, fn) {
        return Math.max(...items.map(fn));
    }

    function itemTile(group, item, bests) {
        const tile = el('div', 'dupe-item' + (item.id === group.keeper_id ? ' keeper' : ''));
        tile.dataset.id = item.id;

        const thumbWrap = el('label', 'dupe-thumb-wrap');
        thumbWrap.title = 'Keep this one';
        if (item.thumb_url) {
            const img = el('img', 'dupe-thumb');
            img.loading = 'lazy';
            img.src = item.thumb_url;
            img.alt = `#${item.id}`;
            thumbWrap.appendChild(img);
        } else {
            thumbWrap.appendChild(el('div', 'dupe-thumb dupe-thumb-missing', 'no preview'));
        }
        const keep = el('input', 'dupe-keep');
        keep.type = 'radio';
        keep.name = `keep-${group.key}`;
        keep.value = item.id;
        keep.checked = item.id === group.keeper_id;
        keep.setAttribute('aria-label', `Keep #${item.id}`);
        thumbWrap.appendChild(keep);
        thumbWrap.appendChild(el('span', 'dupe-keep-tag', 'Keep'));
        if (item.ftype === 'video') thumbWrap.appendChild(el('span', 'dupe-play', '▶'));
        tile.appendChild(thumbWrap);

        const body = el('div', 'dupe-item-body');
        const head = el('div', 'dupe-item-head');
        head.appendChild(el('span', 'dupe-id', `#${item.id}`));
        head.appendChild(el('span', 'dupe-type', TYPE_LABEL[item.ftype] || item.ftype));
        if (item.suggested) {
            head.appendChild(el('span', 'dupe-match best', '★ best copy'));
        } else {
            const match = el('span', 'dupe-match', `${item.similarity}% match`);
            match.title = 'How closely this matches the best copy';
            head.appendChild(match);
        }
        body.appendChild(head);

        const dims = el('div', 'dupe-meta');
        const pixels = (item.width || 0) * (item.height || 0);
        const res = el('span', pixels && pixels === bests.pixels ? 'dupe-top' : '',
            (item.width && item.height) ? `${item.width}×${item.height}` : 'unknown size');
        dims.appendChild(res);
        dims.appendChild(document.createTextNode(' · '));
        dims.appendChild(el('span', item.bytes && item.bytes === bests.bytes ? 'dupe-top' : '', item.size_h));
        body.appendChild(dims);
        body.appendChild(el('div', 'dupe-meta', `${item.uploader} · ${(item.upload_date || '').slice(0, 10)}`));
        if (item.subset) body.appendChild(el('div', 'dupe-meta dupe-warn', 'part of a longer clip'));

        const tags = el('div', 'dupe-tags', item.tags || '(no tags)');
        tags.title = item.tags || '';
        body.appendChild(tags);

        const open = el('a', 'dupe-link', 'Open ↗');
        open.href = item.media_url;
        open.target = '_blank';
        open.rel = 'noopener';
        body.appendChild(open);

        tile.appendChild(body);
        return tile;
    }

    function groupCard(group) {
        const card = el('div', 'dupe-group');
        card.dataset.key = group.key;
        const bests = {
            pixels: best(group.items, it => (it.width || 0) * (it.height || 0)),
            bytes: best(group.items, it => it.bytes || 0),
        };

        const head = el('div', 'dupe-group-head');
        const title = el('div', 'dupe-group-title');
        title.appendChild(el('span', 'dupe-similarity', `${group.similarity}% alike`));
        title.appendChild(el('span', 'dupe-group-sub',
            `${group.size} copies · ${group.wasted_h} to free`));
        head.appendChild(title);
        const badges = el('div', 'dupe-badges');
        group.types.forEach(t => badges.appendChild(el('span', 'dupe-badge', TYPE_LABEL[t] || t)));
        if (group.cross_uploader) badges.appendChild(el('span', 'dupe-badge warn', 'different uploaders'));
        head.appendChild(badges);
        card.appendChild(head);

        const row = el('div', 'dupe-row');
        const items = el('div', 'dupe-items');
        group.items.forEach(item => items.appendChild(itemTile(group, item, bests)));
        row.appendChild(items);
        const compare = el('button', 'dupe-compare-btn');
        compare.type = 'button';
        compare.title = 'Open every copy side by side';
        compare.appendChild(el('span', 'dupe-compare-icon', '◫'));
        compare.appendChild(el('span', 'dupe-compare-label', 'Compare'));
        compare.appendChild(el('span', 'dupe-compare-sub', `${group.size} side by side`));
        row.appendChild(compare);
        card.appendChild(row);

        const actions = el('div', 'dupe-group-actions');
        const resolve = el('button', 'btn btn-primary btn-sm');
        resolve.type = 'button';
        actions.appendChild(resolve);
        const dismiss = el('button', 'btn btn-ghost btn-sm', 'Not duplicates');
        dismiss.type = 'button';
        actions.appendChild(dismiss);
        const status = el('span', 'dupe-group-status');
        actions.appendChild(status);
        card.appendChild(actions);

        function keeperId() {
            const chosen = card.querySelector('.dupe-keep:checked');
            return chosen ? parseInt(chosen.value, 10) : group.keeper_id;
        }
        function labelResolve() {
            resolve.textContent = resolveLabel(group, keeperId());
            card.querySelectorAll('.dupe-item').forEach(tile => {
                tile.classList.toggle('keeper', parseInt(tile.dataset.id, 10) === keeperId());
            });
        }
        function setKeeper(id) {
            const radio = card.querySelector(`.dupe-keep[value="${id}"]`);
            if (radio) radio.checked = true;
            labelResolve();
        }
        items.addEventListener('change', labelResolve);
        labelResolve();

        resolve.addEventListener('click', () => resolveGroup(card, group, keeperId(), status, [resolve, dismiss]));
        dismiss.addEventListener('click', () => dismissGroup(card, group, status, [resolve, dismiss]));
        compare.addEventListener('click', () => openCompare(group, bests, {
            keeperId, setKeeper, resolve, dismiss, opener: compare,
        }));
        return card;
    }

    function resolveLabel(group, keepId) {
        const others = group.ids.length - 1;
        return `Keep #${keepId} · quarantine ${others} other${others === 1 ? '' : 's'}`;
    }

    // ── compare view ──────────────────────────────────────────────────────
    /* Every copy of one group at full quality, side by side, in an overlay.
     * "Fit" shows each file whole; "Full size" draws them all at the width of
     * the largest copy and scrolls them together, so the same spot of every
     * copy is on screen and a lower resolution shows as softer detail. The
     * keeper picked here is the card's keeper radio, so the overlay's own
     * Keep / Not duplicates buttons simply press the card's. */
    let closeCompare = null;

    function openCompare(group, bests, card) {
        if (closeCompare) closeCompare();
        const maxWidth = best(group.items, it => it.width || 0);

        const overlay = el('div', 'dupe-compare');
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        overlay.setAttribute('aria-label', `Compare ${group.size} copies`);

        const head = el('div', 'dupe-compare-head');
        const title = el('div', 'dupe-compare-title');
        title.appendChild(el('span', 'dupe-similarity', 'Compare'));
        title.appendChild(el('span', 'dupe-group-sub', `${group.similarity}% alike · ${group.size} copies`));
        head.appendChild(title);
        const tools = el('div', 'dupe-compare-tools');
        const zoomBtn = el('button', 'btn btn-ghost btn-sm', 'Full size');
        zoomBtn.type = 'button';
        zoomBtn.title = 'Show every copy at the size of the largest and scroll them together';
        tools.appendChild(zoomBtn);
        let playBtn = null;
        if (group.items.some(it => it.ftype === 'video')) {
            playBtn = el('button', 'btn btn-ghost btn-sm', '▶ Play all');
            playBtn.type = 'button';
            tools.appendChild(playBtn);
        }
        const closeBtn = el('button', 'btn btn-ghost btn-sm dupe-compare-close', '✕');
        closeBtn.type = 'button';
        closeBtn.title = 'Close (Esc)';
        closeBtn.setAttribute('aria-label', 'Close');
        tools.appendChild(closeBtn);
        head.appendChild(tools);
        overlay.appendChild(head);

        const panes = el('div', 'dupe-compare-panes');
        const boxes = [];
        const videos = [];
        group.items.forEach(item => {
            const pane = el('div', 'dupe-compare-pane');
            pane.dataset.id = item.id;

            const box = el('div', 'dupe-compare-media loading');
            let media;
            if (item.ftype === 'video') {
                media = el('video');
                media.controls = true;
                media.muted = true;
                media.loop = true;
                media.playsInline = true;
                media.preload = 'metadata';
                media.addEventListener('loadedmetadata', () => box.classList.remove('loading'));
                media.addEventListener('play', syncPlayLabel);
                media.addEventListener('pause', syncPlayLabel);
                videos.push(media);
            } else {
                media = el('img');
                media.alt = `#${item.id}`;
                media.decoding = 'async';
                media.addEventListener('load', () => box.classList.remove('loading'));
                media.addEventListener('click', e => toggleZoom(box, e));
            }
            media.addEventListener('error', () => {
                box.classList.remove('loading');
                box.classList.add('failed');
            });
            media.src = item.media_url;
            box.appendChild(media);
            box.addEventListener('scroll', () => syncScroll(box));
            boxes.push(box);
            pane.appendChild(box);

            const info = el('div', 'dupe-compare-info');
            const line = el('div', 'dupe-item-head');
            line.appendChild(el('span', 'dupe-id', `#${item.id}`));
            line.appendChild(el('span', 'dupe-type', TYPE_LABEL[item.ftype] || item.ftype));
            line.appendChild(item.suggested
                ? el('span', 'dupe-match best', '★ best copy')
                : el('span', 'dupe-match', `${item.similarity}% match`));
            info.appendChild(line);
            const dims = el('div', 'dupe-meta');
            const pixels = (item.width || 0) * (item.height || 0);
            dims.appendChild(el('span', pixels && pixels === bests.pixels ? 'dupe-top' : '',
                (item.width && item.height) ? `${item.width}×${item.height}` : 'unknown size'));
            dims.appendChild(document.createTextNode(' · '));
            dims.appendChild(el('span', item.bytes && item.bytes === bests.bytes ? 'dupe-top' : '', item.size_h));
            dims.appendChild(document.createTextNode(` · ${item.uploader} · ${(item.upload_date || '').slice(0, 10)}`));
            info.appendChild(dims);
            if (item.subset) info.appendChild(el('div', 'dupe-meta dupe-warn', 'part of a longer clip'));

            const acts = el('div', 'dupe-compare-acts');
            const keep = el('button', 'btn btn-ghost btn-sm dupe-compare-keep');
            keep.type = 'button';
            keep.addEventListener('click', () => {
                card.setKeeper(item.id);
                syncKeeper();
            });
            acts.appendChild(keep);
            const open = el('a', 'dupe-link', 'Open ↗');
            open.href = item.media_url;
            open.target = '_blank';
            open.rel = 'noopener';
            acts.appendChild(open);
            info.appendChild(acts);
            pane.appendChild(info);
            panes.appendChild(pane);
        });
        overlay.appendChild(panes);

        const foot = el('div', 'dupe-compare-foot');
        const resolve = el('button', 'btn btn-primary btn-sm');
        resolve.type = 'button';
        foot.appendChild(resolve);
        const dismiss = el('button', 'btn btn-ghost btn-sm', 'Not duplicates');
        dismiss.type = 'button';
        foot.appendChild(dismiss);
        overlay.appendChild(foot);

        function syncKeeper() {
            const keepId = card.keeperId();
            resolve.textContent = resolveLabel(group, keepId);
            panes.querySelectorAll('.dupe-compare-pane').forEach(pane => {
                const isKeeper = parseInt(pane.dataset.id, 10) === keepId;
                pane.classList.toggle('keeper', isKeeper);
                const btn = pane.querySelector('.dupe-compare-keep');
                btn.textContent = isKeeper ? '✓ Keeping this' : 'Keep this';
                btn.setAttribute('aria-pressed', String(isKeeper));
            });
        }

        function syncPlayLabel() {
            if (!playBtn) return;
            playBtn.textContent = videos.some(v => !v.paused) ? '❚❚ Pause all' : '▶ Play all';
        }

        /* Full size: every copy drawn at the largest copy's width. Clicking an
         * image keeps the clicked spot under the pointer. */
        function setZoom(on, anchor) {
            overlay.classList.toggle('zoomed', on);
            zoomBtn.textContent = on ? 'Fit' : 'Full size';
            boxes.forEach(box => {
                const media = box.firstChild;
                media.style.width = on && maxWidth ? `${maxWidth}px` : '';
            });
            expected.clear();
            if (on && anchor) {
                const { box, fx, fy } = anchor;
                box.scrollLeft = fx * box.scrollWidth - box.clientWidth / 2;
                box.scrollTop = fy * box.scrollHeight - box.clientHeight / 2;
                syncScroll(box);
            }
        }

        function toggleZoom(box, event) {
            if (overlay.classList.contains('zoomed')) return setZoom(false);
            const rect = event.target.getBoundingClientRect();
            setZoom(true, {
                box,
                fx: (event.clientX - rect.left) / rect.width,
                fy: (event.clientY - rect.top) / rect.height,
            });
        }

        /* The scroll event of a pane moved here arrives a frame later; it
         * matches the position recorded for it and is not passed on again. */
        const expected = new Map();
        function syncScroll(source) {
            if (!overlay.classList.contains('zoomed')) return;
            const was = expected.get(source);
            expected.delete(source);
            if (was && Math.abs(source.scrollLeft - was.left) <= 1
                && Math.abs(source.scrollTop - was.top) <= 1) return;
            const fx = source.scrollLeft / Math.max(1, source.scrollWidth - source.clientWidth);
            const fy = source.scrollTop / Math.max(1, source.scrollHeight - source.clientHeight);
            boxes.forEach(box => {
                if (box === source) return;
                box.scrollLeft = fx * (box.scrollWidth - box.clientWidth);
                box.scrollTop = fy * (box.scrollHeight - box.clientHeight);
                expected.set(box, { left: box.scrollLeft, top: box.scrollTop });
            });
        }

        function onKey(e) {
            if (e.key === 'Escape') close();
        }

        function close() {
            document.removeEventListener('keydown', onKey);
            // A detached <video> keeps playing and downloading; stop it first.
            videos.forEach(v => {
                v.pause();
                v.removeAttribute('src');
                v.load();
            });
            overlay.remove();
            document.body.classList.remove('dupe-compare-open');
            closeCompare = null;
            if (card.opener.isConnected) card.opener.focus();
        }

        zoomBtn.addEventListener('click', () => setZoom(!overlay.classList.contains('zoomed')));
        if (playBtn) {
            playBtn.addEventListener('click', () => {
                if (videos.some(v => !v.paused)) videos.forEach(v => v.pause());
                else videos.forEach(v => v.play().catch(() => {}));
            });
        }
        closeBtn.addEventListener('click', close);
        resolve.addEventListener('click', () => { close(); card.resolve.click(); });
        dismiss.addEventListener('click', () => { close(); card.dismiss.click(); });
        document.addEventListener('keydown', onKey);

        syncKeeper();
        document.body.appendChild(overlay);
        document.body.classList.add('dupe-compare-open');
        closeCompare = close;
        closeBtn.focus();
    }

    /* Replace a handled card with a one-line summary and an Undo. */
    function settle(card, group, message, undo) {
        const done = el('div', 'dupe-group dupe-group-done');
        done.appendChild(el('span', 'dupe-done-text', message));
        const undoBtn = el('button', 'btn btn-ghost btn-sm', 'Undo');
        undoBtn.type = 'button';
        undoBtn.addEventListener('click', () => {
            undoBtn.disabled = true;
            undo().then(ok => {
                if (!ok) {
                    undoBtn.disabled = false;
                    return;
                }
                done.replaceWith(groupCard(group));
                refreshStats();
                refreshPanels();
            });
        });
        done.appendChild(undoBtn);
        card.replaceWith(done);
        refreshStats();
        refreshPanels();
        offerNextPage();
    }

    function failed(status, buttons, message) {
        status.textContent = message;
        status.classList.add('error');
        buttons.forEach(b => { b.disabled = false; });
    }

    function resolveGroup(card, group, keepId, status, buttons) {
        const losers = group.ids.filter(id => id !== keepId);
        buttons.forEach(b => { b.disabled = true; });
        status.classList.remove('error');
        status.textContent = 'Moving to quarantine…';
        postJSON('/admin/duplicates/resolve', {
            keep_id: keepId,
            ids: group.ids,
            merge_tags: mergeTags.checked,
            distance: Math.round(group.distance),
        }).then(({ ok, data }) => {
            if (!ok) return failed(status, buttons, data.error || 'Could not resolve this group.');
            settle(card, group,
                `Kept #${keepId}. ${data.quarantined} moved to quarantine` +
                (data.failed ? ` (${data.failed} failed)` : '') + '.',
                () => postJSON('/admin/duplicates/quarantine/restore', {
                    ids: losers, keep_id: keepId, merged_tags: data.merged_tags || [],
                }).then(({ ok: undone }) => undone));
        }).catch(() => failed(status, buttons, 'Request failed.'));
    }

    function dismissGroup(card, group, status, buttons) {
        buttons.forEach(b => { b.disabled = true; });
        status.classList.remove('error');
        postJSON('/admin/duplicates/dismiss', { ids: group.ids }).then(({ ok, data }) => {
            if (!ok) return failed(status, buttons, data.error || 'Could not dismiss this group.');
            settle(card, group, `Marked ${group.size} items as not duplicates.`,
                () => postJSON('/admin/duplicates/undismiss', { ids: group.ids })
                    .then(({ ok: undone }) => undone));
        }).catch(() => failed(status, buttons, 'Request failed.'));
    }

    /* Once every card on the page is handled, offer the next batch: the
     * handled groups are gone server-side, so "the same page" is new. */
    function offerNextPage() {
        if (groupsEl.querySelector('.dupe-group:not(.dupe-group-done)')) return;
        if ($('nextBatch')) return;
        const more = el('button', 'btn btn-primary btn-sm', 'Show the next groups');
        more.id = 'nextBatch';
        more.type = 'button';
        more.addEventListener('click', () => loadGroups());
        const wrap = el('div', 'dupe-next');
        wrap.appendChild(more);
        groupsEl.appendChild(wrap);
    }

    function renderGroups(payload) {
        if (closeCompare) closeCompare();   // its group may be gone from the new list
        groupsEl.innerHTML = '';
        const groups = payload.groups || [];
        page = payload.page || 1;
        renderStats(payload.stats);

        const notes = [];
        if (payload.truncated) {
            notes.push('Too many possible matches to compare them all, so this list is incomplete. ' +
                       'Choose a stricter setting for a complete result.');
        }
        if (pending > 0 && payload.stats.compared) {
            notes.push(`${num(pending)} item(s) are not fingerprinted yet and can't show up here until they are scanned.`);
        }
        noteEl.hidden = !notes.length;
        noteEl.textContent = notes.join(' ');

        if (!groups.length) {
            emptyEl.hidden = false;
            emptyEl.textContent = payload.stats.compared
                ? `No duplicates among ${num(payload.stats.compared)} fingerprinted item(s) at this setting.`
                : 'Nothing is fingerprinted yet. Start a scan above.';
            pagerEl.hidden = true;
            return;
        }
        emptyEl.hidden = true;
        groups.forEach(group => groupsEl.appendChild(groupCard(group)));

        pagerEl.hidden = payload.pages <= 1;
        $('pageLabel').textContent = `Page ${payload.page} of ${payload.pages}`;
        $('prevPage').disabled = payload.page <= 1;
        $('nextPage').disabled = !payload.has_more;
    }

    function loadGroups() {
        const params = currentParams();
        syncUrl(params);
        params.set('page', page);
        const ticket = ++groupsRequest;
        countEl.textContent = '…';
        groupsEl.classList.add('loading');
        refreshBtn.hidden = true;
        loadedAtHashed = lastStatus ? lastStatus.coverage.hashed : null;
        fetch(`/admin/duplicates/groups?${params.toString()}`)
            .then(r => r.json())
            .then(payload => { if (ticket === groupsRequest) renderGroups(payload); })
            .catch(() => {
                if (ticket !== groupsRequest) return;
                emptyEl.hidden = false;
                emptyEl.textContent = 'Could not load the groups. Reload the page to try again.';
            })
            .finally(() => { if (ticket === groupsRequest) groupsEl.classList.remove('loading'); });
    }

    // ── scan progress ─────────────────────────────────────────────────────
    function renderCoverage(cov) {
        pending = cov.pending;
        $('statIndexed').textContent = num(cov.hashed);
        $('statIndexedLabel').textContent = `Fingerprinted of ${num(cov.total)}`;
        let line;
        if (!cov.total) line = 'The public library is empty.';
        else if (!cov.hashed && !cov.failed) line = `None of the ${num(cov.total)} public items is fingerprinted yet.`;
        else if (cov.pending) line = `${num(cov.pending)} of ${num(cov.total)} items are not fingerprinted yet.`;
        else line = `All ${num(cov.total)} public items are fingerprinted.`;
        if (cov.failed) line += ` ${num(cov.failed)} could not be read (listed at the bottom).`;
        $('coverageLine').textContent = line;
        scanBtn.textContent = !cov.hashed ? 'Scan library'
            : cov.pending ? `Scan ${num(cov.pending)} new item${cov.pending === 1 ? '' : 's'}`
            : 'Scan for new items';
    }

    function renderRunning(status) {
        const fill = $('progressFill');
        const todo = status.todo || {};
        const done = status.done || {};
        let title = status.phase === 'videos' ? 'Fingerprinting videos…' : 'Fingerprinting photos and GIFs…';
        if (status.cancel_requested) title = 'Stopping…';
        if (status.stalled) title = 'The scan is not responding…';
        $('progressTitle').textContent = title;
        $('progressPct').textContent = `${Math.floor(status.percent)}%`;
        fill.style.width = `${status.percent}%`;
        fill.classList.toggle('stalled', !!status.stalled);
        fill.classList.remove('error');

        const counts = [];
        if (todo.still) counts.push(`Photos & GIFs ${num(done.still)} / ${num(todo.still)}`);
        if (todo.video) counts.push(`Videos ${num(done.video)} / ${num(todo.video)}`);
        if (status.failed) counts.push(`${num(status.failed)} could not be read`);
        if (status.skipped) counts.push(`${num(status.skipped)} already done`);
        $('progressCounts').textContent = counts.join(' · ');

        const timing = [`${fmtDuration(status.elapsed)} elapsed`];
        if (status.rate) timing.push(`${status.rate >= 10 ? Math.round(status.rate) : status.rate} items/s`);
        if (status.eta !== null && !status.cancel_requested) timing.push(fmtEta(status.eta));
        $('progressTiming').textContent = timing.join(' · ');

        const now = (status.current || []).filter(c => c.ftype === 'video' || c.secs >= 2);
        $('progressNow').textContent = status.stalled
            ? 'No progress report for a while. If the server restarted, the scan is closed out within 2 minutes; scan again to continue where it stopped.'
            : now.length
                ? 'Working on ' + now.map(c => `#${c.id} (${TYPE_LABEL[c.ftype] || c.ftype}, ${fmtDuration(c.secs)})`).join(', ')
                : '';
    }

    function renderFinished(status) {
        const banner = $('scanResult');
        if (!status.job_id || status.state === 'idle') {
            banner.hidden = true;
            return;
        }
        const when = fmtAgo(status.finished_at);
        const took = status.elapsed !== null ? ` in ${fmtDuration(status.elapsed)}` : '';
        let text;
        let tone = '';
        if (status.state === 'done') {
            text = `Last scan finished ${when}${took}: ${num(status.hashed)} fingerprinted`;
            if (status.failed) text += `, ${num(status.failed)} could not be read`;
            text += '.';
        } else if (status.state === 'cancelled') {
            text = `Last scan was stopped ${when} after ${num(status.processed)} of ${num(status.total)} items. ` +
                   ((status.options || {}).rehash
                       ? 'The items it did not reach keep their previous fingerprint.'
                       : 'Their fingerprints are kept; scan again to do the rest.');
            tone = 'warn';
        } else {
            text = `Last scan stopped ${when}: ${status.error || 'unknown error'}. ` +
                   'Everything fingerprinted until then is kept; scan again to continue.';
            tone = 'error';
        }
        banner.className = `dupe-banner ${tone}`;
        banner.textContent = text;
        banner.hidden = false;
    }

    function renderStatus(status) {
        lastStatus = status;
        if (loadedAtHashed === null) loadedAtHashed = status.coverage.hashed;
        renderCoverage(status.coverage);
        const running = !!status.running;
        $('progress').hidden = !running;
        cancelBtn.hidden = !running;
        cancelBtn.disabled = running && status.cancel_requested;
        scanBtn.disabled = running;
        scanForm.querySelectorAll('input[type="checkbox"]').forEach(box => { box.disabled = running; });

        if (running) {
            renderRunning(status);
            $('scanResult').hidden = true;
            // New fingerprints may hold new groups: offer them without
            // re-drawing a grid the admin may be working through.
            refreshBtn.hidden = loadedAtHashed === null || status.coverage.hashed === loadedAtHashed;
        } else {
            renderFinished(status);
        }

        if (wasRunning && !running) {
            // A finished scan changes the index — pull fresh groups.
            page = 1;
            loadGroups();
            refreshPanels();
        }
        wasRunning = running;
        schedulePoll(running ? 1000 : 15000);
    }

    function schedulePoll(delay) {
        clearTimeout(pollTimer);
        pollTimer = setTimeout(pollStatus, document.hidden ? Math.max(delay, 30000) : delay);
    }

    function pollStatus() {
        fetch('/admin/duplicates/status')
            .then(r => {
                if (!r.ok) throw new Error(r.status);
                return r.json();
            })
            .then(renderStatus)
            .catch(() => schedulePoll(5000));
    }

    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) pollStatus();
    });

    scanForm.addEventListener('submit', e => {
        e.preventDefault();
        scanBtn.disabled = true;
        $('scanResult').hidden = true;
        postJSON('/admin/duplicates/scan', {
            rehash: scanForm.rehash.checked,
            retry_failed: scanForm.retry_failed.checked,
        }).then(({ data }) => {
            if (data.status) renderStatus(data.status);
            if (data.started) {
                scanForm.rehash.checked = false;
                scanForm.retry_failed.checked = false;
                scanForm.querySelector('details').open = false;
                return;
            }
            scanBtn.disabled = false;
            const banner = $('scanResult');
            banner.className = 'dupe-banner';
            banner.textContent = data.message || 'The scan did not start.';
            banner.hidden = false;
        }).catch(() => {
            scanBtn.disabled = false;
            pollStatus();
        });
    });

    cancelBtn.addEventListener('click', () => {
        cancelBtn.disabled = true;
        $('progressTitle').textContent = 'Stopping…';
        postJSON('/admin/duplicates/cancel', {}).finally(pollStatus);
    });

    /* "Try these again" in the failures panel, which is re-rendered from
     * the server — hence the delegated listener. */
    document.addEventListener('submit', e => {
        if (e.target.id !== 'retryForm') return;
        e.preventDefault();
        scanForm.retry_failed.checked = true;
        scanForm.requestSubmit();
        window.scrollTo({ top: $('scanSection').offsetTop - 80, behavior: 'smooth' });
    });

    // ── bulk resolve, always previewed ────────────────────────────────────
    $('resolveAllBtn').addEventListener('click', () => {
        const params = {};
        currentParams().forEach((value, key) => { params[key] = value; });
        const merge = mergeTags.checked;
        postJSON('/admin/duplicates/resolve-all', { params, merge_tags: merge, dry_run: true })
            .then(({ data }) => {
                if (!data.quarantined) {
                    window.alert('Nothing to resolve at the current settings.');
                    return;
                }
                if (!window.confirm(
                    `Keep the ★ best copy in each of ${num(data.groups)} group(s) and ` +
                    `move ${num(data.quarantined)} duplicate(s) to the quarantine? ` +
                    `Deleting them later frees about ${data.bytes_h}.\n\n` +
                    'Nothing is deleted by this step, and every item can be restored.')) return;
                return postJSON('/admin/duplicates/resolve-all',
                                { params, merge_tags: merge, dry_run: false })
                    .then(({ data: done }) => {
                        const banner = $('resolveResult');
                        banner.hidden = false;
                        banner.textContent = `${num(done.quarantined)} item(s) moved to the quarantine` +
                            (done.failed ? `, ${num(done.failed)} failed` : '') +
                            '. Review them below, then restore or delete them there.';
                        page = 1;
                        loadGroups();
                        refreshPanels();
                    });
            })
            .catch(() => window.alert('Request failed.'));
    });

    // ── wiring ────────────────────────────────────────────────────────────
    matchForm.addEventListener('submit', e => e.preventDefault());
    matchForm.addEventListener('change', e => {
        $('resolveResult').hidden = true;
        // Showing no type at all would be an empty page: keep the last one.
        if (e.target.name === 'type' && !matchForm.querySelector('input[name="type"]:checked')) {
            e.target.checked = true;
            return;
        }
        if (e.target.name === 'preset') setThreshold(e.target.value, true);
        if (e.target === thresholdRange) setThreshold(thresholdRange.value, false);
        page = 1;
        loadGroups();
    });
    thresholdRange.addEventListener('input', () => {
        thresholdNote.textContent = `${thresholdRange.value} of 64 bits`;
    });
    refreshBtn.addEventListener('click', () => loadGroups());
    $('prevPage').addEventListener('click', () => {
        if (page > 1) { page--; loadGroups(); window.scrollTo({ top: $('resultsSection').offsetTop - 80 }); }
    });
    $('nextPage').addEventListener('click', () => {
        page++;
        loadGroups();
        window.scrollTo({ top: $('resultsSection').offsetTop - 80 });
    });

    setThreshold(thresholdValue.value, false);
    syncUrl(currentParams());
    pollStatus();
    loadGroups();
});
