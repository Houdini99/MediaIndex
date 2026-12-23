/* Empty-state markup for a card or lightbox with no tags. Passed to
 * MI.tagPills, which otherwise renders an empty string. */
const NO_TAGS = '<span class="no-tags">No tags</span>';

/* ── Lazy image observer ── */
    const lazyObserver = new IntersectionObserver((entries, obs) => {
        entries.forEach(e => {
            if (e.isIntersecting) {
                e.target.src = e.target.dataset.src;
                obs.unobserve(e.target);
            }
        });
    }, { rootMargin: '150px', threshold: 0.05 });

    document.addEventListener('DOMContentLoaded', function () {
        document.querySelectorAll('img.thumb').forEach(img => lazyObserver.observe(img));

        const sentinel = document.getElementById('scroll-sentinel');
        const gallery  = document.querySelector('.gallery');
        if (!sentinel || !gallery) return;

        let loading = false, exhausted = false;
        // The last item loaded: the next page is "what follows it". A page
        // number would skip or repeat items once one is deleted or uploaded.
        const last = [...gallery.querySelectorAll('.gallery-item[data-id]')].pop();
        let after = last ? last.dataset.id : null;
        const params = new URLSearchParams(window.location.search);

        const esc = MI.esc;   // shared helper (static/js/common.js)

        /* Same markup as the server-rendered card in templates/index.html
         * (the first page): change both. */
        function createCard(media) {
            const id   = media.id;
            const type = media.type;
            const div  = document.createElement('div');
            div.className = 'gallery-item';
            div.dataset.id = id;
            div.innerHTML =
                `<div class="action-buttons">
                   <button class="action-btn edit-btn" data-action="edit" data-id="${id}" data-stop title="Edit tags">✎</button>
                   <button class="action-btn delete-btn" data-action="delete" data-id="${id}" data-stop title="Delete File">×</button>
                 </div>
                 <div class="thumb-wrapper">
                   <img class="thumb" loading="lazy" data-action="open" data-id="${id}"
                        data-src="/thumbs/${esc(media.thumb)}"
                        src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
                        alt=""/>
                   <div class="thumb-overlay"></div>
                   ${type ? `<span class="type-badge ${esc(type)}">${esc(type)}</span>` : ''}
                   ${media.is_private ? `<span class="type-badge private" title="Only visible to you">private</span>` : ''}
                 </div>
                 <div class="card-body">
                   <div class="card-tags">${MI.tagPills(media.tags, NO_TAGS)}</div>
                 </div>
                 <div id="edit-form-${id}" class="edit-form">
                   <input type="text" id="edit-input-${id}" value="${esc(media.tags||'')}" placeholder="Tags separated by commas…" data-tag-ac>
                   <div class="edit-form-btns">
                     <button type="button" class="cancel-btn" data-action="edit-cancel" data-id="${id}">Cancel</button>
                     <button type="button" class="save-btn" data-action="edit-save" data-id="${id}">Save</button>
                   </div>
                 </div>`;
            return div;
        }

        function loadNextPage(onDone) {
            if (loading || exhausted || after === null) { if (onDone) onDone(false); return; }
            loading = true;
            sentinel.innerHTML = '<div class="loader"></div>';
            const url = new URL('/api/media', location.origin);
            ['type','search','exclude_tags','hide_ai','private_only','sort','sort_seed'].forEach(k => {
                const v = params.get(k);
                if (v) url.searchParams.set(k, v);
            });
            url.searchParams.set('after', after);
            fetch(url).then(r => {
                if (!r.ok) throw new Error(r.status);
                return r.json();
            }).then(data => {
                if (data.media.length) after = data.media[data.media.length - 1].id;
                data.media.forEach(m => {
                    const card = createCard(m);
                    gallery.insertBefore(card, sentinel);
                    lazyObserver.observe(card.querySelector('img.thumb'));
                });
                sentinel.innerHTML = '';
                if (!data.has_more) {
                    exhausted = true;
                    sentinel.style.display = 'none';
                    scrollObs.disconnect();
                }
                loading = false;
                if (onDone) onDone(data.media.length > 0);
            }).catch(() => {
                // Nothing moved on, so the button (or scrolling away and
                // back) asks for the same page again.
                loading = false;
                sentinel.innerHTML = '<p>Could not load more.</p>' +
                    '<button class="btn btn-ghost" type="button" data-action="load-more">Try again</button>';
                if (onDone) onDone(false);
            });
        }

        // Lets the lightbox pull in the next page when navigating past the
        // last loaded card.
        window.__galleryLoadMore = loadNextPage;
        MI.on('load-more', () => loadNextPage());

        const scrollObs = new IntersectionObserver(
            entries => { if (entries[0].isIntersecting) loadNextPage(); },
            { rootMargin: '250px' }
        );
        scrollObs.observe(sentinel);
    });

    /* ── Modal ── */
    //: The /mediadata answer for the item on screen: its tags seed the
    //  in-lightbox editor, can_edit decides whether Edit and Delete show.
    let modalData = null;

    function openModal(id) {
        fetch('/mediadata/' + id).then(r => r.json()).then(d => {
            if (d.error) return;
            const modal    = document.getElementById('modal-bg');
            const wasOpen  = modal.classList.contains('active');
            const isVideo  = d.type === 'video';
            const container = modal.querySelector('.modal-view-content');
            zoom.out();           // clear any zoom left over from the last image
            resetSwipe(false);    // a swipe that carried the last one away
            container.innerHTML = '';
            const el = document.createElement(isVideo ? 'video' : 'img');
            el.className = 'modal-media';
            el.src = d.filepath;          // already the /media/<name> URL
            if (isVideo) {
                el.controls = true;
                el.loop = true;   // the slideshow turns it off while it runs
            } else {
                el.alt = '';
                // Click-to-zoom, dispatched by common.js. Images and GIFs
                // only — on a video a click belongs to play/pause.
                el.classList.add('zoomable');
                el.dataset.action = 'zoom';
            }
            container.appendChild(el);

            modalData = d;
            closeModalEdit();
            renderModalTags(d.tags);

            const dl = document.getElementById('modal-download');
            dl.href = d.filepath;
            dl.setAttribute('download', d.download_name);
            dl.title = 'Download ' + d.download_name;
            document.getElementById('modal-download-name').textContent = d.download_name;

            // The server refuses anyone else's edit or delete; offering the
            // buttons regardless made the refusal look like a broken page.
            modal.querySelector('.modal-delete-btn').hidden = !d.can_edit;
            modal.querySelector('.modal-edit-btn').hidden = !d.can_edit;

            modal.dataset.currentId = id;
            if (!wasOpen) {
                modal.classList.add('active');
                document.documentElement.classList.add('modal-open');
                pushLightboxHistory();
            }
            updateModalNavButtons();
            if (slideshowOn) scheduleSlideshowAdvance();
        }).catch(() => resetSwipe(true));
    }

    function renderModalTags(tags) {
        const footer = document.querySelector('#modal-bg .modal-tags');
        footer.innerHTML = tags
            ? '<span class="modal-tag-label">Tags:</span>' + MI.tagPills(tags)
            : NO_TAGS;
    }

    /* ── Lightbox ↔ browser history ─────────────────────────────────────
     * On a phone the system Back gesture is how anything gets closed. With
     * no history entry of its own, Back left the gallery altogether — and
     * with it every page infinite scroll had loaded. Opening pushes an
     * entry, Back (popstate) closes, and every other way of closing goes
     * through history.back() so the entry never outlives the lightbox.
     */
    const LIGHTBOX_STATE = 'miLightbox';

    function pushLightboxHistory() {
        if (!(history.state && history.state[LIGHTBOX_STATE])) {
            history.pushState({ [LIGHTBOX_STATE]: true }, '');
        }
    }

    function closeModal() {
        if (history.state && history.state[LIGHTBOX_STATE]) history.back();   // → popstate
        else closeModalNow();
    }

    function closeModalNow() {
        stopSlideshow();
        zoom.out();
        resetSwipe(false);
        closeModalEdit();
        modalData = null;
        const modal = document.getElementById('modal-bg');
        modal.classList.remove('active');
        document.documentElement.classList.remove('modal-open');
        // Stop video playback
        const v = modal.querySelector('video');
        if (v) { v.pause(); v.src = ''; }
        modal.querySelector('.modal-view-content').innerHTML = '';
        modal.querySelector('.modal-tags').innerHTML = '';
    }

    window.addEventListener('popstate', () => {
        const modal = document.getElementById('modal-bg');
        if (modal && modal.classList.contains('active')) closeModalNow();
    });
    // A reload (bulk actions end in one) keeps the entry but not the open
    // lightbox; drop the marker so the next Back is a real one.
    if (history.state && history.state[LIGHTBOX_STATE]) history.replaceState(null, '');

    /* ── Tags: edit in place ────────────────────────────────────────────
     * Both editors — the card's (desktop) and the lightbox's (every width,
     * and the only one on a phone) — save through here. The route answers
     * scripted callers with the tags as stored, normalized, so the card is
     * redrawn from those rather than reloading the page and losing every
     * page infinite scroll had loaded.
     */
    function saveTags(id, value) {
        const fd = new FormData();
        fd.append('tags', value.trim());
        return MI.post(`/edit/${id}`, fd)
            .then(r => r.json().catch(() => ({ updated: false })))
            .then(data => {
                if (!data.updated) throw new Error('refused');
                const tags = data.tags || '';
                updateCardTags(id, tags);
                return tags;
            });
    }

    function updateCardTags(id, tags) {
        document.querySelectorAll(`.gallery-item[data-id="${id}"]`).forEach(card => {
            const pills = card.querySelector('.card-tags');
            if (pills) pills.innerHTML = MI.tagPills(tags, NO_TAGS);
            const input = card.querySelector('.edit-form input');
            if (input) input.value = tags;
        });
    }

    function openModalEdit() {
        if (!modalData) return;
        stopSlideshow();
        zoom.out();
        const input = document.getElementById('modal-edit-input');
        // Ready to add to: the existing tags, then a separator and the caret.
        const tags = (modalData.tags || '').split(',').map(t => t.trim()).filter(Boolean);
        input.value = tags.length ? tags.join(', ') + ', ' : '';
        document.querySelector('#modal-bg .modal-tags-row').hidden = true;
        document.getElementById('modal-edit').hidden = false;
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
    }

    function closeModalEdit() {
        const edit = document.getElementById('modal-edit');
        if (!edit || edit.hidden) return false;
        edit.hidden = true;
        document.querySelector('#modal-bg .modal-tags-row').hidden = false;
        return true;
    }

    function saveModalEdit() {
        if (!modalData) return;
        const id = modalData.id;
        const btn = document.getElementById('modal-edit-save');
        btn.disabled = true;
        saveTags(id, document.getElementById('modal-edit-input').value)
            .then(tags => {
                if (modalData && modalData.id === id) {
                    modalData.tags = tags;
                    renderModalTags(tags);
                }
                closeModalEdit();
            })
            .catch(() => alert('Could not save the tags — the file may not be yours.'))
            .finally(() => { btn.disabled = false; });
    }

    /* ── Preview zoom ────────────────────────────────────────────────────
     * Click the preview image to magnify it about the cursor; while zoomed
     * the wheel steps the level. scale() with a transform-origin that
     * tracks the pointer holds the point under the cursor still, so moving
     * the mouse pans the magnified image. Only the <img> is transformed and
     * .modal-view-content clips it, so nothing else on the page moves.
     *
     * The clip box is pinned to the image's rendered box in pixels rather
     * than left to CSS: .modal-view-content is a shrink-to-fit flex item,
     * and wherever it comes out wider than a height-capped image the crop
     * would show backdrop down the image's sides. Pinning it only while
     * zoomed leaves the normal layout exactly as it was.
     */
    function zoomViewport() {
        return document.querySelector('#modal-bg .modal-view-content');
    }

    /* The cursor as a percentage of the image box. Measured on the viewport,
     * not the image: once zoomed, the image's own rect is the scaled one. */
    function setZoomOrigin(ev, img) {
        const r = img.parentElement.getBoundingClientRect();
        const pct = (v, size) => Math.max(0, Math.min(100, size ? v / size * 100 : 50));
        img.style.transformOrigin =
            pct(ev.clientX - r.left, r.width) + '% ' +
            pct(ev.clientY - r.top,  r.height) + '%';
    }

    /* zoom.out() is safe to call unconditionally — openModal and
     * closeModal both do. */
    const zoom = MI.zoom({
        origin: setZoomOrigin,
        enter(img) {
            const vp = img.parentElement;
            const r  = img.getBoundingClientRect();   // still the untransformed box
            vp.style.width  = r.width + 'px';
            vp.style.height = r.height + 'px';
            vp.classList.add('zoom-viewport');
            img.classList.add('zoomed');
            document.getElementById('modal-bg').classList.add('zoom-active');
            // An image that slides away five seconds into a close look is useless.
            stopSlideshow();
        },
        leave(img) {
            if (img) img.classList.remove('zoomed');
            const vp = zoomViewport();
            if (vp) {
                vp.classList.remove('zoom-viewport');
                vp.style.width  = '';
                vp.style.height = '';
            }
            const bg = document.getElementById('modal-bg');
            if (bg) bg.classList.remove('zoom-active');
        },
    });

    /* ── Lightbox swipe (touch) ─────────────────────────────────────────
     * Sideways moves to the neighbour, down closes, and the picture follows
     * the finger so the gesture shows what it will do before it does it.
     * Nothing here runs while zoomed: a drag then pans (MI.zoom). On a
     * phone .modal-body is touch-action:none (index.css), so the browser
     * neither scrolls nor pull-to-refreshes underneath the gesture.
     */
    const SWIPE_COMMIT = 60;    // px sideways to change picture
    const SWIPE_CLOSE  = 110;   // px down to close
    let swipe = null;

    function swipeTarget() {
        return document.querySelector('#modal-bg .modal-view-content');
    }

    function resetSwipe(animated) {
        swipe = null;
        const vp = swipeTarget();
        if (!vp) return;
        vp.style.transition = animated ? 'transform .2s ease-out, opacity .2s ease-out' : '';
        vp.style.transform = '';
        vp.style.opacity = '';
    }

    document.addEventListener('DOMContentLoaded', () => {
        const body = document.querySelector('#modal-bg .modal-body');
        if (!body) return;
        body.addEventListener('touchstart', e => {
            swipe = null;
            if (e.touches.length !== 1 || zoom.scale) return;
            const t = e.touches[0];
            // A video's own controls take the drags along its bottom edge.
            if (e.target.tagName === 'VIDEO') {
                const r = e.target.getBoundingClientRect();
                if (t.clientY > r.bottom - 72) return;
            }
            swipe = { x: t.clientX, y: t.clientY, dx: 0, dy: 0, axis: null };
        }, { passive: true });

        body.addEventListener('touchmove', e => {
            if (!swipe || zoom.scale || e.touches.length !== 1) return;
            const t = e.touches[0];
            swipe.dx = t.clientX - swipe.x;
            swipe.dy = t.clientY - swipe.y;
            if (!swipe.axis && Math.hypot(swipe.dx, swipe.dy) > 10) {
                swipe.axis = Math.abs(swipe.dx) > Math.abs(swipe.dy) ? 'x' : 'y';
            }
            const vp = swipeTarget();
            vp.style.transition = 'none';
            if (swipe.axis === 'x') {
                vp.style.transform = `translateX(${swipe.dx}px)`;
            } else if (swipe.axis === 'y' && swipe.dy > 0) {
                vp.style.transform = `translateY(${swipe.dy}px) scale(${Math.max(.85, 1 - swipe.dy / 1500)})`;
                vp.style.opacity = String(Math.max(.35, 1 - swipe.dy / 450));
            }
        }, { passive: true });

        body.addEventListener('touchend', () => {
            const s = swipe;
            swipe = null;
            if (!s || !s.axis || zoom.scale) return;
            if (s.axis === 'x' && Math.abs(s.dx) > SWIPE_COMMIT) {
                const dir = s.dx < 0 ? 1 : -1;
                const vp = swipeTarget();
                vp.style.transition = 'transform .16s ease-in, opacity .16s ease-in';
                vp.style.transform = `translateX(${dir > 0 ? -60 : 60}%)`;
                vp.style.opacity = '0';
                // openModal() puts it back once the neighbour has loaded;
                // at either end of the gallery there is none, so spring back.
                if (!modalNav(dir)) resetSwipe(true);
            } else if (s.axis === 'y' && s.dy > SWIPE_CLOSE) {
                closeModal();
            } else {
                resetSwipe(true);
            }
        });
        body.addEventListener('touchcancel', () => resetSwipe(true));
    });

    /* ── Lightbox navigation ── */
    function galleryIds() {
        return [...document.querySelectorAll('.gallery-item[data-id]')]
            .map(el => parseInt(el.dataset.id, 10));
    }

    function modalIndex() {
        const cur = parseInt(document.getElementById('modal-bg').dataset.currentId, 10);
        const ids = galleryIds();
        return { ids, idx: ids.indexOf(cur) };
    }

    function modalNav(dir) {
        const { ids, idx } = modalIndex();
        if (idx === -1) return false;
        const target = idx + dir;
        if (target < 0) return false;
        if (target >= ids.length) {
            // Past the last loaded card — fetch the next page, then continue.
            if (window.__galleryLoadMore) {
                window.__galleryLoadMore(gotMore => {
                    const more = galleryIds();
                    if (gotMore && target < more.length) openModal(more[target]);
                    else stopSlideshow();
                });
            } else {
                stopSlideshow();
            }
            return false;
        }
        openModal(ids[target]);
        // Prefetch when the slideshow/user approaches the end of the page.
        if (ids.length - target <= 5 && window.__galleryLoadMore) window.__galleryLoadMore();
        return true;
    }

    function updateModalNavButtons() {
        const { ids, idx } = modalIndex();
        document.querySelector('.modal-nav-prev').disabled = idx <= 0;
        document.querySelector('.modal-nav-next').disabled = idx === -1;
    }

    /* ── Slideshow ── */
    const SLIDESHOW_MS = 5000;
    let slideshowOn = false;
    let slideshowTimer = null;

    function scheduleSlideshowAdvance() {
        clearTimeout(slideshowTimer);
        const modal = document.getElementById('modal-bg');
        const v = modal.querySelector('video');
        if (v) {
            // Let videos play through instead of cutting them off mid-play.
            // A looping video never fires `ended`, so it plays once here.
            v.loop = false;
            v.onended = () => { if (slideshowOn) modalNav(1); };
            v.muted = true;   // autoplay is blocked for unmuted video
            v.play().catch(() => {
                slideshowTimer = setTimeout(() => { if (slideshowOn) modalNav(1); }, SLIDESHOW_MS);
            });
        } else {
            slideshowTimer = setTimeout(() => { if (slideshowOn) modalNav(1); }, SLIDESHOW_MS);
        }
    }

    function toggleSlideshow() {
        slideshowOn ? stopSlideshow() : startSlideshow();
    }

    function setSlideshowButton(on) {
        const btn = document.getElementById('modal-slideshow');
        if (!btn) return;
        btn.classList.toggle('active', on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        btn.setAttribute('aria-label', on ? 'Stop slideshow' : 'Start slideshow');
        btn.querySelector('[data-ss-play]').hidden = on;
        btn.querySelector('[data-ss-pause]').hidden = !on;
        document.getElementById('modal-slideshow-label').textContent = on ? 'Stop' : 'Slideshow';
    }

    function startSlideshow() {
        slideshowOn = true;
        setSlideshowButton(true);
        closeModalEdit();
        scheduleSlideshowAdvance();
    }

    function stopSlideshow() {
        if (!slideshowOn && !slideshowTimer) return;
        slideshowOn = false;
        clearTimeout(slideshowTimer);
        slideshowTimer = null;
        setSlideshowButton(false);
        const v = document.querySelector('#modal-bg video');
        if (v) v.loop = true;
    }

    function modalDelete() {
        const id = document.getElementById('modal-bg').dataset.currentId;
        if (id) deleteMedia(id);
    }

    /* ── Bulk select / delete ── */
    let selectMode = false;
    const selectedIds = new Set();

    function toggleSelectMode() {
        selectMode = !selectMode;
        document.body.classList.toggle('select-mode', selectMode);
        const toggle = document.getElementById('select-toggle');
        toggle.classList.toggle('active', selectMode);
        toggle.setAttribute('aria-pressed', selectMode ? 'true' : 'false');
        document.getElementById('select-toggle-label').textContent = selectMode ? 'Done' : 'Select';
        if (selectMode) {
            // Open edit forms would swallow the selection clicks.
            document.querySelectorAll('.edit-form').forEach(f => f.classList.remove('active'));
        } else {
            closeBulkTagEditor();
            bulkClear();
        }
    }

    function updateBulkBar() {
        const n = selectedIds.size;
        document.getElementById('bulk-count').textContent =
            `${n} selected`;
        document.querySelectorAll('.bulk-needs-sel').forEach(b => { b.disabled = n === 0; });
    }

    function bulkClear() {
        selectedIds.clear();
        document.querySelectorAll('.gallery-item.selected').forEach(el => el.classList.remove('selected'));
        updateBulkBar();
    }

    function bulkSelectAll() {
        document.querySelectorAll('.gallery-item[data-id]').forEach(el => {
            selectedIds.add(parseInt(el.dataset.id, 10));
            el.classList.add('selected');
        });
        updateBulkBar();
    }

    /* Send a bulk action in parts, one after the other: the server takes at
     * most 500 ids a request (MAX_IDS), and a privacy change, which rewrites
     * every file, has to answer before the reverse proxy gives up on it.
     * The last part carries the counts of the earlier ones, for the one
     * message the reloaded page shows. */
    let bulkRunning = false;

    async function bulkSend(url, ids, extra, size, onProgress) {
        if (bulkRunning) return;
        bulkRunning = true;
        const count = { ok: 0, failed: 0 };
        let done = 0;
        try {
            while (done < ids.length) {
                const part = ids.slice(done, done + size);
                const r = await MI.postJSON(url, {
                    ...extra, ids: part, more: done + part.length < ids.length,
                    ok_before: count.ok, failed_before: count.failed,
                });
                if (!r.ok) throw new Error(r.status);
                const data = await r.json();
                count.ok += data.deleted || data.updated || 0;
                count.failed += data.failed || 0;
                done += part.length;
                if (onProgress && done < ids.length) onProgress(done);
            }
        } catch (err) {
            if (!done) throw err;
            alert(`Stopped after ${done} of ${ids.length} files. Select the rest and try again.`);
        } finally {
            bulkRunning = false;
        }
        location.reload();
    }

    function bulkDelete() {
        const ids = [...selectedIds];
        if (!ids.length || bulkRunning) return;
        if (!confirm(`Are you sure you want to delete ${ids.length} file${ids.length !== 1 ? 's' : ''}? This cannot be undone.`)) return;
        const btn = document.getElementById('bulk-delete');
        btn.disabled = true;
        btn.textContent = 'Deleting…';
        bulkSend('/delete-bulk', ids, {}, 500,
                 done => { btn.textContent = `Deleting… ${done}/${ids.length}`; })
            .catch(() => {
                alert('Error deleting files.');
                btn.textContent = '🗑 Delete';
                updateBulkBar();
            });
    }

    function bulkSetPrivacy(makePrivate) {
        const ids = [...selectedIds];
        if (!ids.length || bulkRunning) return;
        const s = ids.length !== 1 ? 's' : '';
        const msg = makePrivate
            ? `Make ${ids.length} file${s} private? They will be encrypted and only visible to their owner.`
            : `Make ${ids.length} file${s} public? They will be decrypted and visible to every user.`;
        if (!confirm(msg)) return;
        const label = document.getElementById('bulk-count');
        const progress = done => {
            label.textContent = `Making ${makePrivate ? 'private' : 'public'}… ${done}/${ids.length}`;
        };
        document.querySelectorAll('.bulk-needs-sel').forEach(b => { b.disabled = true; });
        progress(0);
        bulkSend('/privacy-bulk', ids, { private: makePrivate }, 10, progress)
            .catch(() => { alert('Error changing privacy.'); updateBulkBar(); });
    }

    /* Bulk tag editor (add/remove tags on the selection) */
    let bulkTagMode = null;

    function openBulkTagEditor(mode) {
        bulkTagMode = mode;
        const input = document.getElementById('bulk-tag-input');
        input.placeholder = mode === 'add'
            ? 'Tags to add, comma separated…'
            : 'Tags to remove, comma separated…';
        document.getElementById('bulk-tag-apply').textContent = mode === 'add' ? 'Add' : 'Remove';
        input.value = '';
        document.getElementById('bulk-tag-editor').classList.add('active');
        input.focus();
    }

    function closeBulkTagEditor() {
        bulkTagMode = null;
        document.getElementById('bulk-tag-editor').classList.remove('active');
    }

    function applyBulkTagEdit() {
        const tags = document.getElementById('bulk-tag-input').value
            .split(',').map(t => t.trim()).filter(Boolean).join(',');
        if (!bulkTagMode || !tags || !selectedIds.size) return;
        const btn = document.getElementById('bulk-tag-apply');
        btn.disabled = true;
        bulkSend('/edit-bulk', [...selectedIds], {
            add: bulkTagMode === 'add' ? tags : '',
            remove: bulkTagMode === 'remove' ? tags : ''
        }, 500)
            .catch(() => { alert('Error updating tags.'); btn.disabled = false; });
    }

    document.addEventListener('DOMContentLoaded', () => {
        document.getElementById('bulk-tag-input').addEventListener('keydown', e => {
            if (e.key === 'Enter') { e.preventDefault(); applyBulkTagEdit(); }
        });
        document.getElementById('modal-edit-input').addEventListener('keydown', e => {
            if (e.key === 'Enter') { e.preventDefault(); saveModalEdit(); }
        });
    });

    // Capture-phase: in select mode a click anywhere on a card toggles its
    // selection instead of triggering the card's own inline handlers.
    document.addEventListener('click', e => {
        if (!selectMode) return;
        const item = e.target.closest('.gallery-item');
        if (!item || !item.dataset.id) return;
        e.preventDefault();
        e.stopPropagation();
        const id = parseInt(item.dataset.id, 10);
        if (selectedIds.has(id)) {
            selectedIds.delete(id);
            item.classList.remove('selected');
        } else {
            selectedIds.add(id);
            item.classList.add('selected');
        }
        updateBulkBar();
    }, true);

    document.addEventListener('keydown', e => {
        if (e.key === 'Escape') {
            if (zoom.scale) zoom.out();
            else if (closeModalEdit()) { /* the editor was the top layer */ }
            else if (document.getElementById('modal-bg').classList.contains('active')) closeModal();
            else if (bulkTagMode) closeBulkTagEditor();
            else if (selectMode) toggleSelectMode();
            return;
        }
        const modal = document.getElementById('modal-bg');
        if (!modal.classList.contains('active')) return;
        if (/^(input|textarea|select)$/i.test(e.target.tagName)) return;
        if (e.key === 'ArrowRight') { e.preventDefault(); modalNav(1); }
        else if (e.key === 'ArrowLeft') { e.preventDefault(); modalNav(-1); }
    });

    function showEditForm(id) {
        document.querySelectorAll('.edit-form').forEach(f => f.classList.remove('active'));
        document.getElementById('edit-form-' + id).classList.add('active');
    }
    function hideEditForm(id) {
        document.getElementById('edit-form-' + id).classList.remove('active');
    }
    function saveEditedTags(id) {
        const input = document.getElementById('edit-input-' + id);
        saveTags(id, input.value)
            .then(() => hideEditForm(id))
            .catch(() => alert('Could not save the tags — the file may not be yours.'));
    }

    /* Removed in place, like a tag edit: a reload threw away every page
     * infinite scroll had loaded and, from the lightbox, the place in it.
     * `/delete/<id>` answers scripted callers with JSON and a 403 when the
     * row is not yours. */
    function deleteMedia(id) {
        if (!confirm('Are you sure you want to delete this file?')) return;
        MI.post(`/delete/${id}`)
            .then(r => r.json().catch(() => ({ deleted: false })))
            .then(data => {
                if (!data.deleted) throw new Error('refused');
                removeCard(+id);
            })
            .catch(() => alert('Could not delete this file — it may not be yours.'));
    }

    /* Drop a card; if the lightbox was showing it, move on to its
     * neighbour (the next one, else the previous), or close when it was
     * the last. */
    function removeCard(id) {
        const modal = document.getElementById('modal-bg');
        const showing = modal.classList.contains('active') && +modal.dataset.currentId === id;
        let neighbour = null;
        if (showing) {
            const { ids, idx } = modalIndex();
            if (idx !== -1) neighbour = ids[idx + 1] !== undefined ? ids[idx + 1] : (ids[idx - 1] !== undefined ? ids[idx - 1] : null);
        }
        document.querySelectorAll(`.gallery-item[data-id="${id}"]`).forEach(el => el.remove());
        if (selectedIds.delete(id)) updateBulkBar();
        if (!showing) return;
        if (neighbour !== null) openModal(neighbour);
        else closeModal();
    }

    /* ── Delegated action wiring ────────────────────────────────────────
     * Replaces the inline handler attributes the CSP doesn't permit. One
     * registration serves both the server-rendered cards and the ones
     * createCard() builds during infinite scroll, because common.js
     * dispatches from a document-level listener.
     */
    MI.on('open',        el => openModal(+el.dataset.id));
    MI.on('edit',        el => showEditForm(+el.dataset.id));
    MI.on('edit-cancel', el => hideEditForm(+el.dataset.id));
    MI.on('edit-save',   el => saveEditedTags(+el.dataset.id));
    MI.on('delete',      el => deleteMedia(+el.dataset.id));

    MI.on('select-mode',    () => toggleSelectMode());
    MI.on('bulk-all',       () => bulkSelectAll());
    MI.on('bulk-clear',     () => bulkClear());
    MI.on('bulk-tags',      el => openBulkTagEditor(el.dataset.mode));
    MI.on('bulk-privacy',   el => bulkSetPrivacy(el.dataset.private === '1'));
    MI.on('bulk-delete',    () => bulkDelete());
    MI.on('bulk-tag-apply', () => applyBulkTagEdit());
    MI.on('bulk-tag-close', () => closeBulkTagEditor());

    MI.on('slideshow',   () => toggleSlideshow());
    MI.on('modal-delete', () => modalDelete());
    MI.on('modal-close', () => closeModal());
    MI.on('modal-prev',  () => modalNav(-1));
    MI.on('modal-next',  () => modalNav(1));
    MI.on('zoom',        (el, ev) => zoom.scale ? zoom.out() : zoom.in(ev, el));
    MI.on('modal-edit',        () => openModalEdit());
    MI.on('modal-edit-cancel', () => closeModalEdit());
    MI.on('modal-edit-save',   () => saveModalEdit());

    // Phone toolbar: the filters beyond the search box fold away behind a
    // button (index.css). On a wide screen the button is not shown.
    MI.on('toggle-filters', el => {
        const form = el.closest('form');
        const open = !form.classList.contains('filters-open');
        form.classList.toggle('filters-open', open);
        el.setAttribute('aria-expanded', open ? 'true' : 'false');
    });

    // The toolbar is docked to the bottom of the screen (index.css). Its
    // height — one row or several, the phone's filters open or folded — is
    // the room the grid and the bulk bar leave it.
    document.addEventListener('DOMContentLoaded', () => {
        const bar = document.getElementById('galleryToolbar');
        if (!bar) return;
        const root = document.documentElement.style;
        new ResizeObserver(() => {
            root.setProperty('--gallery-toolbar-h', bar.offsetHeight + 'px');
        }).observe(bar);
        // Open, the phone's filters lie over the grid: a tap anywhere else
        // folds them. pointerdown, not click — a tag suggestion is taken
        // on mousedown and gone from the page by the time a click lands.
        // A tap on the grid only folds them; it doesn't also open the card
        // under the finger. The tab bar and the top bar still work at once.
        let swallowClickUntil = 0;
        document.addEventListener('pointerdown', e => {
            if (!bar.classList.contains('filters-open') || bar.contains(e.target)) return;
            bar.classList.remove('filters-open');
            bar.querySelector('[data-action="toggle-filters"]').setAttribute('aria-expanded', 'false');
            if (e.target.closest('.gallery')) swallowClickUntil = e.timeStamp + 600;
        });
        document.addEventListener('click', e => {
            if (e.timeStamp > swallowClickUntil) return;
            swallowClickUntil = 0;
            e.preventDefault();
            e.stopPropagation();
        }, true);
    });

    // Backdrop click closes the lightbox. The target check is what the
    // old markup achieved with a stopPropagation() handler on .modal-box:
    // only a click on the backdrop itself counts, not one that bubbled up
    // from the content inside it.
    document.addEventListener('DOMContentLoaded', () => {
        const bg = document.getElementById('modal-bg');
        if (bg) bg.addEventListener('click', e => { if (e.target === bg) closeModal(); });

        // The viewport div outlives every image openModal puts in it, so the
        // zoom listeners are bound once here rather than per image. Both are
        // no-ops until a click has actually zoomed in.
        const vp = zoomViewport();
        if (!vp) return;
        vp.addEventListener('pointermove', e => zoom.move(e));
        // passive:false — .modal-body scrolls, and the wheel is ours while zoomed.
        vp.addEventListener('wheel', e => {
            if (!zoom.scale) return;
            e.preventDefault();
            zoom.wheel(e);
        }, { passive: false });
        // A resize re-letterboxes the image, leaving the pinned clip box the
        // wrong size for it. Dropping out of the zoom is the honest answer —
        // the next click re-measures.
        window.addEventListener('resize', () => { if (zoom.scale) zoom.out(); });
    });
