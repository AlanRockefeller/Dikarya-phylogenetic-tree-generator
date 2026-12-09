// Alan 12/8/26 - New: interactive dark-field mycelium simulation for the 404 page.
/* Dikarya 404 page (templates/errors/error.html, kind == 'not_found').

   A procedural simulation of a clamp-forming basidiomycete seen under
   dark-field illumination, with a fluorescence overlay for nuclei and the
   tip-growth machinery. Nothing here is decorative keyframing: every hypha is
   a polyline that only ever grows at its tip.

   Model, in the order things happen:
     * Spores germinate into monokaryotic germ tubes, one nucleus each, of the
       mating type the visitor chose (A1B1 green, A2B2 magenta).
     * Tip growth: the Spitzenkörper leads; heading is a persistent random walk,
       leading hyphae steer outward from their colony and away from their own
       hyphae (negative autotropism). Old wall never moves.
     * Septation: in a monokaryon the apical nucleus divides once the apical
       cell is long enough, and a septum closes between the daughters, behind
       the advancing tip. Lateral branches arise just behind septa.
     * Anastomosis: a tip that touches another hypha fuses with it. Some
       branches are fusion-competent and home in on neighbours first.
     * Dikaryotization: when hyphae carrying different mating types fuse,
       nuclei migrate through the recipient network (passing branch points and
       earlier fusions) and every growing tip they reach becomes dikaryotic. A
       dikaryon fusing with a monokaryon donates a nucleus too (Buller).
     * Clamp connections, after the live imaging of Coprinopsis cinerea in
       Sci. Rep. 13:10132 (2023), Fig. 6: the conjugate nuclei pair up, Cla4
       marks the wall between them, a clamp cell protrudes and grows BACKWARD
       with its own tip apparatus, the leading nucleus enters it, both nuclei
       divide, the main-hypha anterior daughter overtakes the one returning from
       the clamp (so the pair's order is exchanged in the new apical cell),
       septin-actin rings contract into two septa, a subapical peg forms, and
       the clamp fuses with it to release the trapped nucleus. Branches then
       arise behind the clamp.

   World units are CSS pixels of the field (1 unit ~ 2 um). The finished wall is
   baked incrementally into two offscreen layers, all walls under all lumens,
   so branches, fusions and clamps open into each other without seams; only
   what changes (tips, nuclei, forming clamps and septa, migrating nuclei) is
   drawn each frame. The inset re-renders the same world as vectors at x6. */
(function () {
    'use strict';

    var stage = document.getElementById('myco-stage');
    var field = document.getElementById('myco-field');
    var loupe = document.getElementById('myco-loupe');
    if (!stage || !field || !loupe || !field.getContext) return;
    var fctx = field.getContext('2d');
    var lctx = loupe.getContext('2d');
    if (!fctx || !lctx) return;

    // ---- constants ----------------------------------------------------------
    var STEP = 2;                       // world units between stored axis points
    var GRID = 10;                      // spatial hash cell size
    var W_MONO = 2.5, W_DK = 2.9;       // hyphal diameters (~5 and ~6 um)
    var V_LEAD = 13, V_BRANCH = 9.5, DK_SPEEDUP = 1.12;
    var MIGRATION_SPEED = 55;           // nuclear migration outruns tip growth
    var MAX_TIPS = 160, MAX_POINTS = 60000;
    var LOUPE_ZOOM = 6;
    var MIN_PER_SECOND = 6;             // simulated minutes per real second
    var QUIET_RESET_SECONDS = 30;
    var TYPE_NAMES = ['A1B1', 'A2B2'];
    var TYPE_RGB = [[92, 255, 160], [255, 84, 205]];
    var COL = {
        bloomMono: 'rgba(120,170,255,0.07)',
        bloomDk: 'rgba(255,200,120,0.08)',
        edgeMono: '#d4e3fa',
        edgeDk: '#f5dfb8',
        fill: '#0f161a',
        spore: '#1b140e'
    };
    var PHASES = [
        ['approach', 1.0], ['protrude', 1.7], ['enter', 0.9], ['mitosis', 1.3],
        ['segregate', 1.1], ['septa', 1.5], ['peg', 0.7], ['fuse', 0.6], ['release', 1.0]
    ];
    var PHASE_TEXT = {
        approach: 'Conjugate nuclei pair up; Cla4 marks the wall between them',
        protrude: 'Clamp cell protrudes and grows backward from its own tip',
        enter: 'The leading nucleus enters the clamp cell',
        mitosis: 'Conjugate nuclear division: one in the clamp, one in the hypha',
        segregate: 'The sister nucleus overtakes the one returning from the clamp',
        septa: 'Septin-actin rings contract into two septa',
        peg: 'A subapical peg grows to meet the clamp tip',
        fuse: 'Clamp fuses with the peg',
        release: 'Trapped nucleus released: the subapical cell is dikaryotic'
    };

    var reduceMotion = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);

    // ---- small helpers ------------------------------------------------------
    function rand(a, b) { return a + Math.random() * (b - a); }
    function angleDiff(a, b) { return Math.atan2(Math.sin(a - b), Math.cos(a - b)); }
    function clampAbs(v, m) { return v > m ? m : (v < -m ? -m : v); }
    function ease(f) { return f < 0.5 ? 2 * f * f : 1 - Math.pow(-2 * f + 2, 2) / 2; }

    // ---- state --------------------------------------------------------------
    var S;
    var view = { w: 0, h: 0, dpr: 1 };
    var layers = null;
    var ui = { type: 0, paused: reduceMotion, speed: 1, fluor: true, interactedAt: 0 };
    var track = { id: -1, user: false, cx: 0, cy: 0, pickAt: 0 };
    var curDt = 0;

    function freshState() {
        S = {
            hyphae: [], colonies: [], spores: [], migrants: [], flashes: [], septa: [],
            grid: new Map(), points: 0, time: 0, alive: 0, quiet: 0, seen: {},
            stats: { septa: 0, fusions: 0, clamps: 0, dikaryons: 0 }
        };
        track.id = -1;
        track.user = false;
    }

    // ---- spatial hash -------------------------------------------------------
    function gkey(cx, cy) { return (cx + 4096) * 8192 + (cy + 4096); }

    function gridAdd(h, i) {
        var k = gkey(Math.floor(h.xs[i] / GRID), Math.floor(h.ys[i] / GRID));
        var cell = S.grid.get(k);
        if (!cell) { cell = []; S.grid.set(k, cell); }
        cell.push(h.id, i);
    }

    function near(x, y, r, fn) {
        var x0 = Math.floor((x - r) / GRID), x1 = Math.floor((x + r) / GRID);
        var y0 = Math.floor((y - r) / GRID), y1 = Math.floor((y + r) / GRID);
        var r2 = r * r;
        for (var cx = x0; cx <= x1; cx++) {
            for (var cy = y0; cy <= y1; cy++) {
                var cell = S.grid.get(gkey(cx, cy));
                if (!cell) continue;
                for (var j = 0; j < cell.length; j += 2) {
                    var h = S.hyphae[cell[j]], i = cell[j + 1];
                    var dx = h.xs[i] - x, dy = h.ys[i] - y, d2 = dx * dx + dy * dy;
                    if (d2 <= r2) fn(h, i, d2);
                }
            }
        }
    }

    // ---- geometry along a hypha ---------------------------------------------
    // Point and unit tangent at arc length s (0 = base, h.len = the live tip).
    function pointAt(h, s) {
        var n = h.xs.length - 1, last = h.cum[n];
        var ax, ay, bx, by, f;
        if (s >= last) {
            if (h.len - last < 0.05) {
                if (n === 0) return { x: h.hx, y: h.hy, tx: Math.cos(h.angle), ty: Math.sin(h.angle) };
                ax = h.xs[n - 1]; ay = h.ys[n - 1]; bx = h.xs[n]; by = h.ys[n]; f = 1;
            } else {
                ax = h.xs[n]; ay = h.ys[n]; bx = h.hx; by = h.hy;
                f = Math.min(1, (s - last) / (h.len - last));
            }
        } else {
            if (s < 0) s = 0;
            var lo = 0, hi = n;
            while (hi - lo > 1) {
                var mid = (lo + hi) >> 1;
                if (h.cum[mid] <= s) lo = mid; else hi = mid;
            }
            ax = h.xs[lo]; ay = h.ys[lo]; bx = h.xs[hi]; by = h.ys[hi];
            f = (s - h.cum[lo]) / ((h.cum[hi] - h.cum[lo]) || 1);
        }
        var dx = bx - ax, dy = by - ay, d = Math.sqrt(dx * dx + dy * dy) || 1;
        return { x: ax + dx * f, y: ay + dy * f, tx: dx / d, ty: dy / d };
    }

    function mainAt(h, s, lat) {
        var p = pointAt(h, s);
        return { x: p.x - p.ty * lat, y: p.y + p.tx * lat };
    }

    function tipPoint(h, off) { return pointAt(h, h.len - off); }

    // Clamp geometry lives in a frame fixed at the clamp site: u runs toward
    // the apex, v away from the hypha axis on the clamp's side.
    function local(cl, u, v) {
        return { x: cl.ox + cl.tx * u + cl.nx * v, y: cl.oy + cl.ty * u + cl.ny * v };
    }

    function hookUV(cl, f) {
        var W = cl.W, Lc = cl.Lc, g = 1 - f;
        var a = g * g * g, b = 3 * g * g * f, c = 3 * g * f * f, d = f * f * f;
        return {
            u: a * 0.6 + b * (-0.1 * W) + c * (-Lc + 0.2 * W) + d * (-Lc),
            v: a * 0.3 * W + b * 1.15 * W + c * 1.35 * W + d * 0.38 * W
        };
    }

    function hookAt(cl, f) { var p = hookUV(cl, f); return local(cl, p.u, p.v); }

    function hookPts(cl, upTo) {
        var pts = [], n = Math.max(2, Math.ceil(upTo * 18));
        for (var k = 0; k <= n; k++) pts.push(hookAt(cl, upTo * k / n));
        return pts;
    }

    // ---- nuclei -------------------------------------------------------------
    function nucleus(type, x, y) { return { type: type, x: x, y: y, div: 0, ang: 0 }; }

    function aim(n, p, k) {
        if (!n || !p) return;
        var f = Math.min(1, k * curDt);
        n.x += (p.x - n.x) * f;
        n.y += (p.y - n.y) * f;
    }

    function followTip(h) {
        for (var k = 0; k < h.tipNuc.length; k++) aim(h.tipNuc[k], tipPoint(h, 9 + 6 * k), k ? 2.2 : 2.8);
    }

    // ---- creation -----------------------------------------------------------
    function addHypha(colony, x, y, angle, o) {
        var dk = !!o.dk;
        var h = {
            id: S.hyphae.length, colony: colony, mt: colony.mt,
            xs: [x], ys: [y], cum: [0], hx: x, hy: y, len: 0,
            angle: angle, dir0: angle, speed: o.speed || 2, vmax: o.vmax, alive: true,
            order: o.order || 0, parent: o.parent == null ? -1 : o.parent, parentPos: o.parentPos || 0,
            W: dk ? W_DK : W_MONO, dk: dk, homing: !!o.homing,
            junctions: [], septa: [], clamps: [], nuclei: [], invaded: [false, false],
            tipNuc: [], cyc: null, mdiv: null, pending: [],
            homeTime: 0, cellStart: 0, cellLen: dk ? rand(30, 40) : rand(34, 50), turnBias: rand(-0.05, 0.05)
        };
        S.hyphae.push(h);
        gridAdd(h, 0);
        S.points++;
        return h;
    }

    function addSpore(x, y, mt) {
        if (S.spores.length >= 24) {
            note('This slide has enough spores. Start a new slide to inoculate again.');
            return false;
        }
        var colony = { id: S.colonies.length, mt: mt, x: x, y: y };
        S.colonies.push(colony);
        S.spores.push({ x: x, y: y, colony: colony, t: 0, germ: false, rot: rand(0, Math.PI) });
        S.quiet = 0;
        return true;
    }

    function germinate(sp) {
        sp.germ = true;
        var tubes = Math.random() < 0.65 ? 2 : 1;
        var a0 = rand(0, Math.PI * 2);
        for (var k = 0; k < tubes; k++) {
            var a = a0 + k * Math.PI + rand(-0.5, 0.5);
            var x = sp.x + Math.cos(a) * 2.6, y = sp.y + Math.sin(a) * 2.2;
            var h = addHypha(sp.colony, x, y, a, { order: 0, vmax: V_LEAD * rand(0.9, 1.1), speed: 1.2 });
            h.tipNuc.push(nucleus(sp.colony.mt, sp.x, sp.y));
        }
        note('An ' + TYPE_NAMES[sp.colony.mt] + ' spore germinates: a monokaryotic germ tube grows from its tip.', 'germ');
    }

    function scheduleBranch(h, pos, delay) { h.pending.push({ pos: pos, at: S.time + delay }); }

    function spawnBranch(h, pos) {
        if (S.alive >= MAX_TIPS || S.points > MAX_POINTS * 0.9 || h.order >= 5 || pos < 4) return;
        var p = pointAt(h, pos);
        var crowd = 0;
        near(p.x, p.y, 9, function (o) { if (o !== h) crowd++; });
        if (crowd > 4) return;
        var side = Math.random() < 0.5 ? -1 : 1;
        var angle = Math.atan2(p.ty, p.tx) + side * rand(0.7, 1.15);
        var dk = h.dk || h.invaded[1 - h.mt];
        var order = h.order + 1;
        var c = addHypha(h.colony, p.x, p.y, angle, {
            parent: h.id, parentPos: pos, order: order, dk: dk, speed: 0.4,
            vmax: V_BRANCH * rand(0.85, 1.08) * Math.pow(0.92, order - 1),
            homing: Math.random() < 0.38
        });
        h.junctions.push({ pos: pos, other: c.id, otherPos: 0 });
        c.junctions.push({ pos: 0, other: h.id, otherPos: pos });
        c.tipNuc.push(nucleus(h.mt, p.x, p.y));
        if (dk) c.tipNuc.push(nucleus(1 - h.mt, p.x, p.y));
    }

    // ---- growth -------------------------------------------------------------
    function appendPoint(h) {
        var n = h.xs.length;
        h.xs.push(h.hx);
        h.ys.push(h.hy);
        h.cum.push(h.len);
        gridAdd(h, n);
        S.points++;
        bakeSegment(h, n - 1, n);
    }

    function endTip(h) {
        var n = h.xs.length - 1;
        if (Math.abs(h.hx - h.xs[n]) + Math.abs(h.hy - h.ys[n]) > 0.05) appendPoint(h);
        h.alive = false;
    }

    function sense(h) {
        var res = { contact: null, idx: -1, homeAngle: null, rep: 0, repAngle: 0 };
        var cd2 = 1e9, hd2 = 1e9, hdx = 0, hdy = 0, rx = 0, ry = 0;
        var parent = h.parent >= 0 ? S.hyphae[h.parent] : null;
        var grand = parent && parent.parent;
        var fx = Math.cos(h.angle), fy = Math.sin(h.angle);
        var canHome = h.homeTime < 3;
        near(h.hx, h.hy, 18, function (o, i, d2) {
            if (o === h) {
                // a hypha avoids its own older wall rather than crossing it
                if (o.cum[i] < h.len - 20) { var w0 = 1 / (d2 + 6); rx -= (o.xs[i] - h.hx) * w0; ry -= (o.ys[i] - h.hy) * w0; }
                return;
            }
            if (o === parent && Math.abs(o.cum[i] - h.parentPos) < 14) return;
            if (o.parent === h.id && o.cum[i] < 14) return;
            var dx = o.xs[i] - h.hx, dy = o.ys[i] - h.hy;
            var cr = o.W * 0.5 + h.W * 0.45;
            if (d2 < cr * cr && d2 < cd2) { cd2 = d2; res.contact = o; res.idx = i; }
            var foreign = o.colony !== h.colony;
            var lineage = o === parent || o.parent === h.id || o.id === grand;
            // only what lies within ~60 degrees of the heading attracts
            var ahead = dx * fx + dy * fy > 0.5 * Math.sqrt(d2);
            // Never home on another tip's newest wall: two tips doing that
            // chase each other in circles instead of meeting.
            var moving = o.alive && o.len - o.cum[i] < 10;
            var attract = (foreign && !h.dk) || (h.homing && !lineage && h.len > 20);
            if (canHome && attract && ahead && !moving) {
                if (d2 < hd2) { hd2 = d2; hdx = dx; hdy = dy; }
            } else if (!foreign || h.dk) {
                var w = 1 / (d2 + 6);
                rx -= dx * w;
                ry -= dy * w;
            }
        });
        if (hd2 < 1e9) res.homeAngle = Math.atan2(hdy, hdx);
        res.rep = Math.sqrt(rx * rx + ry * ry);
        if (res.rep > 0) res.repAngle = Math.atan2(ry, rx);
        return res;
    }

    function grow(h, dt) {
        if (S.points > MAX_POINTS) { endTip(h); return; }
        var vmax = h.vmax * (h.dk ? DK_SPEEDUP : 1);
        h.speed += (vmax - h.speed) * Math.min(1, dt * 0.7);
        var turn = (Math.random() - 0.5) * 1.1 * Math.sqrt(dt) + h.turnBias * dt;
        // Directional persistence: a tip keeps returning toward the heading it
        // was born with, so hyphae stay long and fairly straight, as on agar.
        turn += angleDiff(h.dir0, h.angle) * 0.3 * dt;
        if (h.order === 0) {
            var out = Math.atan2(h.hy - h.colony.y, h.hx - h.colony.x);
            turn += angleDiff(out, h.angle) * 0.35 * dt;
        }
        if (h.len > 10) {
            var s = sense(h);
            if (s.contact) { fuse(h, s.contact, s.idx); return; }
            // Both steering terms are bounded: an unbounded pull made tips
            // orbit a target they had just missed.
            if (s.homeAngle !== null) {
                h.homeTime += dt;   // give up after ~3 s that did not end in a fusion
                turn += clampAbs(angleDiff(s.homeAngle, h.angle), 0.8) * 1.4 * dt;
            } else if (s.rep > 0) {
                turn += clampAbs(angleDiff(s.repAngle, h.angle), 0.6) * Math.min(1, s.rep * 3) * 0.9 * dt;
            }
        }
        h.angle += turn;
        var d = h.speed * dt;
        h.hx += Math.cos(h.angle) * d;
        h.hy += Math.sin(h.angle) * d;
        h.len += d;
        var n = h.xs.length - 1;
        var dx = h.hx - h.xs[n], dy = h.hy - h.ys[n];
        if (dx * dx + dy * dy >= STEP * STEP) appendPoint(h);
        if (h.hx < 3 || h.hy < 3 || h.hx > view.w - 3 || h.hy > view.h - 3) endTip(h);
    }

    // ---- anastomosis and nuclear migration ----------------------------------
    function fuse(h, o, i) {
        var cx = o.xs[i], cy = o.ys[i], n = h.xs.length - 1;
        h.hx = cx;
        h.hy = cy;
        h.len = h.cum[n] + Math.sqrt((cx - h.xs[n]) * (cx - h.xs[n]) + (cy - h.ys[n]) * (cy - h.ys[n]));
        appendPoint(h);
        h.alive = false;
        var pos = o.cum[i];
        h.junctions.push({ pos: h.len, other: o.id, otherPos: pos });
        o.junctions.push({ pos: pos, other: h.id, otherPos: h.len });
        if (o.alive && i >= o.xs.length - 2) endTip(o);  // tip-to-tip
        S.stats.fusions++;
        var buller = (h.dk && !o.dk) || (o.dk && !h.dk);
        var mated = exchangeNuclei(h, h.len, o, pos);
        S.flashes.push({ x: cx, y: cy, t: 0, mate: mated });
        if (mated && buller) {
            note('A dikaryon fused with a monokaryon and donated a nucleus: the Buller phenomenon.', 'buller');
        } else if (mated) {
            note('Compatible monokaryons fused. Nuclei now migrate through the partner’s mycelium.', 'mate');
        } else if (h.colony === o.colony) {
            note('Anastomosis: two hyphae of one colony fuse, joining the network.', 'self');
        } else if (!h.dk && !o.dk && h.mt === o.mt) {
            note('Two colonies of the same mating type fused: no nuclear exchange, no dikaryon.', 'same');
        } else {
            note('Anastomosis between colonies joins their networks.', 'cross');
        }
    }

    function typesOf(h) { return h.dk ? [0, 1] : [h.mt]; }

    function exchangeNuclei(a, apos, b, bpos) {
        var mated = false;
        typesOf(a).forEach(function (T) {
            if (T !== b.mt && !b.invaded[T]) { if (!b.dk) mated = true; invade(b, bpos, T); }
        });
        typesOf(b).forEach(function (T) {
            if (T !== a.mt && !a.invaded[T]) { if (!a.dk) mated = true; invade(a, apos, T); }
        });
        return mated;
    }

    function invade(h, pos, T) {
        if (h.mt === T || h.invaded[T]) return;
        h.invaded[T] = true;
        S.migrants.push({ h: h.id, pos: pos, dir: 1, type: T }, { h: h.id, pos: pos, dir: -1, type: T });
    }

    function moveMigrants(dt) {
        var list = S.migrants;
        S.migrants = [];
        for (var k = 0; k < list.length; k++) {
            var m = list[k], h = S.hyphae[m.h];
            var from = m.pos;
            m.pos += m.dir * MIGRATION_SPEED * dt;
            var lo = Math.min(from, m.pos), hi = Math.max(from, m.pos);
            for (var j = 0; j < h.junctions.length; j++) {
                var J = h.junctions[j];
                if (J.pos > lo && J.pos <= hi) invade(S.hyphae[J.other], J.otherPos, m.type);
            }
            if (m.dir > 0 && m.pos >= h.len) {
                if (h.alive && !h.dk) dikaryotize(h, m.type);
                continue;
            }
            if (m.dir < 0 && m.pos <= 0) continue;
            S.migrants.push(m);
        }
    }

    function dikaryotize(h, T) {
        h.dk = true;
        h.invaded[T] = true;
        h.mdiv = null;
        if (!h.tipNuc.length) { var q = tipPoint(h, 9); h.tipNuc.push(nucleus(h.mt, q.x, q.y)); }
        h.tipNuc.length = 1;
        h.tipNuc[0].div = 0;
        var p = tipPoint(h, 16);
        h.tipNuc.push(nucleus(T, p.x, p.y));
        h.cellStart = h.len - 6;
        h.cellLen = rand(24, 34);
        S.stats.dikaryons++;
        note('Dikaryon established: this tip now carries one nucleus of each mating type.', 'dk');
        if (!track.user) { var cur = S.hyphae[track.id]; if (!cur || !cur.dk) track.id = h.id; }
    }

    // ---- monokaryon: division and simple septa ------------------------------
    function addSeptum(h, s) {
        var p = pointAt(h, s);
        var sp = { x: p.x, y: p.y, nx: -p.ty, ny: p.tx, W: h.W, prog: 0, dk: h.dk };
        h.septa.push(sp);
        S.septa.push(sp);
        S.stats.septa++;
    }

    function monoUpdate(h) {
        var N = h.tipNuc[0];
        if (!N) return;
        if (h.mdiv) {
            h.mdiv.t += curDt;
            var f = Math.min(1, h.mdiv.t / 1.0);
            N.div = f;
            N.ang = h.mdiv.ang;
            aim(N, h.mdiv, 3);
            if (f >= 1) {
                var s = h.mdiv.s;
                var back = pointAt(h, s - 2.4), fwd = pointAt(h, s + 2.4);
                h.nuclei.push({ type: N.type, x: back.x, y: back.y });
                N.div = 0;
                N.x = fwd.x;
                N.y = fwd.y;
                addSeptum(h, s);
                h.cellStart = s;
                h.cellLen = rand(34, 52);
                if (Math.random() < 0.62) scheduleBranch(h, s - rand(2.5, 5), rand(0.8, 2.6));
                h.mdiv = null;
            }
            return;
        }
        followTip(h);
        if (h.alive && h.len - h.cellStart > h.cellLen && h.len > 18) {
            var at = h.len - 10, q = pointAt(h, at);
            h.mdiv = { t: 0, s: at, x: q.x, y: q.y, ang: Math.atan2(q.ty, q.tx) };
        }
    }

    // ---- dikaryon: the clamp cycle ------------------------------------------
    function startClamp(h) {
        var site = h.len - 13, p = pointAt(h, site);
        var side = Math.random() < 0.5 ? -1 : 1;
        var W = h.W;
        var cl = {
            h: h.id, site: site, W: W, Lc: 3.3 * W, ox: p.x, oy: p.y, tx: p.tx, ty: p.ty,
            nx: -p.ty * side, ny: p.tx * side,
            hook: 0, peg: 0, ring: 0, cla4: 0, cla4b: 0, phase: 'approach', done: false
        };
        h.cyc = { phase: 0, t: 0, cl: cl, L: h.tipNuc[0], F: h.tipNuc[1] };
    }

    function holdDaughters(h, c) {
        var cl = c.cl;
        aim(c.Lp, hookAt(cl, 0.64), 2.4);
        aim(c.Fp, mainAt(h, cl.site - 0.68 * cl.Lc, -0.12 * cl.W), 2);
        followTip(h);
    }

    function stepClamp(h, c, name, f) {
        var cl = c.cl, s = cl.site, W = cl.W, Lc = cl.Lc;
        cl.phase = name;
        switch (name) {
        case 'approach':
            aim(c.L, mainAt(h, s + 3.0, 0), 2.2);
            aim(c.F, mainAt(h, s - 3.0, 0), 2.2);
            cl.cla4 = f;
            break;
        case 'protrude':
            cl.hook = 0.78 * ease(f);
            aim(c.L, mainAt(h, s + 2.4, -0.1 * W), 2.2);
            aim(c.F, mainAt(h, s - 2.8, 0), 2.2);
            break;
        case 'enter':
            aim(c.L, hookAt(cl, 0.42), 2.6);
            aim(c.F, mainAt(h, s - 1.6, 0), 2);
            break;
        case 'mitosis':
            c.L.div = c.F.div = f;
            var a = hookAt(cl, 0.36), b = hookAt(cl, 0.5);
            c.L.ang = Math.atan2(b.y - a.y, b.x - a.x);
            c.F.ang = Math.atan2(cl.ty, cl.tx);
            aim(c.L, hookAt(cl, 0.42), 2);
            aim(c.F, mainAt(h, s - 1.6, 0), 2);
            cl.cla4 = 1 - f;
            break;
        case 'segregate':
            aim(c.Lp, hookAt(cl, 0.64), 2.4);
            aim(c.La, f < 0.45 ? mainAt(h, s + 1.4, 0.12 * W) : tipPoint(h, 15), f < 0.45 ? 3 : 1.5);
            aim(c.Fa, tipPoint(h, 9), 3.4);
            aim(c.Fp, mainAt(h, s - 0.68 * Lc, -0.12 * W), 2);
            break;
        case 'septa':
            cl.cla4b = f < 0.35 ? Math.sin(f / 0.35 * Math.PI) : 0;
            cl.ring = f < 0.2 ? 0 : (f - 0.2) / 0.8;
            holdDaughters(h, c);
            break;
        case 'peg':
            cl.peg = f;
            holdDaughters(h, c);
            break;
        case 'fuse':
            cl.hook = 0.78 + 0.22 * ease(f);
            holdDaughters(h, c);
            break;
        case 'release':
            aim(c.Lp, f < 0.5 ? hookAt(cl, 0.96) : mainAt(h, s - Lc - 1.8, -0.1 * W), 2.8);
            aim(c.Fp, mainAt(h, s - 0.68 * Lc, -0.12 * W), 2);
            followTip(h);
            break;
        }
    }

    function finishPhase(h, c, name) {
        var cl = c.cl;
        if (name === 'mitosis') {
            var ca = Math.cos(c.L.ang) * 0.9, sa = Math.sin(c.L.ang) * 0.9;
            var cf = Math.cos(c.F.ang) * 0.9, sf = Math.sin(c.F.ang) * 0.9;
            c.La = nucleus(c.L.type, c.L.x - ca, c.L.y - sa);   // toward the clamp neck
            c.Lp = nucleus(c.L.type, c.L.x + ca, c.L.y + sa);   // deeper in the clamp
            c.Fa = nucleus(c.F.type, c.F.x + cf, c.F.y + sf);
            c.Fp = nucleus(c.F.type, c.F.x - cf, c.F.y - sf);
            h.tipNuc = [c.Fa, c.La];   // order exchanged in the new apical cell
        } else if (name === 'septa') {
            S.stats.septa += 2;
        } else if (name === 'fuse') {
            var p = local(cl, -cl.Lc, 0.6 * cl.W);
            S.flashes.push({ x: p.x, y: p.y, t: 0, mate: true, small: true });
        }
    }

    function finishClamp(h, c) {
        var cl = c.cl;
        cl.done = true;
        cl.hook = 1; cl.peg = 1; cl.ring = 1; cl.cla4 = 0; cl.cla4b = 0;
        h.clamps.push(cl);
        h.nuclei.push({ type: c.Fp.type, x: c.Fp.x, y: c.Fp.y }, { type: c.Lp.type, x: c.Lp.x, y: c.Lp.y });
        bakeClamp(cl);
        S.stats.clamps++;
        h.cyc = null;
        h.cellStart = cl.site - 0.42 * cl.Lc;
        h.cellLen = rand(44, 62);
        if (Math.random() < 0.5) scheduleBranch(h, cl.site - cl.Lc - rand(2, 4), rand(0.6, 2));
        note('Clamp connection complete: the released nucleus makes the subapical cell dikaryotic.', 'clamp');
    }

    function dkUpdate(h, dt) {
        var c = h.cyc;
        if (!c) {
            followTip(h);
            if (h.alive && h.tipNuc.length >= 2 && h.len > 26 && h.len - h.cellStart > h.cellLen) startClamp(h);
            return;
        }
        c.t += dt;
        var ph = PHASES[c.phase];
        var f = Math.min(1, c.t / ph[1]);
        stepClamp(h, c, ph[0], f);
        if (f >= 1) {
            finishPhase(h, c, ph[0]);
            c.phase++;
            c.t = 0;
            if (c.phase >= PHASES.length) finishClamp(h, c);
        }
    }

    // ---- simulation step ----------------------------------------------------
    function step(dt) {
        curDt = dt;
        S.time += dt;
        var k;
        for (k = 0; k < S.spores.length; k++) {
            var sp = S.spores[k];
            sp.t += dt;
            if (!sp.germ && sp.t > 0.8) germinate(sp);
        }
        var alive = 0, busy = false;
        for (k = 0; k < S.hyphae.length; k++) {
            var h = S.hyphae[k];
            if (h.pending.length) {
                for (var j = h.pending.length - 1; j >= 0; j--) {
                    if (S.time >= h.pending[j].at) { var b = h.pending.splice(j, 1)[0]; spawnBranch(h, b.pos); }
                }
                busy = true;
            }
            if (h.alive) { grow(h, dt); alive++; }
            if (h.dk) { dkUpdate(h, dt); if (h.cyc) busy = true; }
            else if (h.alive || h.mdiv) monoUpdate(h);
        }
        S.alive = alive;
        moveMigrants(dt);
        for (k = S.septa.length - 1; k >= 0; k--) {
            var sp2 = S.septa[k];
            sp2.prog += dt / 1.3;
            if (sp2.prog >= 1) { sp2.prog = 1; bakeSeptum(sp2); S.septa.splice(k, 1); }
        }
        for (k = S.flashes.length - 1; k >= 0; k--) {
            S.flashes[k].t += dt;
            if (S.flashes[k].t > 1.8) S.flashes.splice(k, 1);
        }
        var pending = S.spores.some(function (sp3) { return !sp3.germ; });
        if (!alive && !busy && !pending && !S.migrants.length && !S.septa.length) S.quiet += dt; else S.quiet = 0;
    }

    // ---- drawing primitives -------------------------------------------------
    // pass 0: bloom, 1: wall (bright under dark field), 2: lumen.
    function tubeStyle(ctx, pass, W, px, dk) {
        var wall = Math.max(0.24, 0.85 * px);
        if (pass === 0) {
            ctx.strokeStyle = dk ? COL.bloomDk : COL.bloomMono;
            ctx.lineWidth = W + 1.5 + 4 * px;
        } else if (pass === 1) {
            ctx.strokeStyle = dk ? COL.edgeDk : COL.edgeMono;
            ctx.lineWidth = W + wall;
        } else {
            ctx.strokeStyle = COL.fill;
            ctx.lineWidth = Math.max(0.3, W - wall);
        }
    }

    function strokePts(ctx, pts) {
        ctx.beginPath();
        ctx.moveTo(pts[0].x, pts[0].y);
        for (var k = 1; k < pts.length; k++) ctx.lineTo(pts[k].x, pts[k].y);
        ctx.stroke();
    }

    function strokeLine(ctx, a, b) {
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(b.x, b.y);
        ctx.stroke();
    }

    function clampTubes(ctx, cl, pass, px) {
        if (cl.hook > 0.02) {
            tubeStyle(ctx, pass, cl.W * 0.56, px, true);
            strokePts(ctx, hookPts(cl, cl.hook));
        }
        if (cl.peg > 0) {
            tubeStyle(ctx, pass, cl.W * 0.48, px, true);
            strokeLine(ctx, local(cl, -cl.Lc, 0.2 * cl.W), local(cl, -cl.Lc, (0.45 + 0.3 * cl.peg) * cl.W));
        }
    }

    // A septum closes like a diaphragm: from both walls toward the middle.
    function septumStroke(ctx, a, b, prog, px, dk) {
        if (prog <= 0) return;
        var mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2, f = Math.min(1, prog);
        ctx.strokeStyle = dk ? COL.edgeDk : COL.edgeMono;
        ctx.lineWidth = Math.max(0.3, 0.75 * px);
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(a.x + (mx - a.x) * f, a.y + (my - a.y) * f);
        ctx.moveTo(b.x, b.y);
        ctx.lineTo(b.x + (mx - b.x) * f, b.y + (my - b.y) * f);
        ctx.stroke();
    }

    function septumEnds(sp) {
        var r = sp.W / 2;
        return [{ x: sp.x + sp.nx * r, y: sp.y + sp.ny * r }, { x: sp.x - sp.nx * r, y: sp.y - sp.ny * r }];
    }

    function clampSeptaEnds(cl) {
        var u = -0.42 * cl.Lc, r = cl.W / 2;
        var main = [local(cl, u, -r), local(cl, u, r)];
        var p = hookAt(cl, 0.16), q = hookAt(cl, 0.2);
        var dx = q.x - p.x, dy = q.y - p.y, d = Math.sqrt(dx * dx + dy * dy) || 1;
        var rc = cl.W * 0.28;
        var neck = [{ x: p.x - dy / d * rc, y: p.y + dx / d * rc }, { x: p.x + dy / d * rc, y: p.y - dx / d * rc }];
        return [main, neck];
    }

    function clampSepta(ctx, cl, px) {
        if (cl.ring <= 0) return;
        var e = clampSeptaEnds(cl);
        septumStroke(ctx, e[0][0], e[0][1], cl.ring, px, true);
        septumStroke(ctx, e[1][0], e[1][1], cl.ring, px, true);
    }

    // ---- baking into the static layers --------------------------------------
    function makeLayer() {
        var c = document.createElement('canvas');
        c.width = Math.max(1, Math.round(view.w * view.dpr));
        c.height = Math.max(1, Math.round(view.h * view.dpr));
        var x = c.getContext('2d');
        x.setTransform(view.dpr, 0, 0, view.dpr, 0, 0);
        x.lineCap = 'round';
        x.lineJoin = 'round';
        return { c: c, x: x };
    }

    function bakeSegment(h, a, b) {
        if (!layers) return;
        var E = layers.edge.x, F = layers.fill.x;
        var p = { x: h.xs[a], y: h.ys[a] }, q = { x: h.xs[b], y: h.ys[b] };
        E.lineCap = 'butt';
        tubeStyle(E, 0, h.W, 1, h.dk); strokeLine(E, p, q);
        E.lineCap = 'round';
        tubeStyle(E, 1, h.W, 1, h.dk); strokeLine(E, p, q);
        tubeStyle(F, 2, h.W, 1, h.dk); strokeLine(F, p, q);
    }

    function bakeSeptum(sp) {
        if (!layers) return;
        var e = septumEnds(sp);
        septumStroke(layers.fill.x, e[0], e[1], 1, 1, sp.dk);
    }

    function bakeClamp(cl) {
        if (!layers) return;
        clampTubes(layers.edge.x, cl, 0, 1);
        clampTubes(layers.edge.x, cl, 1, 1);
        clampTubes(layers.fill.x, cl, 2, 1);
        clampSepta(layers.fill.x, cl, 1);
    }

    function hyphaPts(h, a, b, withHead) {
        var pts = [];
        for (var k = a; k <= b; k++) pts.push({ x: h.xs[k], y: h.ys[k] });
        if (withHead) pts.push({ x: h.hx, y: h.hy });
        return pts;
    }

    function bakeAll() {
        var E = layers.edge.x, F = layers.fill.x;
        S.hyphae.forEach(function (h) {
            if (h.xs.length < 2) return;
            var pts = hyphaPts(h, 0, h.xs.length - 1, false);
            tubeStyle(E, 0, h.W, 1, h.dk); strokePts(E, pts);
            tubeStyle(E, 1, h.W, 1, h.dk); strokePts(E, pts);
            tubeStyle(F, 2, h.W, 1, h.dk); strokePts(F, pts);
        });
        S.hyphae.forEach(function (h) {
            h.septa.forEach(function (sp) { if (sp.prog >= 1) bakeSeptum(sp); });
            h.clamps.forEach(bakeClamp);
        });
    }

    function paintBackground() {
        var c = layers.bg.x, w = view.w, h = view.h;
        var g = c.createRadialGradient(w * 0.5, h * 0.45, 0, w * 0.5, h * 0.5, Math.max(w, h) * 0.75);
        g.addColorStop(0, '#0a1115');
        g.addColorStop(0.6, '#05090b');
        g.addColorStop(1, '#010203');
        c.fillStyle = g;
        c.fillRect(0, 0, w, h);
        var specks = Math.round(w * h / 2600);
        for (var k = 0; k < specks; k++) {
            c.fillStyle = 'rgba(200,220,255,' + rand(0.03, 0.14).toFixed(3) + ')';
            c.beginPath();
            c.arc(rand(0, w), rand(0, h), rand(0.25, 1.1), 0, Math.PI * 2);
            c.fill();
        }
        for (k = 0; k < 7; k++) {
            c.strokeStyle = 'rgba(190,215,255,' + rand(0.025, 0.05).toFixed(3) + ')';
            c.lineWidth = rand(0.6, 1.6);
            c.beginPath();
            c.arc(rand(0, w), rand(0, h), rand(6, 20), 0, Math.PI * 2);
            c.stroke();
        }
    }

    // ---- fluorescence sprites -----------------------------------------------
    var sprites = {};
    function sprite(name, rgb, core) {
        var c = document.createElement('canvas');
        c.width = c.height = 64;
        var x = c.getContext('2d');
        var g = x.createRadialGradient(32, 32, 0, 32, 32, 32);
        var col = rgb.join(',');
        g.addColorStop(0, 'rgba(255,255,255,0.95)');
        g.addColorStop(core * 0.5, 'rgba(' + col + ',0.95)');
        g.addColorStop(core, 'rgba(' + col + ',0.55)');
        g.addColorStop(Math.min(1, core * 1.9), 'rgba(' + col + ',0.12)');
        g.addColorStop(1, 'rgba(' + col + ',0)');
        x.fillStyle = g;
        x.fillRect(0, 0, 64, 64);
        sprites[name] = c;
    }
    sprite('n0', TYPE_RGB[0], 0.32);
    sprite('n1', TYPE_RGB[1], 0.32);
    sprite('spk', [255, 236, 180], 0.28);
    sprite('gold', [255, 195, 77], 0.3);
    sprite('septin', [111, 227, 255], 0.3);
    sprite('actin', [255, 107, 90], 0.3);
    sprite('flash0', [140, 220, 255], 0.2);
    sprite('flash1', [255, 210, 120], 0.2);

    function glow(ctx, name, x, y, r, alpha) {
        if (alpha <= 0) return;
        ctx.globalAlpha = Math.min(1, alpha);
        ctx.drawImage(sprites[name], x - r * 2, y - r * 2, r * 4, r * 4);
    }

    function drawNucleus(ctx, n, px, bright) {
        var r = Math.max(0.85, 1.3 * px) * (bright || 1);
        var name = 'n' + n.type;
        if (n.div > 0) {
            var sep = n.div * r * 1.15, ca = Math.cos(n.ang) * sep, sa = Math.sin(n.ang) * sep;
            var a = 1 - 0.5 * Math.sin(Math.PI * n.div);   // nuclear envelope opens
            glow(ctx, name, n.x - ca, n.y - sa, r * 0.85, a);
            glow(ctx, name, n.x + ca, n.y + sa, r * 0.85, a);
        } else {
            glow(ctx, name, n.x, n.y, r, 1);
        }
    }

    // ---- per-frame rendering ------------------------------------------------
    function inRect(x, y, R) { return x >= R.x0 && x <= R.x1 && y >= R.y0 && y <= R.y1; }

    function drawTipApparatus(ctx, h, px, R) {
        var fx = Math.cos(h.angle), fy = Math.sin(h.angle), nx = -fy, ny = fx;
        if (R && !inRect(h.hx, h.hy, R)) return;
        glow(ctx, 'spk', h.hx - fx * 0.5, h.hy - fy * 0.5, Math.max(0.75, 1.15 * px), 0.95);
        if (px > 0.5) return;
        // At high magnification: the septin "dome with a hole" seen in section
        // as two spots ~1 um behind the apex, a fluctuating Cla4 crescent over
        // the apex, and actin patches in the subapical region (Figs. 1-2).
        var r = h.W / 2 - 0.2;
        glow(ctx, 'septin', h.hx - fx * 0.9 + nx * r, h.hy - fy * 0.9 + ny * r, 0.32, 0.9);
        glow(ctx, 'septin', h.hx - fx * 0.9 - nx * r, h.hy - fy * 0.9 - ny * r, 0.32, 0.9);
        var flick = 0.25 + 0.2 * Math.sin(S.time * 7 + h.id);
        ctx.globalAlpha = flick;
        ctx.strokeStyle = '#ffc34d';
        ctx.lineWidth = 0.35;
        ctx.beginPath();
        ctx.arc(h.hx - fx * 0.2, h.hy - fy * 0.2, h.W / 2 + 0.1, h.angle - 1.2, h.angle + 1.2);
        ctx.stroke();
        var seed = Math.floor(S.time * 3) * 7 + h.id * 13;
        for (var k = 0; k < 4; k++) {
            var u = 1.4 + ((seed * (k + 3)) % 29) / 29 * 3.2;
            var side = (seed + k) % 2 ? 1 : -1;
            glow(ctx, 'actin', h.hx - fx * u + nx * r * side * 0.9, h.hy - fy * u + ny * r * side * 0.9, 0.22,
                0.35 + 0.3 * Math.sin(S.time * 5 + k + h.id));
        }
    }

    function drawClampFluor(ctx, cl, px) {
        var W = cl.W;
        if (cl.cla4 > 0) {
            var p = cl.hook > 0.05 ? hookAt(cl, cl.hook) : local(cl, 0, 0.5 * W);
            glow(ctx, 'gold', p.x, p.y, Math.max(0.5, 1.1 * px), cl.cla4);
            if (cl.hook > 0.05) {
                // septins collect on the negatively curved base of the protrusion
                var b1 = local(cl, 0.9, 0.5 * W), b2 = local(cl, -1.6, 0.55 * W);
                glow(ctx, 'septin', b1.x, b1.y, Math.max(0.35, 0.8 * px), 0.8);
                glow(ctx, 'septin', b2.x, b2.y, Math.max(0.35, 0.8 * px), 0.8);
            }
        }
        if (cl.cla4b > 0) {
            var m = local(cl, -0.4 * cl.Lc, 0.6 * W);
            glow(ctx, 'gold', m.x, m.y, Math.max(2.2, 3 * px), cl.cla4b * 0.55);
        }
        if (cl.ring > 0 && cl.ring < 1) {
            var e = clampSeptaEnds(cl);
            for (var k = 0; k < 2; k++) {
                var a = e[k][0], b = e[k][1], mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
                var f = cl.ring;
                glow(ctx, 'septin', a.x + (mx - a.x) * f, a.y + (my - a.y) * f, Math.max(0.3, 0.7 * px), 0.9);
                glow(ctx, 'septin', b.x + (mx - b.x) * f, b.y + (my - b.y) * f, Math.max(0.3, 0.7 * px), 0.9);
            }
        }
        if (cl.phase === 'peg' || cl.phase === 'fuse') {
            var q = local(cl, -cl.Lc, (0.45 + 0.3 * cl.peg) * W);
            glow(ctx, 'gold', q.x, q.y, Math.max(0.45, 0.9 * px), 0.8);
        }
    }

    // Live clamps in the main view: wall, then the parent's lumen again (so the
    // clamp's inner wall does not show inside the hypha), then the clamp lumen.
    function drawLiveClamp(ctx, h, cl) {
        clampTubes(ctx, cl, 0, 1);
        clampTubes(ctx, cl, 1, 1);
        var pts = [];
        for (var s = cl.site - cl.Lc - 3; s <= cl.site + 3; s += 1.5) pts.push(pointAt(h, s));
        tubeStyle(ctx, 2, h.W, 1, h.dk);
        strokePts(ctx, pts);
        clampTubes(ctx, cl, 2, 1);
        clampSepta(ctx, cl, 1);
    }

    function drawFluorescence(ctx, px, R) {
        ctx.save();
        ctx.globalCompositeOperation = 'lighter';
        var k, j;
        for (k = 0; k < S.hyphae.length; k++) {
            var h = S.hyphae[k];
            if (ui.fluor) {
                for (j = 0; j < h.nuclei.length; j++) {
                    var n = h.nuclei[j];
                    if (!R || inRect(n.x, n.y, R)) drawNucleus(ctx, n, px);
                }
                for (j = 0; j < h.tipNuc.length; j++) {
                    if (!R || inRect(h.tipNuc[j].x, h.tipNuc[j].y, R)) drawNucleus(ctx, h.tipNuc[j], px);
                }
                if (h.cyc) {
                    if (h.cyc.Lp) { drawNucleus(ctx, h.cyc.Lp, px); drawNucleus(ctx, h.cyc.Fp, px); }
                    drawClampFluor(ctx, h.cyc.cl, px);
                }
            }
            if (h.alive) drawTipApparatus(ctx, h, px, R);
        }
        if (ui.fluor) {
            for (k = 0; k < S.septa.length; k++) {
                var sp = S.septa[k], e = septumEnds(sp), f = sp.prog;
                var mx = sp.x, my = sp.y;
                glow(ctx, 'septin', e[0].x + (mx - e[0].x) * f, e[0].y + (my - e[0].y) * f, Math.max(0.3, 0.7 * px), 0.85);
                glow(ctx, 'septin', e[1].x + (mx - e[1].x) * f, e[1].y + (my - e[1].y) * f, Math.max(0.3, 0.7 * px), 0.85);
            }
        }
        // Migrating nuclei are always shown: they are the story of mating.
        for (k = 0; k < S.migrants.length; k++) {
            var m = S.migrants[k], hm = S.hyphae[m.h];
            for (j = 3; j >= 0; j--) {
                var p = pointAt(hm, m.pos - m.dir * j * 1.6);
                glow(ctx, 'n' + m.type, p.x, p.y, Math.max(0.6, 1.25 * px) * (1 - j * 0.18), j ? 0.35 : 1);
            }
        }
        for (k = 0; k < S.flashes.length; k++) {
            var fl = S.flashes[k], t = fl.t / 1.8, rr = (fl.small ? 4 : 12) * (0.3 + t);
            glow(ctx, fl.mate ? 'flash1' : 'flash0', fl.x, fl.y, (fl.small ? 1.6 : 3.2) * (1 - t * 0.5), 1 - t);
            ctx.globalAlpha = (1 - t) * 0.8;
            ctx.strokeStyle = fl.mate ? '#ffd27a' : '#8cdcff';
            ctx.lineWidth = Math.max(0.3, 0.8 * px);
            ctx.beginPath();
            ctx.arc(fl.x, fl.y, rr, 0, Math.PI * 2);
            ctx.stroke();
        }
        ctx.restore();
    }

    function drawSpores(ctx, px) {
        S.spores.forEach(function (sp) {
            ctx.save();
            ctx.translate(sp.x, sp.y);
            ctx.rotate(sp.rot);
            ctx.beginPath();
            ctx.ellipse(0, 0, 3.4, 2.4, 0, 0, Math.PI * 2);
            ctx.fillStyle = COL.spore;
            ctx.fill();
            ctx.lineWidth = Math.max(0.3, 0.9 * px);
            ctx.strokeStyle = '#efe2c8';
            ctx.stroke();
            ctx.restore();
            if (ui.fluor && !sp.germ) {
                ctx.save();
                ctx.globalCompositeOperation = 'lighter';
                glow(ctx, 'n' + sp.colony.mt, sp.x, sp.y, Math.max(0.85, 1.3 * px), 1);
                ctx.restore();
            }
        });
    }

    function renderField() {
        var c = fctx;
        c.setTransform(view.dpr, 0, 0, view.dpr, 0, 0);
        c.globalAlpha = 1;
        c.globalCompositeOperation = 'source-over';
        c.drawImage(layers.bg.c, 0, 0, view.w, view.h);
        c.drawImage(layers.edge.c, 0, 0, view.w, view.h);
        c.drawImage(layers.fill.c, 0, 0, view.w, view.h);
        c.lineCap = 'round';
        c.lineJoin = 'round';
        var k, h, n;
        // the live stretch between each tip's last stored point and the apex
        for (var pass = 1; pass <= 2; pass++) {
            for (k = 0; k < S.hyphae.length; k++) {
                h = S.hyphae[k];
                if (!h.alive) continue;
                n = h.xs.length - 1;
                tubeStyle(c, pass, h.W, 1, h.dk);
                strokeLine(c, { x: h.xs[n], y: h.ys[n] }, { x: h.hx, y: h.hy });
            }
        }
        for (k = 0; k < S.hyphae.length; k++) {
            h = S.hyphae[k];
            if (h.cyc) drawLiveClamp(c, h, h.cyc.cl);
        }
        for (k = 0; k < S.septa.length; k++) {
            var e = septumEnds(S.septa[k]);
            septumStroke(c, e[0], e[1], S.septa[k].prog, 1, S.septa[k].dk);
        }
        drawSpores(c, 1);
        drawFluorescence(c, 1, null);
        // where the inset is looking
        if (track.id >= 0) {
            var rad = (loupeSize() / 2) / LOUPE_ZOOM;
            c.globalAlpha = 0.45;
            c.strokeStyle = '#c9a962';
            c.lineWidth = 1;
            c.setLineDash([3, 4]);
            c.beginPath();
            c.arc(track.cx, track.cy, rad, 0, Math.PI * 2);
            c.stroke();
            c.setLineDash([]);
            c.globalAlpha = 1;
        }
    }

    function loupeSize() { return loupe.clientWidth || 210; }

    function renderLoupe() {
        var size = loupeSize();
        var dpr = view.dpr;
        if (loupe.width !== Math.round(size * dpr)) {
            loupe.width = loupe.height = Math.round(size * dpr);
        }
        var c = lctx, Z = LOUPE_ZOOM, px = 1 / Z;
        c.setTransform(1, 0, 0, 1, 0, 0);
        c.globalAlpha = 1;
        c.globalCompositeOperation = 'source-over';
        var g = c.createRadialGradient(loupe.width / 2, loupe.height / 2, 0, loupe.width / 2, loupe.height / 2, loupe.width / 2);
        g.addColorStop(0, '#0b1317');
        g.addColorStop(1, '#020304');
        c.fillStyle = g;
        c.fillRect(0, 0, loupe.width, loupe.height);
        var half = size / 2 / Z;
        var R = { x0: track.cx - half - 4, x1: track.cx + half + 4, y0: track.cy - half - 4, y1: track.cy + half + 4 };
        c.setTransform(dpr * Z, 0, 0, dpr * Z, dpr * (size / 2 - track.cx * Z), dpr * (size / 2 - track.cy * Z));
        c.lineCap = 'round';
        c.lineJoin = 'round';

        // which stretch of which hypha is in view
        var ranges = new Map();
        near(track.cx, track.cy, half * 1.45 + 4, function (h, i) {
            var r = ranges.get(h.id);
            if (!r) ranges.set(h.id, [i, i]);
            else { if (i < r[0]) r[0] = i; if (i > r[1]) r[1] = i; }
        });
        S.hyphae.forEach(function (h) {
            if ((h.alive || h.cyc) && inRect(h.hx, h.hy, R)) {
                var n = h.xs.length - 1, r = ranges.get(h.id);
                if (!r) ranges.set(h.id, [n, n]); else r[1] = n;
            }
        });
        var visible = [];
        ranges.forEach(function (r, id) {
            var h = S.hyphae[id], n = h.xs.length - 1;
            var a = Math.max(0, r[0] - 1), b = Math.min(n, r[1] + 1);
            visible.push({ h: h, pts: hyphaPts(h, a, b, h.alive && b === n) });
        });

        for (var pass = 0; pass <= 2; pass++) {
            visible.forEach(function (v) {
                if (v.pts.length > 1) { tubeStyle(c, pass, v.h.W, px, v.h.dk); strokePts(c, v.pts); }
                v.h.clamps.forEach(function (cl) { clampTubes(c, cl, pass, px); });
                if (v.h.cyc) clampTubes(c, v.h.cyc.cl, pass, px);
            });
        }
        visible.forEach(function (v) {
            v.h.septa.forEach(function (sp) {
                var e = septumEnds(sp);
                septumStroke(c, e[0], e[1], sp.prog, px, sp.dk);
            });
            v.h.clamps.forEach(function (cl) { clampSepta(c, cl, px); });
            if (v.h.cyc) clampSepta(c, v.h.cyc.cl, px);
        });
        drawSpores(c, px);
        drawFluorescence(c, px, R);
    }

    // ---- tracking, captions, HUD --------------------------------------------
    function pickTrack() {
        var cur = track.id >= 0 ? S.hyphae[track.id] : null;
        var curOk = cur && (cur.alive || cur.cyc);
        if (track.user && curOk) return;
        track.user = false;
        if (curOk && cur.dk) return;
        var best = null, bestScore = -1e9, cx = view.w / 2, cy = view.h / 2;
        S.hyphae.forEach(function (h) {
            if (!h.alive) return;
            var dx = h.hx - cx, dy = h.hy - cy;
            var score = (h.dk ? 1000 : 0) + (h.cyc ? 300 : 0) + Math.min(h.len, 200) * 0.2 - Math.sqrt(dx * dx + dy * dy) * 0.15;
            if (score > bestScore) { bestScore = score; best = h; }
        });
        if (curOk && (!best || !best.dk)) return;
        if (best) track.id = best.id;
    }

    function camTarget() {
        var h = track.id >= 0 ? S.hyphae[track.id] : null;
        if (h && h.cyc) return local(h.cyc.cl, -0.3 * h.cyc.cl.Lc, 0.35 * h.cyc.cl.W);
        if (h) return tipPoint(h, h.dk ? 9 : 13);
        var sp = S.spores[0];
        return sp ? { x: sp.x, y: sp.y } : { x: view.w / 2, y: view.h / 2 };
    }

    var captionEl = document.getElementById('myco-caption');
    var trackEl = document.getElementById('myco-track');
    var clockEl = document.getElementById('myco-clock');
    var statsEl = document.getElementById('myco-stats');
    var tickerEl = document.getElementById('myco-ticker');
    var lastCaption = '', lastTrack = '', hudAt = -1, noteAt = 0;

    function setText(el, text) { if (el && el.textContent !== text) el.textContent = text; }

    function caption() {
        var h = track.id >= 0 ? S.hyphae[track.id] : null;
        if (!h) return S.spores.length ? 'Spores germinating…' : 'Click the field to inoculate a spore.';
        if (h.cyc) return PHASE_TEXT[h.cyc.cl.phase];
        if (!h.alive) return 'This tip has stopped: it fused with another hypha or left the field.';
        if (h.dk) return 'Dikaryon: the conjugate nuclei follow the growing tip.';
        if (h.mdiv) return 'Monokaryon: the nucleus divides and a septum closes behind the tip.';
        return 'Monokaryon: apical growth, led by the Spitzenkörper.';
    }

    function updateHud() {
        var text = caption();
        if (text !== lastCaption) { lastCaption = text; setText(captionEl, text); }
        var h = track.id >= 0 ? S.hyphae[track.id] : null;
        var t = h ? ('tip ' + (h.id + 1) + ' · ' + (h.dk ? 'dikaryon' : TYPE_NAMES[h.mt])) : 'waiting';
        if (t !== lastTrack) { lastTrack = t; setText(trackEl, t); }
        var mins = Math.round(S.time * MIN_PER_SECOND);
        setText(clockEl, 't + ' + (mins >= 60 ? Math.floor(mins / 60) + ' h ' + ('0' + (mins % 60)).slice(-2) + ' min' : mins + ' min'));
        setText(statsEl, S.alive + ' tips · ' + S.stats.septa + ' septa · ' + S.stats.fusions + ' fusions · ' + S.stats.clamps + ' clamps');
        if (tickerEl && noteAt && performance.now() - noteAt > 9000) tickerEl.classList.add('is-quiet');
    }

    function note(msg, key) {
        if (key) {
            if (S.seen[key]) return;
            S.seen[key] = true;
        }
        if (!tickerEl) return;
        tickerEl.textContent = msg;
        tickerEl.classList.remove('is-fresh', 'is-quiet');
        void tickerEl.offsetWidth;
        tickerEl.classList.add('is-fresh');
        noteAt = performance.now();
    }

    // ---- setup, sizing, loop ------------------------------------------------
    function resize() {
        var rect = stage.getBoundingClientRect();
        var w = Math.max(200, Math.round(rect.width)), h = Math.max(200, Math.round(rect.height));
        var dpr = Math.min(2, window.devicePixelRatio || 1);
        if (w === view.w && h === view.h && dpr === view.dpr) return false;
        view.w = w; view.h = h; view.dpr = dpr;
        field.width = Math.round(w * dpr);
        field.height = Math.round(h * dpr);
        layers = { bg: makeLayer(), edge: makeLayer(), fill: makeLayer() };
        paintBackground();
        if (S) bakeAll();
        return true;
    }

    function seed() {
        freshState();
        var w = view.w, h = view.h;
        // close enough that the colonies meet within the first half minute
        var a = { x: w * rand(0.3, 0.37), y: h * rand(0.38, 0.58) };
        var b = { x: w * rand(0.58, 0.64), y: h * rand(0.42, 0.6) };
        addSpore(a.x, a.y, 0);
        addSpore(b.x, b.y, 1);
        S.seen = {};
        hudAt = -1;  // S.time restarted at 0; the old stamp would freeze the HUD
    }

    function newSlide() {
        layers = { bg: layers.bg, edge: makeLayer(), fill: makeLayer() };
        seed();
        track.cx = view.w / 2;
        track.cy = view.h / 2;
        note('New slide: two compatible monokaryons, A1B1 and A2B2.');
    }

    function advance(seconds) {
        var left = seconds;
        while (left > 1e-6) {
            var dt = Math.min(1 / 60, left);
            step(dt);
            left -= dt;
        }
    }

    function frame(dt) {
        if (S.time - track.pickAt > 0.8 || track.id < 0) { pickTrack(); track.pickAt = S.time; }
        var t = camTarget();
        var f = Math.min(1, dt * 3);
        // a far jump (a new tip) cuts rather than panning across empty field
        if (Math.abs(t.x - track.cx) + Math.abs(t.y - track.cy) > 80) f = 1;
        track.cx += (t.x - track.cx) * f;
        track.cy += (t.y - track.cy) * f;
        renderField();
        renderLoupe();
        if (S.time - hudAt > 0.25 || ui.paused) { updateHud(); hudAt = S.time; }
    }

    var last = 0, running = false, visibleOnScreen = true, rafId = 0;
    function loop(now) {
        rafId = 0;
        if (!running) return;
        var dt = last ? Math.min(0.05, (now - last) / 1000) : 1 / 60;
        last = now;
        if (!ui.paused) {
            advance(dt * ui.speed);
            if (S.quiet > QUIET_RESET_SECONDS && performance.now() - ui.interactedAt > 20000) newSlide();
        }
        frame(dt);
        if (ui.paused) { running = false; return; }
        rafId = requestAnimationFrame(loop);
    }

    // A hidden tab holds its pending frame and runs it on return; cancel it so
    // start() never leaves two loops running.
    function stop() {
        running = false;
        if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
    }

    function start() {
        if (running || ui.paused || !visibleOnScreen || document.hidden) return;
        running = true;
        last = 0;
        if (rafId) cancelAnimationFrame(rafId);
        rafId = requestAnimationFrame(loop);
    }

    function redraw() { if (!running) { track.cx = track.cx || view.w / 2; frame(1 / 60); } }

    // ---- interaction --------------------------------------------------------
    function nearestAliveTip(x, y, from) {
        var best = null, bd = 1e18;
        var consider = function (h) {
            if (!h.alive) return;
            var d = (h.hx - x) * (h.hx - x) + (h.hy - y) * (h.hy - y);
            if (d < bd) { bd = d; best = h; }
        };
        if (from) {
            // the clicked hypha or, if it has stopped, its growing descendants
            var queue = [from], seen = {};
            while (queue.length) {
                var h = queue.shift();
                if (seen[h.id]) continue;
                seen[h.id] = true;
                consider(h);
                h.junctions.forEach(function (J) {
                    var o = S.hyphae[J.other];
                    if (o.parent === h.id) queue.push(o);
                });
            }
            if (best || from.cyc) return best || from;
        }
        S.hyphae.forEach(consider);
        return bd < 60 * 60 ? best : null;
    }

    field.addEventListener('pointerdown', function (e) {
        var rect = field.getBoundingClientRect();
        var x = e.clientX - rect.left, y = e.clientY - rect.top;
        ui.interactedAt = performance.now();
        var hit = null, hd = 7 * 7;
        near(x, y, 7, function (h, i, d2) { if (d2 < hd) { hd = d2; hit = h; } });
        S.hyphae.forEach(function (h) {
            if (!h.alive) return;
            var d2 = (h.hx - x) * (h.hx - x) + (h.hy - y) * (h.hy - y);
            if (d2 < hd) { hd = d2; hit = h; }
        });
        if (hit) {
            var tip = nearestAliveTip(x, y, hit);
            if (tip) {
                track.id = tip.id;
                track.user = true;
                note('Following tip ' + (tip.id + 1) + ' in the inset.');
                redraw();
                return;
            }
        }
        addSpore(x, y, ui.type);
        redraw();
    });

    field.addEventListener('keydown', function (e) {
        if (e.key !== 'Enter' && e.key !== ' ') return;
        e.preventDefault();
        ui.interactedAt = performance.now();
        if (addSpore(rand(0.12, 0.88) * view.w, rand(0.15, 0.85) * view.h, ui.type)) {
            note('Inoculated an ' + TYPE_NAMES[ui.type] + ' spore.');
        }
        redraw();
    });

    var typeButtons = stage.querySelectorAll('[data-type]');
    Array.prototype.forEach.call(typeButtons, function (btn) {
        btn.addEventListener('click', function () {
            ui.type = Number(btn.getAttribute('data-type')) || 0;
            Array.prototype.forEach.call(typeButtons, function (b) {
                b.setAttribute('aria-pressed', b === btn ? 'true' : 'false');
            });
        });
    });

    function action(name) { return stage.querySelector('[data-action="' + name + '"]'); }

    var pauseBtn = action('pause');
    function syncPause() {
        if (!pauseBtn) return;
        pauseBtn.textContent = ui.paused ? 'Play' : 'Pause';
        pauseBtn.setAttribute('aria-pressed', ui.paused ? 'true' : 'false');
    }
    if (pauseBtn) pauseBtn.addEventListener('click', function () {
        ui.paused = !ui.paused;
        ui.interactedAt = performance.now();
        syncPause();
        if (!ui.paused) start();
    });

    var speedBtn = action('speed');
    if (speedBtn) speedBtn.addEventListener('click', function () {
        ui.speed = ui.speed === 1 ? 2.5 : 1;
        speedBtn.textContent = ui.speed === 1 ? '1×' : '2.5×';
    });

    var fluorBtn = action('fluor');
    if (fluorBtn) fluorBtn.addEventListener('click', function () {
        ui.fluor = !ui.fluor;
        fluorBtn.setAttribute('aria-pressed', ui.fluor ? 'true' : 'false');
        redraw();
    });

    var resetBtn = action('reset');
    if (resetBtn) resetBtn.addEventListener('click', function () {
        ui.interactedAt = performance.now();
        newSlide();
        redraw();
    });

    // ---- boot ---------------------------------------------------------------
    resize();
    seed();
    if (reduceMotion) {
        // A still, already-grown field; Play runs it from there.
        advance(28);
    } else {
        advance(1.2);
    }
    track.cx = view.w / 2;
    track.cy = view.h / 2;
    pickTrack();
    var t0 = camTarget();
    track.cx = t0.x;
    track.cy = t0.y;
    syncPause();
    frame(1 / 60);

    if (window.ResizeObserver) {
        new ResizeObserver(function () { if (resize()) redraw(); }).observe(stage);
    } else {
        window.addEventListener('resize', function () { if (resize()) redraw(); });
    }
    if (window.IntersectionObserver) {
        new IntersectionObserver(function (entries) {
            visibleOnScreen = entries[0].isIntersecting;
            if (visibleOnScreen) start(); else stop();
        }).observe(stage);
    }
    document.addEventListener('visibilitychange', function () {
        if (document.hidden) stop(); else start();
    });
    start();
})();
