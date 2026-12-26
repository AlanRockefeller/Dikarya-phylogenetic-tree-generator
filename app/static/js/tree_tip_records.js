// Alan 12/12/26 - Tip record cards for the tree viewer (/job/<id>/view).
//
// A tip whose label names an iNaturalist observation, a Mushroom Observer
// observation or a GenBank accession gets a small card on hover: photo,
// species, observer/collector, date, place, coordinates and, for GenBank, the
// paper. Which records each tip names is resolved on the server at page render
// (window.TIP_RECORD_REFS, tip_record_service.tip_refs_for_job) so there is no
// browser copy of the label patterns to drift; the cards themselves come from
// GET /api/job/<id>/tip-records, fetched on the first hover (or when the map
// opens), never during the page load.
//
// Rules that matter when editing this file:
// - Every value in a card comes from a third-party API. Build the card with
//   createElement/textContent only -- never innerHTML with record text.
// - The card is an HTML element outside the tree SVG, so image exports never
//   see it. Do not move it into the SVG.
// - Hover is one delegated listener on #tree-container, which survives every
//   phylotree redraw; do not add per-node handlers or touch the node styler.
// - An obscured or approximate coordinate is always labelled as such.
(function () {
    'use strict';

    const HOVER_DELAY_MS = 250;
    const HIDE_GRACE_MS = 220;
    const POLL_DELAY_MS = 3000;
    const POLL_MAX_ATTEMPTS = 45;
    // Alan 12/12/26 - A load that ended with records unavailable (network error,
    // 502, an upstream that did not answer) may be retried after this long, so
    // one transient failure no longer disables cards for the whole page session.
    const RETRY_DELAY_MS = 15000;
    const SOURCE_ORDER = { inat: 0, mo: 1, gb: 2, mm: 3 };
    const SOURCE_LABEL = { inat: 'iNaturalist', mo: 'Mushroom Observer', gb: 'GenBank', mm: 'MycoMap' };

    const state = {
        viewer: null,
        names: Object.create(null),
        // Alan 12/23/26 - Server-built cards for MycoMap dataset records (UNITE,
        // BOLD, curated annotation files) keyed by header, like names.
        local: Object.create(null),
        records: Object.create(null),
        // Alan 12/25/26 - Header -> references whose record has another tip's DNA, not this one's.
        differentDna: Object.create(null),
        pending: new Set(),
        unavailable: new Set(),
        loadPromise: null,
        inflight: false,
        loadedOnce: false,
        stale: false,
        // Alan 12/12/26 - When an unsuccessful load may be retried (0 = no retry due).
        retryAt: 0,
        listeners: new Set(),
        hoverListeners: new Set(),
        card: null,
        cardPinned: false,
        cardKey: '',
        showTimer: null,
        hideTimer: null,
        // Alan 12/15/26 - Pointer distance to the open card on the last move, and when
        // it last shrank: a pointer heading for the card keeps it open (job u0px).
        approachDistance: null,
        approachAt: 0,
        hoverNode: null,
    };

    // ---- references ----------------------------------------------------

    function ingestNames(names) {
        if (!names || typeof names !== 'object') return;
        for (const [header, refs] of Object.entries(names)) {
            if (Array.isArray(refs) && refs.length) state.names[header] = refs.slice(0, 4);
        }
    }

    function ingestLocal(local) {
        if (!local || typeof local !== 'object') return;
        for (const [header, card] of Object.entries(local)) {
            if (card && typeof card === 'object') state.local[header] = card;
        }
    }

    // Alan 12/25/26 - A record can fit one tip and not another that names the same
    // number, so the server's DNA check is applied per tip, not per record.
    function recordForTip(name, ref) {
        const exact = String(name || '').trim();
        for (const label of [exact, normalizeLabel(exact)]) {
            const refs = Object.prototype.hasOwnProperty.call(state.differentDna, label) ? state.differentDna[label] : null;
            if (Array.isArray(refs) && refs.includes(ref)) return { status: 'different_dna' };
        }
        return state.records[ref];
    }

    function normalizeLabel(name) {
        let label = String(name || '').trim();
        if (label.startsWith('_R_')) label = label.slice(3);
        return label;
    }

    // Alan 12/13/26 - Try the exact header first: an input header that itself
    // starts with "_R_" is published under that name. The stripped form is only
    // the fallback for the prefix MAFFT adds to a reversed record.
    function refsForName(name) {
        const exact = String(name || '').trim();
        if (!exact) return [];
        for (const label of [exact, normalizeLabel(exact)]) {
            const refs = Object.prototype.hasOwnProperty.call(state.names, label) ? state.names[label] : null;
            if (Array.isArray(refs)) return refs;
        }
        return [];
    }

    function localForName(name) {
        const exact = String(name || '').trim();
        if (!exact) return null;
        for (const label of [exact, normalizeLabel(exact)]) {
            if (Object.prototype.hasOwnProperty.call(state.local, label)) return state.local[label];
        }
        return null;
    }

    function isLeaf(node) {
        const kids = node?.children || node?.data?.children;
        return !kids || kids.length === 0;
    }

    function originalName(node) {
        return node?.data?.__original_name || node?.__original_name || node?.data?.name || node?.name || '';
    }

    function displayName(node) {
        return node?.data?.name || node?.name || originalName(node);
    }

    function refsForNode(node) {
        if (!node || !isLeaf(node)) return [];
        return refsForName(originalName(node));
    }

    function localForNode(node) {
        if (!node || !isLeaf(node)) return null;
        return localForName(originalName(node));
    }

    // A record card can be shown: external records, or a MycoMap dataset card.
    function hasCardForNode(node) {
        return refsForNode(node).length > 0 || Boolean(localForNode(node));
    }

    function hasAnyRefs() {
        return Object.keys(state.names).length > 0;
    }

    function sortedRefs(refs) {
        return refs.slice().sort((a, b) =>
            (SOURCE_ORDER[a.split(':')[0]] ?? 9) - (SOURCE_ORDER[b.split(':')[0]] ?? 9));
    }

    // The coordinate a tip is mapped at: iNaturalist first (the observer's own
    // GPS), then Mushroom Observer, then GenBank's lat_lon.
    function locationForRefs(refs) {
        for (const ref of sortedRefs(refs)) {
            const card = state.records[ref];
            if (card && card.status === 'ok' && Number.isFinite(card.lat) && Number.isFinite(card.lon)) {
                return card;
            }
        }
        return null;
    }

    // ---- loading -------------------------------------------------------

    function notify() {
        for (const listener of state.listeners) {
            try { listener(); } catch (err) { console.warn('tip record listener failed', err); }
        }
        if (state.card && state.cardKey) refreshOpenCard();
    }

    function sleep(ms) {
        return new Promise(resolve => setTimeout(resolve, ms));
    }

    async function fetchOnce() {
        const response = await fetch(`/api/job/${encodeURIComponent(window.JOB_ID)}/tip-records`, {
            credentials: 'same-origin',
            headers: { Accept: 'application/json' },
        });
        if (response.status === 429 || response.status === 503) {
            const retry = Number(response.headers.get('Retry-After'));
            return { retryAfter: Number.isFinite(retry) && retry > 0 ? retry * 1000 : POLL_DELAY_MS * 2 };
        }
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return { payload: await response.json() };
    }

    async function loadLoop() {
        for (let attempt = 0; attempt < POLL_MAX_ATTEMPTS; attempt += 1) {
            let result;
            try {
                result = await fetchOnce();
            } catch (err) {
                console.warn('Tip records could not be loaded:', err);
                for (const ref of state.pending) state.unavailable.add(ref);
                state.pending.clear();
                notify();
                return;
            }
            if (result.retryAfter) {
                await sleep(result.retryAfter);
                continue;
            }
            const payload = result.payload || {};
            ingestNames(payload.names);
            ingestLocal(payload.local);
            Object.assign(state.records, payload.records || {});
            // Alan 12/25/26 - Which tips each record does not belong to (recordForTip). Each
            // response is the whole answer: a tip can stop being listed once more records arrive.
            state.differentDna = Object.assign(Object.create(null), payload.different_dna || {});
            state.pending = new Set(payload.pending || []);
            // Alan 12/13/26 - A not_found card kept from an earlier poll is not an answer once
            // its refresh has failed: drop it so the reference stays retryable.
            for (const ref of payload.unavailable || []) {
                const kept = state.records[ref];
                if (kept && kept.status === 'not_found') delete state.records[ref];
            }
            state.unavailable = new Set((payload.unavailable || []).filter(ref => !state.records[ref]));
            state.loadedOnce = true;
            notify();
            if (!state.pending.size) return;
            await sleep(POLL_DELAY_MS);
        }
        for (const ref of state.pending) state.unavailable.add(ref);
        state.pending.clear();
        notify();
    }

    function ensureLoaded() {
        if (!window.JOB_ID || !hasAnyRefs()) return Promise.resolve();
        // Alan 12/12/26 - A settled load that left records unavailable is retried
        // once its delay has passed, the same way a stale mark restarts it.
        const retryDue = !state.inflight && state.retryAt && Date.now() >= state.retryAt;
        // One poll loop at a time; a stale mark made while it runs is picked up next call.
        if (state.loadPromise && (state.inflight || (!state.stale && !retryDue))) return state.loadPromise;
        state.stale = false;
        state.retryAt = 0;
        if (!state.loadedOnce) {
            for (const refs of Object.values(state.names)) refs.forEach(ref => state.pending.add(ref));
        }
        for (const ref of state.unavailable) state.pending.add(ref);
        state.unavailable.clear();
        state.inflight = true;
        state.loadPromise = loadLoop().finally(() => {
            state.inflight = false;
            // Alan 12/12/26 - Allow a later hover or map open to try again.
            if (state.unavailable.size) state.retryAt = Date.now() + RETRY_DELAY_MS;
        });
        return state.loadPromise;
    }

    function loadStatus() {
        const total = new Set();
        for (const refs of Object.values(state.names)) refs.forEach(ref => total.add(ref));
        return {
            total: total.size,
            loaded: Object.keys(state.records).length,
            pending: state.pending.size,
            unavailable: state.unavailable.size,
            started: Boolean(state.loadPromise),
        };
    }

    // ---- card ----------------------------------------------------------

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null && text !== '') node.textContent = String(text);
        return node;
    }

    function icon(name) {
        const i = el('i', `fas ${name} tip-card-icon`);
        i.setAttribute('aria-hidden', 'true');
        return i;
    }

    function row(iconName, children) {
        const line = el('div', 'tip-card-row');
        line.appendChild(icon(iconName));
        const body = el('div', 'tip-card-row-body');
        for (const child of children) {
            if (child === null || child === undefined || child === '') continue;
            body.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
        }
        line.appendChild(body);
        return line;
    }

    function externalLink(href, text) {
        const a = el('a', 'tip-card-link', text);
        // Only ever an https link the server built for this record.
        if (/^https:\/\//i.test(String(href || ''))) {
            a.href = href;
            a.target = '_blank';
            a.rel = 'noopener noreferrer';
        }
        return a;
    }

    function formatDistance(meters) {
        const m = Number(meters);
        if (!Number.isFinite(m) || m <= 0) return '';
        return m >= 1000 ? `${(m / 1000).toFixed(m >= 10000 ? 0 : 1)} km` : `${Math.round(m)} m`;
    }

    function copyButton(text) {
        const button = el('button', 'tip-card-copy');
        button.type = 'button';
        button.title = 'Copy coordinates';
        button.setAttribute('aria-label', 'Copy coordinates');
        button.appendChild(icon('fa-copy'));
        button.addEventListener('click', (event) => {
            event.stopPropagation();
            const done = () => { button.classList.add('copied'); setTimeout(() => button.classList.remove('copied'), 1200); };
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(text).then(done, () => {});
            }
        });
        return button;
    }

    function coordinateRows(card) {
        const rows = [];
        if (!Number.isFinite(card.lat) || !Number.isFinite(card.lon)) return rows;
        const text = `${card.lat.toFixed(5)}, ${card.lon.toFixed(5)}`;
        const coords = el('span', 'tip-card-mono', text);
        const parts = [coords, copyButton(text)];
        const accuracy = formatDistance(card.accuracy_m);
        if (card.obscured) {
            parts.push(el('div', 'tip-card-warn', `Obscured location: the true site is within about ${accuracy || '22 km'}.`));
        } else if (card.approximate) {
            parts.push(el('div', 'tip-card-warn', `Approximate: centre of the named location${accuracy ? ` (±${accuracy})` : ''}.`));
        } else if (accuracy) {
            parts.push(el('span', 'tip-card-muted', ` ±${accuracy}`));
        }
        rows.push(row('fa-location-crosshairs', parts));
        return rows;
    }

    function referenceRow(reference) {
        const parts = [];
        if (reference.authors) parts.push(el('span', 'tip-card-authors', reference.authors));
        if (reference.title && !reference.direct_submission) parts.push(el('span', 'tip-card-title', ` ${reference.title}.`));
        if (reference.journal) parts.push(el('span', 'tip-card-muted', ` ${reference.journal}`));
        if (reference.pubmed) {
            parts.push(document.createTextNode(' '));
            parts.push(externalLink(`https://pubmed.ncbi.nlm.nih.gov/${reference.pubmed}/`, 'PubMed'));
        }
        return row(reference.direct_submission ? 'fa-inbox' : 'fa-book-open', parts);
    }

    function recordSection(ref, card, { withPhoto }) {
        const [source, ident] = ref.split(':');
        const section = el('section', 'tip-card-section');
        const head = el('div', 'tip-card-source');
        head.appendChild(el('span', `tip-card-badge tip-card-badge-${source}`, SOURCE_LABEL[source] || source));
        head.appendChild(el('span', 'tip-card-muted', source === 'gb' ? ident : `#${ident}`));
        section.appendChild(head);

        if (!card) {
            if (state.unavailable.has(ref)) {
                section.appendChild(el('div', 'tip-card-muted', 'Could not load this record right now.'));
            } else {
                const loading = el('div', 'tip-card-muted tip-card-loading');
                loading.appendChild(icon('fa-spinner fa-spin'));
                loading.appendChild(document.createTextNode(' Loading record…'));
                section.appendChild(loading);
            }
            return section;
        }
        if (card.status === 'not_found') {
            section.appendChild(el('div', 'tip-card-muted',
                source === 'gb' ? 'NCBI has no record under this accession.'
                    : source === 'mm' ? 'MycoMap.org has no sequence under this number.'
                    : 'This observation was not found (deleted, or not public).'));
            return section;
        }

        // Alan 12/24/26 - The number in the label leads to a record that is not this sequence.
        if (card.status === 'different_dna') {
            section.appendChild(el('div', 'tip-card-muted',
                'MycoMap.org\'s record under this number has different DNA from this tip, so it is not shown.'));
            return section;
        }

        if (withPhoto && card.photo && card.photo.url) {
            const figure = el('figure', 'tip-card-photo');
            const img = document.createElement('img');
            img.alt = card.name ? `Photo of ${card.name}` : 'Observation photo';
            img.loading = 'lazy';
            img.decoding = 'async';
            img.referrerPolicy = 'no-referrer';
            img.src = card.photo.url;
            // Alan 12/12/26 - The card was positioned before the photo had a height;
            // re-clamp it to the viewport once the photo loads (or is dropped).
            img.addEventListener('load', repositionOpenCard);
            img.addEventListener('error', () => { figure.remove(); repositionOpenCard(); });
            figure.appendChild(img);
            const credit = [card.photo.attribution, card.photo.license && !String(card.photo.attribution || '').includes(card.photo.license) ? card.photo.license : '']
                .filter(Boolean).join(' · ');
            if (credit) figure.appendChild(el('figcaption', '', credit));
            section.appendChild(figure);
        }

        if (card.name) {
            const name = el('div', 'tip-card-name');
            const italic = !card.rank || ['species', 'subspecies', 'variety', 'form', 'genus', 'section',
                'subgenus', 'complex', 'hybrid'].includes(String(card.rank).toLowerCase());
            name.appendChild(el(italic ? 'em' : 'span', '', card.name));
            if (card.rank && !['species'].includes(String(card.rank).toLowerCase())) {
                name.appendChild(el('span', 'tip-card-muted', ` (${card.rank})`));
            }
            section.appendChild(name);
        }
        if (source === 'mm' && !card.name) section.appendChild(el('div', 'tip-card-muted', 'No species name on MycoMap.'));
        if (card.title) section.appendChild(row('fa-tag', [card.title]));
        if (card.common_name) section.appendChild(el('div', 'tip-card-muted', card.common_name));
        if (card.definition && source === 'gb') section.appendChild(el('div', 'tip-card-definition', card.definition));

        if (card.person || card.date) {
            const role = { collector: 'Collected', uploader: 'Added to MycoMap' }[card.person_role] || 'Observed';
            const line = card.person ? `${role} by ${card.person}` : role;
            section.appendChild(row(card.person_role === 'collector' ? 'fa-user-tag' : 'fa-user',
                [line, card.date ? el('span', 'tip-card-muted', ` · ${card.date}`) : null]));
        }
        if (card.place) section.appendChild(row('fa-location-dot', [card.place]));
        coordinateRows(card).forEach(line => section.appendChild(line));
        if (card.voucher) section.appendChild(row('fa-tag', [`Voucher ${card.voucher}`]));
        if (card.reads) section.appendChild(row('fa-chart-simple', [`${Number(card.reads).toLocaleString()} reads in the consensus (RiC)`]));
        if ((card.projects || []).length) section.appendChild(row('fa-layer-group', [`Projects: ${card.projects.join(', ')}`]));
        if (card.type_material) section.appendChild(row('fa-star', [card.type_material]));
        if (card.quality_grade && source === 'inat') {
            const grade = { research: 'Research grade', needs_id: 'Needs ID', casual: 'Casual' }[card.quality_grade] || card.quality_grade;
            section.appendChild(row('fa-circle-check', [grade]));
        }
        (card.references || []).forEach(reference => section.appendChild(referenceRow(reference)));
        if (card.url) {
            const links = el('div', 'tip-card-links');
            links.appendChild(externalLink(card.url, `Open on ${SOURCE_LABEL[source] || 'source'} ↗`));
            for (const link of card.links || []) {
                links.appendChild(document.createTextNode(' · '));
                links.appendChild(externalLink(link.url, `${link.text} ↗`));
            }
            section.appendChild(links);
        }
        return section;
    }

    const LOCAL_ROW_ICONS = {
        person: 'fa-user-tag', date: 'fa-calendar', place: 'fa-location-dot', marker: 'fa-dna',
        // Alan 12/23/26 - The type row a MycoMap type record's card has.
        type: 'fa-star',
        id: 'fa-hashtag', cluster: 'fa-layer-group', reads: 'fa-chart-simple', blast: 'fa-percent',
        voucher: 'fa-tag', original: 'fa-clock-rotate-left', spores: 'fa-microscope', note: 'fa-note-sticky',
    };
    const LOCAL_KIND_LABEL = { bold: 'BOLD', unite: 'UNITE', dataset: 'MycoMap dataset', mycomap: 'MycoMap' };

    // Alan 12/23/26 - A MycoMap local record: everything comes from the job (no fetch).
    function localSection(local, title) {
        const section = el('section', 'tip-card-section');
        const head = el('div', 'tip-card-source');
        const kind = LOCAL_KIND_LABEL[local.kind] ? local.kind : 'mycomap';
        head.appendChild(el('span', `tip-card-badge tip-card-badge-local tip-card-badge-${kind}`, LOCAL_KIND_LABEL[kind]));
        if (local.dataset) head.appendChild(el('span', 'tip-card-muted', local.dataset));
        section.appendChild(head);
        if (local.about) section.appendChild(el('div', 'tip-card-definition', local.about));
        if (local.name && String(local.name).trim() !== String(title || '').trim()) {
            const name = el('div', 'tip-card-name');
            name.appendChild(el(local.italic ? 'em' : 'span', '', local.name));
            section.appendChild(name);
        }
        for (const item of Array.isArray(local.rows) ? local.rows : []) {
            if (!item || !item.text) continue;
            section.appendChild(row(LOCAL_ROW_ICONS[item.kind] || 'fa-circle-info',
                [String(item.text), item.detail ? el('span', 'tip-card-muted', ` · ${item.detail}`) : null]));
        }
        if (local.parsed) {
            section.appendChild(el('div', 'tip-card-muted tip-card-footnote', 'Fields read from the label as written.'));
        }
        if (local.kind === 'mycomap' && !(local.rows || []).length) {
            section.appendChild(el('div', 'tip-card-muted', 'A sequence in MycoMap\'s own database that names no iNaturalist, Mushroom Observer or GenBank record.'));
        }
        const links = (Array.isArray(local.links) ? local.links : []).filter(link => link && link.url);
        if (links.length) {
            const box = el('div', 'tip-card-links');
            links.forEach((link, index) => {
                if (index) box.appendChild(document.createTextNode(' · '));
                box.appendChild(externalLink(link.url, link.text || 'Open ↗'));
            });
            section.appendChild(box);
        }
        return section;
    }

    function buildCard(title, refs, local) {
        const card = el('div', 'tip-card-body');
        const header = el('div', 'tip-card-header');
        header.appendChild(el('div', 'tip-card-tip', title));
        if (state.cardPinned) {
            const close = el('button', 'tip-card-close');
            close.type = 'button';
            close.setAttribute('aria-label', 'Close');
            close.appendChild(icon('fa-times'));
            close.addEventListener('click', () => hideCard(true));
            header.appendChild(close);
        }
        card.appendChild(header);
        let photoShown = false;
        for (const ref of sortedRefs(refs)) {
            // Alan 12/25/26 - cardKey is the tip's own header (showCard).
            const record = recordForTip(state.cardKey, ref);
            const withPhoto = !photoShown;
            if (record && record.photo && record.photo.url) photoShown = true;
            card.appendChild(recordSection(ref, record, { withPhoto }));
        }
        if (local) card.appendChild(localSection(local, title));
        return card;
    }

    function cardElement() {
        if (state.card) return state.card;
        const card = el('div', 'tip-card');
        card.id = 'tip-record-card';
        card.setAttribute('role', 'dialog');
        card.setAttribute('aria-label', 'Sequence record');
        card.hidden = true;
        // Alan 12/15/26 - Null the handle too: a pending hide is now tested by it.
        card.addEventListener('mouseenter', () => { clearTimeout(state.hideTimer); state.hideTimer = null; });
        card.addEventListener('mouseleave', () => { if (!state.cardPinned) scheduleHide(); });
        // Inside the expanded tree panel when it is full screen, so it stays above it.
        (document.getElementById('tree-viewer-panel') || document.body).appendChild(card);
        state.card = card;
        return card;
    }

    function positionCard(card, anchor) {
        const margin = 10;
        const vw = window.innerWidth;
        const vh = window.innerHeight;
        card.style.left = '0px';
        card.style.top = '0px';
        const rect = card.getBoundingClientRect();
        let left = anchor.right + margin;
        if (left + rect.width > vw - margin) left = anchor.left - rect.width - margin;
        if (left < margin) left = Math.max(margin, Math.min(vw - rect.width - margin, anchor.left));
        let top = anchor.top + (anchor.height / 2) - Math.min(80, rect.height / 2);
        if (top + rect.height > vh - margin) top = vh - rect.height - margin;
        if (top < margin) top = margin;
        card.style.left = `${Math.round(left)}px`;
        card.style.top = `${Math.round(top)}px`;
    }

    let lastAnchor = null;
    let lastTitle = '';
    let lastRefs = [];
    let lastLocal = null;

    // Alan 12/12/26 - Re-clamp the open card after its content changes size.
    function repositionOpenCard() {
        if (state.card && !state.card.hidden && lastAnchor) positionCard(state.card, lastAnchor);
    }

    function renderCard() {
        const card = cardElement();
        card.replaceChildren(buildCard(lastTitle, lastRefs, lastLocal));
        card.classList.toggle('tip-card-pinned', state.cardPinned);
        card.hidden = false;
        if (lastAnchor) positionCard(card, lastAnchor);
    }

    function refreshOpenCard() {
        if (!state.card || state.card.hidden) return;
        renderCard();
    }

    function showCard(title, refs, anchorRect, { pinned = false, key = '', local = null } = {}) {
        refs = Array.isArray(refs) ? refs : [];
        if (!refs.length && !local) return;
        clearTimeout(state.hideTimer);
        // Alan 12/15/26 - No hide pending, and approach is measured afresh for this card.
        state.hideTimer = null;
        state.approachDistance = null;
        state.cardPinned = pinned;
        state.cardKey = key || refs.join('|');
        lastAnchor = anchorRect;
        lastTitle = title;
        lastRefs = refs;
        lastLocal = local || null;
        renderCard();
        if (refs.length) ensureLoaded();
    }

    function hideCard(force) {
        clearTimeout(state.showTimer);
        clearTimeout(state.hideTimer);
        state.hideTimer = null;
        if (!state.card) return;
        if (state.cardPinned && !force) return;
        state.card.hidden = true;
        state.cardPinned = false;
        state.cardKey = '';
        state.approachDistance = null;
    }

    function scheduleHide() {
        clearTimeout(state.hideTimer);
        state.hideTimer = setTimeout(() => hideCard(false), HIDE_GRACE_MS);
    }

    // Alan 12/15/26 - The card opens past the end of a long label, so reaching its
    // links means crossing the tree (and other tips) for longer than HIDE_GRACE_MS;
    // it hid before the pointer arrived (job u0px, 1440x900). While the pointer keeps
    // closing in on the card, restart the pending hide instead of letting it fire.
    function trackApproach(event) {
        const card = state.card;
        if (!card || card.hidden || state.cardPinned) {
            state.approachDistance = null;
            return;
        }
        const r = card.getBoundingClientRect();
        const dx = Math.max(r.left - event.clientX, 0, event.clientX - r.right);
        const dy = Math.max(r.top - event.clientY, 0, event.clientY - r.bottom);
        const distance = Math.hypot(dx, dy);
        if (state.approachDistance !== null && distance < state.approachDistance) {
            state.approachAt = performance.now();
            if (state.hideTimer) scheduleHide();
        }
        state.approachDistance = distance;
    }

    function approachingCard() {
        return performance.now() - state.approachAt < HOVER_DELAY_MS;
    }

    function anchorForNode(node) {
        const element = elementForNode(node);
        if (!element) return null;
        const label = element.querySelector('text.phylotree-node-text') || element;
        return label.getBoundingClientRect();
    }

    function showCardForNode(node, options = {}) {
        const refs = refsForNode(node);
        const local = localForNode(node);
        if (!refs.length && !local) return false;
        // Alan 12/13/26 - A hover (map pin) must not replace a pinned card, as
        // tree hover already does not; only another pinned request replaces it.
        if (!options.pinned && state.cardPinned && state.card && !state.card.hidden) return false;
        const anchor = options.anchorRect || anchorForNode(node)
            || { left: window.innerWidth / 2, right: window.innerWidth / 2, top: 120, height: 0 };
        showCard(displayName(node), refs, anchor, { pinned: Boolean(options.pinned), key: originalName(node), local });
        return true;
    }

    // ---- tree hover ----------------------------------------------------

    function elementForNode(node) {
        const container = document.getElementById('tree-container');
        if (!container || !node) return null;
        return Array.from(container.querySelectorAll('svg g.node')).find(g => g.__data__ === node) || null;
    }

    function nodeFromEvent(event) {
        const target = event.target;
        if (!target || typeof target.closest !== 'function') return null;
        const group = target.closest('g.node');
        if (!group) return null;
        const node = group.__data__;
        return node && isLeaf(node) ? { node, group } : null;
    }

    function emitHover(node) {
        if (state.hoverNode === node) return;
        state.hoverNode = node;
        for (const listener of state.hoverListeners) {
            try { listener(node); } catch (err) { console.warn('tip hover listener failed', err); }
        }
    }

    function wireHover() {
        const container = document.getElementById('tree-container');
        if (!container || container.__tipRecordHoverWired) return;
        container.__tipRecordHoverWired = true;
        const finePointer = !window.matchMedia || window.matchMedia('(hover: hover)').matches;

        container.addEventListener('mouseover', (event) => {
            const hit = nodeFromEvent(event);
            if (!hit) return;
            const refs = refsForNode(hit.node);
            const local = localForNode(hit.node);
            if (!refs.length && !local) return;
            emitHover(hit.node);
            // A drag (box select, pan) is not a hover.
            if (!finePointer || event.buttons) return;
            clearTimeout(state.hideTimer);
            // Alan 12/15/26 - Null the handle too: a pending hide is now tested by it.
            state.hideTimer = null;
            if (state.cardPinned) return;
            clearTimeout(state.showTimer);
            const node = hit.node;
            const fire = () => {
                if (state.hoverNode !== node) return;
                // Alan 12/15/26 - A tip crossed on the way to the open card is not a
                // hover: wait until the pointer stops closing in before switching to it.
                if (state.card && !state.card.hidden && state.cardKey !== originalName(node) && approachingCard()) {
                    state.showTimer = setTimeout(fire, HOVER_DELAY_MS);
                    return;
                }
                const label = hit.group.querySelector('text.phylotree-node-text') || hit.group;
                showCard(displayName(node), refs, label.getBoundingClientRect(), { key: originalName(node), local });
            };
            state.showTimer = setTimeout(fire, HOVER_DELAY_MS);
        });

        container.addEventListener('mouseout', (event) => {
            const from = nodeFromEvent(event);
            if (!from) return;
            const to = event.relatedTarget && typeof event.relatedTarget.closest === 'function'
                ? event.relatedTarget.closest('g.node') : null;
            if (to === from.group) return;
            clearTimeout(state.showTimer);
            emitHover(null);
            if (!state.cardPinned) scheduleHide();
        });

        // Any press elsewhere closes a pinned card; the tree's own menus open on click.
        document.addEventListener('mousedown', (event) => {
            if (!state.card || state.card.hidden) return;
            if (state.card.contains(event.target)) return;
            if (event.target && typeof event.target.closest === 'function'
                && event.target.closest('#tree-map-pane')) return;
            hideCard(true);
        }, true);
        // Alan 12/15/26 - Capture phase, like the Export menu's: an Escape that closes the card
        // stops there, instead of also leaving the expanded view or cancelling reroot mode.
        // A dialog opened over the card (shortcut help) gets the Escape first.
        document.addEventListener('keydown', (event) => {
            if (event.key !== 'Escape' || !state.card || state.card.hidden) return;
            const dialogOpen = Array.from(document.querySelectorAll('[aria-modal="true"]'))
                .some(el => !el.contains(state.card) && el.getClientRects().length > 0);
            if (dialogOpen) return;
            hideCard(true);
            event.stopPropagation();
        }, true);
        // Alan 12/15/26 - Keep a card open while the pointer heads for it.
        document.addEventListener('mousemove', trackApproach, { passive: true });
        container.addEventListener('scroll', () => { if (!state.cardPinned) hideCard(false); }, { passive: true });
    }

    // ---- public API ----------------------------------------------------

    function init(viewer) {
        state.viewer = viewer;
        ingestNames((window.TIP_RECORD_REFS || {}).names);
        ingestLocal((window.TIP_RECORD_REFS || {}).local);
        wireHover();
    }

    // After the tree is redrawn from the server (prune, add sequences, recompute) the
    // server may know headers this page was rendered without; the next load re-asks.
    function markStale() {
        if (state.loadPromise) state.stale = true;
    }

    window.DikaryaTipRecords = {
        init,
        markStale,
        ensureLoaded,
        loadStatus,
        hasAnyRefs,
        refsForName,
        refsForNode,
        localForNode,
        hasCardForNode,
        locationForRefs,
        recordFor: ref => state.records[ref] || null,
        sortedRefs,
        displayName,
        originalName,
        isLeaf,
        elementForNode,
        showCard,
        showCardForNode,
        hideCard,
        hideCardSoon: () => { if (!state.cardPinned) scheduleHide(); },
        onChange(listener) { state.listeners.add(listener); return () => state.listeners.delete(listener); },
        onTipHover(listener) { state.hoverListeners.add(listener); return () => state.hoverListeners.delete(listener); },
        get viewer() { return state.viewer; },
    };
})();
