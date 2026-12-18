// Alan 12/16/26 - Morphing comparison of a Quick Tree and a Thorough Tree built from the
// same alignment, for the "Quick Tree or Thorough Tree?" page. Each dataset carries both
// trees as node lists (preorder, root first) from the 2026-12-16 replay study:
//   {p: parent index, x: distance from root, tip?: tip index, s?: support values,
//    m?: index of the same clade in the other tree, c?: 1 contradicted / 0 unresolved there}
// Clades present in both trees slide from one layout to the other; clades found in only
// one tree fade in or out where the other tree has their tips. Built with createElement
// and textContent only, so labels never pass through innerHTML.
(function () {
    'use strict';

    const SVGNS = 'http://www.w3.org/2000/svg';
    const ROW = 13;
    const PAD_TOP = 14;
    const PAD_LEFT = 14;
    const LABEL_GAP = 5;
    const MAX_LABEL_CHARS = 64;
    const DURATION = 1700;
    const HOLD = 1300;

    const WHY = {
        most_different: 'The most different pair in the whole test: the largest share of branches and four-sequence groupings changed.',
        largest_likelihood_gain: 'The largest likelihood improvement the thorough search found anywhere in the test.',
        most_tips_regrouped: 'The most sequences whose closest group changed between the two trees.',
        only_significant: 'The only dataset of 60 where a statistical test (AU) said the Quick Tree fits the data significantly worse.',
        high_rf: 'Many near-identical sequences: lots of rearranged branches, few of them supported.',
        unsupported_only: 'Many branches differ, yet not one supported group is contradicted.',
        typical: 'A typical tree from the test (median amount of difference), for comparison.',
    };
    const WHY_SHORT = {
        most_different: 'most different',
        largest_likelihood_gain: 'largest likelihood gain',
        most_tips_regrouped: 'most sequences regrouped',
        only_significant: 'only significant difference',
        high_rf: 'many near-identical sequences',
        unsupported_only: 'unsupported differences only',
        typical: 'typical tree',
    };

    function h(tag, attrs, text) {
        const node = document.createElement(tag);
        Object.entries(attrs || {}).forEach(([k, v]) => {
            if (v === null || v === undefined || v === false) return;
            if (k === 'class') node.className = v;
            else node.setAttribute(k, v === true ? '' : String(v));
        });
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function s(tag, attrs) {
        const node = document.createElementNS(SVGNS, tag);
        Object.entries(attrs || {}).forEach(([k, v]) => node.setAttribute(k, String(v)));
        return node;
    }

    function prepare(nodes) {
        const n = nodes.length;
        const kids = Array.from({ length: n }, () => []);
        const depth = new Array(n).fill(0);
        nodes.forEach((d, i) => {
            if (d.p !== null && d.p !== undefined) {
                kids[d.p].push(i);
                depth[i] = depth[d.p] + 1;
            }
        });
        const y = new Array(n);
        const tipNode = [];
        let row = 0;
        nodes.forEach((d, i) => {
            if (d.tip !== undefined) {
                y[i] = row++;
                tipNode[d.tip] = i;
            }
        });
        const tips = new Array(n);
        for (let i = n - 1; i >= 0; i--) {
            if (kids[i].length) {
                y[i] = (y[kids[i][0]] + y[kids[i][kids[i].length - 1]]) / 2;
                tips[i] = [].concat(...kids[i].map((k) => tips[k]));
            } else {
                tips[i] = [nodes[i].tip];
            }
        }
        // Alan 12/16/26 - Phylogram x with the tree viewer's long-branch breaks (same
        // constants as _findLongBranchBreaks in tree_viewer_phylotree_v2.js): at most 3
        // branches that are 6x the 90th-percentile branch and a quarter of the tree deep are
        // drawn 2x that percentile long, marked //. The earlier height-based cladogram drew a
        // polytomy of near-identical sequences as long branches (same species looked
        // scattered in whichever tree left them unresolved); true lengths show them as the
        // tight cluster they are.
        const bl = nodes.map((d, i) => (i === 0 ? 0 : Math.max(0, d.x - nodes[d.p].x)));
        const shown = bl.slice();
        const broken = new Set();
        const deepest = () => {
            const acc = new Array(n).fill(0);
            let best = 0;
            for (let i = 1; i < n; i++) {
                acc[i] = acc[nodes[i].p] + shown[i];
                if (!kids[i].length) best = Math.max(best, acc[i]);
            }
            return best;
        };
        const positive = bl.slice(1).filter((v) => v > 1e-5).sort((a, b) => a - b);
        if (positive.length >= 5) {
            const q90 = positive[Math.floor(0.9 * (positive.length - 1))];
            const drawnLen = 2 * q90;
            const fullDepth = deepest();
            const order = bl.map((v, i) => i).filter((i) => i > 0 && bl[i] > drawnLen).sort((a, b) => bl[b] - bl[a]);
            for (const i of order) {
                if (broken.size >= 3) break;
                if (bl[i] <= 6 * q90 || bl[i] <= 0.25 * deepest()) break;
                shown[i] = drawnLen;
                broken.add(i);
            }
            if (broken.size && fullDepth / deepest() < 1.25) {
                broken.forEach((i) => { shown[i] = bl[i]; });
                broken.clear();
            }
        }
        const px = new Array(n).fill(0);
        for (let i = 1; i < n; i++) px[i] = px[nodes[i].p] + shown[i];
        const maxX = Math.max(...px);
        const maxDepth = Math.max(...depth);
        return { nodes, kids, depth, y, tips, tipNode, maxX, px, broken, bl, maxDepth };
    }

    function lca(tree, tipList) {
        let a = tree.tipNode[tipList[0]];
        for (let k = 1; k < tipList.length; k++) {
            let b = tree.tipNode[tipList[k]];
            while (a !== b) {
                if (tree.depth[a] > tree.depth[b]) a = tree.nodes[a].p;
                else if (tree.depth[b] > tree.depth[a]) b = tree.nodes[b].p;
                else { a = tree.nodes[a].p; b = tree.nodes[b].p; }
            }
        }
        return a;
    }

    function niceScale(maxX) {
        const target = maxX / 5;
        const pow = Math.pow(10, Math.floor(Math.log10(target)));
        const step = [1, 2, 5, 10].map((m) => m * pow).find((v) => v >= target) || pow;
        return step;
    }

    function supportText(sup, thorough) {
        if (!sup || !sup.length) return 'no support value';
        if (thorough && sup.length > 1) return `SH-aLRT ${sup[0]}, UFBoot ${sup[1]}`;
        return `SH-aLRT ${sup[0]}`;
    }

    function dotClass(sup, thorough) {
        if (!sup || !sup.length) return null;
        if (thorough) {
            if (sup.length > 1 && sup[0] >= 80 && sup[1] >= 95) return 'is-strong';
            if (sup[0] >= 80) return 'is-moderate';
            return null;
        }
        return sup[0] >= 80 ? 'is-strong' : null;
    }

    function ease(t) {
        return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
    }

    function lerp(a, b, t) { return a + (b - a) * t; }

    function mount(root, datasets, options) {
        const opts = Object.assign({ showJob: false, downloads: false, autoplay: true }, options || {});
        const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        root.classList.add('tcd');
        root.textContent = '';

        // ---- toolbar ----
        const toolbar = h('div', { class: 'tcd-toolbar' });
        const pickLabel = h('label', {}, 'Dataset');
        const pick = h('select', { 'aria-label': 'Example dataset' });
        datasets.forEach((d, i) => {
            const name = `${d.genus} · ${d.stats.n} sequences · ${WHY_SHORT[d.why] || d.why}` + (opts.showJob && d.job ? ` · job ${d.job}` : '');
            pick.appendChild(h('option', { value: i }, name));
        });
        pickLabel.appendChild(pick);
        const btnQuick = h('button', { type: 'button', 'aria-pressed': 'true' }, 'Quick Tree');
        const btnThorough = h('button', { type: 'button', 'aria-pressed': 'false' }, 'Thorough Tree');
        const btnPlay = h('button', { type: 'button', 'aria-pressed': 'false' }, '▶ Animate');
        const sliderWrap = h('label', { class: 'tcd-slider' });
        sliderWrap.appendChild(document.createTextNode('Quick'));
        const slider = h('input', { type: 'range', min: 0, max: 1000, value: 0, 'aria-label': 'Morph from Quick Tree (left) to Thorough Tree (right)' });
        sliderWrap.appendChild(slider);
        sliderWrap.appendChild(document.createTextNode('Thorough'));
        const hlLabel = h('label', {});
        const hl = h('input', { type: 'checkbox', checked: true });
        hlLabel.append(hl, document.createTextNode('Highlight differences'));
        const supLabel = h('label', {});
        const supToggle = h('input', { type: 'checkbox' });
        supLabel.append(supToggle, document.createTextNode('Support values'));
        // Alan 12/16/26 - True branch lengths by default; the cladogram is an option.
        const blLabel = h('label', {});
        const blToggle = h('input', { type: 'checkbox', checked: true });
        blLabel.append(blToggle, document.createTextNode('Branch lengths'));
        toolbar.append(pickLabel, btnQuick, btnThorough, btnPlay, sliderWrap, h('span', { class: 'tcd-spacer' }), hlLabel, supLabel, blLabel);

        // ---- body ----
        const body = h('div', { class: 'tcd-body' });
        const stage = h('div', { class: 'tcd-stage' });
        const state = h('div', { class: 'tcd-state', 'aria-live': 'polite' });
        const stateTitle = h('strong', {}, 'Quick Tree');
        const stateSub = h('span', {}, '');
        state.append(stateTitle, stateSub);
        const why = h('p', { class: 'tcd-why' }, '');
        const scroll = h('div', { class: 'tcd-scroll' });
        stage.append(state, why, scroll);
        const side = h('div', { class: 'tcd-side' });
        const downloadUrls = [];
        body.append(stage, side);
        root.append(toolbar, body);

        let current = null;   // prepared dataset
        let t = 0;
        let anim = null;
        let playing = false;
        let playTimer = null;
        let focus = null;

        function build(index) {
            const data = datasets[index];
            const Q = prepare(data.quick);
            const T = prepare(data.thorough);
            const maxX = Math.max(Q.maxX, T.maxX) || 1;
            const labels = data.labels.map((l) => (l.length > MAX_LABEL_CHARS ? l.slice(0, MAX_LABEL_CHARS - 1) + '…' : l));
            const longest = Math.max(...labels.map((l) => l.length));
            const labelW = Math.min(460, longest * 6.7 + 24);
            const width = Math.max(scroll.clientWidth || 700, 560);
            const treeW = Math.max(220, width - labelW - PAD_LEFT - LABEL_GAP - 8);
            const sx = treeW / maxX;
            const phylogram = blToggle.checked;
            // Alan 12/16/26 - Room for the scale bar only when it is drawn.
            const top = PAD_TOP + (phylogram ? 18 : 0);
            const height = top + data.labels.length * ROW + 12;
            // Alan 12/16/26 - Cladogram (Branch lengths off) places each node by its edge count
            // from the root, so every tip line is one step long: nothing reads as a long branch.
            const maxD = Math.max(Q.maxDepth, T.maxDepth) || 1;
            const P = (tree, i) => ({
                x: PAD_LEFT + (phylogram ? tree.px[i] * sx : tree.depth[i] * (treeW / maxD)),
                y: top + tree.y[i] * ROW,
            });
            const parentOr = (tree, i) => (tree.nodes[i].p === null || tree.nodes[i].p === undefined ? P(tree, i) : P(tree, tree.nodes[i].p));

            const svg = s('svg', { width, height, role: 'img', 'aria-label': `${data.genus} tree, Quick Tree and Thorough Tree` });
            const gEdges = s('g', {});
            const gDots = s('g', {});
            const gSup = s('g', {});
            const gTips = s('g', {});
            svg.append(gEdges, gDots, gSup, gTips);

            // scale bar
            const step = niceScale(maxX);
            const gScale = s('g', { class: 'tcd-scale' });
            gScale.append(s('line', { x1: PAD_LEFT, x2: PAD_LEFT + step * sx, y1: 12, y2: 12 }));
            const scaleText = s('text', { x: PAD_LEFT + step * sx + 6, y: 15 });
            scaleText.textContent = `${step} substitutions/site`;
            gScale.append(scaleText);
            if (phylogram) svg.append(gScale);

            const items = [];   // edges with their two layouts
            const dots = [];
            const quickItem = new Array(Q.nodes.length);
            const thoroughItem = new Array(T.nodes.length);

            Q.nodes.forEach((d, i) => {
                if (i === 0) return;
                let a1; let b1;
                if (d.m !== undefined) {
                    a1 = P(T, d.m); b1 = parentOr(T, d.m);
                } else {
                    const L = lca(T, Q.tips[i]);
                    a1 = P(T, L); b1 = parentOr(T, L);
                }
                const cls = d.tip !== undefined || d.m !== undefined ? '' : (d.c === 1 ? 'is-conflict' : (d.c === 0 ? 'is-unresolved' : ''));
                const path = s('path', { class: `tcd-edge ${cls}` });
                gEdges.append(path);
                const it = { path, a0: P(Q, i), b0: parentOr(Q, i), a1, b1, fade: d.m === undefined ? 'out' : null, tree: 'quick', i,
                    breakQ: phylogram && Q.broken.has(i), breakT: phylogram && d.m !== undefined && T.broken.has(d.m) };
                items.push(it);
                quickItem[i] = it;
                if (d.m !== undefined) thoroughItem[d.m] = it;
            });
            T.nodes.forEach((d, j) => {
                if (j === 0 || d.m !== undefined) return;
                const L = lca(Q, T.tips[j]);
                const cls = d.c === 1 ? 'is-conflict' : (d.c === 0 ? 'is-unresolved' : '');
                const path = s('path', { class: `tcd-edge ${cls}` });
                gEdges.append(path);
                const it = { path, a0: P(Q, L), b0: parentOr(Q, L), a1: P(T, j), b1: parentOr(T, j), fade: 'in', tree: 'thorough', i: j,
                    breakQ: false, breakT: phylogram && T.broken.has(j) };
                items.push(it);
                thoroughItem[j] = it;
            });

            // Alan 12/16/26 - A // mark on each branch drawn shortened, in the tree that broke it.
            items.forEach((it) => {
                if (!it.breakQ && !it.breakT) return;
                it.mark = s('path', { class: 'tcd-break' });
                const title = s('title', {});
                title.textContent = 'Long branch, drawn shortened';
                it.mark.append(title);
                gEdges.append(it.mark);
            });

            // support dots: Quick's fade out, Thorough's fade in
            [[Q, quickItem, false], [T, thoroughItem, true]].forEach(([tree, map, thorough]) => {
                tree.nodes.forEach((d, i) => {
                    if (i === 0 || d.tip !== undefined || !map[i]) return;
                    const cls = dotClass(d.s, thorough);
                    let circle = null;
                    if (cls) {
                        circle = s('circle', { r: 3.1, class: `tcd-dot ${cls}` });
                        const title = s('title', {});
                        title.textContent = `${thorough ? 'Thorough' : 'Quick'} Tree: ${supportText(d.s, thorough)}`;
                        circle.append(title);
                        gDots.append(circle);
                    }
                    let label = null;
                    if (d.s && d.s.length) {
                        label = s('text', { class: 'tcd-sup', 'text-anchor': 'end' });
                        label.textContent = thorough && d.s.length > 1 ? `${d.s[0]}/${d.s[1]}` : `${d.s[0]}`;
                        gSup.append(label);
                    }
                    dots.push({ circle, label, item: map[i], thorough });
                });
            });

            const tipEls = [];
            Q.nodes.forEach((d, i) => {
                if (d.tip === undefined) return;
                const st = data.tipStatus[d.tip] || 0;
                const isSoi = data.soi === d.tip;
                const text = s('text', { class: `tcd-tip st-${st}${isSoi ? ' is-soi' : ''}` });
                text.textContent = (isSoi ? '★ ' : '') + labels[d.tip];
                const title = s('title', {});
                title.textContent = data.labels[d.tip] + (isSoi ? ' (sequence of interest)' : '');
                text.append(title);
                gTips.append(text);
                tipEls[d.tip] = { text, item: quickItem[i] };
            });

            scroll.textContent = '';
            scroll.append(svg);
            current = { data, Q, T, items, dots, tipEls, quickItem, thoroughItem };
            why.textContent = WHY[data.why] || '';
            renderSide();
            // Alan 12/17/26 - A rebuild of the same dataset (Branch lengths, resize) keeps the selected group.
            if (focus) highlightFocus(focus.item);
            draw();
        }

        function draw() {
            if (!current) return;
            const e = ease(t);
            current.items.forEach((it) => {
                const ax = lerp(it.a0.x, it.a1.x, e); const ay = lerp(it.a0.y, it.a1.y, e);
                const bx = lerp(it.b0.x, it.b1.x, e); const by = lerp(it.b0.y, it.b1.y, e);
                it.ax = ax; it.ay = ay;
                it.path.setAttribute('d', `M${bx.toFixed(1)},${by.toFixed(1)}V${ay.toFixed(1)}H${ax.toFixed(1)}`);
                const op = it.fade === 'out' ? 1 - e : (it.fade === 'in' ? e : 1);
                it.path.style.opacity = op.toFixed(3);
                it.path.style.display = op < 0.01 ? 'none' : '';
                if (it.mark) {
                    const mo = (it.breakQ ? 1 - e : 0) + (it.breakT ? e : 0);
                    const mx = (bx + ax) / 2;
                    it.mark.setAttribute('d', `M${(mx - 5).toFixed(1)},${(ay + 4).toFixed(1)}l4,-8M${(mx).toFixed(1)},${(ay + 4).toFixed(1)}l4,-8`);
                    it.mark.style.opacity = (mo * op).toFixed(3);
                    it.mark.style.display = mo * op < 0.01 ? 'none' : '';
                }
            });
            const showSup = supToggle.checked;
            current.dots.forEach((dt) => {
                const op = dt.thorough ? e : 1 - e;
                if (dt.circle) {
                    dt.circle.setAttribute('cx', dt.item.ax.toFixed(1));
                    dt.circle.setAttribute('cy', dt.item.ay.toFixed(1));
                    dt.circle.style.opacity = op.toFixed(3);
                    dt.circle.style.display = op < 0.01 ? 'none' : '';
                }
                if (dt.label) {
                    dt.label.setAttribute('x', (dt.item.ax - 4).toFixed(1));
                    dt.label.setAttribute('y', (dt.item.ay - 3).toFixed(1));
                    dt.label.style.opacity = op.toFixed(3);
                    dt.label.style.display = !showSup || op < 0.01 ? 'none' : '';
                }
            });
            current.tipEls.forEach((tp) => {
                if (!tp) return;
                tp.text.setAttribute('x', (tp.item.ax + LABEL_GAP).toFixed(1));
                tp.text.setAttribute('y', (tp.item.ay + 4).toFixed(1));
            });
            const model = current.data.stats.model;
            if (t <= 0.02) {
                stateTitle.textContent = 'Quick Tree';
                stateSub.textContent = 'IQ-TREE, 5 search iterations, GTR+G · filled dot = SH-aLRT ≥ 80';
            } else if (t >= 0.98) {
                stateTitle.textContent = 'Thorough Tree';
                stateSub.textContent = `IQ-TREE, full search, ${model} (best fit) · filled dot = SH-aLRT ≥ 80 and UFBoot ≥ 95; open dot = SH-aLRT ≥ 80 only`;
            } else {
                stateTitle.textContent = 'Morphing…';
                stateSub.textContent = `${Math.round(t * 100)}% of the way to the Thorough Tree`;
            }
            btnQuick.setAttribute('aria-pressed', String(t <= 0.02));
            btnThorough.setAttribute('aria-pressed', String(t >= 0.98));
            slider.value = String(Math.round(t * 1000));
        }

        function animateTo(target, done) {
            if (anim) cancelAnimationFrame(anim);
            const start = t;
            const dur = reduceMotion ? 0 : DURATION * Math.abs(target - start);
            const t0 = performance.now();
            function frame(now) {
                const k = dur ? Math.min(1, (now - t0) / dur) : 1;
                t = start + (target - start) * k;
                draw();
                if (k < 1) anim = requestAnimationFrame(frame);
                else { anim = null; if (done) done(); }
            }
            anim = requestAnimationFrame(frame);
        }

        function stopPlay() {
            playing = false;
            clearTimeout(playTimer);
            // Alan 12/17/26 - Pause (or a dataset change) also stops a morph in progress.
            if (anim) { cancelAnimationFrame(anim); anim = null; }
            btnPlay.setAttribute('aria-pressed', 'false');
            btnPlay.textContent = '▶ Animate';
        }

        function playStep() {
            if (!playing) return;
            const target = t < 0.5 ? 1 : 0;
            animateTo(target, () => { if (playing) playTimer = setTimeout(playStep, HOLD); });
        }

        function startPlay() {
            playing = true;
            btnPlay.setAttribute('aria-pressed', 'true');
            btnPlay.textContent = '❚❚ Pause';
            playStep();
        }

        function clearFocusHighlight() {
            side.querySelectorAll('.tcd-diffs button').forEach((b) => b.setAttribute('aria-pressed', 'false'));
            current.tipEls.forEach((tp) => tp && tp.text.classList.remove('is-focus'));
            current.items.forEach((it) => it.path.classList.remove('is-focus'));
        }

        // Alan 12/17/26 - Highlight a group and press its button; build() calls it again after a rebuild.
        function highlightFocus(item) {
            clearFocusHighlight();
            side.querySelectorAll('.tcd-diffs button').forEach((b) => {
                if (b.dataset.tree === item.tree && Number(b.dataset.node) === item.node) b.setAttribute('aria-pressed', 'true');
            });
            const tree = item.tree === 'quick' ? current.Q : current.T;
            tree.tips[item.node].forEach((tip) => current.tipEls[tip] && current.tipEls[tip].text.classList.add('is-focus'));
            const map = item.tree === 'quick' ? current.quickItem : current.thoroughItem;
            if (map[item.node]) map[item.node].path.classList.add('is-focus');
        }

        function setFocus(item) {
            // Alan 12/17/26 - Each click makes a new object, so compare the group, not the object.
            const same = focus && focus.item.tree === item.tree && focus.item.node === item.node;
            clearFocusHighlight();
            focus = null;
            if (same) return;
            focus = { item };
            highlightFocus(item);
            const map = item.tree === 'quick' ? current.quickItem : current.thoroughItem;
            stopPlay();
            animateTo(item.tree === 'quick' ? 0 : 1, () => {
                const it = map[item.node];
                if (it) scroll.scrollTo({ top: Math.max(0, it.ay - scroll.clientHeight / 2), behavior: reduceMotion ? 'auto' : 'smooth' });
            });
        }

        function groupNames(tree, node, labels) {
            const tips = tree.tips[node];
            const names = tips.slice(0, 3).map((k) => labels[k]);
            return names.join('; ') + (tips.length > 3 ? `; +${tips.length - 3} more` : '');
        }

        function renderSide() {
            const { data, Q, T } = current;
            const st = data.stats;
            for (const url of downloadUrls) URL.revokeObjectURL(url);
            downloadUrls.length = 0;
            side.textContent = '';

            const sec1 = h('section');
            sec1.append(h('h4', {}, 'This dataset'));
            const dl = h('dl', { class: 'tcd-stats' });
            const add = (k, v) => { dl.append(h('dt', {}, k), h('dd', {}, v)); };
            add('Sequences', String(st.n));
            add('Thorough model (BIC)', st.model);
            add('Likelihood gain, Thorough', `${st.dlogl >= 0 ? '+' : ''}${st.dlogl} log-L`);
            add('AU test p (Quick topology)', String(st.p_au) + (st.p_au < 0.05 ? ' (rejected)' : ' (not rejected)'));
            add('Branches that differ', `${Math.round(st.nrf * 100)}%`);
            add('4-sequence groupings that differ', `${(st.quartets * 100).toFixed(1)}%`);
            add('Quick groups with SH-aLRT ≥ 80', String(st.quick_supported));
            add('…contradicted by Thorough', String(st.quick_supported_contradicted));
            add('Thorough strong groups', String(st.thorough_strong));
            add('…missing from Quick', String(st.thorough_strong_missing_in_quick));
            add('Run time (one core)', `${Math.round(st.time_quick)} s vs ${Math.round(st.time_thorough)} s`);
            sec1.append(dl);
            side.append(sec1);

            const sec2 = h('section');
            sec2.append(h('h4', {}, 'Key'));
            const ul = h('ul', { class: 'tcd-legend' });
            const legend = (svgChild, text) => {
                const li = h('li');
                const sw = s('svg', { width: 26, height: 12, 'aria-hidden': 'true' });
                sw.append(svgChild);
                li.append(sw, document.createTextNode(text));
                ul.append(li);
            };
            legend(s('line', { x1: 1, x2: 25, y1: 6, y2: 6, class: 'tcd-edge is-conflict' }), 'Group in this tree only, contradicted by the other');
            legend(s('line', { x1: 1, x2: 25, y1: 6, y2: 6, class: 'tcd-edge is-unresolved' }), 'Group in this tree only, left unresolved by the other');
            legend(s('circle', { cx: 13, cy: 6, r: 3.1, class: 'tcd-dot is-strong' }), 'Strong support (see bar above the tree)');
            legend(s('circle', { cx: 13, cy: 6, r: 3.1, class: 'tcd-dot is-moderate' }), 'Thorough: SH-aLRT ≥ 80 but UFBoot < 95');
            const tipKey = (cls, label, text) => {
                const li = h('li');
                const span = s('svg', { width: 26, height: 14, 'aria-hidden': 'true' });
                const tx = s('text', { x: 0, y: 11, class: `tcd-tip ${cls}` });
                tx.textContent = label;
                span.append(tx);
                li.append(span, document.createTextNode(text));
                ul.append(li);
            };
            tipKey('st-2', 'Abc', 'A supported group containing it is contradicted');
            tipKey('st-1', 'Abc', 'Its closest group changed, without support either way');
            if (data.soi !== null && data.soi !== undefined) tipKey('is-soi', '★', 'The sequence of interest');
            sec2.append(ul);
            sec2.append(h('p', { class: 'tcd-note' }, 'Branches shorter than 0.00001 substitutions/site are drawn as polytomies in both trees: IQ-TREE\'s floor is 0.000001, so those groupings carry no information. // marks a very long branch drawn shortened, as in the tree viewer. With Branch lengths off, every branch is drawn one step long.'));
            side.append(sec2);

            const sec3 = h('section');
            const diffs = data.diffs;
            sec3.append(h('h4', {}, `Contradicting groups (${diffs.length})`));
            if (!diffs.length) {
                sec3.append(h('p', { class: 'tcd-note' }, 'None: every group in either tree is at least compatible with the other tree.'));
            } else {
                sec3.append(h('p', { class: 'tcd-note' }, 'Groups found by one tree that the other tree breaks up, strongest first. Click one to highlight its sequences, then switch trees to see where they go.'));
                const list = h('ul', { class: 'tcd-diffs' });
                diffs.forEach((dfi) => {
                    const thorough = dfi.tree === 'thorough';
                    const tree = thorough ? T : Q;
                    const other = thorough ? Q : T;
                    const li = h('li');
                    // Alan 12/17/26 - data-tree/data-node let highlightFocus() find this button after a rebuild.
                    const b = h('button', { type: 'button', 'aria-pressed': 'false', 'data-tree': dfi.tree, 'data-node': dfi.node });
                    b.append(h('span', { class: 'tcd-which' }, `${thorough ? 'Thorough' : 'Quick'} only: `));
                    b.append(document.createTextNode(`${tree.tips[dfi.node].length} sequences, ${supportText(dfi.s, thorough)}`));
                    b.append(h('span', { class: 'tcd-names' }, groupNames(tree, dfi.node, data.labels)));
                    if (dfi.vs && dfi.vs.length) {
                        const v = dfi.vs[0];
                        const vs = other.nodes[v].s;
                        b.append(h('span', { class: 'tcd-names' }, `${thorough ? 'Quick' : 'Thorough'} instead groups ${other.tips[v].length} sequences, ${supportText(vs, !thorough)}`));
                    }
                    b.addEventListener('click', () => setFocus({ tree: dfi.tree, node: dfi.node }));
                    li.append(b);
                    list.append(li);
                });
                sec3.append(list);
            }
            side.append(sec3);

            if (opts.downloads && data.newickQuick) {
                const sec4 = h('section');
                sec4.append(h('h4', {}, opts.downloads === 'copy' ? 'Newick' : 'Download Newick'));
                const row = h('div', { class: 'tcd-downloads' });
                [['Quick Tree', data.newickQuick, 'quick'], ['Thorough Tree', data.newickThorough, 'thorough']].forEach(([label, nwk, key]) => {
                    // Alan 12/16/26 - Sandboxed viewers refuse downloads, so 'copy' mode offers
                    // the Newick through the clipboard, with a text box when that is refused too.
                    if (opts.downloads === 'copy') {
                        const btn = h('button', { type: 'button' }, `Copy ${label}`);
                        btn.addEventListener('click', () => {
                            const done = () => { btn.textContent = `Copied ${label}`; };
                            const fallback = () => {
                                const box = h('textarea', { readonly: true, rows: 4, 'aria-label': `${label} Newick` });
                                box.style.width = '100%';
                                box.value = nwk;
                                row.after(box);
                                box.select();
                            };
                            try {
                                navigator.clipboard.writeText(nwk).then(done, fallback);
                            } catch (err) {
                                fallback();
                            }
                        });
                        row.append(btn);
                        return;
                    }
                    const a = h('a', { download: `${data.job || data.genus}_${key}.newick`, class: 'tcd-dl' }, label);
                    a.href = URL.createObjectURL(new Blob([nwk + '\n'], { type: 'text/plain' }));
                    downloadUrls.push(a.href);
                    row.append(a);
                });
                sec4.append(row);
                sec4.append(h('p', { class: 'tcd-note' }, 'Full labels, rooted as drawn, zero-length branches collapsed.'));
                side.append(sec4);
            }
        }

        pick.addEventListener('change', () => { stopPlay(); focus = null; t = 0; build(Number(pick.value)); });
        btnQuick.addEventListener('click', () => { stopPlay(); animateTo(0); });
        btnThorough.addEventListener('click', () => { stopPlay(); animateTo(1); });
        btnPlay.addEventListener('click', () => (playing ? stopPlay() : startPlay()));
        slider.addEventListener('input', () => { stopPlay(); if (anim) cancelAnimationFrame(anim); t = Number(slider.value) / 1000; draw(); });
        hl.addEventListener('change', () => root.classList.toggle('no-highlight', !hl.checked));
        supToggle.addEventListener('change', draw);
        blToggle.addEventListener('change', () => { const keep = t; build(Number(pick.value)); t = keep; draw(); });

        let lastWidth = 0;
        if (window.ResizeObserver) {
            new ResizeObserver(() => {
                const w = scroll.clientWidth;
                if (current && Math.abs(w - lastWidth) > 24) { lastWidth = w; const keep = t; build(Number(pick.value)); t = keep; draw(); }
            }).observe(scroll);
        }

        build(0);
        lastWidth = scroll.clientWidth;
        if (opts.autoplay && !reduceMotion && window.IntersectionObserver) {
            const io = new IntersectionObserver((entries) => {
                if (entries.some((en) => en.isIntersecting)) { io.disconnect(); startPlay(); }
            }, { threshold: 0.35 });
            io.observe(root);
        }
    }

    window.TreeCompareDemo = { mount };
})();
