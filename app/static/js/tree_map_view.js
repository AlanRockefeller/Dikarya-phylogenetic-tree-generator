// Alan 12/12/26 - Map view beside the tree (/job/<id>/view): every tip whose
// record carries coordinates, pinned where it was collected, linked to the tree.
//
// - MapLibre GL JS is vendored and loaded only when the map is first opened
//   (MAPLIBRE_JS / MAPLIBRE_CSS); pages that never open it pay nothing.
// - The basemap is OpenFreeMap (no key): positron in light mode, dark in dark
//   mode, switched when the site theme changes. The style carries its own
//   OpenStreetMap / OpenMapTiles attribution.
// - Coordinates come from window.DikaryaTipRecords (tree_tip_records.js), which
//   owns the record fetch. An obscured or approximate point is drawn as a hollow
//   ring and its uncertainty circle is shown on hover -- never as an exact pin.
// - The split layout is applied before the first tree render when the map was
//   left open, so the tree is laid out once at its final width (see
//   app/static/js/CLAUDE.md, "Layout must settle before the first paint").
// - Open/closed state and the split width are viewer preferences in
//   localStorage, not tree state: no undo snapshot, nothing sent to the server.
(function () {
    'use strict';

    const MAPLIBRE_JS = '/static/vendor/maplibre-gl-5.24.1.js';
    const MAPLIBRE_CSS = '/static/vendor/maplibre-gl-5.24.1.css';
    const STYLE_LIGHT = 'https://tiles.openfreemap.org/styles/positron';
    const STYLE_DARK = 'https://tiles.openfreemap.org/styles/dark';
    const PREF_OPEN = 'dikarya.treeMap.open';
    const PREF_WIDTH = 'dikarya.treeMap.widthPercent';
    const SOURCE_COLOR = { inat: '#2f7d32', mo: '#7c3aed', gb: '#1f6feb' };
    // Alan 12/12/26 - Legend labels for the source colours, in legend order.
    const SOURCE_LABEL = { inat: 'iNaturalist', mo: 'Mushroom Observer', gb: 'GenBank' };
    const NEUTRAL_KEY = '#6b7280';
    // Alan 12/12/26 - Group colours come from the d3 category10 palette, which reuses blue, green
    // and purple, so once any mapped tip is in a colour group the pins follow the groups and an
    // ungrouped pin is grey: a source colour beside group colours would be ambiguous.
    const UNGROUPED_COLOR = '#9ca3af';
    const TYPE_STROKE = '#c9a962';
    const HOVER_STROKE = '#111827';
    // Alan 12/12/26 - Clustering stops above this zoom; the cluster click compares against it.
    const CLUSTER_MAX_ZOOM = 13;
    // Alan 12/13/26 - Positional accuracy (metres) past which an unobscured point
    // is drawn as approximate rather than as an exact collection site.
    const INEXACT_ACCURACY_M = 10000;

    const state = {
        viewer: null,
        map: null,
        mapReady: false,
        loadingLib: null,
        open: false,
        features: [],
        featureByKey: new Map(),
        nodeByKey: new Map(),
        cladeKeys: null,
        // Alan 12/15/26 - What the clade filter is ("of the selected clade"); the chip's tip
        // count is computed when it is drawn, so a prune inside the clade updates it.
        cladeWhat: '',
        hoverId: null,
        hoverFromTree: null,
        styleUrl: '',
        treeHighlight: null,
        popup: null,
        // Alan 12/12/26 - The tip "Show on map" asked for, until its record (and pin) arrives.
        pendingFocus: null,
    };

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null && text !== '') node.textContent = String(text);
        return node;
    }

    function records() { return window.DikaryaTipRecords; }

    function isDark() {
        return document.documentElement.classList.contains('dark')
            || document.documentElement.getAttribute('data-theme') === 'dark';
    }

    function readPref(key) {
        try { return window.localStorage.getItem(key); } catch (_) { return null; }
    }

    function writePref(key, value) {
        try {
            if (value === null) window.localStorage.removeItem(key);
            else window.localStorage.setItem(key, value);
        } catch (_) { /* private mode */ }
    }

    // ---- layout ---------------------------------------------------------

    function splitEl() { return document.getElementById('tree-split'); }
    function paneEl() { return document.getElementById('tree-map-pane'); }

    function applyWidth() {
        const pane = paneEl();
        if (!pane) return;
        const saved = Number(readPref(PREF_WIDTH));
        const percent = Number.isFinite(saved) && saved >= 20 && saved <= 75 ? saved : 42;
        pane.style.setProperty('--tree-map-width', `${percent}%`);
    }

    function setOpenClass(open) {
        const split = splitEl();
        const pane = paneEl();
        if (!split || !pane) return;
        split.classList.toggle('map-open', open);
        pane.hidden = !open;
        const button = document.getElementById('btn-map-view');
        if (button) button.setAttribute('aria-pressed', open ? 'true' : 'false');
    }

    function wireDivider() {
        const divider = document.getElementById('tree-map-divider');
        const split = splitEl();
        if (!divider || !split || divider.__wired) return;
        divider.__wired = true;
        divider.addEventListener('pointerdown', (event) => {
            if (event.button !== 0) return;
            event.preventDefault();
            divider.setPointerCapture(event.pointerId);
            const rect = split.getBoundingClientRect();
            const move = (e) => {
                const percent = Math.min(75, Math.max(20, ((rect.right - e.clientX) / rect.width) * 100));
                paneEl().style.setProperty('--tree-map-width', `${percent.toFixed(1)}%`);
                writePref(PREF_WIDTH, percent.toFixed(1));
            };
            const up = () => {
                divider.removeEventListener('pointermove', move);
                divider.removeEventListener('pointerup', up);
                divider.removeEventListener('pointercancel', up);
                if (state.map) state.map.resize();
            };
            divider.addEventListener('pointermove', move);
            divider.addEventListener('pointerup', up);
            divider.addEventListener('pointercancel', up);
        });
        divider.addEventListener('keydown', (event) => {
            if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
            const current = parseFloat(paneEl().style.getPropertyValue('--tree-map-width')) || 42;
            const next = Math.min(75, Math.max(20, current + (event.key === 'ArrowLeft' ? 3 : -3)));
            paneEl().style.setProperty('--tree-map-width', `${next}%`);
            writePref(PREF_WIDTH, String(next));
            if (state.map) state.map.resize();
            event.preventDefault();
        });
    }

    // ---- MapLibre loading ----------------------------------------------

    function loadLibrary() {
        if (window.maplibregl) return Promise.resolve(window.maplibregl);
        if (state.loadingLib) return state.loadingLib;
        state.loadingLib = new Promise((resolve, reject) => {
            if (!document.querySelector(`link[href="${MAPLIBRE_CSS}"]`)) {
                const link = document.createElement('link');
                link.rel = 'stylesheet';
                link.href = MAPLIBRE_CSS;
                document.head.appendChild(link);
            }
            const script = document.createElement('script');
            script.src = MAPLIBRE_JS;
            script.async = true;
            script.onload = () => (window.maplibregl ? resolve(window.maplibregl) : reject(new Error('MapLibre did not load')));
            script.onerror = () => reject(new Error('MapLibre could not be downloaded'));
            document.head.appendChild(script);
        });
        state.loadingLib.catch(() => { state.loadingLib = null; });
        return state.loadingLib;
    }

    // ---- data -----------------------------------------------------------

    // Alan 12/15/26 - A tip hidden by the BLAST coverage/identity sliders (notshown) is out of
    // the view, so it is off the map and out of the export too. A tip inside a collapsed clade
    // (hidden) stays: collapsing is display-only, and its pin leads to the collapsed clade.
    // Alan 12/31/26 - So does a tip folded into an identical one ("+ 31 identical").
    function isFilteredOut(node) {
        return Boolean(node && node.notshown && !node.__foldedInto);
    }

    function leafNodes() {
        const viewer = state.viewer;
        const nodes = (viewer && Array.isArray(viewer.allNodes)) ? viewer.allNodes : [];
        return nodes.filter(node => records().isLeaf(node) && !isFilteredOut(node));
    }

    // Alan 12/12/26 - Returns { color, source, group } so the legend can say what each colour means.
    function tipColor(node, card) {
        const viewer = state.viewer;
        const source = card && card.ref ? card.ref.split(':')[0] : 'inat';
        try {
            const id = viewer && typeof viewer._getNodeId === 'function' ? viewer._getNodeId(node) : null;
            const group = id && typeof viewer._persistentGroupNameForTip === 'function'
                ? viewer._persistentGroupNameForTip(id) : null;
            if (group && typeof viewer.getSelectionSetColor === 'function') {
                const color = viewer.getSelectionSetColor(group);
                if (color) return { color, source, group };
            }
        } catch (_) { /* fall back to the source colour */ }
        return { color: SOURCE_COLOR[source] || SOURCE_COLOR.inat, source, group: null };
    }

    function buildFeatures() {
        const api = records();
        const features = [];
        state.featureByKey = new Map();
        state.nodeByKey = new Map();
        let withRefs = 0;
        let unresolved = 0;
        let approximate = 0;
        let types = 0;
        // Alan 12/12/26 - What the legend needs: sources coloured by source, and colour groups.
        const sources = new Set();
        const groups = new Map();
        let id = 1;
        for (const node of leafNodes()) {
            const refs = api.refsForNode(node);
            if (!refs.length) continue;
            const key = api.originalName(node);
            state.nodeByKey.set(key, node);
            if (state.cladeKeys && !state.cladeKeys.has(key)) continue;
            withRefs += 1;
            const card = api.locationForRefs(refs);
            if (!card) {
                unresolved += 1;
                continue;
            }
            // Alan 12/13/26 - An unobscured point whose stated accuracy is over 10 km
            // (some iNat records say hundreds) is not an exact site either: draw it
            // hollow, count it as approximate and give it the hover circle.
            const inexact = Boolean(card.obscured || card.approximate
                || Number(card.accuracy_m) > INEXACT_ACCURACY_M);
            if (inexact) approximate += 1;
            const colored = tipColor(node, card);
            if (colored.group) groups.set(colored.group, colored.color);
            else sources.add(colored.source);
            if (node.__typeSpecimen) types += 1;
            const feature = {
                type: 'Feature',
                id,
                geometry: { type: 'Point', coordinates: [card.lon, card.lat] },
                properties: {
                    key,
                    name: api.displayName(node),
                    color: colored.color,
                    group: colored.group || '',
                    inexact,
                    type: Boolean(node.__typeSpecimen),
                    accuracy: Number(card.accuracy_m) || 0,
                },
            };
            features.push(feature);
            state.featureByKey.set(key, feature);
            id += 1;
        }
        const ungrouped = groups.size > 0 && features.some(feature => !feature.properties.group);
        if (groups.size) {
            sources.clear();
            for (const feature of features) {
                if (!feature.properties.group) feature.properties.color = UNGROUPED_COLOR;
            }
        }
        state.features = features;
        return { withRefs, unresolved, approximate, types, sources, groups, ungrouped };
    }

    function circlePolygon(lon, lat, meters) {
        const points = [];
        const earth = 6378137;
        const steps = 64;
        for (let i = 0; i <= steps; i += 1) {
            const angle = (i / steps) * 2 * Math.PI;
            const dx = meters * Math.cos(angle);
            const dy = meters * Math.sin(angle);
            const dLat = (dy / earth) * (180 / Math.PI);
            const dLon = (dx / (earth * Math.cos((lat * Math.PI) / 180))) * (180 / Math.PI);
            points.push([lon + dLon, lat + dLat]);
        }
        return { type: 'Feature', geometry: { type: 'Polygon', coordinates: [points] }, properties: {} };
    }

    // ---- map layers -----------------------------------------------------

    function addLayers() {
        const map = state.map;
        if (!map || map.getSource('tips')) return;
        map.addSource('tips', {
            type: 'geojson',
            data: { type: 'FeatureCollection', features: state.features },
            cluster: true,
            clusterRadius: 36,
            clusterMaxZoom: CLUSTER_MAX_ZOOM,
        });
        map.addSource('tip-accuracy', { type: 'geojson', data: { type: 'FeatureCollection', features: [] } });
        map.addLayer({
            id: 'tip-accuracy-fill', type: 'fill', source: 'tip-accuracy',
            paint: { 'fill-color': '#c9a962', 'fill-opacity': 0.18 },
        });
        map.addLayer({
            id: 'tip-accuracy-line', type: 'line', source: 'tip-accuracy',
            paint: { 'line-color': '#b08d3c', 'line-width': 1.5, 'line-dasharray': [2, 2] },
        });
        map.addLayer({
            id: 'tip-clusters', type: 'circle', source: 'tips', filter: ['has', 'point_count'],
            paint: {
                'circle-color': isDark() ? '#3f3f46' : '#1f2937',
                'circle-opacity': 0.85,
                'circle-stroke-color': '#c9a962',
                'circle-stroke-width': 2,
                'circle-radius': ['step', ['get', 'point_count'], 13, 10, 17, 50, 22],
            },
        });
        map.addLayer({
            id: 'tip-cluster-count', type: 'symbol', source: 'tips', filter: ['has', 'point_count'],
            layout: {
                'text-field': ['get', 'point_count_abbreviated'],
                'text-font': ['Noto Sans Bold'],
                'text-size': 12,
                'text-allow-overlap': true,
            },
            paint: { 'text-color': '#ffffff' },
        });
        map.addLayer({
            id: 'tip-points', type: 'circle', source: 'tips', filter: ['!', ['has', 'point_count']],
            paint: {
                'circle-radius': ['case', ['boolean', ['feature-state', 'hover'], false], 9, 6.5],
                'circle-color': ['get', 'color'],
                'circle-opacity': ['case', ['get', 'inexact'], 0.12, 0.92],
                'circle-stroke-color': ['case',
                    ['boolean', ['feature-state', 'hover'], false], isDark() ? '#ffffff' : HOVER_STROKE,
                    ['get', 'type'], TYPE_STROKE,
                    ['get', 'inexact'], ['get', 'color'],
                    isDark() ? '#0b0b0b' : '#ffffff'],
                'circle-stroke-width': ['case',
                    ['boolean', ['feature-state', 'hover'], false], 2.5,
                    ['get', 'type'], 2.5,
                    ['get', 'inexact'], 2,
                    1.5],
            },
        });
    }

    function updateSource(fit) {
        const map = state.map;
        const source = map && map.getSource('tips');
        if (!source) return;
        state.hoverId = null;
        // Alan 12/13/26 - A cluster list's ids and paging offset belong to the
        // index this setData replaces, so close it; reopening queries the new one.
        if (state.popup && state.popupIsClusterList) {
            state.popup.remove();
            state.popup = null;
        }
        source.setData({ type: 'FeatureCollection', features: state.features });
        if (fit) fitToFeatures();
    }

    function fitToFeatures() {
        const map = state.map;
        if (!map || !state.features.length) return;
        const bounds = new window.maplibregl.LngLatBounds();
        state.features.forEach(f => bounds.extend(f.geometry.coordinates));
        map.fitBounds(bounds, { padding: 48, maxZoom: 9, duration: 0 });
    }

    function setHover(id) {
        const map = state.map;
        if (!map || !map.getSource('tips')) return;
        if (state.hoverId !== null) map.setFeatureState({ source: 'tips', id: state.hoverId }, { hover: false });
        state.hoverId = id;
        if (id !== null) map.setFeatureState({ source: 'tips', id }, { hover: true });
    }

    function showAccuracy(feature) {
        const source = state.map && state.map.getSource('tip-accuracy');
        if (!source) return;
        const props = feature ? feature.properties : null;
        if (!props || !props.inexact || !props.accuracy) {
            source.setData({ type: 'FeatureCollection', features: [] });
            return;
        }
        const [lon, lat] = feature.geometry.coordinates;
        source.setData({ type: 'FeatureCollection', features: [circlePolygon(lon, lat, props.accuracy)] });
    }

    // ---- tree <-> map linking ------------------------------------------

    // Alan 12/15/26 - A tip inside a collapsed clade has no element of its own (phylotree does
    // not draw it), so link it to the drawn collapsed ancestor instead.
    function treeElementFor(node) {
        if (!node) return null;
        const own = records().elementForNode(node);
        if (own || !node.hidden) return own;
        const container = document.getElementById('tree-container');
        if (!container) return null;
        let ancestor = node.parent;
        while (ancestor && ancestor.hidden) ancestor = ancestor.parent;
        if (!ancestor) return null;
        return Array.from(container.querySelectorAll('svg g.internal-node'))
            .find(g => g.__data__ === ancestor) || null;
    }

    function highlightTreeTip(key) {
        if (state.treeHighlight) state.treeHighlight.classList.remove('tip-map-hover');
        state.treeHighlight = null;
        const node = key ? state.nodeByKey.get(key) : null;
        // Alan 12/15/26 - Falls back to the collapsed clade holding the tip.
        const element = treeElementFor(node);
        if (element) {
            element.classList.add('tip-map-hover');
            state.treeHighlight = element;
        }
    }

    function scrollToTip(key) {
        const node = state.nodeByKey.get(key);
        // Alan 12/15/26 - Falls back to the collapsed clade holding the tip.
        const element = treeElementFor(node);
        if (!element) return false;
        element.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'smooth' });
        element.classList.remove('tip-flash');
        // Restart the animation even when the same tip is clicked twice.
        void element.getBoundingClientRect();
        element.classList.add('tip-flash');
        setTimeout(() => element.classList.remove('tip-flash'), 1800);
        return true;
    }

    function pointRect(lngLat) {
        const map = state.map;
        const point = map.project(lngLat);
        const box = map.getContainer().getBoundingClientRect();
        const x = box.left + point.x;
        const y = box.top + point.y;
        return { left: x - 8, right: x + 8, top: y - 8, bottom: y + 8, height: 16, width: 16 };
    }

    function onTreeHover(node) {
        if (!state.open || !state.map) return;
        const key = node ? records().originalName(node) : null;
        const feature = key ? state.featureByKey.get(key) : null;
        setHover(feature ? feature.id : null);
        showAccuracy(feature || null);
    }

    function showClusterList(feature, lngLat) {
        const map = state.map;
        const source = map.getSource('tips');
        const clusterId = feature.properties.cluster_id;
        // Alan 12/13/26 - The title counts the whole cluster (point_count), and
        // tips past the first page are reachable through "Show more" instead of
        // being silently dropped; each request stays bounded at CLUSTER_PAGE.
        const CLUSTER_PAGE = 200;
        const total = Number(feature.properties.point_count) || 0;
        let list = null;
        let shown = 0;
        function appendLeaves(leaves) {
            leaves.forEach((leaf) => {
                const item = el('li');
                const button = el('button', '', leaf.properties.name);
                button.type = 'button';
                button.addEventListener('click', () => {
                    const node = state.nodeByKey.get(leaf.properties.key);
                    scrollToTip(leaf.properties.key);
                    if (node) records().showCardForNode(node, { pinned: true, anchorRect: pointRect(lngLat) });
                });
                item.appendChild(button);
                list.appendChild(item);
            });
            shown += leaves.length;
            if (leaves.length === CLUSTER_PAGE && shown < total) {
                const item = el('li');
                const more = el('button', '', `Show more (${total - shown} left)`);
                more.type = 'button';
                more.addEventListener('click', () => {
                    more.disabled = true;
                    source.getClusterLeaves(clusterId, CLUSTER_PAGE, shown).then((next) => {
                        item.remove();
                        appendLeaves(next);
                    }).catch(() => { more.disabled = false; });
                });
                item.appendChild(more);
                list.appendChild(item);
            }
        }
        source.getClusterLeaves(clusterId, CLUSTER_PAGE, 0).then((leaves) => {
            if (state.popup) state.popup.remove();
            const box = el('div', 'tree-map-cluster-list');
            box.appendChild(el('div', 'tree-map-cluster-title',
                `${Math.max(total, leaves.length)} tips at this spot`));
            list = el('ul');
            appendLeaves(leaves);
            box.appendChild(list);
            state.popup = new window.maplibregl.Popup({ closeButton: true, maxWidth: '320px' })
                .setLngLat(lngLat).setDOMContent(box).addTo(map);
            // Alan 12/13/26 - Marked so a source replacement closes it (see updateSource).
            state.popupIsClusterList = true;
        }).catch(() => {});
    }

    function wireMapEvents() {
        const map = state.map;
        map.on('mousemove', 'tip-points', (event) => {
            const feature = event.features && event.features[0];
            if (!feature) return;
            map.getCanvas().style.cursor = 'pointer';
            if (state.hoverId === feature.id) return;
            setHover(feature.id);
            showAccuracy(state.features.find(f => f.id === feature.id) || feature);
            highlightTreeTip(feature.properties.key);
            const node = state.nodeByKey.get(feature.properties.key);
            if (node) records().showCardForNode(node, { anchorRect: pointRect(feature.geometry.coordinates) });
        });
        map.on('mouseleave', 'tip-points', () => {
            map.getCanvas().style.cursor = '';
            setHover(null);
            showAccuracy(null);
            highlightTreeTip(null);
            records().hideCardSoon();
        });
        map.on('click', 'tip-points', (event) => {
            const feature = event.features && event.features[0];
            if (!feature) return;
            const key = feature.properties.key;
            scrollToTip(key);
            const node = state.nodeByKey.get(key);
            if (node) records().showCardForNode(node, { pinned: true, anchorRect: pointRect(feature.geometry.coordinates) });
        });
        map.on('mouseenter', 'tip-clusters', () => { map.getCanvas().style.cursor = 'pointer'; });
        map.on('mouseleave', 'tip-clusters', () => { map.getCanvas().style.cursor = ''; });
        map.on('click', 'tip-clusters', (event) => {
            const feature = event.features && event.features[0];
            if (!feature) return;
            const source = map.getSource('tips');
            const coordinates = feature.geometry.coordinates.slice();
            source.getClusterExpansionZoom(feature.properties.cluster_id).then((zoom) => {
                // Alan 12/12/26 - Coincident tips expand only past CLUSTER_MAX_ZOOM, where
                // clustering is off and the pins overlap, so list them instead.
                if (zoom > CLUSTER_MAX_ZOOM || map.getZoom() >= CLUSTER_MAX_ZOOM) {
                    showClusterList(feature, coordinates);
                } else {
                    map.easeTo({ center: coordinates, zoom: Math.min(zoom, 14) });
                }
            }).catch(() => showClusterList(feature, coordinates));
        });
    }

    function createMap() {
        const container = document.getElementById('tree-map');
        if (!container || state.map) return;
        state.styleUrl = isDark() ? STYLE_DARK : STYLE_LIGHT;
        const map = new window.maplibregl.Map({
            container,
            style: state.styleUrl,
            center: [0, 20],
            zoom: 1,
            attributionControl: { compact: true },
            cooperativeGestures: window.matchMedia && window.matchMedia('(pointer: coarse)').matches,
        });
        map.addControl(new window.maplibregl.NavigationControl({ showCompass: false }), 'top-right');
        map.addControl(new window.maplibregl.ScaleControl({ unit: 'metric' }), 'bottom-left');
        state.map = map;
        map.on('load', () => {
            state.mapReady = true;
            addLayers();
            wireMapEvents();
            // Alan 12/15/26 - A tip "Show on map" asked for while MapLibre or the style was still
            // loading pans to that pin now, rather than being replaced by the full fit.
            const focus = state.pendingFocus;
            refresh(!focus);
            if (focus) {
                if (focusKey(focus)) {
                    state.pendingFocus = null;
                } else if (!(records().loadStatus().pending > 0)) {
                    state.pendingFocus = null;
                    fitToFeatures();
                }
            }
        });
        // A theme switch replaces the style, which drops our sources and layers.
        map.on('style.load', () => {
            if (!state.mapReady) return;
            addLayers();
            updateSource(false);
        });
        map.on('error', (event) => {
            const message = event && event.error && event.error.message;
            if (message) console.warn('Map:', message);
        });
    }

    function watchTheme() {
        const observer = new MutationObserver(() => {
            if (!state.map || !state.mapReady) return;
            const wanted = isDark() ? STYLE_DARK : STYLE_LIGHT;
            if (wanted === state.styleUrl) return;
            state.styleUrl = wanted;
            state.map.setStyle(wanted);
        });
        observer.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'data-theme'] });
    }

    // ---- footer ----------------------------------------------------------

    // Alan 12/12/26 - The key lists only what is on the map: one swatch per source colour in use,
    // each colour group in use, then the outline meanings (exact / approximate / type).
    function legendKey(label, fill, extraClass) {
        const item = document.createElement('span');
        item.className = 'tree-map-legend-item';
        const swatch = document.createElement('span');
        swatch.className = `tree-map-key${extraClass ? ` ${extraClass}` : ''}`;
        if (fill) swatch.style.setProperty('--key-color', fill);
        item.appendChild(swatch);
        item.appendChild(document.createTextNode(label));
        return item;
    }

    function renderLegend(stats) {
        const legend = document.getElementById('tree-map-legend');
        if (!legend) return;
        legend.replaceChildren();
        if (!state.features.length) return;
        for (const source of Object.keys(SOURCE_LABEL)) {
            if (stats.sources.has(source)) legend.appendChild(legendKey(SOURCE_LABEL[source], SOURCE_COLOR[source]));
        }
        for (const [group, color] of stats.groups) {
            legend.appendChild(legendKey(`Group: ${group}`, color));
        }
        if (stats.ungrouped) legend.appendChild(legendKey('not in a group', UNGROUPED_COLOR));
        if (stats.approximate && stats.approximate < state.features.length) {
            legend.appendChild(legendKey('exact', NEUTRAL_KEY, 'tree-map-key-exact'));
        }
        if (stats.approximate) {
            legend.appendChild(legendKey('obscured / approximate', NEUTRAL_KEY, 'tree-map-key-inexact'));
        }
        if (stats.types) legend.appendChild(legendKey('type specimen', NEUTRAL_KEY, 'tree-map-key-type'));
    }

    function renderFooter(stats) {
        const footer = document.getElementById('tree-map-status');
        if (!footer) return;
        const status = records().loadStatus();
        const parts = [];
        const mapped = state.features.length;
        parts.push(`${mapped} of ${stats.withRefs} linked tip${stats.withRefs === 1 ? '' : 's'} mapped`);
        if (stats.approximate) parts.push(`${stats.approximate} approximate`);
        const waiting = status.pending > 0;
        if (!waiting && stats.unresolved) parts.push(`${stats.unresolved} without coordinates`);
        if (waiting) parts.push(`loading records (${status.loaded} of ${status.total})…`);
        if (status.unavailable) parts.push(`${status.unavailable} could not be loaded`);
        footer.textContent = parts.join(' · ');
        renderLegend(stats);

        const clade = document.getElementById('tree-map-clade');
        if (clade) {
            clade.hidden = !state.cladeKeys;
            const label = document.getElementById('tree-map-clade-label');
            // Alan 12/15/26 - Counted now, from the tips still in the tree, so pruning inside
            // the filtered clade does not leave the chip showing the old count.
            let count = 0;
            if (state.cladeKeys) {
                for (const key of state.cladeKeys) if (state.nodeByKey.has(key)) count += 1;
            }
            if (label) {
                label.textContent = state.cladeKeys
                    ? `Showing ${count} tip${count === 1 ? '' : 's'} ${state.cladeWhat}` : '';
            }
        }
        const empty = document.getElementById('tree-map-empty');
        if (empty) {
            empty.hidden = mapped > 0 || waiting;
            empty.textContent = stats.withRefs
                ? 'None of these records carry coordinates.'
                : 'No tips in this view link to an iNaturalist, Mushroom Observer or GenBank record.';
        }
    }

    function refresh(fit) {
        if (!state.open) return;
        const stats = buildFeatures();
        if (state.mapReady) updateSource(fit);
        renderFooter(stats);
    }

    // Alan 12/12/26 - Pan to a tip's pin. False when it has no pin (yet).
    function focusKey(key) {
        const feature = key ? state.featureByKey.get(key) : null;
        if (!feature || !state.map || !state.mapReady) return false;
        state.map.easeTo({ center: feature.geometry.coordinates, zoom: Math.max(state.map.getZoom(), 8) });
        setHover(feature.id);
        return true;
    }

    let lastCount = 0;
    function onRecordsChanged() {
        if (!state.open) return;
        const before = lastCount;
        refresh(false);
        lastCount = state.features.length;
        // Alan 12/12/26 - A "Show on map" made before its record arrived focuses the pin
        // when it does; once the lookup finishes without one, fall back to the full fit.
        if (state.pendingFocus && state.mapReady) {
            if (focusKey(state.pendingFocus)) {
                state.pendingFocus = null;
                return;
            }
            if (records().loadStatus().pending > 0) return;
            state.pendingFocus = null;
            if (lastCount > 0) fitToFeatures();
            return;
        }
        // Fit once, when the first batch of points arrives.
        if (before === 0 && lastCount > 0 && state.mapReady) fitToFeatures();
    }

    // Alan 12/12/26 - Called by the viewer when colour groups change (assign, remove, delete,
    // recolour), so open pins and the legend follow the groups without a reopen.
    function groupsChanged() {
        if (state.open) refresh(false);
    }

    // Alan 12/15/26 - Called by the viewer when the BLAST coverage/identity sliders change which
    // tips are shown. Debounced: the sliders fire on every input event while dragged.
    let visibilityTimer = null;
    function visibilityChanged() {
        if (!state.open) return;
        clearTimeout(visibilityTimer);
        visibilityTimer = setTimeout(() => {
            visibilityTimer = null;
            if (!state.open) return;
            // Clear a stale tree highlight; the tip it pointed at may have just been hidden.
            highlightTreeTip(null);
            refresh(false);
        }, 150);
    }

    function downloadGeoJSON() {
        const api = records();
        const features = [];
        for (const node of leafNodes()) {
            // Alan 12/12/26 - Export only what the map shows: the same clade/selection filter.
            if (state.cladeKeys && !state.cladeKeys.has(api.originalName(node))) continue;
            const refs = api.refsForNode(node);
            const card = refs.length ? api.locationForRefs(refs) : null;
            if (!card) continue;
            features.push({
                type: 'Feature',
                geometry: { type: 'Point', coordinates: [card.lon, card.lat] },
                properties: {
                    tip: api.displayName(node),
                    original_name: api.originalName(node),
                    records: refs,
                    location_source: card.ref,
                    name: card.name || '',
                    person: card.person || '',
                    date: card.date || '',
                    place: card.place || '',
                    accuracy_m: card.accuracy_m ?? null,
                    obscured: Boolean(card.obscured),
                    approximate: Boolean(card.approximate),
                },
            });
        }
        const blob = new Blob([JSON.stringify({ type: 'FeatureCollection', features }, null, 2)],
            { type: 'application/geo+json' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `dikarya-${window.JOB_ID || 'tree'}-tips.geojson`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    // ---- open / close ------------------------------------------------------

    async function open() {
        if (state.open) return;
        state.open = true;
        writePref(PREF_OPEN, '1');
        setOpenClass(true);
        refresh(false);
        records().ensureLoaded();
        try {
            await loadLibrary();
        } catch (err) {
            const footer = document.getElementById('tree-map-status');
            if (footer) footer.textContent = 'The map library could not be loaded. Reload the page to try again.';
            return;
        }
        if (!state.open) return;
        if (!state.map) {
            // Alan 12/12/26 - MapLibre throws here without WebGL; restore the tree-only
            // layout (and forget the open preference) instead of leaving an empty pane.
            try {
                createMap();
            } catch (err) {
                console.warn('Map could not start:', err);
                if (state.map) {
                    try { state.map.remove(); } catch (_) { /* already gone */ }
                }
                state.map = null;
                state.mapReady = false;
                close();
                if (typeof window.showStatus === 'function') {
                    window.showStatus('The map could not start: this browser has WebGL turned off or unsupported. '
                        + 'Enable hardware acceleration or try another browser.', 'error', 0);
                }
            }
        } else {
            state.map.resize();
            refresh(true);
        }
    }

    function close() {
        if (!state.open) return;
        state.open = false;
        // Alan 12/12/26 - A pending "Show on map" focus does not outlive the map.
        state.pendingFocus = null;
        writePref(PREF_OPEN, null);
        setOpenClass(false);
        highlightTreeTip(null);
        if (state.popup) state.popup.remove();
        records().hideCard(true);
    }

    function toggle() {
        if (state.open) close();
        else open();
    }

    // "Show on map" from the node menu: a tip pans to its pin; a clade filters the
    // map to its own tips until "Show all".
    // Alan 12/12/26 - Also takes an array of tips (a selection), filtered like a clade; label
    // names what the filter is for the header chip.
    // Alan 12/16/26 - Bumped by every showNodes() call, so a call still waiting for the map
    // to open cannot apply its focus over a later one's.
    let showNodesRequest = 0;
    function showNodes(target, label) {
        const api = records();
        const roots = Array.isArray(target) ? target.filter(Boolean) : [target].filter(Boolean);
        if (!roots.length) return;
        const node = roots[0];
        const leaves = [];
        const stack = roots.slice();
        while (stack.length) {
            const current = stack.pop();
            const kids = current.children || [];
            if (kids.length) stack.push(...kids);
            // Alan 12/15/26 - Every member, slider-hidden tips included: buildFeatures() and the
            // chip count go through leafNodes(), which leaves hidden tips out, so moving a slider
            // back shows them again without the clade being picked again.
            else leaves.push(current);
        }
        const keys = new Set(leaves.filter(leaf => api.refsForNode(leaf).length).map(leaf => api.originalName(leaf)));
        if (!keys.size) return;
        // Single-tip mode follows what was asked for, not how many tips the sliders leave.
        const single = roots.length === 1 && !(node.children && node.children.length);
        if (single && isFilteredOut(node)) return;
        state.cladeKeys = single ? null : keys;
        // Alan 12/15/26 - The count is filled in by renderFooter (see cladeWhat).
        state.cladeWhat = single ? '' : (label || 'of the selected clade');
        // Alan 12/12/26 - A tip whose record has not arrived yet stays the requested focus
        // (onRecordsChanged pans to it) instead of being dropped for the full fit.
        state.pendingFocus = null;
        // Alan 12/16/26 - Clicking tip B while tip A's map was still loading let A's
        // once('load') callback run last and pan back to A.
        const request = ++showNodesRequest;
        const after = () => {
            if (request !== showNodesRequest) return;
            refresh(!single);
            if (single) {
                const key = api.originalName(node);
                // Alan 12/15/26 - The map may be open but not loaded yet (library or style still
                // loading); keep the focus for the 'load' handler instead of dropping it.
                if (!state.mapReady) state.pendingFocus = key;
                else if (!focusKey(key) && records().loadStatus().pending > 0) state.pendingFocus = key;
            }
        };
        if (!state.open) {
            open().then(() => {
                if (state.mapReady) after();
                else if (state.map) state.map.once('load', () => setTimeout(after, 0));
            });
        } else {
            after();
        }
    }

    function countLinkedLeaves(node) {
        const api = records();
        let count = 0;
        const stack = [node];
        while (stack.length) {
            const current = stack.pop();
            const kids = current.children || [];
            if (kids.length) stack.push(...kids);
            // Alan 12/15/26 - Same visibility rule as the map itself.
            else if (!isFilteredOut(current) && api.refsForNode(current).length) count += 1;
        }
        return count;
    }

    function init(viewer) {
        state.viewer = viewer;
        const api = records();
        const button = document.getElementById('btn-map-view');
        if (!api || !api.hasAnyRefs() || !splitEl()) {
            if (button) button.hidden = true;
            return;
        }
        if (button) {
            button.hidden = false;
            button.addEventListener('click', toggle);
        }
        document.getElementById('btn-tree-map-close')?.addEventListener('click', close);
        document.getElementById('btn-tree-map-download')?.addEventListener('click', downloadGeoJSON);
        document.getElementById('btn-tree-map-fit')?.addEventListener('click', () => fitToFeatures());
        document.getElementById('btn-tree-map-clade-clear')?.addEventListener('click', () => {
            state.cladeKeys = null;
            refresh(true);
        });
        applyWidth();
        wireDivider();
        watchTheme();
        api.onChange(onRecordsChanged);
        api.onTipHover(onTreeHover);
        // Restore the split before the first tree render so the tree is fitted to its
        // final width once; the map itself loads after the tree is drawn.
        if (readPref(PREF_OPEN) === '1') {
            state.open = true;
            setOpenClass(true);
        }
    }

    // Called by the controller after every tree (re)render.
    function treeRendered() {
        state.nodeByKey = new Map();
        records().markStale();
        if (!state.open) return;
        if (!state.map && !state.loadingLib) {
            state.open = false;
            open();
            return;
        }
        if (records().loadStatus().started) records().ensureLoaded();
        refresh(false);
    }

    window.DikaryaTreeMap = {
        init,
        open,
        close,
        toggle,
        showNodes,
        treeRendered,
        groupsChanged,
        visibilityChanged,
        countLinkedLeaves,
        isAvailable: () => Boolean(records() && records().hasAnyRefs() && splitEl()),
        isOpen: () => state.open,
        // The MapLibre instance, for debugging from the console; null until first opened.
        get map() { return state.map; },
    };
})();
