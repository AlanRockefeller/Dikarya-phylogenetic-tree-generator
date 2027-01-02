/**
 * DikaryaTreeViewer - Advanced Phylotree Wrapper
 * Adds selection management, incremental updates, and state persistence.
 */
(function () {
    'use strict';

    const DEBUG_MODE = new URLSearchParams(window.location.search).has('debug');
    // Tree builders write small positive stand-ins for branches whose optimized length is
    // effectively zero: FastTree commonly emits values around 1e-8, and RAxML-NG and IQ-TREE 3
    // floor them at 1e-6. Use the same near-zero boundary as the tree-analysis metrics so any
    // engine's arbitrary binary resolution is presented as one soft polytomy.
    // Alan 12/4/26 - Raised from 1e-6 to 1e-5. IQ-TREE's final branch-length optimisation
    // does not land exactly on its 1e-6 floor: it leaves these branches anywhere from 1.0e-6
    // to ~5e-6 (on disk, 5,700 such internal edges in 191 advanced IQ-TREE jobs and 21,000 in
    // Quick Tree jobs, against a few hundred in (5e-6, 1e-5]), and every one kept a drawn
    // "0/27"-style label stacked on its neighbours (job fc2r). The test that decides it: a
    // branch of length b on an alignment of L sites carries b*L expected substitutions, and
    // 1e-5 on a 3,000-site alignment is 0.03, i.e. no site can support the split. Only an
    // alignment past ~50,000 sites could hold a real split this short.
    // Alan 9/23/26 - This is the ONE definition of "effectively zero-length" in the viewer:
    // a branch at or below this numerical floor is treated as zero and contracted into a
    // polytomy (tip components and internal edges alike), and its support label is not drawn.
    // Anything longer is a real inferred split and is kept; weak ones are faded by support
    // instead. Must stay equal to NEAR_ZERO_BRANCH_LENGTH in tree_analysis_service.py, with the
    // same <= comparison, so the viewer and the review agree on what counts as zero.
    const ZERO_LENGTH_POLYTOMY_EPSILON = 1e-5;
    // Alan 9/23/26 - Screen length of the short connector drawn in front of a tip that sits
    // directly on a multifurcation with an effectively zero-length branch (see
    // _needsPolytomyConnector). Without it such a label touches the vertical backbone. It is a
    // layout marker, not evolutionary distance, so it is held at this many screen pixels at
    // any zoom, exactly like the tip labels it leads into.
    const POLYTOMY_CONNECTOR_PX = 8;
    const SVG_NS = 'http://www.w3.org/2000/svg';
    // Alan 10/20/26 - Horizontal width of a rectangular tree. Its branches are sized to the
    // part of the tree pane its labels leave free (_fittedBranchWidth); the Width control
    // scales that by these steps, so 100 always means "fits the screen". Before this the
    // width was max_depth x 20px: set by how many nodes the longest path happened to have,
    // which gave 60px to one tree and 1,700px to the next.
    const HORIZONTAL_PERCENT_STEPS = [25, 33, 50, 67, 80, 100, 125, 150, 200, 300, 400, 600, 800];
    const HORIZONTAL_PERCENT_MIN = 25;
    // The saved Width preference stays inside the button range; a clade stretch can go further
    // but is a view of the moment, not a preference.
    const HORIZONTAL_PERCENT_SAVED_MAX = 800;
    // On a pane narrower than the labels (a phone) the reader pans anyway, so branches keep
    // this much room rather than being squeezed toward nothing.
    const FIT_MIN_BRANCH_PX = 320;
    const FIT_MARGIN_PX = 12;
    // Hard ceiling on drawn branch width: a stretched clade on a deep tree could otherwise
    // ask for an SVG wider than browsers will rasterise when it is exported.
    const MAX_BRANCH_WIDTH_PX = 20000;
    // Alan 11/8/26 - phylotree draws a rectangular tree's deepest tip at 0.8 x its
    // 'branch-width' (placenodes: d.y *= scales[1] * .8). Every width here is a DRAWN width;
    // divide by this when writing the option and multiply when reading it back. Mixing the
    // two made the fit feed on itself: 200% drew 2.67x, and 400%+ ran to the cap.
    const PHYLOTREE_RECT_DEPTH_SCALE = 0.8;
    // Alan 10/20/26 - Long-branch breaks (_computeLongBranchBreaks). Calibrated on 1,026 job
    // trees: about 7% qualify, almost all with one or two breaks, and those draw a median
    // 1.6x wider (up to 16x when an outgroup or contaminant sits on a very long branch).
    const LONG_BRANCH_DEPTH_SHARE = 0.25;  // the branch alone spans a quarter of the tree...
    const LONG_BRANCH_OUTLIER_RATIO = 6;   // ...and is 6x the 90th-percentile branch length
    const LONG_BRANCH_DRAWN_RATIO = 2;     // it is then drawn 2x that percentile long
    const LONG_BRANCH_MAX_BREAKS = 3;
    const LONG_BRANCH_MIN_GAIN = 1.25;     // and nothing is broken for less than this gain

    // Alan 8/24/26 - Say why a phylotree instance is not usable, or null when it is.
    // phylotree.js does not throw on a truncated or otherwise unparseable Newick: its
    // parser hands back a plain array instead of a d3 hierarchy, and the constructor
    // now tolerates that rather than dying inside .links(). That tolerance is what
    // keeps the bundle from taking the page down, but on its own it would turn a
    // corrupt tree artifact into a blank viewer with no explanation. Every caller
    // must run the model past this before treating it as renderable.
    function describeTreeParseFailure(tree) {
        const root = tree && (typeof tree.getNodes === 'function' ? tree.getNodes() : tree.nodes);
        if (!root || Array.isArray(root) || typeof root.descendants !== 'function') {
            return 'The tree file could not be parsed as Newick (it looks truncated or malformed).';
        }
        const tips = typeof tree.getTips === 'function' ? tree.getTips() : [];
        if (!tips || tips.length === 0) {
            return 'The tree file parsed but contains no sequences.';
        }
        return null;
    }

    // Exported so the Node regression harness can drive it without a DOM.
    window.describeTreeParseFailure = describeTreeParseFailure;

    // Alan 8/24/26 - The same stable internal-node ID the backend computes in
    // tree_edit_service._stable_internal_node_id_from_names() and the controller computes in
    // stableInternalNodeIdFromTipNames(): FNV-1a over the sorted descendant tip names. Two
    // distinct clades can only collide by having identical tip sets, which in a tree means a
    // unary chain -- and those are excluded from collapse targets below. Sorting is by Unicode
    // code point (not UTF-16 unit) so it agrees with Python's sorted()/ord() on non-BMP names.
    function stableCladeIdFromTipNames(tipNames) {
        const names = (Array.isArray(tipNames) ? tipNames : [])
            .filter(Boolean)
            .map(String)
            .sort((a, b) => {
                const ca = Array.from(a), cb = Array.from(b);
                const n = Math.min(ca.length, cb.length);
                for (let i = 0; i < n; i += 1) {
                    const d = ca[i].codePointAt(0) - cb[i].codePointAt(0);
                    if (d !== 0) return d;
                }
                return ca.length - cb.length;
            });
        let hash = 2166136261;
        for (const ch of names.join('\x1f')) {
            hash ^= ch.codePointAt(0);
            hash = Math.imul(hash, 16777619) >>> 0;
        }
        return `internal:${hash.toString(16).padStart(8, '0')}`;
    }

    // Older iNaturalist imports stripped the quotes from numbered provisional
    // species codes. Restore those quotes for display so the species-name
    // parser can distinguish Pisolithus sp. 'AZ01' from Pisolithus sp. 'PNW01'.
    // Requiring a digit keeps ordinary unquoted "Genus sp. locality" labels
    // from being reinterpreted as provisional names.
    // Alan 12/3/26 - Never a UNITE species hypothesis: once "Russula_sp|SH1519650.08FU" displays
    // as "Russula sp SH1519650.08FU", the code is a record number, not a provisional name.
    const UNQUOTED_PROVISIONAL_CODE_RE = /\b([A-Z][A-Za-z-]+\s+sp\.?)\s+(?!SH[0-9]{6,8}\.[0-9]{2}FU\b)([A-Za-z][A-Za-z0-9.-]*\d[A-Za-z0-9.-]*)\b/g;

    // Danny Miller's provisional codes also travel with no "sp." at all ("OP028476 Hydnellum
    // PNW10 iNat65285395"). Same species as Hydnellum sp. 'PNW10', so display it that way.
    // Narrow on purpose (2-4 capitals + 2-3 digits, whole token) so accessions, iNat ids and
    // vouchers such as REB-49 are never rewritten. Mirrors speciesUnquotedCode() in
    // tree_viewer_controller.js.
    const BARE_PROVISIONAL_CODE_RE = /(^|\s)([A-Z][a-z]{2,})\s+([A-Z]{2,4}\d{2,3})(?=\s|$)/g;

    // Alan 12/3/26 - Public record numbers in a tip label, drawn as links that open in a new tab
    // (_decorateRecordLinks) and used to decide when the MycoMap id can be hidden. Matched
    // leftmost-first; on a tie the earlier pattern wins, so "SH1261222.10FU" is a UNITE species
    // hypothesis rather than a GenBank "SH1261222", and a bare "MO123456" is a Mushroom Observer
    // observation while "MO123456.1" (versioned) is a GenBank accession -- the rule
    // record_accession() applies on the server. The GenBank shapes mirror
    // fasta_utils.GENBANK_ACCESSION_RE rather than phylotree's looser menu parser, because here a
    // false match puts a wrong link on every matching tip at once. No i flag: GenBank prefixes
    // are capitals, and "ric12345" must never read as an accession.
    // Alan 12/23/26 - "(?:_[0-9]{1,3})?" admits the occurrence suffix Dikarya gives a repeated
    // MycoMap hit ("iNat197183572_2"); without it those tips had no link.
    const TIP_RECORD_LINK_PATTERNS = [
        {
            re: /\b[iI][nN][aA][tT](?:[uU][rR][aA][lL][iI][sS][tT])?\s*#?\s*([0-9]{5,12})(?:_[0-9]{1,3})?\b/g,
            url: id => `https://www.inaturalist.org/observations/${id}`,
            title: id => `iNaturalist observation ${id}`
        },
        {
            re: /\b(?:MO|[Mm]ushroom\s?[Oo]bserver)\s*#?\s*([0-9]{5,7})(?:_[0-9]{1,3})?\b(?!\.[0-9])/g,
            url: id => `https://mushroomobserver.org/obs/${id}`,
            title: id => `Mushroom Observer observation ${id}`
        },
        {
            re: /\b(SH[0-9]{6,8}\.[0-9]{2}FU)\b/g,
            url: id => `https://unite.ut.ee/sh/${id}`,
            title: id => `UNITE species hypothesis ${id}`
        },
        {
            re: /\b(UDB[0-9]{6,9})(?:_[0-9]{1,3})?\b/g,
            url: id => `https://unite.ut.ee/bl_forw.php?nimi=${id}`,
            title: id => `UNITE sequence ${id}`
        },
        {
            // A standalone token only (group 1 is the separator before it): MycoMap sample codes
            // such as "F12-MP13400341-1.v1" carry a GenBank-shaped "MP13400341" that is not one.
            re: /(^|[\s|(,;:])((?:[A-Z][0-9]{5}|[A-Z]{2}[0-9]{6}|[A-Z]{2}[0-9]{8}|[A-Z]{2}_[0-9]{6}|[A-Z]{2}_[0-9]{8,9}|[A-Z]{4}[0-9]{8,10}|[A-Z]{6}[0-9]{9,11})(?:\.[0-9]+)?)(?:_[0-9]+)?(?=$|[\s|),;:/])/g,
            leadGroup: 1,
            idGroup: 2,
            // Only in the run of record ids that opens a label ("iNat184477343 PP626475 ...",
            // "OB998032 / OB998030 ..."). Later in a label a GenBank-shaped token is nearly always
            // a voucher -- TU135101, LE254361, GG160815, WA162928 in real labels.
            leadingOnly: true,
            url: id => `https://www.ncbi.nlm.nih.gov/nuccore/${id}`,
            title: id => `GenBank ${id}`
        }
    ];

    // Alan 12/3/26 - Dikarya's own "MycoMap#<id>" prefix, one or more " / "-joined.
    const LEADING_MYCOMAP_IDS_RE = /^((?:MycoMap#\S+\s*\/\s*)*MycoMap#\S+)\s+/;

    // Alan 12/3/26 - Non-overlapping record-number spans in display text, left to right:
    // [{start, end, url, title}]. `end` covers the whole token ("iNat # 366747623", not the digits).
    function findTipRecordLinks(text) {
        const links = [];
        if (typeof text !== 'string' || !text) return links;
        let position = 0;
        while (position < text.length) {
            let best = null;
            for (const pattern of TIP_RECORD_LINK_PATTERNS) {
                pattern.re.lastIndex = position;
                const match = pattern.re.exec(text);
                const start = match ? match.index + (pattern.leadGroup ? match[pattern.leadGroup].length : 0) : 0;
                if (match && (!best || start < best.start)) best = { match, pattern, start };
            }
            if (!best) break;
            const { match, pattern } = best;
            const lead = pattern.leadGroup ? match[pattern.leadGroup].length : 0;
            const id = match[pattern.idGroup || 1];
            links.push({
                start: match.index + lead,
                end: match.index + match[0].length,
                url: pattern.url(id),
                title: pattern.title(id)
            });
            if (pattern.leadingOnly) links[links.length - 1].leadingOnly = true;
            position = match.index + Math.max(1, match[0].length);
        }
        // Alan 12/3/26 - Drop a leading-only match that is not part of the opening run of ids
        // (a MycoMap id on show counts as part of that run).
        const separatorsOnly = /^[\s/|,;:()]*$/;
        const leadingMycomap = text.match(LEADING_MYCOMAP_IDS_RE);
        let runEnd = leadingMycomap ? leadingMycomap[0].length : 0;
        let inRun = true;
        return links.filter(link => {
            inRun = inRun && separatorsOnly.test(text.slice(runEnd, link.start));
            if (inRun) runEnd = link.end;
            return inRun || !link.leadingOnly;
        }).map(({ leadingOnly, ...link }) => link);
    }

    // Alan 12/3/26 - A MycoMap local hit's label starts with Dikarya's own "MycoMap#<id>"
    // (several, " / "-joined, when observation dedup merged records). When the rest of the label
    // names a public record -- an iNaturalist or Mushroom Observer observation, a GenBank
    // accession, a UNITE record -- that number identifies the sequence and the MycoMap id is
    // clutter, so it is not displayed. Display only: the saved tip name, and every lookup keyed
    // on it (renames, provenance, the MycoMap sequence link), keeps the full label. MycoMap.org
    // titles an unnamed hit "<sample> ric=14 - <its id>", so the label also ends in the same id
    // again; that echo is dropped whether or not the prefix is.
    function hideRedundantMycomapIds(name, { keepIds = false } = {}) {
        const match = name.match(LEADING_MYCOMAP_IDS_RE);
        if (!match) return name;
        const ids = match[1].split('/').map(token => token.trim().replace(/^MycoMap#/, ''));
        let rest = name.slice(match[0].length).replace(/\s+-\s+(\S+)\s*$/,
            (whole, tail) => (ids.includes(tail) ? '' : whole));
        if (!rest.trim()) return name;
        return !keepIds && findTipRecordLinks(rest).length ? rest : `${match[1]} ${rest}`;
    }

    // Alan 7/15/26 - Hide pipeline-only MAFFT and RiC annotations from tip labels while preserving stable tree IDs.
    // Alan 12/3/26 - keepMycomapIds gives the form that still shows the MycoMap id, used when
    // two tips on screen would otherwise read the same (_disambiguateTipLabel).
    function cleanTipDisplayName(name, { keepMycomapIds = false } = {}) {
        if (typeof name !== 'string') return name;
        // Alan 12/3/26 - Hide a MycoMap id that a public record number in the same label makes redundant.
        const unreversed = name.replace(/^_R_/, '');
        return (keepMycomapIds ? hideRedundantMycomapIds(unreversed, { keepIds: true })
                               : hideRedundantMycomapIds(unreversed))
            .replace(/\s+RiC(?:\s+\d+)?\s*$/i, '')
            // Alan 12/3/26 - BOLD and UNITE records arrive "|"-delimited
            // ("NOBAS927-15|Inocybe violacea|...|Norway|Ostfold|ITS"); show the fields
            // space-separated. A run such as "Norway||ITS" (an empty field) is one space.
            .replace(/\s*\|+\s*/g, ' ')
            // Alan 12/3/26 - UNITE writes binomials with an underscore ("Inocybe_aphroditeana").
            // Only a standalone Genus_species word is converted: a sample code or voucher that
            // merely contains one ("ONT69-314-_B04_6126", "Agaricus_kerriganii_BRodriguez_BR319")
            // keeps its underscores.
            .replace(/(^|\s)([A-Z][a-z]+)_([a-z]+(?:-[a-z]+)?\.?)(?=\s|$)/g, '$1$2 $3')
            .replace(UNQUOTED_PROVISIONAL_CODE_RE, "$1 '$2'")
            .replace(BARE_PROVISIONAL_CODE_RE, "$1$2 sp. '$3'")
            .trim();
    }

    // Alan 9/24/26 - Type-specimen tips. The server resolves which of a job's sequences are
    // types (type_specimen_service.type_specimens_for_job) and passes
    // {records: {ACCESSION: info}, names: {input header: ACCESSION}} as window.TYPE_SPECIMENS.
    const TYPE_SOURCE_LABELS = {
        genbank: 'GenBank /type_material',
        genbank_definition: 'NCBI definition ("from TYPE material")',
        mycomap: 'MycoMap type specimen list',
        // Alan 11/8/26 - Types a curator flagged on MycoMap.org (genbank-curation isType), e.g. OP739129.
        mycomap_curation: 'MycoMap.org curation',
        mycomap_types: 'MycoMap Types BLAST'
    };

    // Alan 9/24/26 - Own-property read, so a label such as "constructor" can never resolve to
    // something on Object.prototype.
    function ownValue(obj, key) {
        return obj && key && Object.prototype.hasOwnProperty.call(obj, key) ? obj[key] : undefined;
    }

    // Alan 9/24/26 - Mirror of type_specimen_service.append_type_status(): "(holotype)" is
    // appended unless the label already names that status (BLAST headers often end in it).
    function appendTypeStatusToLabel(label, info) {
        const status = String((info && info.status) || '').trim();
        if (!status || typeof label !== 'string') return label;
        const base = status.startsWith('ex-') ? status.slice(3) : status;
        const escaped = base.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        if (new RegExp(`\\b${escaped}\\b`, 'i').test(label)) return label;
        return `${label} (${status})`;
    }
    window.appendTypeStatusToLabel = appendTypeStatusToLabel;

    // Alan 9/24/26 - Hover text for a type-specimen tip.
    function describeTypeSpecimen(info) {
        const lines = [`Type specimen: ${info.status || 'type'}`];
        if (info.type_material) lines.push(info.type_material);
        if (info.voucher) lines.push(`Voucher: ${info.voucher}`);
        const sources = (Array.isArray(info.sources) ? info.sources : [])
            .map(source => TYPE_SOURCE_LABELS[source] || source);
        if (sources.length) lines.push(`Source: ${sources.join('; ')}`);
        return lines.join('\n');
    }

    // Alan 10/5/26 - Hover text for a suspected dirty read end (dirty_read_service.py). Same wording as
    // the Alignment Viewer's, where the suspect bases are drawn hatched.
    function describeDirtyRead(info) {
        const parts = [];
        const seg = (where, s) => `${where} ${s.bases} bp (${s.mismatches} of ${s.compared} compared positions disagree with its closest relatives)`;
        if (info.start) parts.push(seg('first', info.start));
        if (info.end) parts.push(seg('last', info.end));
        return 'Suspected dirty read end: ' + parts.join('; ') + '.\n'
            + 'The rest of the read matches its closest relatives, so this is most often a low-quality trace end; '
            + 'a chimera or a genuinely divergent region looks the same. Open the Alignment Viewer to see the bases.';
    }

    // Alan 8/15/26 - Curated font list for clade annotations, shared with the controller's
    // editor UI and mirrored by ALLOWED_FONT_FAMILIES in tree_annotation_service.py. Using a
    // fixed list plus a fixed fallback stack means a font value can never carry a CSS fragment
    // into the SVG.
    window.DikaryaCladeAnnotations = {
        FONT_FAMILIES: [
            'Inter', 'Arial', 'Helvetica', 'Times New Roman', 'Georgia',
            'Verdana', 'Courier New', 'serif', 'sans-serif', 'monospace'
        ],
        FONT_STACKS: {
            'Inter': "Inter, system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif",
            'Arial': "Arial, Helvetica, sans-serif",
            'Helvetica': "Helvetica, Arial, sans-serif",
            'Times New Roman': "'Times New Roman', Times, serif",
            'Georgia': "Georgia, 'Times New Roman', serif",
            'Verdana': "Verdana, Geneva, sans-serif",
            'Courier New': "'Courier New', Courier, monospace",
            'serif': "serif",
            'sans-serif': "sans-serif",
            'monospace': "monospace"
        },
        MIN_FONT_SIZE: 6,
        MAX_FONT_SIZE: 72,
        DEFAULTS: {
            font_family: 'Arial',
            font_size: 12,
            font_style: 'normal',
            font_weight: 'normal',
            text_color: '#1f2937',
            // Alan 8/17/26 - Supply default border, fill, and opacity for branch bubbles.
            line_color: '#1f2937',
            fill_color: '#ffffff',
            fill_opacity: 0.9,
            // Alan 8/24/26 - Clade highlights get their OWN fill fields. Reusing the bubble's
            // fill_color/fill_opacity would paint every highlight near-opaque white and hide
            // the tree underneath it. journal-gold at 0.15 tints both themes without dominating.
            highlight_color: '#c9a962',
            // Alan 8/24/26 - Automatic means "work the colour out from the tree": the clade's
            // own persistent colour group when it has one, otherwise the next palette colour.
            highlight_color_mode: 'auto',
            // Alan 8/24/26 - Equal to AUTO_HIGHLIGHT_OPACITY.light below, and it must stay
            // equal: an untouched highlight is drawn with the automatic, theme-aware opacity,
            // so a shared default that differed from it made the layer card report a number
            // the figure never used. Mirrors DEFAULT_HIGHLIGHT_OPACITY in the service.
            highlight_opacity: 0.2
        }
    };

    // Alan 8/24/26 - The style properties every annotation resolves, in one place: the live
    // renderer and the editor preview used to carry two copies of this list, so adding the
    // highlight fields to one and not the other would have silently unstyled the preview.
    // Mirrors _LAYER_STYLE_FIELDS in tree_annotation_service.py.
    const ANNOTATION_STYLE_FIELDS = [
        'font_family', 'font_size', 'font_style', 'font_weight', 'text_color',
        'line_color', 'fill_color', 'fill_opacity', 'highlight_color',
        'highlight_color_mode', 'highlight_opacity'
    ];
    const ANNOTATION_NUMERIC_STYLE_FIELDS = new Set([
        'font_size', 'fill_opacity', 'highlight_opacity'
    ]);
    // Alan 8/24/26 - Layer fields the server leaves absent rather than backfilling with the
    // shared default, so absence really means "nobody chose this". Mirrors
    // _LAYER_OPTIONAL_STYLE_FIELDS in tree_annotation_service.py.
    const ANNOTATION_OPTIONAL_LAYER_STYLE_FIELDS = new Set(['highlight_opacity']);

    // Alan 8/24/26 - Curated fills for LARGE translucent clade backgrounds, which is a very
    // different job from the categorical line colours in _selectionColors: those are chosen to
    // be legible as a 1px stroke and read as neon poster paint when spread over a third of a
    // figure. These are mid-tone and slightly desaturated so that, at the automatic opacities
    // below, a light theme gets a pale tint that black tip labels stay readable on and a dark
    // theme gets a deep tint that white ones do. Order is the assignment order for successive
    // unstyled highlights, arranged so the first four are maximally distinct.
    const HIGHLIGHT_PALETTE = [
        '#3b6fb6',  // blue
        '#7a5aa6',  // purple
        '#2f8f83',  // teal
        '#b8536b',  // rose
        '#c08a2e',  // amber
        '#4a8b4a',  // green
        '#a8503c',  // muted red
        '#2b7f9e'   // cyan
    ];

    // Alan 8/24/26 - The opacity an UNSTYLED highlight is drawn at. A pale wash that reads
    // clearly on white is nearly invisible on black, so the automatic value differs by theme --
    // but it is resolved here and written inline, never applied as a CSS override, so the
    // exported SVG carries exactly what was on screen. An opacity the user chose is used
    // verbatim in both themes.
    const AUTO_HIGHLIGHT_OPACITY = { light: 0.2, dark: 0.26 };

    // Alan 8/26/26 - Minimum HSL lightness a colour-group / marker colour is DRAWN at in dark
    // mode. The categorical group colours are picked to read against white and were then used
    // verbatim in both themes, but the dark tree panel is #2d4a3e: the Blue group (#2563eb)
    // sat at 1.88:1 against bare canvas, and 1.06:1 where it crossed a light user-picked clade
    // highlight -- text that is effectively not on the page. 0.76 roughly doubles that worst
    // case while leaving the closest pair of group colours about 7 CIE76 units apart, so the
    // groups stay tellable apart. See _displayColorForTheme().
    const DARK_LABEL_MIN_LIGHTNESS = 0.76;

    // Alan 8/24/26 - Published on the shared config so the editor and the regression harness
    // resolve styles through the same list the renderer uses, instead of their own copies.
    window.DikaryaCladeAnnotations.STYLE_FIELDS = ANNOTATION_STYLE_FIELDS;
    window.DikaryaCladeAnnotations.NUMERIC_STYLE_FIELDS = Array.from(
        ANNOTATION_NUMERIC_STYLE_FIELDS
    );
    window.DikaryaCladeAnnotations.HIGHLIGHT_PALETTE = HIGHLIGHT_PALETTE;
    window.DikaryaCladeAnnotations.AUTO_HIGHLIGHT_OPACITY = AUTO_HIGHLIGHT_OPACITY;

    // Alan 8/15/26 - Map a validated family name onto its fallback stack; anything unknown
    // falls back to the default rather than reaching the SVG verbatim.
    function annotationFontStack(family) {
        const stacks = window.DikaryaCladeAnnotations.FONT_STACKS;
        return stacks[family] || stacks[window.DikaryaCladeAnnotations.DEFAULTS.font_family];
    }

    // Alan 8/4/26 - Shared descriptions of what each support scale actually means, so the
    // badge and the on-tree node labels can both explain that SH-like local supports are
    // neither bootstrap proportions nor Bayesian posterior probabilities. Reviewers were
    // reading FastTree's 0-1 values as posteriors from a Bayesian run.
    window.SUPPORT_TYPE_INFO = {
        BS: {
            label: 'Bootstrap',
            tooltip: 'Bootstrap support (0-100): percentage of pseudoreplicate trees containing this clade.'
        },
        PP: {
            label: 'Posterior',
            tooltip: 'Bayesian posterior probability (0-1): probability of this clade given the data and model.'
        },
        SH: {
            label: 'FastTree SH-like',
            tooltip: 'FastTree SH-like local support (0-1). NOT a bootstrap proportion and NOT a Bayesian posterior probability. '
                + 'It only tests this node against its two nearest-neighbour-interchange alternatives, so it is local, known to be '
                + 'anti-conservative, and cannot detect long-branch attraction. High values on long branches deserve scepticism.'
        },
        // Alan 8/22/26 - IQ-TREE's single-value support is the ultrafast bootstrap, which
        // is not the classical bootstrap and does not share its 70 "moderate" convention.
        // Labelling it "Bootstrap" told users a UFBoot of 80 was moderately supported.
        UFBOOT: {
            label: 'UFBoot',
            tooltip: 'IQ-TREE ultrafast bootstrap (0-100). NOT the classical bootstrap scale: UFBoot is '
                + 'markedly less conservative, so the conventional cutoff is 95, and the 70 "moderate" '
                + 'convention from standard bootstrap does not apply to it.'
        },
        ALRT: {
            label: 'SH-aLRT',
            tooltip: 'IQ-TREE SH-aLRT branch test (0-100), written when -alrt ran without ultrafast '
                + 'bootstrap. A likelihood-ratio test of the branch, not a bootstrap proportion; the '
                + 'conventional cutoff is 80. '
                + 'SH-aLRT is a local branch-support test; high support indicates strong preference for this split over its local alternatives, not certainty that the overall topology is correct.'
        },
        ALRT_UFBOOT: {
            label: 'SH-aLRT / UFBoot',
            tooltip: 'IQ-TREE dual support, shown as SH-aLRT/UFBoot. Both are percentages (0-100). '
                + 'A clade is normally called well supported when SH-aLRT is at least 80 AND UFBoot is at least 95. '
                + 'The threshold filter applies to the UFBoot half. '
                + 'SH-aLRT is a local branch-support test; high support indicates strong preference for this split over its local alternatives, not certainty that the overall topology is correct.'
        },
        mixed: {
            label: 'Mixed',
            tooltip: 'Mixed support scales detected in this tree. Check the tree source before comparing values across nodes.'
        },
        none: {
            label: 'None',
            tooltip: 'This tree carries no node support values.'
        }
    };

    // Alan 8/21/26 - Support scale is decided by which program built the tree, not by how
    // big the numbers are. RAxML-NG happily writes bootstrap values of 0, 1 and 0.95 for
    // poorly supported clades, and the old "everything <= 1 must be posterior" rule
    // relabelled those trees as Bayesian. Mirrors _classify_support() /
    // _normalize_tree_method() in app/services/tree_analysis_service.py -- the cases in
    // tests/fixtures/support_classification_cases.json are run against both.
    const SUPPORT_METHOD_ALIASES = {
        'raxml-ng': 'raxml', 'raxmlng': 'raxml', 'raxml_ng': 'raxml', 'raxml8': 'raxml',
        'iq-tree': 'iqtree', 'iqtree2': 'iqtree', 'iq-tree2': 'iqtree',
        'iqtree3': 'iqtree', 'iq-tree3': 'iqtree',
        'mr_bayes': 'mrbayes', 'mrbayes3': 'mrbayes',
        'fasttree2': 'fasttree',
        'neighbor-joining': 'nj', 'neighbour-joining': 'nj',
        // Spellings of the fast method. Whitespace is already removed before
        // the lookup, so "IQ-TREE fast" arrives as "iq-treefast".
        'iqtreefast': 'iqtree_fast', 'iq-treefast': 'iqtree_fast',
        'iq-tree_fast': 'iqtree_fast', 'iqtree3fast': 'iqtree_fast'
    };
    const SUPPORT_METHOD_TYPES = {
        fasttree: 'SH',
        raxml: 'BS',
        iqtree: 'UFBOOT',
        // Alan 9/17/26 - The IQ-TREE Quick Tree preset runs fixed SH-aLRT
        // support without ultrafast bootstrap, so its node labels are always
        // single SH-aLRT percentages.
        iqtree_fast: 'ALRT',
        mrbayes: 'PP'
    };

    // Alan 8/22/26 - Whitespace is removed rather than trimmed, so "IQ-TREE 2", "RAxML NG"
    // and "Fast Tree" normalize onto the same builder as their hyphenated spellings instead
    // of falling through to the value-shape fallback.
    window.normalizeTreeMethod = function (treeMethod) {
        const method = String(treeMethod == null ? '' : treeMethod).toLowerCase().replace(/\s+/g, '');
        return SUPPORT_METHOD_ALIASES[method] || method;
    };

    // Alan 8/22/26 - `options.alrtOnly` marks an IQ-TREE run that used -alrt without
    // ultrafast bootstrap: the node labels are then single SH-aLRT percentages, and reading
    // them as bootstrap gives both the wrong test and the wrong threshold. The flag is
    // resolved server-side (tree_analysis_service.resolve_tree_support_context) so the badge
    // and the Claude review cannot disagree about the same tree.
    window.classifySupportType = function (values, hasDual, treeMethod, options) {
        if (hasDual) return 'ALRT_UFBOOT';
        if (!values || !values.length) return 'none';

        const declared = SUPPORT_METHOD_TYPES[window.normalizeTreeMethod(treeMethod)];
        if (declared === 'UFBOOT' && options && options.alrtOnly) return 'ALRT';
        if (declared) return declared;

        // Genuinely unknown or legacy builder: the numbers are all there is to go on.
        if (values.some(v => v > 1.0)) {
            return values.some(v => v > 0 && v < 1.0) ? 'mixed' : 'BS';
        }
        return 'PP';
    };

    // Alan 9/23/26 - "Fade by support": each internal branch is drawn in one of three display
    // classes so a weakly supported split does not carry the same visual weight as a strongly
    // supported one. Display only -- topology, lengths, support values and the Newick are
    // untouched. The bins are per scale because the scales do not share conventions: a UFBoot
    // of 80 is weak, a classical bootstrap of 80 is decent. Opacities live here only; the
    // viewer applies them inline and the export legend draws its samples from the same table.
    const SUPPORT_FADE_LEVELS = ['weak', 'intermediate', 'strong'];
    const SUPPORT_FADE_OPACITY = { strong: 1, intermediate: 0.6, weak: 0.3 };
    const SUPPORT_FADE_BINS = {
        ALRT: { strong: 80, intermediate: 50, proportion: false },
        UFBOOT: { strong: 95, intermediate: 70, proportion: false },
        BS: { strong: 70, intermediate: 50, proportion: false },
        PP: { strong: 0.95, intermediate: 0.80, proportion: true },
        SH: { strong: 0.90, intermediate: 0.70, proportion: true }
    };

    function supportFadeLevel(value, bins) {
        if (!Number.isFinite(value) || !bins) return null;
        if (value >= bins.strong) return 'strong';
        if (value >= bins.intermediate) return 'intermediate';
        return 'weak';
    }

    function formatSupportFadeValue(value, bins) {
        if (bins && bins.proportion) return value.toFixed(2);
        return Number.isInteger(value) ? String(value) : value.toFixed(1);
    }

    // Alan 9/23/26 - Dual SH-aLRT/UFBoot is classified as an intersection of the two
    // classes, never by comparing the numbers: a branch is strong only when BOTH halves meet
    // their own strong cutoff, which is IQ-TREE's own reading (SH-aLRT >= 80 AND UFBoot >= 95).
    // 91/82 therefore follows the UFBoot bin and 62/99 follows the SH-aLRT bin.
    function dualSupportFadeLevel(alrt, ufboot) {
        const a = supportFadeLevel(alrt, SUPPORT_FADE_BINS.ALRT);
        const u = supportFadeLevel(ufboot, SUPPORT_FADE_BINS.UFBOOT);
        if (!a || !u) return null;
        return SUPPORT_FADE_LEVELS[Math.min(SUPPORT_FADE_LEVELS.indexOf(a), SUPPORT_FADE_LEVELS.indexOf(u))];
    }

    // Alan 9/23/26 - What the fading means for one support scale, for the checkbox tooltip and
    // the export legend. Null for a tree whose scale cannot be binned (none, mixed), which is
    // also how the viewer knows not to fade it.
    window.describeSupportFade = function (supportType) {
        const fmt = (value, bins) => formatSupportFadeValue(value, bins);
        if (supportType === 'ALRT_UFBOOT') {
            const a = SUPPORT_FADE_BINS.ALRT;
            const u = SUPPORT_FADE_BINS.UFBOOT;
            return {
                statistic: 'SH-aLRT / UFBoot (a branch takes the weaker of its two classes)',
                rows: [
                    { level: 'strong', text: `SH-aLRT ≥ ${a.strong} and UFBoot ≥ ${u.strong}` },
                    { level: 'intermediate', text: `SH-aLRT ≥ ${a.intermediate} and UFBoot ≥ ${u.intermediate}, not strong` },
                    { level: 'weak', text: `SH-aLRT < ${a.intermediate} or UFBoot < ${u.intermediate}` }
                ],
                opacity: SUPPORT_FADE_OPACITY
            };
        }
        const bins = SUPPORT_FADE_BINS[supportType];
        if (!bins) return null;
        const info = (window.SUPPORT_TYPE_INFO || {})[supportType] || { label: supportType };
        return {
            statistic: info.label,
            rows: [
                { level: 'strong', text: `≥ ${fmt(bins.strong, bins)}` },
                { level: 'intermediate', text: `${fmt(bins.intermediate, bins)} to < ${fmt(bins.strong, bins)}` },
                { level: 'weak', text: `< ${fmt(bins.intermediate, bins)}` }
            ],
            opacity: SUPPORT_FADE_OPACITY
        };
    };

    // Alan 10/3/26 - "Collapse weak branches": internal branches whose support is below a
    // user-chosen cutoff are contracted into polytomies, so a split the data do not support
    // is not drawn as resolved. Display only, like the zero-length contraction: the Newick,
    // tree_state.json and every edit endpoint still see the builder's binary tree. The
    // default cutoff for each scale is the fade's "strong" bin, so the two features agree on
    // what a well-supported branch is. For dual SH-aLRT/UFBoot the slider moves the UFBoot
    // cutoff and SH-aLRT stays at its conventional 80 (IQ-TREE's "SH-aLRT >= 80 and UFBoot
    // >= 95" reading). Null for a tree whose scale cannot be thresholded (none, mixed).
    window.describeSupportCollapse = function (supportType) {
        const dual = supportType === 'ALRT_UFBOOT';
        const bins = dual ? SUPPORT_FADE_BINS.UFBOOT : SUPPORT_FADE_BINS[supportType];
        if (!bins) return null;
        const info = (window.SUPPORT_TYPE_INFO || {})[supportType] || { label: supportType };
        return {
            label: dual ? 'UFBoot' : info.label,
            proportion: bins.proportion,
            min: 0,
            max: bins.proportion ? 1 : 100,
            step: bins.proportion ? 0.01 : 1,
            defaultValue: bins.strong,
            fixedAlrt: dual ? SUPPORT_FADE_BINS.ALRT.strong : null,
            format: (value) => formatSupportFadeValue(value, bins)
        };
    };

    // --- ZOOM PANIC STOP ---
    if (!window.__dikarya_zoom_panic_stop_attached) {
        window.__dikarya_zoom_panic_stop_attached = true;
        window.addEventListener('pointerup', () => {
            if (window.d3v7) {
                window.d3v7.select(window).on('mousemove.zoom', null).on('mouseup.zoom', null);
            }
        }, true);
    }

    /**
     * TreeViewerBase - Abstract base class defining the selection interface.
     * All tree viewer implementations should extend this class to ensure
     * a consistent API for the controller. Methods provide sensible no-op
     * defaults so the controller doesn't need defensive checks.
     * 
     * @interface
     */
    class TreeViewerBase {
        // =========== SELECTION STATE MANAGEMENT ===========

        /**
         * Get all currently selected nodes.
         * @returns {Array} Array of selected node objects
         */
        getSelectedNodes() { return []; }

        /**
         * Get the count of selected nodes.
         * @returns {number}
         */
        getSelectionCount() { return 0; }

        /**
         * Clear ALL selections across ALL selection sets.
         * Use after backend mutations (prune, rename, reroot) when the tree
         * structure changes and all selected node references become stale.
         */
        clearSelection() { }

        /**
         * Clear only the current temporary action selection.
         * Use before applying a new selection action to replace (not append)
         * current action selections.
         */
        clearActiveSelection() { }

        // Alan 5/11/26 - Clear visible active selections without mutating saved selection sets.
        deselectCurrentSelection() { return 0; }

        // Alan 8/24/26 - Viewer-only clade collapse. Non-destructive: no tips are removed, no
        // topology or branch length changes, nothing is persisted and nothing is recomputed.
        getSelectedCladeNodes() { return []; }
        getSelectedCladeCount() { return 0; }
        getBulkCollapseTargets() { return []; }
        getBulkExpandTargets() { return []; }
        collapseSelectedClades() { return 0; }
        expandSelectedClades() { return 0; }
        hasCollapseUndo() { return false; }
        getCollapseUndoLabel() { return null; }
        undoLastCollapseChange() { return null; }
        clearCollapseUndo() { }

        // Alan 5/12/26 - Remove pruned IDs from saved selection sets without clearing unrelated colors.
        removeIdsFromSelectionSets(ids) { return 0; }

        // Alan 5/12/26 - Apply current temporary selections to the active persistent color group.
        addCurrentSelectionToActiveColorGroup() { return 0; }

        // Alan 5/12/26 - Remove current temporary selections from the active persistent color group.
        removeCurrentSelectionFromActiveColorGroup() { return 0; }

        // Alan 5/12/26 - Clear current temporary selections from every persistent color group.
        clearCurrentSelectionColorGroups() { return 0; }

        // Alan 6/4/26 - Let implementations expose a controller-owned context-menu prune action.
        setPruneNodeHandler(fn) { }

        // Alan 11/2/26 - Let implementations expose a controller-owned, persisted context-menu reroot.
        setRerootNodeHandler(fn) { }

        // Alan 8/13/26 - Let implementations expose a controller-owned context-menu rename action.
        setRenameNodeHandler(fn) { }

        // Alan 6/4/26 - Let implementations expose a controller-owned context-menu copy-name action.
        setCopySequenceNameHandler(fn) { }

        // Alan 6/25/26 - Let implementations expose a controller-owned iNaturalist-number copy action.
        setCopyInaturalistNumbersHandler(fn) { }

        /**
         * Perform a bulk selection action.
         * @param {string} action - One of: 'all', 'none', 'inverse', 'all-leaves', 'all-internal', 'select-filtered'
         * @param {Function|null} predicate - Optional filter function for 'select-filtered'
         * @returns {boolean} True if action was handled
         */
        selectionAction(action, predicate = null) { return false; }

        // =========== SELECTION SET MANAGEMENT ===========

        /**
         * Get names of all available selection sets.
         * @returns {string[]}
         */
        getSelectionSetNames() { return []; }

        /**
         * Set the active selection set for editing.
         * @param {string} name - Name of set to activate
         * @returns {boolean} True if set was activated
         */
        setActiveSelectionSet(name) { return false; }

        /**
         * Get the currently active selection set name.
         * @returns {string}
         */
        getActiveSelectionSet() { return 'Default'; }

        /**
         * Create a new named selection set.
         * @param {string} name - Name for the new set
         * @returns {boolean} True if created
         */
        createSelectionSet(name) { return false; }

        /**
         * Delete a named selection set.
         * @param {string} name - Name of set to delete
         * @returns {boolean} True if deleted
         */
        deleteSelectionSet(name) { return false; }

        /**
         * Get the color assigned to a selection set.
         * @param {string} name - Set name
         * @returns {string|null} CSS color or null
         */
        getSelectionSetColor(name) { return null; }

        // Alan 5/12/26 - Let callers persist user-chosen colors for color groups.
        setSelectionSetColor(name, color) { return false; }

        // Alan 5/12/26 - Let the toolbar suggest a distinct default color for new groups.
        suggestSelectionSetColor() { return '#1f77b4'; }

        // =========== RENDERING & LAYOUT ===========

        /**
         * Render the tree from Newick string.
         * @param {string} newick - Newick format tree string
         */
        async render(newick) { }

        /**
         * Update the tree layout.
         * @param {string|null} layout - 'linear' or 'radial'
         * @param {boolean|null} alignTips - Whether to align tip labels
         */
        updateLayout(layout, alignTips) { }

        /**
         * Update tree spacing.
         * @param {number} xDelta - Horizontal spacing delta
         * @param {number} yDelta - Vertical spacing delta
         */
        updateSpacing(xDelta, yDelta) { }

        // Alan 8/28/26 - Camera zoom is separate from figure spacing and shares D3 touch state.
        zoomCamera(factor) { return false; }

        // Alan 7/17/26 - Let saved display preferences replace spacing instead of accumulating it across tree redraws.
        setSpacingState(x, y) { }

        // Alan 10/20/26 - Horizontal width as a percentage of the width that fits the pane.
        getHorizontalPercent() { return 100; }
        setHorizontalPercent(percent, options) { return 100; }
        stepHorizontalPercent(direction) { return 100; }
        /** Widen the tree until one clade fills the pane, and scroll to it. */
        stretchCladeToWidth(node) { return null; }

        // Alan 8/28/26 - Expose the mobile mode and node-menu bridge through the common viewer contract.
        /** Switch touch interaction between camera navigation and deliberate selection. */
        setMobileInteractionMode(mode) { }

        /** Open the existing node action menu for the most recently tapped touch target. */
        openMobileNodeActions() { return false; }

        /** Close the touch-oriented presentation of the existing node action menu. */
        closeMobileNodeActions() { }

        /**
         * Set viewer options.
         * @param {Object} newOpts - Options to merge
         */
        setOptions(newOpts) { }

        /**
         * Get tree statistics.
         * @returns {Object} Stats object with supportType, maxSupport, etc.
         */
        getStats() { return { supportType: 'none', maxSupport: 0 }; }

        // Alan 5/9/26 - Add a public metric-filter stats hook so the controller can size sequence filter sliders from the loaded tree.
        // Alan 12/31/26 - Fold identical tips (stubs for the no-op viewer).
        setFoldIdentical() { return this.getSequenceFilterStats(); }
        getFoldableTipCount() { return 0; }
        getSequenceFilterStats() { return { totalTips: 0, visibleTips: 0, hiddenTips: 0, metricTips: 0, metricsAvailable: false }; }

        // Alan 5/9/26 - Add a public metric-filter setter so toolbar sliders can hide tips without mutating the saved tree.
        setSequenceFilterOptions(newOpts) { return this.getSequenceFilterStats(); }

        // Alan 5/9/26 - Add a public reset hook for restoring all metric-filtered tips in the viewer.
        resetSequenceFilters() { return this.getSequenceFilterStats(); }

        /**
         * Fit the tree to the viewport.
         */
        fitToView() { }

        /**
         * Toggle support value display.
         * @param {boolean} show - Whether to show support values
         */
        toggleSupport(show) { }

        /**
         * Apply text filter to highlight matching nodes.
         * @param {string} text - Filter text
         */
        applyFilter(text) { }

        /**
         * Apply text sizing based on zoom level.
         */
        applyTextSizing() { }
        // Alan 8/17/26 - Let implementations expose the independent tip-label offset.
        setTipLabelGap(value) { }

        /**
         * Sort/ladderize nodes.
         * @param {string} mode - 'asc', 'desc', or 'original'
         */
        sortNodes(mode) { }

        /**
         * Get node ID from a DOM event.
         * @param {Event} event - Click or similar event
         * @returns {string|null} Node ID or null
         */
        getNodeIdFromEvent(event) { return null; }

        /**
         * Export current tree as Newick string.
         * @returns {string} Newick format string
         */
        getNewickString() { return ''; }

        /**
         * Export tree visualization as SVG.
         */
        exportSVG() { }

        /**
         * Export tree visualization as PNG.
         */
        exportPNG() { }
    }

    // Expose the base class globally for potential extension
    window.TreeViewerBase = TreeViewerBase;

    class DikaryaTreeViewer extends TreeViewerBase {
        constructor(elementId, callbacks, initialOptions) {
            super(); // Call base class constructor
            this.elementId = elementId;
            this.container = document.getElementById(elementId);
            this.callbacks = callbacks || {};
            this.options = Object.assign({
                showSupport: true,
                // Alan 9/23/26 - Fade internal branches by their support class (on by default).
                supportFade: true,
                // Alan 10/20/26 - Draw extreme branches shortened with a // mark (on by default).
                breakLongBranches: true,
                ppThreshold: 0.9,
                bootstrapThreshold: 70,
                minTips: 0,
                // Alan 5/9/26 - Track view-only MycoMap metric filters separately from destructive prune actions.
                queryCoverThreshold: 0,
                // Alan 5/9/26 - Track view-only MycoMap subject coverage filters separately from destructive prune actions.
                subjectCoverThreshold: 0,
                // Alan 7/20/26 - Treat identity as a maximum so lowering the slider removes the most similar hits first.
                identityMaximum: 100,
                // Alan 5/9/26 - Store per-sequence BLAST metrics passed from the job metadata.
                sequenceMetrics: [],
                // Alan 9/24/26 - Type-specimen records for this job (window.TYPE_SPECIMENS).
                typeSpecimens: {},
                supportBasePx: 9,
                tipBasePx: 12,
                layout: 'linear',
                alignTips: false
            }, initialOptions);
            // Alan 8/17/26 - Track tip-label spacing independently from branch spacing.
            this.tipLabelGap = 2;
            // Alan 5/9/26 - Build a lookup once so tree tips can be matched to stored BLAST metrics quickly.
            this.sequenceMetricMap = this._buildSequenceMetricMap(this.options.sequenceMetrics);
            // Alan 12/12/26 - Tips whose metadata says GenBank (record_provenance() on the server),
            // so a bare "MO123456" in their label is read as an accession, not a Mushroom Observer id.
            this.genbankProvenanceKeys = this._buildGenbankProvenanceKeys(this.options.sequenceMetrics);
            // Alan 9/24/26 - Keep only object-shaped maps so a missing or malformed payload means
            // "no type specimens" rather than a render error.
            const typeSpecimens = this.options.typeSpecimens || {};
            this.typeSpecimens = {
                records: typeSpecimens.records && typeof typeSpecimens.records === 'object' ? typeSpecimens.records : {},
                names: typeSpecimens.names && typeof typeSpecimens.names === 'object' ? typeSpecimens.names : {}
            };
            this.typeSpecimenCount = 0;
            // Alan 10/5/26 - Suspected dirty read ends, keyed by alignment header (window.DIRTY_READS).
            const dirtyReads = this.options.dirtyReads || {};
            this.dirtyReadNames = dirtyReads.names && typeof dirtyReads.names === 'object' ? dirtyReads.names : {};
            this.dirtyReadCount = 0;

            this.tree = null;
            this.exportTree = null;
            this.newick = null;
            this.allNodes = []; // Node Cache

            // State - Persistent Color Groups
            // Alan 5/12/26 - selectionSets is retained as the saved storage name, but now means color groups.
            this.selectionSets = { 'Default': new Set() };
            // Alan 5/12/26 - Persist user-selected colors separately from group membership.
            this.selectionSetColors = { 'Default': '#1f77b4' };
            this.activeSelectionSet = 'Default';
            // Alan 6/2/26 - Focal/sequence-of-interest tip, highlighted directly from durable
            // state (not via the user-editable Default color group). Set via setFocalTip().
            this.focalTipName = null;
            // Alan 5/12/26 - Track temporary action selection separately from persistent color groups.
            this.currentSelectionIds = new Set();
            // Alan 5/11/26 - Track locally hidden current selections so Deselect does not mutate color groups.
            this.hiddenSelectionIds = new Set();
            // Alan 8/24/26 - Selected INTERNAL nodes are tracked separately, by the same stable
            // descendant-tip ID the backend uses for rotate/prune/reroot. currentSelectionIds keys
            // on _getNodeId(), which for an internal node is its support label ("100") and is
            // therefore shared by dozens of unrelated clades -- fine for highlighting, useless as
            // an identity for "collapse exactly the clades I picked".
            this.selectedCladeIds = new Set();
            // Alan 8/24/26 - Resolving those IDs back to nodes costs a traversal that hashes
            // each clade's descendant tips, and the context menu asks for the target set once
            // per label and per enabled/disabled check. The revision counter lets one menu
            // open share a single resolution; it is bumped wherever the selection or the
            // parsed tree changes.
            this._cladeSelectionRevision = 0;
            this._cladeNodeCache = null;
            // Alan 8/24/26 - One-slot record of the last collapse/expand so the viewer can undo it.
            // Collapse is transient display state (node.collapsed), so this never touches the server.
            this._collapseUndo = null;
            // Alan 8/24/26 - Set while a bulk collapse/expand runs so phylotree's per-node
            // 'collapsed' event does not record N single-node undo entries over the bulk one.
            this._bulkCollapseInProgress = false;
            // Color palette from d3.schemeCategory10 for persistent color groups
            this._selectionColors = [
                '#1f77b4', '#ff7f0e', '#2ca02c', '#d62728', '#9467bd',
                '#8c564b', '#e377c2', '#7f7f7f', '#bcbd22', '#17becf'
            ];
            // Alan 5/12/26 - Backward-compatible selectedIds now means temporary action selection.
            Object.defineProperty(this, 'selectedIds', {
                get: () => this.currentSelectionIds,
                set: (val) => { this.currentSelectionIds = val instanceof Set ? val : new Set(val || []); }
            });

            // Spacing State (relative to default)
            // Alan 10/20/26 - Only y is still read. Horizontal width is horizontalPercent below;
            // x stays so a saved preference or caller that still passes it is harmless.
            this.spacingState = { x: 0, y: 0 };
            // Alan 7/17/26 - Apply automatic large-tree spacing only once so backend redraws retain the current viewer spacing.
            this.automaticSpacingInitialized = false;
            this.spacingTimeout = null;
            // Alan 10/20/26 - Horizontal width (see HORIZONTAL_PERCENT_STEPS). horizontalPercent
            // is what is drawn; savedHorizontalPercent is the reader's own choice, which a clade
            // stretch leaves alone so a momentary view is never written into saved preferences.
            this.horizontalPercent = 100;
            this.savedHorizontalPercent = 100;
            // Width of everything right and left of the branches (offset, tip labels, clade
            // annotations) as last measured; null until the first draw has been measured.
            this._nonBranchWidthPx = null;
            this._lastPaneWidth = 0;
            this._fitCheckTimer = null;
            this._paneResizeTimer = null;
            this._paneResizeObserver = null;
            // Alan 10/20/26 - Branches drawn shortened, from _computeLongBranchBreaks().
            this.longBranchBreaks = [];
            this._branchBreakDrawPending = false;

            // Zoom/UI state
            this.cachedZoomNode = null;
            this.zoomObserver = null;
            this.zoomObservedNodes = [];
            this.rafPending = false;
            this.supportLabelsTimer = null;
            this.lastStats = { supportType: 'none', maxSupport: 0 };
            this.baseSpacing = { x: 20, y: 20 }; // Phylotree fixed_width values (per-node/per-level)
            // Alan 8/16/26 - Track active box-drag state, modifier memory, and removable listeners in one place.
            // The old toggleable "mode" flag is gone: left-drag on empty background always draws the box.
            this.boxSelectState = { drag: null, pointerDownListener: null, contextMenuListener: null, modifierKeyDownListener: null, modifierKeyUpListener: null, modifiers: { alt: false, ctrl: false, meta: false, lastAltDownAt: 0, lastCtrlDownAt: 0, lastMetaDownAt: 0 }, suppressContextMenuUntil: 0 };
            // Alan 8/28/26 - Touch defaults to map-like navigation; explicit Select mode owns
            // selection gestures without feeding camera movement back into spacingState.
            this.mobileInteractionMode = 'navigate';
            this.mobileTouchState = {
                pointers: new Map(), pointerDownListener: null, pointerMoveListener: null,
                pointerUpListener: null, pointerCancelListener: null,
                suppressClickUntil: 0, suppressClickTarget: null, lastTargetNode: null,
                menuDismissListener: null,
                menuActionListener: null
            };
            // Alan 6/2/26 - Controller-supplied handler invoked by the native menu's "Rotate node" item.
            this._onRotateNode = null;
            // Alan 11/2/26 - Controller-supplied handler for the menu's saved "Reroot on this node" item.
            this._onRerootNode = null;
            // Alan 7/17/26 - Controller-supplied handler receives the clicked node and the exact context-menu prune targets.
            this._onPruneNode = null;
            // Alan 8/13/26 - Controller-supplied handler opens Rename for a single selected tip.
            this._onRenameNode = null;
            // Alan 6/4/26 - Controller-supplied handler invoked by the native menu's "Copy sequence name" item.
            this._onCopySequenceName = null;
            // Alan 6/25/26 - Controller-supplied handler invoked by the native menu's iNaturalist-number copy item.
            this._onCopyInaturalistNumbers = null;
            // Alan 7/16/26 - Controller-supplied handler refreshes selected source observations through Mycomap.
            this._onRefreshMycomapRecords = null;
            // Alan 8/15/26 - Persistent layered clade annotations. Membership is stored by
            // canonical leaf ID only; every coordinate is recomputed from the live SVG on redraw.
            this.annotationLayers = [];
            this.cladeAnnotations = [];
            // Alan 8/15/26 - Trailing-debounce handle so a burst of layout/zoom changes redraws once.
            this.annotationRedrawTimer = null;
            // Alan 8/15/26 - Cache measured label widths across redraws, keyed by text plus font.
            this.annotationTextWidthCache = new Map();
            // Alan 8/15/26 - Last computed per-annotation clade validity, read by the manager.
            this.annotationValidity = new Map();
            // Alan 8/15/26 - True only while an annotation group is present in the SVG, so the
            // redraw scheduler can no-op entirely on trees that have never had annotations.
            this._annotationsDrawn = false;
            // Alan 8/15/26 - Controller-supplied handler opens the annotation editor for a clade.
            this._onAddCladeAnnotation = null;
            // Alan 8/21/26 - Controller-supplied handler opens the editor for one drawn annotation,
            // so a right-click on the bracket or label itself edits exactly that annotation.
            this._onEditCladeAnnotation = null;
        }

        // Alan 8/15/26 - Let the controller own the annotation editor while the item lives in
        // phylotree's native internal-node menu, rather than adding a second context-menu system.
        setAddCladeAnnotationHandler(fn) {
            this._onAddCladeAnnotation = typeof fn === 'function' ? fn : null;
        }

        // Alan 8/21/26 - Same arrangement for editing a drawn annotation directly: the viewer
        // knows which annotation was clicked, the controller owns the editor modal.
        setEditCladeAnnotationHandler(fn) {
            this._onEditCladeAnnotation = typeof fn === 'function' ? fn : null;
        }

        // Alan 6/2/26 - Let the controller own the rotate action while the item lives in phylotree's native node menu.
        setRotateNodeHandler(fn) {
            this._onRotateNode = typeof fn === 'function' ? fn : null;
        }

        // Alan 11/2/26 - Let the controller own rerooting from the node menu, so it goes through
        // the backend like the toolbar's reroot mode instead of phylotree's browser-only reroot.
        setRerootNodeHandler(fn) {
            this._onRerootNode = typeof fn === 'function' ? fn : null;
        }

        // Alan 6/4/26 - Let the controller own pruning while the item lives in phylotree's native node menu.
        setPruneNodeHandler(fn) {
            this._onPruneNode = typeof fn === 'function' ? fn : null;
        }

        // Alan 8/13/26 - Let the controller reuse its existing rename modal from the native tip menu.
        setRenameNodeHandler(fn) {
            this._onRenameNode = typeof fn === 'function' ? fn : null;
        }

        // Alan 6/4/26 - Let the controller own clipboard copying while the item lives in phylotree's native node menu.
        setCopySequenceNameHandler(fn) {
            this._onCopySequenceName = typeof fn === 'function' ? fn : null;
        }

        // Alan 6/25/26 - Let the controller own iNaturalist-number clipboard copying from the native node menu.
        setCopyInaturalistNumbersHandler(fn) {
            this._onCopyInaturalistNumbers = typeof fn === 'function' ? fn : null;
        }

        // Alan 7/16/26 - Let the controller own API-backed Mycomap refreshes from the native tip menu.
        setRefreshMycomapRecordsHandler(fn) {
            this._onRefreshMycomapRecords = typeof fn === 'function' ? fn : null;
        }

        // Alan 8/28/26 - Coordinate the wrapper touch mode and reuse phylotree's existing node action menu.
        setMobileInteractionMode(mode) {
            const next = mode === 'select' ? 'select' : 'navigate';
            this.mobileInteractionMode = next;
            this._cancelBoxSelectDrag();
            this.mobileTouchState?.pointers?.clear();
            this.container?.classList.toggle('mobile-select-mode', next === 'select');
            return next;
        }

        openMobileNodeActions() {
            const node = this.mobileTouchState?.lastTargetNode;
            if (!node || !this.tree?.display?.handle_node_click || !this.container) return false;
            const rect = this.container.getBoundingClientRect();
            document.body.classList.add('tree-mobile-node-menu-open');
            this.tree.display.handle_node_click(node, {
                clientX: rect.left + Math.min(rect.width * 0.5, 240),
                clientY: rect.top + Math.min(rect.height * 0.5, 240)
            });
            this._attachMobileMenuDismissListener();
            return true;
        }

        closeMobileNodeActions() {
            this._closeMobileNodeMenu();
        }

        _attachMobileMenuDismissListener() {
            const state = this.mobileTouchState;
            if (!state || state.menuDismissListener) return;
            state.menuDismissListener = (event) => {
                const menu = this.container?.querySelector('.phylotree-context-menu');
                if (menu?.contains(event.target)) return;
                this._closeMobileNodeMenu();
            };
            state.menuActionListener = (event) => {
                const menu = this.container?.querySelector('.phylotree-context-menu');
                if (!menu?.contains(event.target)) return;
                // Let phylotree's action handler finish before removing the shared mobile state.
                setTimeout(() => this._closeMobileNodeMenu(), 0);
            };
            setTimeout(() => document.addEventListener('pointerdown', state.menuDismissListener, true), 0);
            document.addEventListener('click', state.menuActionListener);
        }

        _closeMobileNodeMenu() {
            const menu = this.container?.querySelector('.phylotree-context-menu');
            if (menu) menu.style.display = 'none';
            document.body.classList.remove('tree-mobile-node-menu-open');
            const state = this.mobileTouchState;
            if (state?.menuDismissListener) {
                document.removeEventListener('pointerdown', state.menuDismissListener, true);
                state.menuDismissListener = null;
            }
            if (state?.menuActionListener) {
                document.removeEventListener('click', state.menuActionListener);
                state.menuActionListener = null;
            }
        }

        // Alan 6/2/26 - Highlight the focal/sequence-of-interest tip directly from durable state,
        // independent of the user-editable color groups. Re-styles in place (no full redraw).
        setFocalTip(name) {
            const next = (typeof name === 'string' && name) ? name : null;
            if (this.focalTipName === next) return;
            this.focalTipName = next;
            // Alan 12/31/26 - The sequence of interest keeps its own row when identical tips are folded.
            // Unfolded, this only recounts what the button would hide.
            if (this.tree) this._applySequenceFilters({ updateDisplay: Boolean(this.options.foldIdentical) });
            if (this.tree && typeof this._updateNodeStylesOnly === 'function') this._updateNodeStylesOnly();
        }

        // Alan 9/24/26 - renderOptions.sortMode applies a Sort mode before the first draw, so
        // a reload that keeps the user's sort renders once instead of drawing and re-sorting.
        async render(newick, renderOptions = {}) {
            this.newick = newick;
            this.exportTree = null;
            if (!this.container) return;

            // 1. CLEAR & SETUP
            this.container.innerHTML = '';

            if (!window.d3v7) {
                this.container.innerHTML = '<div class="p-4 bg-red-50 text-red-800 rounded">D3 v7 is required.</div>';
                return;
            }
            const phylotreeLib = window.phylotree;
            if (!phylotreeLib) {
                this.container.innerHTML = '<div class="p-4 bg-red-50 text-red-800 rounded">Phylotree library not loaded.</div>';
                return;
            }

            // Alan 12/23/26 - Which nodes the user has rotated (tree_state's rotated_node_ids); the
            // zero-length grouping below orders polytomies itself and has to honour them.
            this._isRotatedNode = typeof renderOptions.isRotatedNode === 'function'
                ? renderOptions.isRotatedNode : null;

            // 2. CREATE TREE
            this.tree = new phylotreeLib.phylotree(newick);

            // Alan 8/24/26 - Refuse to render a model the parser never actually built.
            // Throwing here reaches loadTreeNow()'s catch in tree_viewer_controller.js,
            // which prints the reason into the container and ships it to the server log,
            // so a corrupt tree/tree_original.newick is a legible failure rather than an
            // empty canvas that looks like a tree with nothing in it.
            const parseFailure = describeTreeParseFailure(this.tree);
            if (parseFailure) {
                this.tree = null;
                this.allNodes = [];
                throw new Error(parseFailure);
            }

            // Tree builders resolve zero-length polytomies into arbitrary binary ladders. Compact
            // each complete zero-length tip component before recording "original" order, so
            // Sort -> Original and later reloads both retain the useful grouped presentation.
            this._groupZeroLengthPolytomies();
            // Keep the full topology for Newick export. Support collapse changes
            // only the live display hierarchy and must not discard weak splits.
            if (this.options.supportCollapse) {
                this.exportTree = new phylotreeLib.phylotree(this.tree.getNewick());
            }
            // Alan 10/3/26 - Then, when enabled, contract branches below the support cutoff.
            this._collapseWeakSupportBranches();

            // Tag original order per-parent for correct restoration
            this.tree.traverse_and_compute(n => {
                // Alan 7/15/26 - Hide MAFFT and RiC annotations while retaining the saved tip ID for tree edits.
                const data = n.data || n;
                const isTip = !n.children || n.children.length === 0;
                const displayName = isTip ? cleanTipDisplayName(data.name) : data.name;
                // Alan 12/3/26 - Keep the form with the MycoMap id too, for the node styler to
                // show when another tip on screen has the same shortened label.
                if (isTip && typeof data.name === 'string' && !data.__mycomap_full) {
                    const fullName = cleanTipDisplayName(data.name, { keepMycomapIds: true });
                    if (fullName !== displayName) {
                        data.__mycomap_full = fullName;
                        data.__mycomap_short = displayName;
                    }
                }
                if (typeof data.name === 'string' && displayName !== data.name) {
                    const originalName = data.name;
                    if (!data.__original_name) data.__original_name = originalName;
                    if (!n.__original_name) n.__original_name = originalName;
                    data.name = displayName;
                    if (n.name !== undefined) n.name = displayName;
                }
                // Alan 7/17/26 - Register a count-aware prune item that passes the same resolved nodes used by its label.
                if (n.parent) {
                    n.menu_items = n.menu_items || [];
                    // Alan 8/17/26 - Priority custom item: phylotree renders the optional fifth-field items
                    // before its built-in collapse/selection actions.
                    n.menu_items.unshift([
                        (node) => {
                            // Alan 8/21/26 - Label the item for the membership it will actually
                            // annotate, which may be the selected clade rather than the clicked tip.
                            const memberIds = this.getAnnotationTargetLeafIds(node);
                            const count = this.getAnnotationsForMemberIds(memberIds).length;
                            if (count === 1) return 'Edit annotation…';
                            if (count > 1) return `Edit annotations… (${count})`;
                            return this._isSelectionAnnotationTarget(node)
                                // Alan 8/21/26 - Say so when the action will use the selection.
                                ? `Add annotation to ${memberIds.length} selected…`
                                : 'Add annotation…';
                        },
                        (node) => {
                            // Alan 8/21/26 - Annotate the selected clade when the clicked tip is part of it.
                            const memberIds = this.getAnnotationTargetLeafIds(node);
                            const annotationIds = this.getAnnotationsForMemberIds(memberIds)
                                .map((annotation) => annotation.id).filter(Boolean);
                            if (typeof this._onAddCladeAnnotation === 'function') {
                                this._onAddCladeAnnotation(node, memberIds, {
                                    annotationIds,
                                    // Alan 8/21/26 - Let a multi-tip selection default to Clade line.
                                    defaultType: this.getDefaultAnnotationType(node, memberIds)
                                });
                            }
                        },
                        (node) => !window.VIEW_ONLY && Boolean(node.parent)
                            && this.getDescendantLeafIds(node).length > 0,
                        false,
                        true
                    ], [
                        // Alan 8/17/26 - Keep an explicit creation path once one or more
                        // annotations already occupy this incoming branch.
                        () => 'Add another annotation…',
                        (node) => {
                            // Alan 8/21/26 - Stack onto the same membership the primary item uses.
                            const memberIds = this.getAnnotationTargetLeafIds(node);
                            if (typeof this._onAddCladeAnnotation === 'function') {
                                this._onAddCladeAnnotation(node, memberIds, {
                                    forceAdd: true,
                                    // Alan 8/21/26 - Let a multi-tip selection default to Clade line.
                                    defaultType: this.getDefaultAnnotationType(node, memberIds)
                                });
                            }
                        },
                        (node) => !window.VIEW_ONLY && Boolean(node.parent)
                            // Alan 8/21/26 - Offer stacking against the resolved membership.
                            && this.getAnnotationsForMemberIds(
                                this.getAnnotationTargetLeafIds(node)
                            ).length > 0,
                        false,
                        true
                    ]);
                    n.menu_items.push([
                        // Alan 7/17/26 - Show how many terminal sequences the context action will remove.
                        (node) => this._getPruneMenuLabel(node),
                        // Alan 7/17/26 - Prune all selected tips when multiple tips are selected, otherwise prune the clicked node.
                        (node) => {
                            // Alan 7/17/26 - Resolve targets at click time so the action remains aligned with the displayed menu count.
                            const nodes = this._getContextPruneNodes(node);
                            // Alan 7/17/26 - Give the controller the resolved bulk target list for the backend prune request.
                            if (typeof this._onPruneNode === 'function') this._onPruneNode(node, nodes);
                        },
                        () => !window.VIEW_ONLY
                    ]);
                    // Alan 11/2/26 - Replaces phylotree's built-in "Reroot on this node" (disabled via
                    // 'reroot': false below), which rerooted only the browser's copy: nothing was
                    // saved, and every clade on the new root path then hashed to an ID the server's
                    // tree lacks, so Rotate failed with "Unknown internal node" (job 342b8d1f).
                    n.menu_items.push([
                        () => 'Reroot on this node',
                        (node) => { if (typeof this._onRerootNode === 'function') this._onRerootNode(node); },
                        () => !window.VIEW_ONLY && typeof this._onRerootNode === 'function'
                    ]);
                    // Alan 8/13/26 - Put Rename below Prune for an unselected tip or the sole selected tip.
                    if (!n.children || n.children.length === 0) {
                        n.menu_items.push([
                            () => 'Rename 1 node',
                            (node) => {
                                const renameNode = this._getContextRenameNode(node);
                                if (renameNode && typeof this._onRenameNode === 'function') this._onRenameNode(renameNode);
                            },
                            (node) => !window.VIEW_ONLY && Boolean(this._getContextRenameNode(node))
                        ]);
                    }
                }
                // Alan 7/14/26 - Copy the clicked sequence name or all visible selected sequence names from terminal nodes.
                if (!n.children || n.children.length === 0) {
                    n.menu_items = n.menu_items || [];
                    n.menu_items.push([
                        (node) => this._getSequenceNameCopyMenuLabel(node),
                        (node) => {
                            const nodes = this._getContextSequenceNameNodes(node);
                            if (typeof this._onCopySequenceName === 'function') this._onCopySequenceName(node, nodes);
                        },
                        (node) => this._getContextSequenceNameNodes(node).length > 0
                    ]);
                    // Alan 6/25/26 - Offer iNaturalist-number copying when the clicked tip or selected tips expose observation IDs.
                    n.menu_items.push([
                        (node) => this._getInaturalistCopyMenuLabel(node),
                        (node) => {
                            const numbers = this._getContextInaturalistNumbers(node);
                            if (typeof this._onCopyInaturalistNumbers === 'function') this._onCopyInaturalistNumbers(node, numbers);
                        },
                        (node) => this._getContextInaturalistNumbers(node).length > 0
                    ]);
                    // Alan 7/16/26 - Refresh one clicked or multiple selected iNaturalist/Mushroom Observer records in Mycomap.
                    n.menu_items.push([
                        (node) => this._getMycomapRefreshMenuLabel(node),
                        (node) => {
                            const nodes = this._getContextMycomapRecordNodes(node);
                            if (typeof this._onRefreshMycomapRecords === 'function') this._onRefreshMycomapRecords(node, nodes);
                        },
                        (node) => !window.VIEW_ONLY && this._getContextMycomapRecordReferences(node).length > 0
                    ]);
                    // Alan 12/12/26 - The tip's record card (tree_tip_records.js), pinned open: the
                    // way to reach it on touch screens, where there is no hover.
                    n.menu_items.push([
                        () => 'Show record card',
                        (node) => window.DikaryaTipRecords?.showCardForNode(node, { pinned: true }),
                        (node) => Boolean(window.DikaryaTipRecords?.hasCardForNode?.(node))
                    ]);
                    // Alan 12/31/26 - Share a frozen picture of the tree centered on this tip, as an
                    // iNaturalist or Mushroom Observer comment or a plain link. Offered for every tip;
                    // it used to need an observation (partials/comment_image_modal.html).
                    n.menu_items.push([
                        () => 'Share tree around this',
                        (node) => window.DikaryaCommentImage?.open(this._getNodeId(node)),
                        (node) => Boolean(window.DikaryaCommentImage && this._getNodeId(node))
                    ]);
                    // Alan 12/12/26 - Pan the collection-site map to this tip (tree_map_view.js).
                    // Alan 12/12/26 - When the clicked tip is part of a multi-tip selection (e.g. a
                    // clade picked with "All descendant branches"), map the whole selection instead,
                    // as Prune and Copy already act on the selection the click belongs to.
                    n.menu_items.push([
                        (node) => {
                            const count = this._getContextSelectedLeaves(node).length;
                            return count > 1 ? `Show ${count} selected tips on map` : 'Show on map';
                        },
                        (node) => {
                            const selected = this._getContextSelectedLeaves(node);
                            if (selected.length > 1) window.DikaryaTreeMap?.showNodes(selected, 'of the selection');
                            else window.DikaryaTreeMap?.showNodes(node);
                        },
                        // Alan 12/12/26 - Offered when this tip, or the selection it belongs to, links a record.
                        (node) => Boolean(window.DikaryaTreeMap?.isAvailable()
                            && (window.DikaryaTipRecords?.refsForNode(node).length
                                || this._getContextSelectedLeaves(node).some(leaf => window.DikaryaTipRecords?.refsForNode(leaf).length)))
                    ]);
                }
                // Alan 8/17/26 - Annotation actions are registered for every parented node above;
                // internal-node-specific registration here now only adds rotation.
                if (n.children) {
                    n.children.forEach((c, i) => c.__original_index = i);
                    // Alan 6/2/26 - Register "Rotate node" as a native phylotree internal-node menu item so it
                    // coexists with Collapse/Select instead of being shadowed by a capture-phase handler.
                    if (n.children.length >= 2) {
                        n.menu_items = n.menu_items || [];
                        n.menu_items.push([
                            () => 'Rotate node',
                            (node) => { if (typeof this._onRotateNode === 'function') this._onRotateNode(node); },
                            (node) => Boolean(node.children && node.children.length >= 2)
                        ]);
                        // Alan 10/20/26 - Widen the tree until this clade fills the screen (a view
                        // only; Fit returns). Named "Stretch", not "Expand": phylotree's Expand
                        // Clade already means un-collapse.
                        n.menu_items.push([
                            () => 'Stretch clade to screen width',
                            (node) => this.stretchCladeToWidth(node),
                            (node) => this.options.layout !== 'radial' && !node.collapsed
                                && this._visibleDescendantTips(node).length >= 2
                        ]);
                        // Alan 12/12/26 - Filter the collection-site map to this clade's tips.
                        n.menu_items.push([
                            () => 'Show clade on map',
                            (node) => window.DikaryaTreeMap?.showNodes(node),
                            (node) => Boolean(window.DikaryaTreeMap?.isAvailable()
                                && window.DikaryaTreeMap.countLinkedLeaves(node) > 0)
                        ]);
                        // Alan 8/24/26 - Bulk collapse/expand of the SELECTED clades. These act on
                        // the selection, not on the clicked node, so they are registered on every
                        // internal node and only appear once two or more clades are selected -- a
                        // single clade is already served by phylotree's own Collapse Clade item.
                        // They are priority items so they sit next to it rather than at the bottom.
                        //
                        // Three items rather than one toggle: when the selected clades are all
                        // expanded (or all collapsed) one unambiguous counted action is clearer,
                        // and when the selection is MIXED a toggle would have to guess, so both
                        // directions are offered explicitly.
                        n.menu_items.push([
                            () => {
                                const collapseCount = this.getBulkCollapseTargets().length;
                                if (collapseCount) {
                                    return `Collapse ${collapseCount} Clade${collapseCount === 1 ? '' : 's'}`;
                                }
                                const expandCount = this.getBulkExpandTargets().length;
                                return `Expand ${expandCount} Clade${expandCount === 1 ? '' : 's'}`;
                            },
                            () => {
                                if (this.getBulkCollapseTargets().length) this.collapseSelectedClades();
                                else this.expandSelectedClades();
                            },
                            () => this.getSelectedCladeCount() >= 2
                                && !(this.getBulkCollapseTargets().length && this.getBulkExpandTargets().length),
                            false,
                            true
                        ], [
                            () => 'Collapse Selected Clades',
                            () => this.collapseSelectedClades(),
                            () => this.getSelectedCladeCount() >= 2
                                && Boolean(this.getBulkCollapseTargets().length)
                                && Boolean(this.getBulkExpandTargets().length),
                            () => this.getBulkCollapseTargets().length === 0,
                            true
                        ], [
                            () => 'Expand Selected Clades',
                            () => this.expandSelectedClades(),
                            () => this.getSelectedCladeCount() >= 2
                                && Boolean(this.getBulkCollapseTargets().length)
                                && Boolean(this.getBulkExpandTargets().length),
                            () => this.getBulkExpandTargets().length === 0,
                            true
                        ]);
                        // Alan 8/17/26 - Annotation creation now stays in the shared priority menu above.
                    }
                }
            });

            // 2b. Cache Nodes & Compute Metadata (Flatten operations)
            this._cacheNodes();

            // Alan 7/17/26 - Give large trees more initial vertical room so tip labels do not appear crowded.
            this._initializeAutomaticSpacing();

            // 2c. Initial Selection Processing
            // Alan 5/12/26 - Full tree reload clears only temporary action selection; color groups restore below.
            this.currentSelectionIds.clear();
            // Alan 5/12/26 - Reset transient hidden state tied to temporary action selection.
            this.hiddenSelectionIds.clear();
            // Alan 8/24/26 - A reload replaces every node object, so both the clade registry and
            // the collapse undo entry (which holds node references) describe a tree that is gone.
            this.selectedCladeIds.clear();
            this._collapseUndo = null;
            this._invalidateCladeSelection();

            // 3. COMPUTE STATS
            this.lastStats = this._computeSupportStats();
            // Alan 10/3/26 - Collapsing can remove every supported node; the tree's support
            // scale is still the one it was built with, so the badge and controls keep it.
            if (this.supportCollapseState) this.lastStats.supportType = this.supportCollapseState.supportType;
            if (this.container) this.container.__treeStats = this.lastStats;

            // Alan 5/9/26 - Apply any existing sequence metric filter state before the first draw.
            this._applySequenceFilters({ updateDisplay: false });

            // Alan 9/24/26 - No display exists yet, so this only reorders the children.
            const sortMode = renderOptions && renderOptions.sortMode;
            if (sortMode && sortMode !== 'original') this._resortChildren(sortMode);

            // 4. DRAW
            this._draw();
        }

        /**
         * Traverses tree once to populate flat cache and pre-compute metadata.
         * Replaces multiple ad-hoc traversals.
         */
        _cacheNodes() {
            if (!this.tree) {
                this.allNodes = [];
                return;
            }

            // ALWAYS use manual traversal to ensure we get a proper array
            // this.tree.get_nodes() might return a generator or non-array
            this.allNodes = [];
            this.tree.traverse_and_compute(n => this.allNodes.push(n));

            // Post-order helper for leaf count
            // We can't rely on allNodes order being post-order, so we recurse from roots.
            const compute = (n) => {
                n.__leafCount = 0;
                // Store original index for sibling restoration
                if (n.children) {
                    n.children.forEach((c, i) => c.__original_index = i);
                }

                if (!n.children || !n.children.length) {
                    n.__leafCount = 1;
                    return 1;
                }
                let c = 0;
                n.children.forEach(kid => c += compute(kid));
                n.__leafCount = c;
                return c;
            };

            // Find roots (nodes without parents)
            const roots = this.allNodes.filter(n => !n.parent);
            if (roots.length === 0 && this.allNodes.length > 0) {
                // Should not happen for valid tree, but fallback:
                try { compute(this.allNodes[0]); } catch (e) { }
            } else {
                roots.forEach(r => compute(r));
            }
            // Alan 5/9/26 - Attach stored BLAST metrics to leaf nodes after names are available.
            this._attachSequenceMetricsToLeaves();
            // Alan 9/24/26 - Mark type-specimen tips from the same names.
            this._attachTypeSpecimensToLeaves();
            this._attachDirtyReadsToLeaves();
        }

        _branchLength(node) {
            const raw = node?.data?.attribute ?? node?.attribute ?? node?.branch_length;
            if (raw === null || raw === undefined || raw === '') return null;
            const value = Number(raw);
            return Number.isFinite(value) ? value : null;
        }

        _hasZeroLengthIncomingBranch(node) {
            const length = this._branchLength(node);
            return length !== null && Math.abs(length) <= ZERO_LENGTH_POLYTOMY_EPSILON;
        }

        /**
         * Return the zero-length connected component containing one tip. Contracting these
         * edges is the viewer's model of a soft polytomy: positive-length side clades are not
         * members even when FastTree happened to attach them inside its binary resolution.
         */
        _zeroLengthPolytomyForTip(tip) {
            if (!tip) return null;
            const component = new Set([tip]);
            const pending = [tip];
            while (pending.length) {
                const node = pending.pop();
                // Alan 10/4/26 - Never climb into the root: a zero-length branch hanging off the
                // root (an outgroup rooted on a zero-length stem) would otherwise splice that
                // whole side into the root and scatter it beside the ingroup (job wida).
                if (node.parent && node.parent.parent && this._hasZeroLengthIncomingBranch(node)
                    && !component.has(node.parent)) {
                    component.add(node.parent);
                    pending.push(node.parent);
                }
                for (const child of (node.children || node.data?.children || [])) {
                    if (this._hasZeroLengthIncomingBranch(child) && !component.has(child)) {
                        component.add(child);
                        pending.push(child);
                    }
                }
            }
            const tips = Array.from(component).filter((node) => {
                const children = node.children || node.data?.children || [];
                return !children.length;
            });
            if (tips.length < 2) return null;
            const memberIds = tips.map((node) => this._getNodeId(node)).filter(Boolean);
            if (memberIds.length !== tips.length) return null;
            const anchor = Array.from(component).find((node) => !component.has(node.parent)) || null;
            return { nodes: component, tips, memberIds, anchor };
        }

        _zeroLengthPolytomyForMemberIds(memberIds) {
            const wanted = new Set(Array.isArray(memberIds) ? memberIds.filter(Boolean) : []);
            if (wanted.size < 2) return null;
            const tip = this.allNodes.find((node) => {
                const children = node.children || node.data?.children || [];
                return !children.length && wanted.has(this._getNodeId(node));
            });
            const polytomy = this._zeroLengthPolytomyForTip(tip);
            if (!polytomy || polytomy.memberIds.length !== wanted.size
                || !polytomy.memberIds.every((id) => wanted.has(id))) return null;
            return polytomy;
        }

        _tipOrderFromModel() {
            const ids = [];
            if (!this.tree) return ids;
            this.tree.traverse_and_compute((node) => {
                const children = node.children || node.data?.children || [];
                if (children.length) return;
                const id = this._getNodeId(node);
                if (id) ids.push(id);
            });
            return ids;
        }

        /**
         * Alan 12/23/26 - Tip order with the user's rotations taken back out. The saved tree
         * file already holds them, and the polytomy sort breaks ties by this order, so reading
         * the rotated file would reverse equal-distance tips twice.
         */
        _tipOrderBeforeRotations(root) {
            if (!this._rotatedNodes?.size) return this._tipOrderFromModel();
            const ids = [];
            const pending = [root];
            while (pending.length) {
                const node = pending.pop();
                const children = node.children || [];
                if (!children.length) {
                    const id = this._getNodeId(node);
                    if (id) ids.push(id);
                    continue;
                }
                // A stack pops last-in first, so push in reverse of the wanted order.
                const wanted = this._rotatedNodes.has(node) ? children.slice().reverse() : children;
                for (let i = wanted.length - 1; i >= 0; i -= 1) pending.push(wanted[i]);
            }
            return ids;
        }

        _selectionRunCount(order, members) {
            const wanted = members instanceof Set ? members : new Set(members || []);
            let runs = 0;
            let inside = false;
            for (const id of order) {
                const selected = wanted.has(id);
                if (selected && !inside) runs += 1;
                inside = selected;
            }
            return runs;
        }

        /**
         * Find the best combination of ordinary node rotations for one member set. The dynamic
         * program retains only the cheapest ordering for each selected/unselected boundary
         * state, so a binary FastTree with hundreds of tips stays linear in practice.
         */
        _bestRotationsForLeafSet(root, memberIds) {
            const wanted = memberIds instanceof Set ? memberIds : new Set(memberIds || []);
            const better = (candidate, current) => !current
                || candidate.transitions < current.transitions
                || (candidate.transitions === current.transitions
                    && candidate.rotations.length < current.rotations.length);

            const solve = (node) => {
                const children = node.children || node.data?.children || [];
                if (!children.length) {
                    const selected = wanted.has(this._getNodeId(node));
                    return new Map([[`${Number(selected)}:${Number(selected)}`, {
                        first: selected, last: selected, transitions: 0, rotations: []
                    }]]);
                }
                const childOptions = children.map((child) => Array.from(solve(child).values()));
                const combinations = [];
                const collect = (index, chosen) => {
                    if (index === childOptions.length) {
                        combinations.push(chosen.slice());
                        return;
                    }
                    childOptions[index].forEach((option) => {
                        chosen.push(option); collect(index + 1, chosen); chosen.pop();
                    });
                };
                collect(0, []);
                const result = new Map();
                const orientations = children.length > 1 ? [false, true] : [false];
                combinations.forEach((chosen) => orientations.forEach((reversed) => {
                    const ordered = reversed ? chosen.slice().reverse() : chosen;
                    let transitions = ordered.reduce((sum, item) => sum + item.transitions, 0);
                    for (let i = 1; i < ordered.length; i += 1) {
                        if (ordered[i - 1].last !== ordered[i].first) transitions += 1;
                    }
                    const rotations = ordered.flatMap((item) => item.rotations);
                    if (reversed) rotations.push(node);
                    const candidate = {
                        first: ordered[0].first,
                        last: ordered[ordered.length - 1].last,
                        transitions,
                        rotations
                    };
                    const key = `${Number(candidate.first)}:${Number(candidate.last)}`;
                    if (better(candidate, result.get(key))) result.set(key, candidate);
                }));
                return result;
            };

            const options = Array.from(solve(root).values());
            return options.reduce((best, option) => better(option, best) ? option : best, null);
        }

        _contractZeroLengthPolytomy(polytomy, originalPositions) {
            const component = polytomy?.nodes;
            const anchor = polytomy?.anchor;
            if (!(component instanceof Set) || !anchor) return false;

            const boundaryChildren = [];
            component.forEach((node) => {
                const children = node.children || node.data?.children || [];
                if (!children.length) {
                    if (node !== anchor) boundaryChildren.push(node);
                    return;
                }
                children.forEach((child) => {
                    if (!component.has(child)) boundaryChildren.push(child);
                });
            });
            if (boundaryChildren.length < 2) return false;

            const componentTips = new Set(polytomy.tips || []);
            // Alan 12/21/26 - Order all contracted polytomy children by ascending nearest-tip
            // distance (zero-length component tips first in original source order), so short-branch
            // singletons stay beside the zero-length block instead of stranding past divergent clades.
            this._sortPolytomyChildrenByDistance(boundaryChildren, originalPositions, componentTips);
            // Alan 12/23/26 - "Rotate node" on this polytomy reverses the default order.
            if (this._rotatedNodes?.has(anchor)) boundaryChildren.reverse();
            anchor.children = boundaryChildren;
            boundaryChildren.forEach((child) => { child.parent = anchor; });
            return true;
        }

        /**
         * Alan 12/21/26 - Order the children of a contracted zero-length soft polytomy in place
         * by ascending nearest-tip branch-length distance from the polytomy node. Zero-length
         * tips have distance 0 so they stay together at the top in original source order; all
         * remaining children (singletons and clades) follow monotonically, using
         * firstOriginalPosition as the tiebreaker and Infinity for missing/non-finite lengths.
         * Display order only -- topology, exports and clade IDs are untouched.
         */
        _sortPolytomyChildrenByDistance(children, originalPositions, componentTips = null) {
            if (!Array.isArray(children) || children.length < 2) return;
            const positionCache = new WeakMap();
            const firstOriginalPosition = (node) => {
                if (positionCache.has(node)) return positionCache.get(node);
                const kids = node.children || node.data?.children || [];
                let position;
                if (!kids.length) {
                    const id = this._getNodeId(node);
                    position = originalPositions.get(id) ?? Number.MAX_SAFE_INTEGER;
                } else {
                    position = Number.MAX_SAFE_INTEGER;
                    for (const child of kids) {
                        const childPos = firstOriginalPosition(child);
                        if (childPos < position) position = childPos;
                    }
                }
                positionCache.set(node, position);
                return position;
            };
            const isZeroTip = (node) => {
                const kids = node.children || node.data?.children || [];
                return !kids.length && (Boolean(componentTips && componentTips.has(node))
                    || this._hasZeroLengthIncomingBranch(node));
            };
            const distanceCache = new WeakMap();
            const nearestTipDistance = (node) => {
                if (distanceCache.has(node)) return distanceCache.get(node);
                const kids = node.children || node.data?.children || [];
                let distance;
                if (!kids.length && componentTips && componentTips.has(node)) {
                    distance = 0;
                } else {
                    const own = this._branchLength(node);
                    if (own === null) {
                        distance = Infinity;
                    } else {
                        const edge = this._hasZeroLengthIncomingBranch(node) ? 0 : Math.max(0, own);
                        if (!kids.length) {
                            distance = edge;
                        } else {
                            let minChild = Infinity;
                            for (const child of kids) {
                                const childDist = nearestTipDistance(child);
                                if (childDist < minChild) minChild = childDist;
                            }
                            distance = edge + minChild;
                        }
                    }
                }
                distanceCache.set(node, distance);
                return distance;
            };
            children.sort((left, right) => {
                const leftDistance = nearestTipDistance(left);
                const rightDistance = nearestTipDistance(right);
                if (leftDistance !== rightDistance) {
                    return leftDistance < rightDistance ? -1 : 1;
                }
                const leftZero = isZeroTip(left) ? 0 : 1;
                const rightZero = isZeroTip(right) ? 0 : 1;
                if (leftZero !== rightZero) return leftZero - rightZero;
                return firstOriginalPosition(left) - firstOriginalPosition(right);
            });
        }

        _refreshHierarchyMetrics(root) {
            const visit = (node, depth) => {
                node.depth = depth;
                const children = node.children || [];
                if (!children.length) {
                    node.height = 0;
                    return 0;
                }
                node.height = 1 + Math.max(...children.map((child) => visit(child, depth + 1)));
                return node.height;
            };
            if (root) visit(root, 0);
        }

        /**
         * Alan 9/23/26 - Contract every remaining internal branch at or below the zero-length
         * floor (ZERO_LENGTH_POLYTOMY_EPSILON), including ones between two positive-length
         * clades, which the tip-component pass above never reaches. Each such node's children
         * are spliced into its parent, and surviving contracted multifurcations are ordered by
         * ascending nearest-tip distance (matching _contractZeroLengthPolytomy). Display only:
         * the tree files, the backend's stable clade ids and every edit endpoint still see the
         * binary tree, and this reruns on every parse. Children of the root are left alone so a
         * rooted tree keeps its two-way root split.
         */
        // Alan 12/21/26 - Accept originalPositions and sort surviving contracted multifurcations
        // by ascending nearest-tip distance so 0- and 1-zero-tip polytomies match multi-tip ones.
        _contractZeroLengthInternalBranches(root, originalPositions = null) {
            let contracted = 0;
            const positions = originalPositions || new Map(
                this._tipOrderFromModel().map((id, index) => [id, index])
            );
            const affectedParents = new Set();
            // Walk the LIVE hierarchy from the root: the tip-component pass leaves its removed
            // nodes still linked to one another, so a node list taken before it would splice
            // children onto detached nodes. Preorder walked backwards contracts the deepest
            // branches first, so a chain of short branches collapses completely into its
            // topmost surviving ancestor.
            const nodes = [];
            const pending = [root];
            while (pending.length) {
                const node = pending.pop();
                nodes.push(node);
                (node.children || []).forEach((child) => pending.push(child));
            }
            for (let i = nodes.length - 1; i >= 0; i -= 1) {
                const node = nodes[i];
                const parent = node.parent;
                if (!parent || !parent.parent) continue;
                const children = node.children || [];
                if (!children.length) continue;
                // Alan 9/23/26 - Same zero-length test as the tip-component pass and the labels.
                if (!this._hasZeroLengthIncomingBranch(node)) continue;
                const siblings = parent.children || [];
                const index = siblings.indexOf(node);
                if (index < 0) continue;
                siblings.splice(index, 1, ...children);
                children.forEach((child) => { child.parent = parent; });
                node.children = [];
                node.parent = null;
                affectedParents.add(parent);
                contracted += 1;
            }
            // Alan 12/21/26 - Reorder only surviving non-root parents that absorbed a zero-length branch.
            affectedParents.forEach((parent) => {
                if (parent.children && parent.children.length > 1) {
                    this._sortPolytomyChildrenByDistance(parent.children, positions);
                    // Alan 12/23/26 - "Rotate node" on this polytomy reverses the default order.
                    if (this._rotatedNodes?.has(parent)) parent.children.reverse();
                }
            });
            return contracted;
        }

        /**
         * Alan 10/3/26 - The support cutoff in force, or null when collapsing is off or the
         * tree's scale cannot be thresholded.
         */
        _supportCollapseCutoff(supportType) {
            if (!this.options.supportCollapse) return null;
            const spec = window.describeSupportCollapse(supportType);
            if (!spec) return null;
            const raw = this.options.supportCollapseThreshold;
            // Alan 10/3/26 - null/'' means "use the default"; Number(null) would read as 0.
            const wanted = (raw === null || raw === undefined || raw === '') ? NaN : Number(raw);
            const value = Number.isFinite(wanted)
                ? Math.max(spec.min, Math.min(spec.max, wanted)) : spec.defaultValue;
            return { spec, value };
        }

        /**
         * Alan 10/3/26 - Contract every internal branch whose support is below the cutoff
         * (see describeSupportCollapse). Runs at parse time, after the zero-length pass, so a
         * change of cutoff is a re-render. Unlike the zero-length pass, a root child may be
         * contracted: a weak branch at the root is just as unsupported, and the root then
         * becomes a multifurcation. A contracted branch's length is added to each of its
         * children so every tip keeps its distance from the root. A node with no support value
         * is never contracted.
         */
        _collapseWeakSupportBranches() {
            this.supportCollapseState = null;
            if (!this.tree || !this.options.supportCollapse) return 0;
            const nodes = [];
            this.tree.traverse_and_compute((node) => nodes.push(node));
            const root = nodes.find((node) => !node.parent);
            if (!root) return 0;
            const supportType = this._computeSupportStats(nodes).supportType;
            const cutoff = this._supportCollapseCutoff(supportType);
            const internalCount = nodes.filter((node) => node.parent && (node.children || []).length).length;
            this.supportCollapseState = { supportType, cutoff, collapsed: 0, internal: internalCount };
            if (!cutoff) return 0;

            const isWeak = (node) => {
                if (supportType === 'ALRT_UFBOOT') {
                    const dual = this._extractDualSupport(node);
                    return Boolean(dual)
                        && (dual.alrt < cutoff.spec.fixedAlrt || dual.ufboot < cutoff.value);
                }
                const value = this._extractSupportValue(node);
                return value !== null && value < cutoff.value;
            };

            // Same live-hierarchy walk as _contractZeroLengthInternalBranches: deepest first,
            // so lengths accumulate correctly down a chain of weak branches.
            const order = [];
            const pending = [root];
            while (pending.length) {
                const node = pending.pop();
                order.push(node);
                (node.children || []).forEach((child) => pending.push(child));
            }
            let collapsed = 0;
            for (let i = order.length - 1; i >= 0; i -= 1) {
                const node = order[i];
                const parent = node.parent;
                const children = node.children || [];
                if (!parent || !children.length || !isWeak(node)) continue;
                const siblings = parent.children || [];
                const index = siblings.indexOf(node);
                if (index < 0) continue;
                const length = this._branchLength(node);
                if (length !== null && length > 0) {
                    children.forEach((child) => {
                        if (!child.data) return;
                        child.data.attribute = String((this._branchLength(child) || 0) + length);
                    });
                }
                siblings.splice(index, 1, ...children);
                children.forEach((child) => { child.parent = parent; });
                node.children = [];
                node.parent = null;
                collapsed += 1;
            }
            this.supportCollapseState.collapsed = collapsed;
            if (collapsed) this._refreshHierarchyMetrics(root);
            return collapsed;
        }

        /**
         * Alan 10/3/26 - One line describing the collapse for the settings panel and the
         * export key, or null when nothing is collapsed by support.
         */
        getSupportCollapseSummary() {
            const state = this.supportCollapseState;
            if (!state || !state.cutoff) return null;
            const { spec, value } = state.cutoff;
            const rule = spec.fixedAlrt !== null
                ? `SH-aLRT < ${spec.fixedAlrt} or UFBoot < ${spec.format(value)}`
                : `${spec.label} < ${spec.format(value)}`;
            return {
                collapsed: state.collapsed,
                internal: state.internal,
                text: `Branches with ${rule} collapsed (${state.collapsed} of ${state.internal} internal branches).`
            };
        }

        _groupZeroLengthPolytomies() {
            if (!this.tree) return 0;
            const nodes = [];
            this.tree.traverse_and_compute((node) => nodes.push(node));
            const root = nodes.find((node) => !node.parent);
            if (!root) return 0;

            // Alan 12/23/26 - Found before contraction, while the nodes are still the backend's.
            this._rotatedNodes = new Set(this._isRotatedNode
                ? nodes.filter((node) => (node.children || []).length > 1 && this._isRotatedNode(node))
                : []);
            const originalPositions = new Map(
                this._tipOrderBeforeRotations(root).map((id, index) => [id, index])
            );
            const components = new Map();
            nodes.forEach((node) => {
                const children = node.children || node.data?.children || [];
                if (children.length) return;
                const polytomy = this._zeroLengthPolytomyForTip(node);
                if (!polytomy) return;
                const key = this._annotationMembershipKey(polytomy.memberIds);
                if (key && !components.has(key)) components.set(key, polytomy);
            });
            const polytomies = Array.from(components.values())
                .sort((a, b) => b.memberIds.length - a.memberIds.length);
            let grouped = 0;
            polytomies.forEach((polytomy) => {
                if (this._contractZeroLengthPolytomy(polytomy, originalPositions)) grouped += 1;
            });
            // Alan 12/21/26 - Pass originalPositions so 0/1-zero-tip contracted polytomies tiebreak cleanly.
            if (this._contractZeroLengthInternalBranches(root, originalPositions)) grouped += 1;
            if (grouped) this._refreshHierarchyMetrics(root);

            // A contraction makes the unresolved tips direct siblings and therefore
            // contiguous. Retain the older rotation pass as a fallback for unusual tree
            // objects that cannot safely be contracted.
            const groups = polytomies.map((item) => new Set(item.memberIds));
            const totalRuns = () => {
                const order = this._tipOrderFromModel();
                return groups.reduce((sum, group) => sum + this._selectionRunCount(order, group), 0);
            };

            let score = totalRuns();
            groups.forEach((group) => {
                const order = this._tipOrderFromModel();
                if (this._selectionRunCount(order, group) <= 1) return;
                const plan = this._bestRotationsForLeafSet(root, group);
                if (!plan || !plan.rotations.length) return;
                plan.rotations.forEach((node) => node.children.reverse());
                const nextScore = totalRuns();
                if (nextScore < score && this._selectionRunCount(this._tipOrderFromModel(), group) === 1) {
                    score = nextScore;
                    grouped += 1;
                } else {
                    // Reversing the same nodes again restores the exact prior order.
                    plan.rotations.slice().reverse().forEach((node) => node.children.reverse());
                }
            });
            return grouped;
        }

        _draw() {
            if (!this.tree) return;

            // Cleanup observers
            this._cleanupZoomObserver();
            this.cachedZoomNode = null; // Clear cached node on redraw
            // Alan 8/28/26 - A node object belongs to one render, so clear the mobile action
            // target and close its menu before replacing the topology/layout DOM.
            if (this.mobileTouchState) {
                this.mobileTouchState.lastTargetNode = null;
                this.container.dispatchEvent(new CustomEvent('dikarya:mobile-target-change', {
                    detail: { available: false }
                }));
            }
            this._closeMobileNodeMenu();
            if (this.supportLabelsTimer) {
                clearTimeout(this.supportLabelsTimer);
                this.supportLabelsTimer = null;
            }

            this.container.innerHTML = '';

            // Alan 10/20/26 - Decide the long-branch breaks before layout, which reads them, and
            // start following the pane width so the fitted width tracks window changes.
            this._fitCorrections = 0;
            this._computeLongBranchBreaks();
            this._observePaneWidth();

            // Phylotree uses 'fixed-step' mode where spacing_x/spacing_y set the per-node/per-level pixel values
            // The render options should use 'fixed-step' and we apply spacing post-render
            const renderOpts = {
                container: "#" + this.elementId,
                'is-radial': (this.options.layout === 'radial'),
                'align-tips': this.options.alignTips,
                'draw-size-bubbles': false,
                // Alan 11/2/26 - phylotree defaults 'reroot' to true, adding a menu item that reroots
                // only the browser's tree. Rerooting must go through the backend (see the saved
                // "Reroot on this node" item registered with the other node-menu actions).
                'reroot': false,
                'zoom': true,
                // Alan 8/16/26 - Keep phylotree's built-in brush off; our own left-drag box select replaces it.
                'brush': false,
                // Alan 8/17/26 - Include custom tip-label spacing in phylotree's SVG padding.
                'tip-label-gap': this.tipLabelGap,
                'left-right-spacing': 'fixed-step',
                'top-bottom-spacing': 'fixed-step',
                // Alan 10/20/26 - Size the branches to the pane from the first layout (the
                // measured correction in _applySpacingViaAPI then settles it), and let layout
                // draw a broken branch at its shortened length.
                // Alan 11/8/26 - phylotree's input, not the drawn width (PHYLOTREE_RECT_DEPTH_SCALE).
                'branch-width': this._targetBranchWidth() / PHYLOTREE_RECT_DEPTH_SCALE,
                'display-branch-length': (node, length) => this._displayBranchLength(node, length),
                // Alan 9/23/26 - No animated relayouts. phylotree animates trees under 300 nodes,
                // so for ~250ms after every update the SVG's width/height and every node were
                // still at their OLD values, and anything that measured the tree in that window
                // got stale numbers: radial framing fitted the previous size, and the annotation
                // canvas kept a viewBox from the old height, so the browser shrank the whole
                // figure (tiny text after a sequence filter; the last tip clipped after Fit).
                'transitions': false,
                'node-styler': (element, node) => {
                    this._styleNode(element, node);
                    // Alan 12/3/26 - Show the MycoMap id where two shown tips would read alike.
                    this._disambiguateTipLabel(element, node);
                    // Alan 12/3/26 - Link record numbers before the badges are appended to the label.
                    this._decorateRecordLinks(element, node);
                    // Alan 9/24/26 - Re-add the type-specimen badge after phylotree rewrites the label.
                    this._decorateTypeSpecimen(element, node);
                    this._decorateDirtyRead(element, node);
                    // Alan 12/31/26 - "+ N identical" on a row that stands for folded tips.
                    this._decorateFoldedTips(element, node);
                    // Alan 11/11/26 - Give the label its saved font now; drawNode just reset it.
                    this._sizeTipLabel(element, node);
                    // Alan 9/23/26 - Runs after phylotree (re)draws each node, so a polytomy
                    // connector follows every update() without a separate pass.
                    this._drawPolytomyConnector(element, node);
                    // Alan 10/20/26 - Every relayout passes through here, whoever triggered it,
                    // so the break marks are redrawn once after it rather than per caller.
                    this._scheduleBranchBreakDraw();
                },
                // Alan 9/23/26 - Runs after phylotree (re)classes and redraws each branch, so the
                // support fade survives every update() without a separate repaint pass.
                'edge-styler': (element, edge) => this._styleBranchSupport(element, edge)
            };

            // D3 Version Lock
            if (!window.__dikarya_d3_locked_to_v7) {
                window.__dikarya_d3_locked_to_v7 = true;
                window.d3 = window.d3v7;
            }

            try {
                const renderer = this.tree.render(renderOpts);

                // Alan 11/11/26 - Every display.update() rewrites each tip label in phylotree's own
                // default style (14px, dx 4.62), so each relayout painted wider labels for a frame
                // and the fit measured the wrong ones. The saved sizing is now re-applied per label
                // from the node-styler (_sizeTipLabel), inside phylotree's own pass, rather than by
                // wrapping update() to restyle every tip and support label after each call.

                // Alan 7/14/26 - Expose visible selected tips to the native source-record menu for bulk observation links.
                if (renderer) renderer.recordTargetNodesProvider = () => this.getSelectedNodes();

                if (this.container.children.length === 0 && renderer) {
                    if (renderer.element) this.container.appendChild(renderer.element);
                    else if (renderer.svg) this.container.appendChild(renderer.svg.node());
                }

                // Alan 11/11/26 - Give the labels their final font BEFORE the width is measured
                // and settled. They used to get it 150ms later, from _addSupportLabels, so every
                // load painted at phylotree's default size, jumped to the saved size, then
                // re-fitted the width once more -- two visible jumps after the first paint.
                const initialSvg = window.d3v7.select(this.container).select("svg");
                if (!initialSvg.empty()) {
                    this.cachedZoomNode = this._findZoomGroup(initialSvg).node() || initialSvg.node();
                    this._applyTextSizingFromZoom();
                }

                // Apply spacing via phylotree's native API
                this._applySpacingViaAPI();

                // Alan 11/11/26 - Support values in the same pass, now that relayouts are not
                // animated ('transitions': false), instead of appearing 150ms after the tree.
                this._addSupportLabels();
                this._attachEventHandlers();

                // Hook into phylotree's native selection system
                this._hookPhylotreeSelection();

                // Alan 8/24/26 - Watch the native Collapse/Expand Clade menu item so a single
                // collapse is undoable and so Dikarya's support labels repaint with it.
                this._hookNativeCollapseEvents();

                // Override click behavior: left-click = select, shift/right = menu
                this._overrideClickBehavior();
                // Alan 5/11/26 - Attach background box-select after phylotree handlers so it can suppress pan only for box gestures.
                this._attachBoxSelectHandlers();
                // Alan 8/28/26 - Reattach the removable touch wrapper after phylotree replaces the SVG.
                this._attachTouchInteractionHandlers();
                // Alan 5/12/26 - Repaint labels immediately so selection-set colors beat base light/dark label CSS.
                this._updateNodeStylesOnly();

                // Alan 5/8/26 - Disable wheel-to-zoom so mouse wheel scrolls the page instead of zooming the tree.
                // Intercept wheel events before D3 and let the page scroll instead.
                const svgEl = this.container.querySelector('svg');
                if (svgEl) {
                    // Alan 7/17/26 - Keep double-clicks on the tree from triggering D3's default zoom-in gesture.
                    window.d3v7.select(svgEl).on('dblclick.zoom', null);
                    svgEl.addEventListener('wheel', (e) => {
                        if (!e.ctrlKey) {
                            e.stopImmediatePropagation();
                        }
                    }, { capture: true, passive: true });
                }

                // Alan 9/23/26 - Radial only: start with the whole tree in view.
                this._frameRadialTree();

            } catch (e) {
                console.error("Render error:", e);
                this.container.innerHTML = `<div class="p-4 bg-red-50 text-red-800 dark:bg-red-900/30 dark:text-red-200 rounded">Render Error: ${e.message}</div>`;
            }
        }

        _applySpacingViaAPI() {
            const display = this.tree?.display;
            if (!display) return;

            try {
                // Calculate absolute spacing values (base + accumulated state)
                // Phylotree constraints: Y: 10-100
                const targetY = Math.max(10, Math.min(100, (this.baseSpacing?.y || 20) + (this.spacingState?.y || 0)));

                if (DEBUG_MODE) console.log('Applying spacing via API:', { targetY, stateY: this.spacingState.y, horizontalPercent: this.horizontalPercent });

                // Set absolute values (not relative/delta)
                // Note: phylotree uses inverted conventions - spacing_x affects vertical, spacing_y affects horizontal
                if (typeof display.spacing_x === 'function') {
                    display.spacing_x(targetY, true); // Y state -> spacing_x (vertical)
                }
                // Alan 10/20/26 - Horizontal is the fitted width x horizontalPercent.
                this._applyHorizontalWidth(display);

                // Now trigger layout recalculation
                if (typeof display.update === 'function') {
                    display.update();
                    // Alan 10/20/26 - The labels are drawn now: measure them and settle the fit.
                    this._settleFittedWidth(display);
                }
            } catch (e) {
                console.error('Error applying spacing via API:', e);
            }
        }

        // Alan 7/18/26 - Keep all trees at the compact established vertical spacing regardless of tip count.
        _recommendedVerticalSpacingDelta() {
            // Alan 7/18/26 - Let users expand spacing manually instead of adding automatic gaps to large trees.
            return 0;
        }

        // Alan 7/17/26 - Set the automatic spacing before the first draw without overwriting later user adjustments.
        _initializeAutomaticSpacing() {
            // Alan 7/17/26 - Skip repeat initialization when the tree reloads after an edit.
            if (this.automaticSpacingInitialized) return;
            // Alan 7/17/26 - Store the recommendation as the same relative vertical value used by toolbar controls.
            this.spacingState.y = this._recommendedVerticalSpacingDelta();
            // Alan 7/17/26 - Remember initialization so reroot, prune, and rename redraws keep the current spacing.
            this.automaticSpacingInitialized = true;
        }

        // --- Alan 10/20/26 - HORIZONTAL WIDTH ---
        // A rectangular tree's root-to-deepest-tip width is phylotree's "branch-width" option,
        // set to (pane width - everything that is not branch) x horizontalPercent. "Not branch"
        // is measured from the drawn SVG -- left offset, tip labels at their real font, type
        // badges, clade annotations -- rather than estimated, so 100% really ends at the
        // pane's right edge. Radial trees are framed by the camera instead (_frameRadialTree)
        // and keep a per-level step, which Width scales.

        _paneWidth() {
            const el = this.container;
            if (!el) return 0;
            let padding = 0;
            try {
                const style = window.getComputedStyle(el);
                padding = (parseFloat(style.paddingLeft) || 0) + (parseFloat(style.paddingRight) || 0);
            } catch (_) { /* no layout yet */ }
            return Math.max(0, (Number(el.clientWidth) || 0) - padding);
        }

        // Before anything is drawn there is nothing to measure: guess from the longest tip
        // name at the tip font. The first draw replaces it with the measured value.
        _estimateNonBranchWidth() {
            let longest = 0;
            (this.allNodes || []).forEach(node => {
                if (node.children && node.children.length) return;
                const name = String(node.data?.name || '');
                if (name.length > longest) longest = name.length;
            });
            const tipFont = Number(document.getElementById('input-tip-font')?.value)
                || this.options.tipBasePx || 12;
            return longest * tipFont * 0.6 + (this.tipLabelGap || 0) + 40;
        }

        _fittedBranchWidth() {
            const pane = this._paneWidth();
            if (!(pane > 0)) return FIT_MIN_BRANCH_PX;
            const nonBranch = Number.isFinite(this._nonBranchWidthPx)
                ? this._nonBranchWidthPx
                : this._estimateNonBranchWidth();
            return Math.max(FIT_MIN_BRANCH_PX, pane - nonBranch - FIT_MARGIN_PX);
        }

        _targetBranchWidth() {
            const width = this._fittedBranchWidth() * this.horizontalPercent / 100;
            return Math.max(1, Math.min(MAX_BRANCH_WIDTH_PX, width));
        }

        _maxHorizontalPercent() {
            return Math.max(100, (MAX_BRANCH_WIDTH_PX / this._fittedBranchWidth()) * 100);
        }

        _applyHorizontalWidth(display) {
            if (!display || !display.options) return;
            if (this.options.layout === 'radial') {
                display.options['branch-width'] = 0;
                // phylotree ignores a per-level step outside 10-100.
                const perLevel = Math.max(10, Math.min(100,
                    (this.baseSpacing?.x || 20) * this.horizontalPercent / 100));
                if (typeof display.spacing_y === 'function') display.spacing_y(perLevel, true);
                return;
            }
            // Alan 11/8/26 - Drawn target converted to phylotree's input.
            display.options['branch-width'] = this._targetBranchWidth() / PHYLOTREE_RECT_DEPTH_SCALE;
        }

        // Width of the drawing that is not branch, in layout pixels: its right edge minus the
        // branch width it was laid out with. The labels do not change size when the branches
        // do, so this is what the next fit subtracts from the pane.
        _measureNonBranchWidth(display) {
            const group = this.container?.querySelector?.('svg g.phylotree-container');
            if (!display || !group || typeof group.getBBox !== 'function') return NaN;
            // Zoomed on desktop, labels are counter-scaled to a constant screen size, so their
            // layout width is not the width they have at 100%: keep the last good measurement.
            if (Math.abs((this._labelVisualK || 1) - 1) > 0.01) return NaN;
            let box;
            try { box = group.getBBox(); } catch (_) { return NaN; }
            if (!box || !(box.width > 0)) return NaN;
            const layout = Array.isArray(display.layout_translate) ? display.layout_translate : [0, 0];
            const branchWidth = Number(display.options?.['branch-width']) || 0;
            if (!(branchWidth > 0)) return NaN;
            // Alan 11/8/26 - Subtract the branch extent actually drawn, not the option value.
            return (layout[0] || 0) + box.x + box.width - branchWidth * PHYLOTREE_RECT_DEPTH_SCALE;
        }

        // Measure what was just drawn and, if the fit is off, lay it out once more.
        // Alan 11/11/26 - Solve the fit in one go, synchronously. The measured label width is
        // the rightmost label's end minus the branch width, but that label is often on a
        // shallower tip than the deepest one, so it moves less than the branches widen and a
        // single correction undershoots. The rest used to be made by the deferred fit checks,
        // one 80ms step at a time after the first paint -- every load visibly jumped the tip
        // labels to the right two or three times. A secant step is exact once one label
        // dominates (the extent is linear in the width), so this settles in 2-3 updates.
        _settleFittedWidth(display) {
            if (this.options.layout === 'radial') return;
            const drawn = () => (Number(display.options['branch-width']) || 0) * PHYLOTREE_RECT_DEPTH_SCALE;
            const residual = () => {
                const measured = this._measureNonBranchWidth(display);
                if (!Number.isFinite(measured)) return NaN;
                this._nonBranchWidthPx = measured;
                // Alan 11/8/26 - Compare and write in drawn pixels (PHYLOTREE_RECT_DEPTH_SCALE).
                return this._targetBranchWidth() - drawn();
            };
            const redrawAnnotations = this.cladeAnnotations.length > 0 && this._annotationsDrawn;
            let x0 = drawn();
            let g0 = residual();
            if (!Number.isFinite(g0) || Math.abs(g0) <= 2) return;
            let x1 = x0 + g0;
            for (let step = 0; step < 4; step += 1) {
                const width = Math.max(1, Math.min(MAX_BRANCH_WIDTH_PX, x1));
                // Alan 11/11/26 - Stop when the clamp pins the width where it already is: every
                // further step would redraw the whole tree at the same width for nothing.
                if (Math.abs(width - drawn()) < 0.5) return;
                display.options['branch-width'] = width / PHYLOTREE_RECT_DEPTH_SCALE;
                display.update();
                // Alan 11/11/26 - Annotations sit in the measured group, right of the labels;
                // redraw them at the new layout or the next measurement reads them stale.
                if (redrawAnnotations) this._renderCladeAnnotations();
                x1 = drawn();
                const g1 = residual();
                if (!Number.isFinite(g1) || Math.abs(g1) <= 2) return;
                const slope = g1 - g0;
                const next = Math.abs(slope) > 1e-6 ? x1 - g1 * (x1 - x0) / slope : x1 + g1;
                x0 = x1;
                g0 = g1;
                x1 = next;
            }
        }

        // Labels reach their final font and annotations their final place only after a
        // delay, so the fit is re-checked then. Bounded, so a measurement that never settles
        // cannot keep relaying out the tree.
        _scheduleFitCheck() {
            if (!this.tree?.display || this.options?.layout === 'radial') return;
            if (this._fitCheckTimer) clearTimeout(this._fitCheckTimer);
            this._fitCheckTimer = setTimeout(() => {
                this._fitCheckTimer = null;
                this._runFitCheck();
            }, 80);
        }

        // Alan 11/11/26 - The fit check's body, so settleLayoutNow() can run it at once.
        _runFitCheck() {
            const display = this.tree?.display;
            if (!display || this.options.layout === 'radial') return false;
            const measured = this._measureNonBranchWidth(display);
            if (!Number.isFinite(measured)) return false;
            this._nonBranchWidthPx = measured;
            // Alan 11/8/26 - Drawn pixels, like _targetBranchWidth().
            const current = (Number(display.options['branch-width']) || 0) * PHYLOTREE_RECT_DEPTH_SCALE;
            if (Math.abs(this._targetBranchWidth() - current) <= 4) {
                this._fitCorrections = 0;
                return false;
            }
            this._fitCorrections = (this._fitCorrections || 0) + 1;
            if (this._fitCorrections > 3) return false;
            return this._relayoutHorizontal();
        }

        // Alan 11/11/26 - Run the deferred annotation draw and fit check now, so a page load's
        // final layout is in its first paint. The controller calls this once the tree, saved
        // renames, display prefs and annotations are all applied, before any network wait.
        settleLayoutNow() {
            if (!this.tree?.display) return;
            if (this.annotationRedrawTimer) {
                clearTimeout(this.annotationRedrawTimer);
                this.annotationRedrawTimer = null;
                this._renderCladeAnnotations();
                this._applySupportFading();
            }
            if (this._fitCheckTimer) {
                clearTimeout(this._fitCheckTimer);
                this._fitCheckTimer = null;
            }
            if (this._runFitCheck() && (this.cladeAnnotations.length || this._annotationsDrawn)) {
                this._renderCladeAnnotations();
                this._applySupportFading();
            }
        }

        // Apply horizontalPercent to the drawn tree without a full redraw.
        _relayoutHorizontal() {
            const display = this.tree?.display;
            if (!display || typeof display.update !== 'function') return false;
            try {
                this._applyHorizontalWidth(display);
                display.update();
                this._settleFittedWidth(display);
            } catch (e) {
                console.error('Error applying horizontal width:', e);
                return false;
            }
            // Re-add support labels after layout change, as updateSpacing does.
            if (this.spacingTimeout) clearTimeout(this.spacingTimeout);
            this.spacingTimeout = setTimeout(() => {
                this._addSupportLabels();
                this._applyTextSizingFromZoom();
            }, 100);
            return true;
        }

        // Refit when the pane changes width (window resize, full screen, the settings panel).
        // Only the width matters: on desktop the pane grows in height with the tree.
        _observePaneWidth() {
            if (this._paneResizeObserver || !this.container || typeof ResizeObserver === 'undefined') return;
            this._lastPaneWidth = this._paneWidth();
            this._paneResizeObserver = new ResizeObserver(() => {
                const width = this._paneWidth();
                if (Math.abs(width - this._lastPaneWidth) <= 4) return;
                this._lastPaneWidth = width;
                if (this._paneResizeTimer) clearTimeout(this._paneResizeTimer);
                this._paneResizeTimer = setTimeout(() => {
                    this._paneResizeTimer = null;
                    if (this.options.layout !== 'radial') this._relayoutHorizontal();
                }, 150);
            });
            this._paneResizeObserver.observe(this.container);
        }

        _announceHorizontalPercent(reason, extra = {}) {
            if (!this.container || typeof this.container.dispatchEvent !== 'function'
                || typeof CustomEvent !== 'function') return;
            this.container.dispatchEvent(new CustomEvent('dikarya:horizontal-width', {
                detail: Object.assign({
                    percent: this.horizontalPercent,
                    saved: this.savedHorizontalPercent,
                    reason
                }, extra)
            }));
        }

        // The visible tips of a clade; a collapsed clade inside it counts as one tip.
        _visibleDescendantTips(node) {
            const tips = [];
            const stack = (node && !node.collapsed) ? (node.children || []).slice() : [];
            while (stack.length) {
                const current = stack.pop();
                if (current.hidden || current.notshown) continue;
                const kids = current.children || [];
                if (!kids.length || current.collapsed) {
                    if (Number.isFinite(current.screen_x)) tips.push(current);
                } else {
                    stack.push(...kids);
                }
            }
            return tips;
        }

        // Put the clade's root a short stem in from the pane's left edge and its middle tip
        // in the middle of the view. The stretch was laid out at camera scale 1, so any
        // camera zoom or pan is cleared first or the scroll would land somewhere else.
        _scrollCladeIntoView(node, tips) {
            const display = this.tree?.display;
            const container = this.container;
            if (!display || !container) return;
            if (typeof display.set_camera === 'function') display.set_camera(1, 0, 0);
            const ys = tips.map(tip => tip.screen_y).filter(Number.isFinite);
            if (ys.length) {
                const midY = (Math.min(...ys) + Math.max(...ys)) / 2;
                const middle = tips.reduce((best, tip) =>
                    Math.abs(tip.screen_y - midY) < Math.abs(best.screen_y - midY) ? tip : best);
                const element = Array.from(container.querySelectorAll('svg g.node'))
                    .find(el => el.__data__ === middle);
                if (element && typeof element.scrollIntoView === 'function') {
                    element.scrollIntoView({ block: 'center', inline: 'nearest' });
                }
            }
            let padLeft = 0;
            try { padLeft = parseFloat(window.getComputedStyle(container).paddingLeft) || 0; } catch (_) { /* default */ }
            const layout = Array.isArray(display.layout_translate) ? display.layout_translate : [0, 0];
            const stem = this._fittedBranchWidth() * 0.1;
            container.scrollLeft = Math.max(0, padLeft + (layout[0] || 0) + node.screen_x - stem);
        }

        // --- Alan 10/20/26 - LONG-BRANCH BREAKS ---
        // A branch is drawn shortened only when it is an outlier twice over: on its own it
        // spans LONG_BRANCH_DEPTH_SHARE of the tree's drawn depth, and it is
        // LONG_BRANCH_OUTLIER_RATIO x the 90th-percentile branch length. Longest first, at
        // most LONG_BRANCH_MAX_BREAKS, each drawn LONG_BRANCH_DRAWN_RATIO x that percentile,
        // and none at all unless the tree gains LONG_BRANCH_MIN_GAIN in width. The true length
        // stays the tree's length: layout alone reads __breakLength, through phylotree's
        // "display-branch-length" hook, so downloads, rerooting and tooltips are unchanged.
        // Each break is marked // on the branch with its true length (_drawBranchBreaks).
        _computeLongBranchBreaks() {
            this._findLongBranchBreaks();
            // Tell the controller, which shows the count beside the Layout checkbox.
            if (this.container && typeof this.container.dispatchEvent === 'function'
                && typeof CustomEvent === 'function') {
                this.container.dispatchEvent(new CustomEvent('dikarya:long-branch-breaks', {
                    detail: { count: this.longBranchBreaks.length }
                }));
            }
        }

        _findLongBranchBreaks() {
            const nodes = this.tree?.nodes && typeof this.tree.nodes.descendants === 'function'
                ? this.tree.nodes.descendants() : [];
            nodes.forEach(node => { node.__breakLength = undefined; });
            this.longBranchBreaks = [];
            if (!this.options.breakLongBranches || this.options.layout === 'radial') return;
            const root = nodes.find(node => !node.parent);
            if (!root) return;
            const lengthOf = (node) => {
                const value = this._branchLength(node);
                return Number.isFinite(value) && value > 0 ? value : 0;
            };
            const branches = nodes.filter(node => node.parent);
            const positive = branches.map(lengthOf)
                .filter(value => value > ZERO_LENGTH_POLYTOMY_EPSILON)
                .sort((a, b) => a - b);
            if (positive.length < 5) return;
            const q90 = positive[Math.floor(0.9 * (positive.length - 1))];
            const drawn = q90 * LONG_BRANCH_DRAWN_RATIO;
            const drawnDepth = () => {
                let deepest = 0;
                const stack = [[root, 0]];
                while (stack.length) {
                    const [node, depth] = stack.pop();
                    const kids = node.children || [];
                    if (!kids.length) deepest = Math.max(deepest, depth);
                    kids.forEach(kid => stack.push([kid,
                        depth + (Number.isFinite(kid.__breakLength) ? kid.__breakLength : lengthOf(kid))]));
                }
                return deepest;
            };
            const fullDepth = drawnDepth();
            if (!(fullDepth > 0)) return;
            const broken = [];
            const candidates = branches.filter(node => lengthOf(node) > drawn)
                .sort((a, b) => lengthOf(b) - lengthOf(a));
            for (const node of candidates) {
                if (broken.length >= LONG_BRANCH_MAX_BREAKS) break;
                const length = lengthOf(node);
                if (length <= LONG_BRANCH_OUTLIER_RATIO * q90
                    || length <= LONG_BRANCH_DEPTH_SHARE * drawnDepth()) break;
                node.__breakLength = drawn;
                broken.push(node);
            }
            if (!broken.length) return;
            if (fullDepth / drawnDepth() < LONG_BRANCH_MIN_GAIN) {
                broken.forEach(node => { node.__breakLength = undefined; });
                return;
            }
            this.longBranchBreaks = broken.map(node => ({ node, length: lengthOf(node) }));
        }

        _displayBranchLength(node, length) {
            if (this.options.layout === 'radial') return length;
            return Number.isFinite(node?.__breakLength) ? node.__breakLength : length;
        }

        _scheduleBranchBreakDraw() {
            if (this._branchBreakDrawPending) return;
            this._branchBreakDrawPending = true;
            Promise.resolve().then(() => {
                this._branchBreakDrawPending = false;
                this._drawBranchBreaks();
            });
        }

        // Shown with 3 significant figures, which is what the scale bar can resolve anyway.
        _formatBreakLength(length) {
            return Number(length.toPrecision(3)).toString();
        }

        // Two slashes across each broken branch, with its true length above them. They live
        // in their own group inside phylotree's container (same coordinates and camera as the
        // nodes) rather than in a node group: phylotree rebinds every <text> in a tip's group
        // to the tip label. No background patch, so they read on a transparent PNG as well.
        _drawBranchBreaks() {
            const enclosure = this.container?.querySelector?.('svg g.phylotree-container');
            if (!enclosure) return;
            let layer = enclosure.querySelector('g.branch-breaks');
            const breaks = this.options?.layout === 'radial' ? [] : (this.longBranchBreaks || []).filter(({ node }) =>
                !node.hidden && !node.notshown && node.parent
                && Number.isFinite(node.screen_x) && Number.isFinite(node.parent.screen_x)
                && Number.isFinite(node.screen_y));
            if (!breaks.length) {
                if (layer) layer.remove();
                return;
            }
            if (!layer) {
                layer = document.createElementNS(SVG_NS, 'g');
                layer.setAttribute('class', 'branch-breaks');
                layer.setAttribute('pointer-events', 'none');
                enclosure.appendChild(layer);
            }
            while (layer.firstChild) layer.removeChild(layer.firstChild);
            // Same size as the support values, held at that screen size like them on desktop
            // (_applyTextSizingFromZoom resizes these on every zoom).
            const supportFont = (Number(document.getElementById('input-support-font')?.value)
                || this.options.supportBasePx || 9) / (this._labelVisualK || 1);
            breaks.forEach(({ node, length }) => {
                const start = node.parent.screen_x;
                const end = node.screen_x;
                const y = node.screen_y;
                if (end - start < 12) return;
                const mid = (start + end) / 2;
                const mark = document.createElementNS(SVG_NS, 'path');
                mark.setAttribute('class', 'branch-break-mark');
                mark.setAttribute('d', `M${mid - 5},${y + 5}L${mid - 1},${y - 5}M${mid + 1},${y + 5}L${mid + 5},${y - 5}`);
                const label = document.createElementNS(SVG_NS, 'text');
                label.setAttribute('class', 'branch-break-label');
                label.setAttribute('x', String(mid));
                label.setAttribute('y', String(y - 7));
                label.setAttribute('text-anchor', 'middle');
                label.setAttribute('style', `font-size:${supportFont}px`);
                label.textContent = this._formatBreakLength(length);
                const title = document.createElementNS(SVG_NS, 'title');
                title.textContent = `Branch drawn shortened to give the rest of the tree room. True length ${length}`
                    + ' (scale bar units). Every other branch is drawn to scale.';
                const group = document.createElementNS(SVG_NS, 'g');
                group.setAttribute('class', 'branch-break');
                group.appendChild(mark);
                group.appendChild(label);
                group.appendChild(title);
                layer.appendChild(group);
            });
        }

        // --- PUBLIC API FOR CONTROLLER ---

        setOptions(newOpts) {
            // Alan 10/20/26 - Breaks change where nodes are drawn, so a change relays the tree.
            const breaksChanged = Boolean(newOpts) && 'breakLongBranches' in newOpts
                && Boolean(newOpts.breakLongBranches) !== Boolean(this.options.breakLongBranches);
            Object.assign(this.options, newOpts);
            if (breaksChanged) {
                this._computeLongBranchBreaks();
                this._relayoutHorizontal();
                this._scheduleBranchBreakDraw();
            }
            // Decide if we need full redraw or implemented partial update
            // For thresholds, we can just re-run support labels
            this._addSupportLabels();
            this._updateNodeStylesOnly(); // in case filter logic uses options
        }

        updateLayout(layout, alignTips) {
            let changed = false;
            // Handle toggle logic safely
            if (layout && layout !== this.options.layout) {
                this.options.layout = layout;
                changed = true;
            }
            if (typeof alignTips === 'boolean' && alignTips !== this.options.alignTips) {
                this.options.alignTips = alignTips;
                changed = true;
            }
            if (changed) {
                // Reset spacing state on layout change prevents weird accumulations
                // Alan 7/17/26 - Retain the large-tree vertical recommendation when a layout change resets manual spacing.
                this.spacingState = { x: 0, y: this._recommendedVerticalSpacingDelta() };
                this._draw();
            }
        }

        updateSpacing(xDelta, yDelta) {
            // Alan 10/20/26 - Horizontal is a Width step now (stepHorizontalPercent); a caller
            // that still sends an x delta gets one step in that direction.
            if (xDelta) this.stepHorizontalPercent(Math.sign(xDelta));
            if (!yDelta) return;

            // Update accumulated state
            // Alan 12/10/26 - Never space tips closer than their labels are tall: below that the
            // names run into each other. The state is clamped too, so after hitting the floor a
            // single + click opens the rows again instead of first paying back invisible steps.
            // A decrease stops at the floor but never pushes rows apart (a large chosen font can
            // put the floor above the current spacing).
            const baseY = this.baseSpacing?.y || 20;
            const currentPitch = Math.max(10, Math.min(100, baseY + this.spacingState.y));
            const floorPitch = Math.min(100, Math.max(10, this._minimumTipPitch()));
            const minPitch = yDelta < 0 ? Math.min(floorPitch, currentPitch) : 10;
            this.spacingState.y = Math.max(minPitch - baseY, Math.min(100 - baseY, this.spacingState.y + yDelta));

            if (DEBUG_MODE) console.log('Spacing update:', { y: this.spacingState.y, yDelta });

            // Try incremental update via phylotree's native API (faster than full redraw)
            const display = this.tree?.display;
            if (display && typeof display.spacing_x === 'function') {
                try {
                    // Calculate new absolute values
                    // Alan 12/10/26 - Same floor as the state above (tips no closer than their labels).
                    const targetY = Math.max(minPitch, Math.min(100, baseY + this.spacingState.y));

                    if (DEBUG_MODE) console.log('Incremental spacing update:', { targetY });

                    // Note: phylotree uses inverted conventions - spacing_x affects vertical
                    display.spacing_x(targetY, true); // Y state -> spacing_x (vertical)

                    if (typeof display.update === 'function') {
                        display.update();
                        // Re-add support labels after layout change
                        if (this.spacingTimeout) clearTimeout(this.spacingTimeout);
                        this.spacingTimeout = setTimeout(() => {
                            this._addSupportLabels();
                            this._applyTextSizingFromZoom();
                        }, 100);
                        return; // Success!
                    }
                } catch (e) {
                    if (DEBUG_MODE) console.log('Incremental spacing failed, falling back to full redraw:', e);
                }
            }

            // Fallback: full redraw
            this._draw();
        }

        // Alan 8/28/26 - Keep +/- on phylotree's D3 behavior so buttons and pinch update the
        // same __zoom transform; no spacing state or redraw participates in camera zoom.
        // Alan 12/10/26 - The buttons used to scale about the middle of the tree pane, but on
        // desktop the pane grows to the tree's full height, so its middle is usually far below
        // the window and every click slid the tree down and right. Anchor instead on the top-left
        // of the part of the pane that is on screen, so what the reader is looking at stays put.
        // Zooming out stops once the whole tree is in view; further out is only empty space.
        // Returns 'zoomed', or 'limit' when the button could not go further.
        zoomCamera(factor) {
            const display = this.tree?.display;
            const svgNode = this.container?.querySelector('svg');
            if (!display || typeof display.set_camera !== 'function' || !svgNode || !(factor > 0)) return false;
            let t;
            try { t = window.d3v7.zoomTransform(this.cachedZoomNode || svgNode); } catch (_) { return false; }
            const k0 = t.k || 1;
            // 0.1-10 is the zoom behaviour's own range (phylotree.js scaleExtent).
            let k1 = Math.max(0.1, Math.min(10, k0 * factor));
            if (factor < 1) {
                const floor = this._wholeTreeZoom();
                if (floor) k1 = Math.max(k1, Math.min(floor, k0));
            }
            if (Math.abs(k1 - k0) < 1e-6) return 'limit';
            const svgRect = svgNode.getBoundingClientRect();
            const pane = this.container.getBoundingClientRect();
            // The tree's own top-left corner when it is on screen (so it does not drift), else
            // the top-left of the visible part of the pane.
            const treeRect = svgNode.querySelector('.phylotree-container')?.getBoundingClientRect();
            const anchorX = Math.max(pane.left, 0, treeRect ? treeRect.left : -Infinity);
            const anchorY = Math.max(pane.top, 0, treeRect ? treeRect.top : -Infinity);
            const px = anchorX - svgRect.left;
            const py = anchorY - svgRect.top;
            const ratio = k1 / k0;
            return display.set_camera(k1, px - (px - t.x) * ratio, py - (py - t.y) * ratio) ? 'zoomed' : false;
        }

        // Alan 12/10/26 - The zoom at which the whole drawn tree fits one window (never above
        // 1), or null when it cannot be measured. The pane usually starts half way down the
        // page, under the toolbar, but the reader can scroll it up, so a full window is the
        // honest measure of "the whole tree is in view"; the pane's own width still applies.
        _wholeTreeZoom() {
            const group = this.container?.querySelector('svg .phylotree-container');
            if (!group) return null;
            let box;
            try { box = group.getBBox(); } catch (_) { return null; }
            if (!(box.width > 0 && box.height > 0)) return null;
            const pane = this.container.getBoundingClientRect();
            // In full screen the pane has a fixed height, which caps it.
            const expanded = document.body.classList.contains('tree-expanded');
            const visibleHeight = Math.min(window.innerHeight || 800, expanded ? this.container.clientHeight : Infinity);
            const visibleWidth = Math.min(pane.right, window.innerWidth || pane.right) - Math.max(0, pane.left);
            if (!(visibleHeight > 0 && visibleWidth > 0)) return null;
            return Math.min(1, (visibleHeight - 16) / box.height, (visibleWidth - 16) / box.width);
        }

        // Alan 12/10/26 - The tip label size the reader chose (Layout -> font size), in screen px.
        _tipBaseFontPx() {
            const input = document.getElementById("input-tip-font");
            const fromInput = input ? Number(input.value) : NaN;
            return Number.isFinite(fromInput) && fromInput > 0 ? fromInput : (this.options.tipBasePx || 14);
        }

        // Alan 12/10/26 - Closest vertical spacing at which full-size tip labels do not touch.
        _minimumTipPitch() {
            // A label's box is ~1.17x its font size, so 1.25x leaves a sliver between rows.
            return Math.ceil(this._tipBaseFontPx() * 1.25);
        }

        // Alan 7/17/26 - Replace the relative spacing state so persisted preferences do not compound after redraws.
        setSpacingState(x, y) {
            // Alan 10/20/26 - x is ignored: it was a per-level pixel offset from the retired
            // max_depth x 20px width, and means nothing against a fitted width. Saved
            // preferences carry widthPercent instead (setHorizontalPercent).
            // Alan 7/17/26 - Normalize malformed stored vertical values to the established zero offset.
            const nextY = Number.isFinite(Number(y)) ? Number(y) : 0;
            // Alan 7/17/26 - Reuse incremental rendering with only the difference from the current state.
            this.updateSpacing(0, nextY - this.spacingState.y);
        }

        // Alan 10/20/26 - The width currently drawn, as a percentage of the fitted width.
        getHorizontalPercent() {
            return this.horizontalPercent;
        }

        // Alan 10/20/26 - Draw the tree at this percentage of the width that fits the pane.
        // options.transient (a clade stretch) changes what is drawn but not the reader's saved
        // choice; options.announce false leaves the change event to the caller.
        setHorizontalPercent(percent, options = {}) {
            const value = Number(percent);
            const next = Number.isFinite(value)
                ? Math.max(HORIZONTAL_PERCENT_MIN, Math.min(this._maxHorizontalPercent(), value))
                : 100;
            this.horizontalPercent = next;
            if (!options.transient) {
                this.savedHorizontalPercent = Math.min(HORIZONTAL_PERCENT_SAVED_MAX, next);
            }
            this._fitCorrections = 0;
            this._relayoutHorizontal();
            if (options.announce !== false) this._announceHorizontalPercent(options.reason || 'set');
            return next;
        }

        // Alan 10/20/26 - One Width button press: the next step in HORIZONTAL_PERCENT_STEPS, or
        // 1.25x beyond either end of it (a stretched clade can sit well past 800%).
        stepHorizontalPercent(direction) {
            const current = this.horizontalPercent;
            let next;
            if (direction > 0) {
                next = HORIZONTAL_PERCENT_STEPS.find(step => step > current + 0.5);
                if (next === undefined) next = current * 1.25;
            } else {
                next = HORIZONTAL_PERCENT_STEPS.slice().reverse().find(step => step < current - 0.5);
                if (next === undefined) next = current / 1.25;
            }
            return this.setHorizontalPercent(next, { reason: 'step' });
        }

        // Alan 10/20/26 - Stretch the whole tree until one clade, from its root to its deepest
        // tip, spans the fitted branch area -- which leaves exactly room for its labels -- and
        // scroll so it is the clade on screen. The rest of the tree is still drawn, at the same
        // scale, so the scale bar stays true and scrolling shows the clade's neighbours. It is
        // a view: nothing is pruned or saved, and Fit returns to the whole tree.
        stretchCladeToWidth(node) {
            const display = this.tree?.display;
            if (!display || !node || this.options.layout === 'radial') return null;
            const tips = this._visibleDescendantTips(node);
            if (tips.length < 2 || !Number.isFinite(node.screen_x)) return null;
            const span = Math.max(...tips.map(tip => tip.screen_x)) - node.screen_x;
            if (!(span > 0)) return null;
            const before = this.horizontalPercent;
            // 0.9 keeps a short run of the clade's own stem visible on the left.
            const wanted = before * (this._fittedBranchWidth() * 0.9) / span;
            const applied = wanted > before * 1.05
                ? this.setHorizontalPercent(wanted, { transient: true, announce: false })
                : before;
            this._scrollCladeIntoView(node, tips);
            const result = {
                percent: applied,
                magnification: applied / before,
                capped: applied < wanted - 0.5,
                alreadyWide: applied === before,
                tipCount: tips.length
            };
            this._announceHorizontalPercent('clade', result);
            return result;
        }

        applyTextSizing() {
            this._applyTextSizingFromZoom();
            // Alan 10/20/26 - A new tip font changes the labels' width, so re-check the fit.
            this._scheduleFitCheck();
        }

        // Alan 8/17/26 - Keep the independent tip-label offset in the requested 0-80 px,
        // two-pixel-step range and repaint without changing branch geometry.
        setTipLabelGap(value) {
            const numeric = Number(value);
            const clamped = Number.isFinite(numeric)
                ? Math.max(0, Math.min(80, Math.round(numeric / 2) * 2))
                : 2;
            this.tipLabelGap = clamped;
            const output = document.getElementById('tip-label-gap-value');
            if (output) output.textContent = String(clamped);
            // Alan 8/17/26 - Ask phylotree to recompute its label padding immediately so a
            // large gap cannot push labels beyond the fixed-step SVG viewport.
            const display = this.tree?.display;
            if (display) {
                display.options['tip-label-gap'] = clamped;
                // Alan 8/17/26 - Reset phylotree's raw size before resizeSvg adds padding,
                // preventing repeated gap clicks from compounding the current SVG dimensions.
                if (typeof display.placenodes === 'function') display.placenodes();
                if (typeof display.resizeSvg === 'function') {
                    display.resizeSvg(display.phylotree, display.svg, false);
                }
            }
            this._applyTextSizingFromZoom();
            // Alan 10/20/26 - The gap is part of the labels' width, so re-check the fit.
            this._scheduleFitCheck();
            return clamped;
        }

        // Alan 8/17/26 - Convert the saved screen-space gap into an outward SVG offset.
        // Alan 9/23/26 - A tip with a polytomy connector starts its gap where the connector ends.
        _tipLabelDx(node, zoomScale = 1) {
            const direction = node?.text_align === 'end' ? -1 : 1;
            // Read the decision _drawPolytomyConnector cached for this draw: the zoom pass calls
            // this for every tip on every frame, and re-scanning siblings made a polytomy O(k^2).
            const connector = node && node.__polytomyConnector ? POLYTOMY_CONNECTOR_PX : 0;
            return direction * (this.tipLabelGap + connector) / (zoomScale || 1);
        }

        /**
         * Alan 9/23/26 - True for a displayed tip whose parent is a multifurcation (more than two
         * displayed children) and whose own incoming branch is effectively zero-length, i.e. a
         * tip that would otherwise be drawn sitting on the vertical backbone. A tip with a
         * positive-length branch already has a visible horizontal segment, and a zero-length tip
         * in a bifurcation is left as drawn. Aligned tips are skipped: their dotted tracer
         * already runs from the backbone to the label column.
         */
        _needsPolytomyConnector(node) {
            if (!node || !node.parent || this.options?.alignTips) return false;
            if ((node.children || []).length) return false;
            const siblings = (node.parent.children || []).filter((child) => !child.notshown && !child.hidden);
            if (siblings.length <= 2) return false;
            return this._hasZeroLengthIncomingBranch(node);
        }

        /**
         * Alan 9/23/26 - Add, update or remove the polytomy connector inside one tip's node group.
         *
         * Display geometry only: a short path from the node outward toward its label, sized in
         * screen pixels with the same zoom factor as the labels (see _applyTextSizingFromZoom).
         * It lives in the node group so it moves with the node and is cloned into every export.
         * Deliberately not a <line> (drawNode removes those as tracers) and not class "branch"
         * (phylotree binds every path.branch to an edge); tree_viewer.css and phylotree.css give
         * it the branch stroke by sharing the branch rules' selector lists.
         */
        _drawPolytomyConnector(element, node) {
            const group = element && typeof element.node === 'function' ? element.node() : null;
            if (!group || typeof group.querySelector !== 'function') return;
            let peg = group.querySelector('path.polytomy-connector');
            if (!this._needsPolytomyConnector(node)) {
                if (peg) peg.remove();
                if (node) node.__polytomyConnector = null;
                return;
            }
            if (!peg) {
                peg = document.createElementNS(SVG_NS, 'path');
                peg.setAttribute('class', 'polytomy-connector');
                peg.setAttribute('fill', 'none');
                peg.setAttribute('pointer-events', 'none');
                // Paint under the label so a long connector can never cover text.
                group.insertBefore(peg, group.firstChild);
            }
            peg.setAttribute('d', this._polytomyConnectorD(node));
            if (this.options.layout === 'radial' && Number.isFinite(node.text_angle)) {
                peg.setAttribute('transform', `rotate(${node.text_angle})`);
            } else {
                peg.removeAttribute('transform');
            }
            node.__polytomyConnector = peg;
            this._syncPolytomyConnectorState(node);
            // drawNode has just reset the label's dx to phylotree's own offset; move it past
            // the connector now rather than waiting for the next text-sizing pass.
            const label = group.querySelector('text.phylotree-node-text');
            if (label) label.setAttribute('dx', String(this._tipLabelDx(node, this._labelVisualK || 1)));
        }

        // Alan 9/24/26 - Path data for a connector at the current label zoom factor, shared by
        // _drawPolytomyConnector and the zoom pass's in-place resize.
        _polytomyConnectorD(node) {
            const direction = node.text_align === 'end' ? -1 : 1;
            const length = POLYTOMY_CONNECTOR_PX / (this._labelVisualK || 1);
            return `M0,0H${direction * length}`;
        }

        // Alan 9/23/26 - A connector extends its tip's branch, so it shows that branch's
        // selection, tag and any explicit stroke colour. It never copies the support fade:
        // terminal branches are not faded, and the connector is a layout marker in any case.
        _syncPolytomyConnectorState(node) {
            const peg = node && node.__polytomyConnector;
            if (!peg || !peg.classList) return;
            const branch = node.__branchPath;
            const classes = branch && branch.classList;
            peg.classList.toggle('polytomy-connector-selected', Boolean(classes && classes.contains('branch-selected')));
            peg.classList.toggle('polytomy-connector-tagged', Boolean(classes && classes.contains('branch-tagged')));
            const stroke = branch && branch.style ? branch.style.stroke : '';
            if (stroke) peg.style.setProperty('stroke', stroke);
            else peg.style.removeProperty('stroke');
        }

        // Alan 9/24/26 - Reorder children for a Sort mode; shared by sortNodes and by render(),
        // which calls it before any display exists. Returns false if phylotree cannot sort.
        _resortChildren(mode) {
            // Metric: Total Descendants (clade size)
            const countDescendants = (node) => {
                if (node.__total_descendants !== undefined) return node.__total_descendants;
                if (!node.children || !node.children.length) return 0;
                let c = 0;
                node.children.forEach(child => c += 1 + countDescendants(child));
                node.__total_descendants = c;
                return c;
            };

            // This method exists in most v2 builds. If not, we can't sort easily without re-implementing.
            // Check for both camelCase and snake_case versions (phylotree builds vary)
            const resortFn = typeof this.tree.resortChildren === 'function'
                ? this.tree.resortChildren.bind(this.tree)
                : (typeof this.tree.resort_children === 'function'
                    ? this.tree.resort_children.bind(this.tree)
                    : null);

            if (!resortFn) return false;
            resortFn((a, b) => {
                if (mode === 'original') return (a.__original_index || 0) - (b.__original_index || 0);
                const valA = countDescendants(a);
                const valB = countDescendants(b);
                return (mode === 'asc') ? valA - valB : valB - valA;
            });
            return true;
        }

        sortNodes(mode) {
            if (!this.tree) return;

            if (this._resortChildren(mode)) {
                // Incremental update if possible
                if (this.tree.display && typeof this.tree.display.update === 'function') {
                    // Alan 5/9/26 - Reapply sequence metric filters after ladderizing so hidden tips stay hidden.
                    this._applySequenceFilters({ updateDisplay: false });
                    this.tree.display.update();
                    this._addSupportLabels(); // Re-position labels
                } else {
                    this._draw();
                }
            } else {
                console.warn("tree.resortChildren / tree.resort_children not found");
            }
        }

        fitToView() {
            // Ideally: manipulate zoom transform.
            // Phylotree v2 usually resets zoom on redraw.
            // Alan 10/20/26 - Fit also returns the width to 100% of the pane (undoing a Width
            // change or a clade stretch) and scrolls back to the root.
            this.horizontalPercent = 100;
            this.savedHorizontalPercent = 100;
            if (this.container) this.container.scrollLeft = 0;
            this._announceHorizontalPercent('fit');
            this._draw();
        }

        // Alan 9/23/26 - Radial trees open fitted to the visible pane. phylotree draws them
        // at full size in the middle of a square padded by the LONGEST label on every side,
        // so at 1:1 the visible corner of that square is empty and the tree reads as "off to
        // the right and down". Fit the drawing's real extent (branches plus the labels as
        // drawn) into the part of the tree pane that is on screen, never enlarging it, and
        // make the canvas the size of that pane so the page does not scroll through the
        // rest of the square. Needs a settled layout, hence 'transitions': false in _draw().
        _frameRadialTree() {
            if (this.options.layout !== 'radial') return;
            const display = this.tree?.display;
            const svgNode = this.container.querySelector('svg');
            const group = svgNode?.querySelector('.phylotree-container');
            if (!display || typeof display.set_camera !== 'function' || !group) return;
            let box;
            try { box = group.getBBox(); } catch (_) { return; }
            if (!(box.width > 0 && box.height > 0)) return;
            const layout = Array.isArray(display.layout_translate) ? display.layout_translate : [0, 0];
            const style = window.getComputedStyle(this.container);
            const padLeft = parseFloat(style.paddingLeft) || 0;
            const padRight = parseFloat(style.paddingRight) || 0;
            const padTop = parseFloat(style.paddingTop) || 0;
            const padBottom = parseFloat(style.paddingBottom) || 0;
            const paneWidth = this.container.clientWidth - padLeft - padRight;
            // On desktop the container grows with the SVG, so its height says nothing about
            // what is on screen: use the window below the pane's top edge. In full screen and
            // on phones the container has a fixed height, which caps it.
            const top = this.container.getBoundingClientRect().top + padTop;
            const fixedHeight = this.container.clientHeight - padTop - padBottom;
            const paneHeight = Math.max(320, Math.min(
                (window.innerHeight || 800) - Math.max(0, top) - 12,
                document.body.classList.contains('tree-expanded') ? fixedHeight : Infinity
            ));
            if (!(paneWidth > 0)) return;
            const margin = 8;
            // 0.1 is the zoom behaviour's lower limit; going below it would jump on the next zoom.
            const k = Math.max(0.1, Math.min(1,
                (paneWidth - 2 * margin) / box.width,
                (paneHeight - 2 * margin) / box.height));
            // The camera sits on top of the layout translate, so the box is shifted by it.
            const x = (paneWidth - k * box.width) / 2 - k * (box.x + layout[0]);
            const y = (paneHeight - k * box.height) / 2 - k * (box.y + layout[1]);
            display.set_camera(k, x, y);
            svgNode.setAttribute('width', String(Math.floor(paneWidth)));
            svgNode.setAttribute('height', String(Math.floor(paneHeight)));
            this._applyTextSizingFromZoom();
        }

        // Alan 5/11/26 - Apply persisted tip renames after loading Newick while preserving original IDs for edit actions.
        applyRenames(renames = {}) {
            if (!this.tree || !renames || typeof renames !== 'object') return;
            let changed = false;
            this.tree.traverse_and_compute(node => {
                const data = node.data || node;
                const originalName = data.__original_name || node.__original_name || data.name || node.name;
                if (!originalName) return;
                if (!data.__original_name) data.__original_name = originalName;
                if (!node.__original_name) node.__original_name = originalName;
                if (Object.prototype.hasOwnProperty.call(renames, originalName)) {
                    // Alan 7/15/26 - Keep persisted rename labels free of pipeline-only MAFFT and RiC annotations too.
                    const displayName = cleanTipDisplayName(renames[originalName]);
                    // Alan 12/3/26 - A renamed tip shows the user's text, never a swapped MycoMap form.
                    delete data.__mycomap_full;
                    delete data.__mycomap_short;
                    if (data.name !== displayName) {
                        data.name = displayName;
                        if (node.name !== undefined) node.name = displayName;
                        changed = true;
                    }
                }
            });
            if (changed) {
                this._cacheNodes();
                this._applySequenceFilters({ updateDisplay: false });
                this._draw();
            }
        }

        toggleSupport(show) {
            this.options.showSupport = show;
            this._addSupportLabels(); // Just add/remove text (no massive redraw)
        }

        applyFilter(text) {
            this._searchText = text || '';
            this._markSearchMatches();
            this._updateNodeStylesOnly();
        }

        // Alan 1/2/27 - Also run when tips are folded or unfolded, which changes the row a match lights up.
        _markSearchMatches() {
            const term = (this._searchText || '').toLowerCase();
            if (!term) {
                // FAST: Iterate Array
                for (const n of this.allNodes) { delete n.__search_match; }
                return;
            }

            // FAST: Iterate Array
            for (const n of this.allNodes) {
                const name = n.data.name || "";
                // Alan 12/3/26 - Also search the saved name, so a MycoMap id the label no longer shows still finds its tip.
                const savedName = n.data.__original_name || "";
                n.__search_match = name.toLowerCase().includes(term) || savedName.toLowerCase().includes(term);
            }
            // Alan 12/31/26 - A match on a folded tip lights up the row that stands for it.
            for (const n of this.allNodes) {
                if (n.__foldedInto && n.__search_match) n.__foldedInto.__search_match = true;
            }
        }

        getNodeIdFromEvent(event) {
            if (!event || !event.target) return null;
            const g = event.target.closest('g.node, g.internal-node');
            if (!g || !window.d3v7) return null;
            try {
                const d = window.d3v7.select(g).datum();
                return d?.data?.__original_name || d?.data?.name || d?.name || null;
            } catch (e) { return null; }
        }



        getStats() {
            return this.lastStats;
        }

        // Alan 5/9/26 - Let the controller update sequence metric filters from live slider input.
        setSequenceFilterOptions(newOpts = {}) {
            // Alan 7/20/26 - Accept minimum coverage thresholds plus the independent maximum-identity cutoff.
            ['queryCoverThreshold', 'subjectCoverThreshold', 'identityMaximum'].forEach(key => {
                if (Object.prototype.hasOwnProperty.call(newOpts, key)) {
                    const nextValue = Number(newOpts[key]);
                    this.options[key] = Number.isFinite(nextValue)
                        ? Math.max(0, Math.min(100, nextValue))
                        : 0;
                }
            });
            return this._applySequenceFilters({ updateDisplay: true });
        }

        // Alan 5/9/26 - Restore all tips by clearing view-only sequence metric filters.
        resetSequenceFilters() {
            this.options.queryCoverThreshold = 0;
            this.options.subjectCoverThreshold = 0;
            // Alan 7/20/26 - Reset maximum identity to 100 so all identity values remain visible.
            this.options.identityMaximum = 100;
            return this._applySequenceFilters({ updateDisplay: true });
        }

        // Alan 5/9/26 - Expose current sequence metric filter values and counts for slider labels.
        getSequenceFilterStats() {
            return this._getSequenceFilterStats();
        }

        /**
         * Export the current tree as a Newick string.
         * Selection is not written: a {Selected} tag after a label is read as part of the
         * name (or replaces a quoted one) by Biopython and most other parsers.
         * @returns {string} Newick string representation of the current tree state.
         */
        getNewickString(options = {}) {
            if (!this.tree) return "";
            // Alan 9/24/26 - With options.typeLabels, type-specimen tips are written as
            // "<label> (holotype)". Names are swapped only for the serialization and restored in
            // `finally`. A tip with no __original_name is keyed by its name, so that is pinned too
            // so its node id stays stable while relabelled.
            const relabeled = [];
            if (options.typeLabels) {
                for (const node of this._getLeafNodes()) {
                    const data = node.data || node;
                    if (!node.__typeSpecimen || typeof data.name !== 'string') continue;
                    const labelled = appendTypeStatusToLabel(data.name, node.__typeSpecimen);
                    if (labelled === data.name) continue;
                    relabeled.push({ data, name: data.name, pinned: !data.__original_name });
                    if (!data.__original_name) data.__original_name = data.name;
                    data.name = labelled;
                }
            }
            try {
                return this._serializeNewick();
            } finally {
                for (const entry of relabeled) {
                    entry.data.name = entry.name;
                    if (entry.pinned) delete entry.data.__original_name;
                }
            }
        }

        // Alan 9/24/26 - Split from getNewickString so the type-label swap can wrap it.
        _serializeNewick() {
            const tree = this.exportTree || this.tree;
            if (this.exportTree) {
                const displayTips = new Map(this._getLeafNodes().map(node => [this._getNodeId(node), node]));
                tree.traverse_and_compute(node => {
                    if (node.children?.length) return;
                    const id = this._getNodeId(node);
                    const display = displayTips.get(id);
                    if (!display) return;
                    node.data.__original_name = id;
                    node.data.name = (display.data || display).name;
                    // Alan 12/31/26 - Folding is only how the tree is drawn; the file keeps those tips.
                    node.notshown = Boolean(display.notshown && !display.__foldedInto);
                });
            }
            // Alan 12/31/26 - Same for the display tree itself, put back once it is written.
            const folded = this.exportTree ? [] : this._getLeafNodes().filter(node => node.__foldedInto);
            folded.forEach((node) => { node.notshown = false; });
            try {
                // Alan 12/13/26 - No {Selected} tag: Biopython read 'A B'{Selected} as a tip named "{Selected}", losing the real name.
                return tree.getNewick(() => "");
            } finally {
                folded.forEach((node) => { node.notshown = true; });
            }
        }

        exportSVG() {
            const svg = this.container.querySelector('svg');
            if (!svg) throw new Error('No SVG found in tree container.');

            const { clone } = this._buildExportClone(svg);

            // Serialize and download
            const data = (new XMLSerializer()).serializeToString(clone);
            const blob = new Blob([data], { type: "image/svg+xml;charset=utf-8" });
            const url = URL.createObjectURL(blob);
            const link = document.createElement("a");
            link.href = url;
            link.download = `tree_${Date.now()}.svg`;
            document.body.appendChild(link);
            link.click();
            document.body.removeChild(link);
            URL.revokeObjectURL(url);
        }

        /**
         * Shared helper: clones the live SVG and prepares it for export.
         *
         * Handles:
         *  - Dark Reader artifact removal
         *  - Embedding relevant document CSS
         *  - Merging selection/search inline styles (preserving existing)
         *  - Copying support-label positioning attributes
         *  - Resolving pixel dimensions via getBoundingClientRect (% attrs ignored)
         *  - Preserving / synthesising the viewBox
         *
         * @param {SVGSVGElement} svg
         * @returns {{ clone: SVGSVGElement, width: number, height: number }}
         */
        _buildExportClone(svg) {
            const clone = svg.cloneNode(true);

            // 1. Strip Dark Reader artifacts (recursive)
            const removeDarkReader = (el) => {
                if (!el || !el.getAttribute) return;
                [...el.attributes].forEach(attr => {
                    if (attr.name.startsWith('data-darkreader')) el.removeAttribute(attr.name);
                });
                const style = el.getAttribute('style');
                if (style) {
                    const clean = style.replace(/--darkreader-[^;]+;?/g, '').trim();
                    if (clean) el.setAttribute('style', clean);
                    else el.removeAttribute('style');
                }
                for (const child of el.children) removeDarkReader(child);
            };
            removeDarkReader(clone);
            // Alan 8/21/26 - The invisible right-click targets behind each annotation are UI
            // only; keep them out of exported SVG/JPG figures.
            clone.querySelectorAll('.clade-annotation-hit').forEach(hit => hit.remove());
            // Alan 10/5/26 - The dirty-read marker is a heuristic for the viewer, not a fact for a figure.
            clone.querySelectorAll('.dirty-read-badge, .dirty-read-title').forEach(el => el.remove());
            // Alan 12/3/26 - Record-number links are a viewer affordance; a figure gets the plain text.
            clone.querySelectorAll('a.tip-record-link').forEach(anchor => {
                anchor.replaceWith(clone.ownerDocument.createTextNode(anchor.textContent));
            });
            clone.querySelectorAll('title.type-specimen-title[data-type-text]').forEach(t => {
                t.textContent = t.getAttribute('data-type-text');
                t.removeAttribute('data-type-text');
            });
            clone.querySelectorAll('style').forEach(s => {
                if ((s.textContent || '').toLowerCase().includes('darkreader')) s.remove();
            });

            // 2. Extract and embed relevant CSS rules
            const relevantPatterns = [
                /\.node\b/, /\.branch\b/, /\.phylotree/, /\.internal-node/,
                /\.tree-/, /circle/, /path/, /text/, /line/,
                /\.node-support-value/, /\.selected/,
                // Alan 9/23/26 - Polytomy connectors carry the branch stroke into the figure.
                /\.polytomy-connector/
            ];
            let cssText = '';
            try {
                for (const sheet of document.styleSheets) {
                    let rules;
                    try { rules = sheet.cssRules || sheet.rules; } catch (_) { continue; }
                    if (!rules) continue;
                    for (const rule of rules) {
                        if (rule.type !== CSSRule.STYLE_RULE) continue;
                        const sel = rule.selectorText || '';
                        if (relevantPatterns.some(p => p.test(sel))) {
                            cssText += rule.cssText.replace(/--darkreader-[^;:]+:[^;]+;?/g, '') + '\n';
                        }
                    }
                }
            } catch (e) {
                if (typeof DEBUG_MODE !== 'undefined' && DEBUG_MODE)
                    console.warn('Could not extract all stylesheets:', e);
            }
            if (cssText) {
                let defs = clone.querySelector('defs');
                if (!defs) {
                    defs = document.createElementNS('http://www.w3.org/2000/svg', 'defs');
                    clone.insertBefore(defs, clone.firstChild);
                }
                const styleEl = document.createElementNS('http://www.w3.org/2000/svg', 'style');
                styleEl.setAttribute('type', 'text/css');
                styleEl.textContent = cssText;
                defs.appendChild(styleEl);
            }

            // 3. Merge selection/search inline styles (prepend so they win; preserve rest)
            const origShapes = svg.querySelectorAll('.node circle, .node path, .node rect');
            const cloneShapes = clone.querySelectorAll('.node circle, .node path, .node rect');
            const sn = Math.min(origShapes.length, cloneShapes.length);
            for (let i = 0; i < sn; i++) {
                const os = origShapes[i].getAttribute('style') || '';
                if (os.includes('fill') || os.includes('stroke')) {
                    const fm = os.match(/fill\s*:\s*([^;]+)/);
                    const sm = os.match(/stroke\s*:\s*([^;]+)/);
                    let ov = '';
                    if (fm) ov += `fill:${fm[1].trim()};`;
                    if (sm) ov += `stroke:${sm[1].trim()};`;
                    if (ov) {
                        const existing = cloneShapes[i].getAttribute('style') || '';
                        cloneShapes[i].setAttribute('style', ov + existing);
                    }
                }
            }

            // 4. Copy support-label positioning + essential styles
            const origTexts = svg.querySelectorAll('text.node-support-value');
            const cloneTexts = clone.querySelectorAll('text.node-support-value');
            const tn = Math.min(origTexts.length, cloneTexts.length);
            for (let i = 0; i < tn; i++) {
                ['x', 'y', 'text-anchor', 'dominant-baseline'].forEach(attr => {
                    const val = origTexts[i].getAttribute(attr);
                    if (val) cloneTexts[i].setAttribute(attr, val);
                });
                const os = origTexts[i].getAttribute('style') || '';
                const fsm = os.match(/font-size\s*:\s*([^;]+)/);
                const swm = os.match(/stroke-width\s*:\s*([^;]+)/);
                let es = '';
                if (fsm) es += `font-size:${fsm[1].trim()};`;
                if (swm) es += `stroke-width:${swm[1].trim()};`;
                if (es) {
                    const existing = cloneTexts[i].getAttribute('style') || '';
                    cloneTexts[i].setAttribute('style', es + existing);
                }
            }

            // Alan 9/23/26 - 4b. Carry each branch's ON-SCREEN opacity into the figure. The
            //    stylesheet rules are scoped to #tree-container and do not match inside the
            //    standalone clone, so the computed value (support fade, minus any selection or
            //    hover override) is written inline. With fading off every branch computes to 1
            //    and nothing is written, so the export is unfaded too.
            const origBranches = svg.querySelectorAll('path.branch');
            const cloneBranches = clone.querySelectorAll('path.branch');
            const bn = Math.min(origBranches.length, cloneBranches.length);
            for (let i = 0; i < bn; i++) {
                const opacity = parseFloat(window.getComputedStyle(origBranches[i]).strokeOpacity);
                if (Number.isFinite(opacity) && opacity < 1) {
                    cloneBranches[i].style.setProperty('stroke-opacity', String(opacity));
                } else {
                    cloneBranches[i].style.removeProperty('stroke-opacity');
                }
            }

            // 5. Resolve pixel dimensions.
            //    Prefer getBoundingClientRect because it is reliable even when SVG attrs use "%" or are unset.
            //    Only fall back to attribute value if it parses as a plain number (no % unit).
            const rect = svg.getBoundingClientRect();
            let width = rect.width || 0;
            let height = rect.height || 0;
            if (!width) {
                const raw = svg.getAttribute('width') || '';
                if (/^\d+(\.\d+)?(px)?$/.test(raw.trim())) width = parseFloat(raw);
            }
            if (!height) {
                const raw = svg.getAttribute('height') || '';
                if (/^\d+(\.\d+)?(px)?$/.test(raw.trim())) height = parseFloat(raw);
            }
            if (!width) width = 1200;
            if (!height) height = 800;

            clone.setAttribute('width', width);
            clone.setAttribute('height', height);

            // 6. Preserve viewBox (ensures correct scaling in rasterisers)
            const vb = svg.getAttribute('viewBox');
            if (vb) clone.setAttribute('viewBox', vb);
            else clone.setAttribute('viewBox', `0 0 ${width} ${height}`);

            // Alan 9/23/26 - 7. A faded branch in a figure is ambiguous without a key, so a
            //    faded export always carries one. Nothing is added when fading is off.
            // Alan 10/3/26 - A support-collapsed export says so, so a screenshot of a collapsed
            // tree cannot pass for the builder's own resolution.
            if (this._supportFadeActive() || this.getSupportCollapseSummary()) {
                ({ width, height } = this._appendSupportFadeLegend(clone, width, height));
            }

            return { clone, width, height };
        }

        // Alan 9/23/26 - True when the fade is on AND this tree has at least one binnable branch.
        _supportFadeActive() {
            if (!this.options.supportFade) return false;
            if (!window.describeSupportFade(this.lastStats?.supportType)) return false;
            return (this.allNodes || []).some((node) => this._supportFadeInfo(node));
        }

        /**
         * Alan 9/23/26 - Append the support-fade key below the tree in an export clone, growing
         * the canvas to make room. Drawn in screen pixels and scaled into the clone's viewBox
         * units. The sample strokes use class "branch" so they pick up exactly the stroke the
         * exported branches get from the embedded stylesheet.
         *
         * @returns {{width: number, height: number}} the new pixel size of the clone
         */
        _appendSupportFadeLegend(clone, width, height) {
            // Alan 10/3/26 - The key now carries the collapse note, the fade rows, or both.
            const legend = this._supportFadeActive()
                ? window.describeSupportFade(this.lastStats?.supportType) : null;
            const collapse = this.getSupportCollapseSummary();
            if (!legend && !collapse) return { width, height };
            const NS = 'http://www.w3.org/2000/svg';
            const vb = (clone.getAttribute('viewBox') || `0 0 ${width} ${height}`)
                .split(/[\s,]+/).map(Number);
            if (vb.length !== 4 || vb.some((v) => !Number.isFinite(v)) || !(vb[2] > 0)) {
                return { width, height };
            }
            const unit = vb[2] / width;

            const FONT = 11;
            const LINE = 16;
            const PAD = 12;
            const SAMPLE = 28;
            // Alan 10/3/26 - Collapse note first, then the fade key when fading is on.
            const lines = [];
            if (collapse) lines.push({ text: collapse.text, bold: true });
            if (legend) {
                lines.push(
                    { text: `Branch opacity: ${legend.statistic} support`, bold: true },
                    ...legend.rows.map((row) => ({ text: `${row.level}: ${row.text}`, level: row.level })),
                    { text: 'Terminal branches and branches without a support value are drawn solid.', note: true }
                );
            }
            // No DOM to measure in (the clone is detached), so estimate generously.
            const longest = Math.max(...lines.map((line) => line.text.length * FONT * 0.6
                + (line.level ? SAMPLE + 8 : 0)));
            const legendWidth = PAD * 2 + longest;
            const legendHeight = PAD + lines.length * LINE + PAD / 2;

            const g = document.createElementNS(NS, 'g');
            g.setAttribute('class', 'support-fade-legend');
            g.setAttribute('transform',
                `translate(${vb[0] + PAD * unit},${vb[1] + vb[3] + (PAD / 2) * unit}) scale(${unit})`);
            lines.forEach((line, index) => {
                const y = index * LINE + LINE / 2;
                let x = 0;
                if (line.level) {
                    const sample = document.createElementNS(NS, 'path');
                    sample.setAttribute('class', 'branch');
                    sample.setAttribute('d', `M0,${y} H${SAMPLE}`);
                    sample.setAttribute('style', `fill:none;stroke-opacity:${legend.opacity[line.level]}`);
                    g.appendChild(sample);
                    x = SAMPLE + 8;
                }
                const text = document.createElementNS(NS, 'text');
                text.setAttribute('x', String(x));
                text.setAttribute('y', String(y));
                text.setAttribute('dominant-baseline', 'central');
                text.setAttribute('style', `font-family:Arial, Helvetica, sans-serif;font-size:${FONT}px;`
                    + `fill:${line.note ? '#4b5563' : '#1f2937'};stroke:none;`
                    + `font-weight:${line.bold ? 'bold' : 'normal'};`
                    + `font-style:${line.note ? 'italic' : 'normal'}`);
                text.textContent = line.text;
                g.appendChild(text);
            });
            clone.appendChild(g);

            const newWidth = Math.max(width, legendWidth);
            const newHeight = height + legendHeight;
            clone.setAttribute('viewBox',
                `${vb[0]} ${vb[1]} ${vb[2] * (newWidth / width)} ${vb[3] + legendHeight * unit}`);
            clone.setAttribute('width', newWidth);
            clone.setAttribute('height', newHeight);
            return { width: newWidth, height: newHeight };
        }

        /**
         * Export the current tree visualization as a JPG image.
         * Returns a Promise that resolves when the download is triggered, or
         * rejects with a descriptive Error on any failure.
         *
         * @param {number} [quality=0.95] - JPEG quality (0–1)
         * @returns {Promise<void>}
         */
        exportJPG(quality = 0.95) {
            return this._exportRasterImage('image/jpeg', 'jpg', quality);
        }

        /**
         * Export the current tree visualization as a PNG image.
         *
         * @returns {Promise<void>}
         */
        exportPNG() {
            return this._exportRasterImage('image/png', 'png');
        }

        /**
         * Rasterize the prepared SVG clone and download it in the requested format.
         *
         * @param {string} mimeType
         * @param {string} extension
         * @param {number|undefined} quality
         * @returns {Promise<void>}
         */
        _exportRasterImage(mimeType, extension, quality) {
            return new Promise((resolve, reject) => {
                const svg = this.container.querySelector('svg');
                if (!svg) { reject(new Error('No SVG found in tree container.')); return; }

                let clone, width, height;
                try {
                    ({ clone, width, height } = this._buildExportClone(svg));
                } catch (err) { reject(err); return; }

                // Alan 9/4/26 - PNG is exported with a transparent background, so strip any
                // background paint the page put on the SVG (or on rules copied into it) before
                // rasterising. JPEG has no alpha channel and still gets a white fill below.
                if (mimeType !== 'image/jpeg') {
                    try { this._makeExportCloneTransparent(clone); } catch (_) { /* non-fatal */ }
                }

                let svgUrl;
                try {
                    const svgData = (new XMLSerializer()).serializeToString(clone);
                    const svgBlob = new Blob([svgData], { type: 'image/svg+xml;charset=utf-8' });
                    svgUrl = URL.createObjectURL(svgBlob);
                } catch (err) { reject(err); return; }

                const img = new Image();

                img.onerror = () => {
                    URL.revokeObjectURL(svgUrl);
                    reject(new Error('Failed to render SVG as image (check for unsupported CSS or external resources).'));
                };

                img.onload = async () => {
                    URL.revokeObjectURL(svgUrl);
                    try {
                        // Alan 10/20/26 - A widened or clade-stretched tree can be wider than
                        // a canvas may be (32,767px a side, ~268M px in all in Chrome), and an
                        // oversized canvas exports silently blank. Lower the resolution to fit.
                        const area = Math.max(1, width * height);
                        const fullScale = Math.min(
                            window.devicePixelRatio || 1,
                            32767 / Math.max(1, width),
                            32767 / Math.max(1, height),
                            Math.sqrt(268000000 / area)
                        );
                        // Alan 12/31/26 - Safari on iPhones and iPads stops far earlier, at
                        // 8192 x 8192 pixels in all (4096 x 4096 on older ones), and answers
                        // with no image, so ask again at those sizes.
                        let imageBlob = null;
                        let tried = null;
                        for (const pixels of [Infinity, 8192 * 8192, 4096 * 4096]) {
                            const scale = Math.min(fullScale, Math.sqrt(pixels / area));
                            if (scale === tried) continue;
                            tried = scale;
                            imageBlob = await this._encodeExportImage(img, width, height, scale, mimeType, quality);
                            if (imageBlob) break;
                        }
                        if (!imageBlob) {
                            reject(new Error(`this browser could not make a ${extension.toUpperCase()} of a tree this large. Try the SVG download.`));
                            return;
                        }
                        const imageUrl = URL.createObjectURL(imageBlob);
                        const link = document.createElement('a');
                        link.href = imageUrl;
                        link.download = `tree_${Date.now()}.${extension}`;
                        document.body.appendChild(link);
                        link.click();
                        document.body.removeChild(link);
                        // Safari reads the file only after the user accepts the download.
                        setTimeout(() => URL.revokeObjectURL(imageUrl), 60000);
                        resolve();
                    } catch (err) { reject(err); }
                };

                img.src = svgUrl;
            });
        }

        /**
         * Draw a loaded SVG image at one scale and encode it.
         *
         * @returns {Promise<Blob|null>} null when the browser cannot make a canvas that large
         */
        _encodeExportImage(img, width, height, scale, mimeType, quality) {
            return new Promise(resolve => {
                const canvas = document.createElement('canvas');
                canvas.width = Math.round(width * scale);
                canvas.height = Math.round(height * scale);
                const ctx = canvas.getContext('2d');
                if (!ctx) { resolve(null); return; }
                // JPEG has no alpha channel; PNG deliberately retains transparency.
                if (mimeType === 'image/jpeg') {
                    ctx.fillStyle = '#ffffff';
                    ctx.fillRect(0, 0, canvas.width, canvas.height);
                }
                ctx.scale(scale, scale);
                ctx.drawImage(img, 0, 0, width, height);
                canvas.toBlob(blob => {
                    canvas.width = canvas.height = 0; // iOS counts canvases against one memory limit
                    resolve(blob);
                }, mimeType, quality);
            });
        }

        /**
         * Remove opaque page background from an export clone so PNG keeps its alpha channel.
         * Drops background declarations from the root element, from any embedded stylesheet,
         * and from full-bleed rects the page may have painted behind the tree.
         *
         * @param {SVGSVGElement} clone
         */
        _makeExportCloneTransparent(clone) {
            const stripBackground = (styleText) =>
                String(styleText || '').replace(/(^|;)\s*background(-color|-image)?\s*:[^;]*/gi, '$1');

            const clean = (el) => {
                const style = el.getAttribute && el.getAttribute('style');
                if (style) {
                    const cleaned = stripBackground(style).replace(/^;+|;+$/g, '').trim();
                    if (cleaned) el.setAttribute('style', cleaned);
                    else el.removeAttribute('style');
                }
            };

            clean(clone);
            clone.querySelectorAll('[style*="background"]').forEach(clean);
            clone.querySelectorAll('style').forEach(styleEl => {
                styleEl.textContent = stripBackground(styleEl.textContent);
            });
            clone.style.background = 'transparent';

            // Any rect that covers the whole drawing and is not part of the tree itself is a
            // backdrop, not data; the tree's own shapes live under .node / .branch groups.
            const width = parseFloat(clone.getAttribute('width')) || 0;
            const height = parseFloat(clone.getAttribute('height')) || 0;
            if (width && height) {
                clone.querySelectorAll('rect').forEach(rect => {
                    if (rect.closest('.node, .branch, .phylotree-clade-annotation')) return;
                    const rw = parseFloat(rect.getAttribute('width')) || 0;
                    const rh = parseFloat(rect.getAttribute('height')) || 0;
                    if (rw >= width - 1 && rh >= height - 1) rect.remove();
                });
            }
        }

        // --- INTERNAL HELPERS ---

        // Alan 5/9/26 - Normalize names from FASTA headers and Newick tips for metric lookups.
        _normalizeMetricKey(value) {
            return String(value || '')
                .replace(/^>/, '')
                .trim()
                .replace(/\s+/g, ' ')
                .toLowerCase();
        }

        // Alan 5/9/26 - Generate forgiving lookup keys for full labels and accession-like first tokens.
        _metricKeysForName(value) {
            const full = this._normalizeMetricKey(value);
            if (!full) return [];
            const firstToken = full.split(' ')[0] || '';
            const accessionRoot = firstToken.split('.')[0] || '';
            return Array.from(new Set([full, firstToken, accessionRoot].filter(Boolean)));
        }

        // Alan 5/9/26 - Parse optional metric numbers from stored job metadata.
        _metricNumber(value) {
            if (value === null || value === undefined || value === '') return null;
            const num = Number(value);
            return Number.isFinite(num) ? num : null;
        }

        // Alan 5/9/26 - Build a name-keyed lookup from saved sequence metadata for fast tip matching.
        _buildSequenceMetricMap(records) {
            const map = new Map();
            if (!Array.isArray(records)) return map;
            for (const record of records) {
                if (!record || typeof record !== 'object') continue;
                // Alan 7/19/26 - Parse subject coverage once so invalid saved values remain missing instead of becoming zero.
                const subjectCover = this._metricNumber(record.subject_cover);
                const metric = {
                    query_cover: this._metricNumber(record.query_cover),
                    // Alan 7/19/26 - Treat MycoMap's negative reverse-strand subject coverage as a positive coverage magnitude for existing jobs.
                    subject_cover: subjectCover === null ? null : Math.abs(subjectCover),
                    identity: this._metricNumber(record.identity),
                    blast_metrics_available: Boolean(record.blast_metrics_available)
                };
                metric.blast_metrics_available = metric.blast_metrics_available ||
                    metric.query_cover !== null ||
                    metric.subject_cover !== null ||
                    metric.identity !== null;
                if (!metric.blast_metrics_available) continue;

                [record.fasta_header, record.name].forEach(name => {
                    this._metricKeysForName(name).forEach(key => map.set(key, metric));
                });
            }
            return map;
        }

        // Alan 12/12/26 - Mirror of sequence_dedup_service.record_provenance()'s metadata check:
        // hit_source, then source, against the same GenBank / observation source names. Keyed on
        // full normalized labels only -- a first token is exactly the ambiguous part.
        _buildGenbankProvenanceKeys(records) {
            const keys = new Set();
            if (!Array.isArray(records)) return keys;
            const genbank = new Set(['genbank', 'ncbi', 'blast', 'nuccore', 'types_ncbi']);
            const observation = new Set(['inat', 'inaturalist', 'mo', 'mushroom_observer',
                'mushroomobserver', 'mycomap', 'mo_observation', 'inat_observation', 'local', 'types_local']);
            for (const record of records) {
                if (!record || typeof record !== 'object') continue;
                let provenance = '';
                for (const value of [record.hit_source, record.source]) {
                    const v = String(value || '').trim().toLowerCase();
                    if (genbank.has(v)) { provenance = 'genbank'; break; }
                    if (observation.has(v)) { provenance = 'observation'; break; }
                }
                if (provenance !== 'genbank') continue;
                [record.fasta_header, record.name, record.display_label].forEach(name => {
                    const key = this._normalizeMetricKey(String(name || '').replace(/^_R_/, ''));
                    if (key) keys.add(key);
                });
            }
            return keys;
        }

        // Alan 12/12/26 - Does this tip's metadata say it came from GenBank?
        _tipHasGenbankProvenance(node) {
            if (!this.genbankProvenanceKeys || !this.genbankProvenanceKeys.size) return false;
            return [node?.data?.__original_name, node?.__original_name, node?.data?.name, node?.name]
                .some(name => name && this.genbankProvenanceKeys.has(
                    this._normalizeMetricKey(String(name).replace(/^_R_/, ''))));
        }

        // Alan 5/9/26 - Attach stored BLAST metrics to matching tips in the phylotree node cache.
        _attachSequenceMetricsToLeaves() {
            for (const node of this.allNodes) {
                node.__sequenceMetrics = null;
                if (node.children && node.children.length) continue;
                const names = [
                    node?.data?.__original_name,
                    node?.data?.name,
                    node?.name
                ];
                for (const name of names) {
                    const metric = this._metricKeysForName(name)
                        .map(key => this.sequenceMetricMap.get(key))
                        .find(Boolean);
                    if (metric) {
                        node.__sequenceMetrics = metric;
                        break;
                    }
                }
            }
        }

        // Alan 9/24/26 - Mirror of type_specimen_service.resolve_tip(): the exact input header
        // first, then the label's first token as an accession under record_accession()'s rule.
        // `records` only holds accessions the server resolved from this job's own headers, and a
        // bare "MO123456" is a Mushroom Observer label, never an accession, so it cannot borrow
        // the status of a GenBank "MO123456.1" in the same job.
        _typeSpecimenForName(name) {
            let label = String(name || '').trim();
            if (label.startsWith('_R_')) label = label.slice(3);
            if (!label) return null;
            const records = this.typeSpecimens.records;
            let acc = ownValue(this.typeSpecimens.names, label);
            if (!acc) {
                const first = label.split(/\s+/)[0] || '';
                // Alan 12/15/26 - MycoPortal "MP" catalogue numbers too, as record_accession() now refuses them.
                if (/^M[OP]\d{5,12}$/i.test(first)) return null;
                acc = first.split('.')[0].toUpperCase();
            }
            const info = ownValue(records, acc);
            return info && typeof info === 'object' ? info : null;
        }

        // Alan 9/24/26 - Tag each tip with its type-specimen record (or null). A renamed tip is
        // matched by its __original_name only: the new name is the user's text, and its first
        // word may well be some other tip's accession.
        _attachTypeSpecimensToLeaves() {
            this.typeSpecimenCount = 0;
            for (const node of this.allNodes) {
                node.__typeSpecimen = null;
                if (node.children && node.children.length) continue;
                const name = node?.data?.__original_name || node?.__original_name
                    || node?.data?.name || node?.name;
                const info = this._typeSpecimenForName(name);
                if (info) {
                    node.__typeSpecimen = info;
                    this.typeSpecimenCount += 1;
                }
            }
        }

        // Alan 12/3/26 - Labels that lost their MycoMap id are compared among the tips actually on
        // screen -- not pruned, not hidden by a sequence filter, not inside a collapsed clade --
        // and two that would read the same both keep their ids, so they can be told apart. The
        // set is computed once per draw pass: phylotree styles every node synchronously, so a
        // microtask marks the end of the pass. Runs in the node styler, on the text drawNode has
        // just written, so the label never paints in the wrong form first.
        _ambiguousShortLabels() {
            if (this._ambiguousLabelPass) return this._ambiguousLabelPass;
            const counts = new Map();
            for (const leaf of this._getLeafNodes()) {
                if (leaf.notshown || leaf.hidden) continue;
                let hiddenByCollapse = false;
                for (let ancestor = leaf.parent; ancestor; ancestor = ancestor.parent) {
                    if (ancestor.collapsed) { hiddenByCollapse = true; break; }
                }
                if (hiddenByCollapse) continue;
                const data = leaf.data || leaf;
                const shortName = data.__mycomap_short || data.name;
                if (typeof shortName === 'string') counts.set(shortName, (counts.get(shortName) || 0) + 1);
            }
            const ambiguous = new Set([...counts].filter(([, count]) => count > 1).map(([name]) => name));
            this._ambiguousLabelPass = ambiguous;
            queueMicrotask(() => { this._ambiguousLabelPass = null; });
            return ambiguous;
        }

        _disambiguateTipLabel(element, node) {
            const data = node && (node.data || node);
            if (!data || !data.__mycomap_full || (node.children && node.children.length)) return;
            const wanted = this._ambiguousShortLabels().has(data.__mycomap_short)
                ? data.__mycomap_full : data.__mycomap_short;
            if (data.name !== wanted) {
                data.name = wanted;
                if (node.name !== undefined) node.name = wanted;
            }
            const group = element && typeof element.node === 'function' ? element.node() : null;
            const label = group && group.querySelector ? group.querySelector('text.phylotree-node-text') : null;
            if (label && label.childNodes.length === 1 && label.firstChild.nodeType === 3
                && label.firstChild.data !== wanted && label.firstChild.data) {
                label.firstChild.data = wanted;
            }
        }

        // Alan 12/3/26 - Record numbers in a tip label (iNaturalist, Mushroom Observer, GenBank,
        // UNITE, and a MycoMap id left on show) become <a> links that open in a new tab. Runs
        // first in the node styler, on the plain text drawNode has just written, so the badges
        // appended after it are untouched; a label that is not a lone text node was decorated
        // already. The links carry no fill of their own, so selection and colour groups still
        // paint the whole label, and no <title> (Firefox prints a <title> nested inside text).
        // _buildExportClone unwraps them, so a figure is plain text as before.
        _decorateRecordLinks(element, node) {
            const group = element && typeof element.node === 'function' ? element.node() : null;
            if (!group || !group.querySelector || (node && node.children && node.children.length)) return;
            const label = group.querySelector('text.phylotree-node-text');
            if (!label || label.childNodes.length !== 1 || label.firstChild.nodeType !== 3) return;
            const text = label.firstChild.data;
            let links = findTipRecordLinks(text);
            // Alan 12/12/26 - A compact "MO123456" is also a valid GenBank accession. When the
            // tip's metadata says GenBank (an NCBI hit), link the accession instead of a Mushroom
            // Observer observation, and drop a compact MO link that is not accession-shaped.
            // Spelled-out forms ("MO #123456", "Mushroom Observer 123456") are left alone.
            // Alan 12/15/26 - Only in the opening run of record ids, where a GenBank record's own
            // accession sits (record_accession() reads the first token too). Later in the label a
            // compact MO token is the voucher: "ON256857 Tricholoma dryophilum MO404856 California
            // US" (job u0px) is GenBank ON256857 of Mushroom Observer 404856, and its MO404856
            // linked to an unrelated GenBank record.
            const genbankProvenance = links.length ? this._tipHasGenbankProvenance(node) : false;
            if (links.length && genbankProvenance) {
                const separatorsOnly = /^[\s/|,;:()]*$/;
                let runEnd = 0;
                let inRun = true;
                // Alan 12/16/26 - Only the label's FIRST record id is the GenBank record's own
                // accession. _merge_identifier_into_name() puts a merged Mushroom Observer id right
                // after it ("ON256857 MO404856 Tricholoma dryophilum"), still inside the opening run,
                // and that MO404856 is an observation, not a second accession.
                let isFirst = true;
                links = links.flatMap(link => {
                    inRun = inRun && separatorsOnly.test(text.slice(runEnd, link.start));
                    if (inRun) runEnd = link.end;
                    const first = isFirst && inRun;
                    isFirst = false;
                    const token = text.slice(link.start, link.end).replace(/_[0-9]{1,3}$/, '');
                    if (!first || !/^MO[0-9]+$/.test(token)) return [link];
                    if (!/^MO[0-9]{6}$/.test(token)) return [];
                    return [{ ...link, url: `https://www.ncbi.nlm.nih.gov/nuccore/${token}`, title: `GenBank ${token}` }];
                });
            }
            // Alan 12/16/26 - A bare MycoPortal "MP343708" catalogue number is accession-shaped but
            // is not one unless the tip came from GenBank (record_accession()'s rule); without this
            // "MP343708 Galerina PNW12" linked to a patent sequence. A versioned "MP343708.1" stays.
            if (links.length && !genbankProvenance) {
                links = links.filter(link => !/^MP[0-9]{5,12}(?:_[0-9]{1,3})?$/.test(text.slice(link.start, link.end)));
            }
            // A MycoMap id still on show (no public number beside it) opens its MycoMap record
            // through the same resolver as the tip menu's "Open sequence in MycoMap". A curator
            // record ("MycoMap#df-...") has no public page, so it is left unlinked.
            // Alan 12/3/26 - A tip whose label needed no cleanup has no __original_name; its own
            // name is the saved one (MycoMap#266947 in job d73m was left unlinked).
            // The resolver gets the saved name as-is (as the tip menu sends it); only the
            // prefix test ignores MAFFT's _R_ marker.
            const original = String(node?.data?.__original_name || node?.__original_name
                || node?.data?.name || '');
            const mycomapId = text.match(/^MycoMap#([0-9]+)\b/);
            if (mycomapId && original.replace(/^_R_/, '').startsWith('MycoMap#') && window.JOB_ID
                && !links.some(link => link.start < mycomapId[0].length)) {
                links.unshift({
                    start: 0,
                    end: mycomapId[0].length,
                    url: `/api/job/${encodeURIComponent(String(window.JOB_ID))}/tree/mycomap-sequence`
                        + `?tip_name=${encodeURIComponent(original)}`
                });
            }
            if (!links.length) return;
            const fragment = document.createDocumentFragment();
            let position = 0;
            for (const link of links) {
                if (link.start > position) fragment.appendChild(document.createTextNode(text.slice(position, link.start)));
                const anchor = document.createElementNS(SVG_NS, 'a');
                anchor.setAttribute('class', 'tip-record-link');
                anchor.setAttribute('href', link.url);
                // Safari before 16 reads only the SVG 1.1 spelling.
                anchor.setAttributeNS('http://www.w3.org/1999/xlink', 'xlink:href', link.url);
                anchor.setAttribute('target', '_blank');
                anchor.setAttribute('rel', 'noopener noreferrer');
                anchor.textContent = text.slice(link.start, link.end);
                fragment.appendChild(anchor);
                position = link.end;
            }
            if (position < text.length) fragment.appendChild(document.createTextNode(text.slice(position)));
            label.textContent = '';
            label.appendChild(fragment);
        }

        // Alan 9/24/26 - Type-specimen tips get a bold label, a gold superscript "T" badge (the
        // usual taxonomic mark for type and ex-type material) and a hover title naming the type.
        // Called from the node styler, i.e. after every phylotree redraw: phylotree resets the
        // label with .text(), which drops the badge, so it is re-added here idempotently. Inline
        // styles, not stylesheet rules, so SVG/PNG/JPG exports carry the marker too.
        _decorateTypeSpecimen(element, node) {
            const group = element && typeof element.node === 'function' ? element.node() : null;
            if (!group || !group.querySelector) return;
            const info = node && node.__typeSpecimen;
            group.classList.toggle('type-specimen-tip', !!info);
            const label = group.querySelector('text.phylotree-node-text');
            if (!label) return;
            let badge = label.querySelector('tspan.type-specimen-badge');
            let title = label.querySelector('title.type-specimen-title');
            if (!info || !label.textContent) {
                if (badge) badge.remove();
                if (title) title.remove();
                // d3 can rebind a label drawn for a type tip to an ordinary one; drop its bold.
                if (label.style.getPropertyValue('font-weight') === '700') {
                    label.style.setProperty('font-weight', '400', 'important');
                }
                return;
            }
            label.style.setProperty('font-weight', '700', 'important');
            if (!badge) {
                badge = document.createElementNS(SVG_NS, 'tspan');
                badge.setAttribute('class', 'type-specimen-badge');
                badge.setAttribute('dx', '0.2em');
                badge.setAttribute('dy', '-0.45em');
                badge.style.setProperty('font-size', '72%');
                badge.style.setProperty('font-weight', '700', 'important');
                // The variable is defined in tree_viewer.css for light/dark; an exported figure
                // has no stylesheet, so it falls back to the light-background gold.
                badge.style.setProperty('fill', 'var(--type-specimen-badge, #8f6b1f)', 'important');
                badge.textContent = 'T';
                label.appendChild(badge);
            }
            if (!title) {
                title = document.createElementNS(SVG_NS, 'title');
                title.setAttribute('class', 'type-specimen-title');
                label.appendChild(title);
            }
            title.textContent = describeTypeSpecimen(info);
            // _decorateDirtyRead re-appends its explanation after this, from a clean slate.
            title.removeAttribute('data-type-text');
        }

        // Alan 10/5/26 - Tag each tip with its suspected dirty read end (or null), matched by the
        // original alignment header like the type markers, so a renamed tip keeps its flag.
        _attachDirtyReadsToLeaves() {
            this.dirtyReadCount = 0;
            const names = this.dirtyReadNames || {};
            const keys = Object.keys(names);
            const stripped = new Map(keys.map(k => [k.replace(/^_R_/, '').trim(), k]));
            for (const node of this.allNodes) {
                node.__dirtyRead = null;
                if (node.children && node.children.length) continue;
                const name = String(node?.data?.__original_name || node?.__original_name
                    || node?.data?.name || node?.name || '').trim();
                if (!name || !keys.length) continue;
                const key = ownValue(names, name) ? name : stripped.get(name.replace(/^_R_/, ''));
                const info = key ? ownValue(names, key) : null;
                if (info && typeof info === 'object' && (info.start || info.end)) {
                    node.__dirtyRead = info;
                    this.dirtyReadCount += 1;
                }
            }
        }

        // Alan 10/5/26 - Amber ⚠ after the label of a suspected dirty read, with a hover title. Re-added
        // after every redraw like the type badge (phylotree resets the label text). Left out of image
        // exports by _buildExportClone.
        // Alan 10/7/26 - The hover text lives in a <title> on the label itself, never inside the ⚠
        // <tspan>: Firefox lays out a <title> nested in a <tspan> as ordinary text, so the whole
        // explanation was printed after the tip name instead of appearing on hover. A label has
        // one tooltip, so on a type tip the explanation is appended to the type title and the
        // original wording is kept in data-type-text for the export clone to restore.
        _decorateDirtyRead(element, node) {
            const group = element && typeof element.node === 'function' ? element.node() : null;
            if (!group || !group.querySelector) return;
            const info = node && node.__dirtyRead;
            const label = group.querySelector('text.phylotree-node-text');
            if (!label) return;
            let badge = label.querySelector('tspan.dirty-read-badge');
            let title = label.querySelector('title.dirty-read-title');
            const typeTitle = label.querySelector('title.type-specimen-title');
            if (!info || !label.textContent) {
                if (badge) badge.remove();
                if (title) title.remove();
                if (typeTitle && typeTitle.hasAttribute('data-type-text')) {
                    typeTitle.textContent = typeTitle.getAttribute('data-type-text');
                    typeTitle.removeAttribute('data-type-text');
                }
                return;
            }
            const text = describeDirtyRead(info);
            if (!badge) {
                badge = document.createElementNS(SVG_NS, 'tspan');
                badge.setAttribute('class', 'dirty-read-badge');
                badge.setAttribute('dx', '0.3em');
                badge.style.setProperty('font-size', '85%');
                badge.style.setProperty('font-weight', '400', 'important');
                badge.style.setProperty('fill', 'var(--dirty-read-badge, #b45309)', 'important');
                badge.style.setProperty('cursor', 'help');
                badge.textContent = '⚠';
            }
            // Keep it last, after a type badge that may have been (re)added this pass.
            if (label.lastElementChild !== badge) label.appendChild(badge);
            if (typeTitle) {
                if (title) title.remove();
                // _decorateTypeSpecimen has just rewritten the type title (and cleared
                // data-type-text), so its text is the plain type wording.
                const typeText = typeTitle.textContent;
                typeTitle.setAttribute('data-type-text', typeText);
                typeTitle.textContent = `${typeText}\n\n${text}`;
            } else {
                if (!title) {
                    title = document.createElementNS(SVG_NS, 'title');
                    title.setAttribute('class', 'dirty-read-title');
                    label.insertBefore(title, label.firstChild);
                }
                title.textContent = text;
            }
        }

        // Alan 10/5/26 - Number of suspected dirty-read tips in the loaded tree.
        getDirtyReadCount() {
            return this.dirtyReadCount || 0;
        }

        // Alan 9/24/26 - Number of type-specimen tips in the loaded tree.
        getTypeSpecimenCount() {
            return this.typeSpecimenCount || 0;
        }

        // Alan 5/9/26 - Return leaf nodes so sequence metric filters only hide terminal tips.
        _getLeafNodes() {
            return (this.allNodes || []).filter(node => !node.children || !node.children.length);
        }

        // Alan 8/22/26 - Display names of the tips currently on screen (renames applied), so
        // the Claude review renderer can tell a sequence the user can actually find from one
        // the model named but the tree does not contain.
        getTipNames() {
            // Alan 12/3/26 - A tip whose label only lost display clutter (a hidden MycoMap id) is
            // still known by its saved name too, which is the name the review was given.
            return this._getLeafNodes()
                .flatMap(node => {
                    const shown = String((node.data && node.data.name) || node.name || '');
                    const saved = String((node.data && node.data.__original_name) || '');
                    const cleaned = node.data && node.data.__mycomap_full === shown ? shown : cleanTipDisplayName(saved);
                    return saved && saved !== shown && cleaned === shown ? [shown, saved] : [shown];
                })
                .filter(Boolean);
        }

        // Alan 5/9/26 - Compare one metric against its current threshold while allowing missing metric fields.
        _passesMetricThreshold(metric, field, threshold) {
            if (!metric || metric[field] === null || metric[field] === undefined) return true;
            return Number(metric[field]) + 1e-9 >= threshold;
        }

        // Alan 7/20/26 - Keep hits at or below the chosen identity maximum, preserving tips with missing metrics.
        _passesMetricMaximum(metric, field, maximum) {
            if (!metric || metric[field] === null || metric[field] === undefined) return true;
            return Number(metric[field]) <= maximum + 1e-9;
        }

        // Alan 5/9/26 - Decide whether a leaf should remain visible under the active MycoMap metric sliders.
        _passesSequenceFilters(node) {
            const metric = node.__sequenceMetrics;
            if (!metric || !metric.blast_metrics_available) return true;
            return this._passesMetricThreshold(metric, 'query_cover', this.options.queryCoverThreshold || 0) &&
                this._passesMetricThreshold(metric, 'subject_cover', this.options.subjectCoverThreshold || 0) &&
                // Alan 7/20/26 - Lower identity values hide highly similar hits instead of imposing a reversed minimum.
                this._passesMetricMaximum(metric, 'identity', this.options.identityMaximum ?? 100);
        }

        // Alan 5/9/26 - Compute counts and current thresholds for the sequence metric filter UI.
        _getSequenceFilterStats(leaves = null) {
            const leafNodes = leaves || this._getLeafNodes();
            const totalTips = leafNodes.length;
            // Alan 12/31/26 - A folded tip is not one the sliders filtered out.
            const hiddenTips = leafNodes.filter(node => node.notshown && !node.__foldedInto).length;
            const metricTips = leafNodes.filter(node => node.__sequenceMetrics?.blast_metrics_available).length;

            return {
                totalTips,
                visibleTips: Math.max(0, totalTips - hiddenTips),
                hiddenTips,
                metricTips,
                metricsAvailable: metricTips > 0,
                queryCoverThreshold: this.options.queryCoverThreshold || 0,
                subjectCoverThreshold: this.options.subjectCoverThreshold || 0,
                // Alan 7/20/26 - Report the direct maximum value displayed by the identity slider.
                identityMaximum: this.options.identityMaximum ?? 100
            };
        }

        // Alan 5/9/26 - Apply the active MycoMap metric sliders to phylotree visibility.
        _applySequenceFilters({ updateDisplay = true } = {}) {
            if (!this.tree) return this._getSequenceFilterStats([]);

            const leaves = this._getLeafNodes();
            for (const node of this.allNodes) {
                node.notshown = false;
            }
            leaves.forEach(leaf => {
                leaf.notshown = !this._passesSequenceFilters(leaf);
            });
            // Alan 12/31/26 - Fold identical tips among those the sliders left on show.
            this._foldIdenticalTips(leaves);
            this._markSearchMatches();

            const stats = this._getSequenceFilterStats(leaves);
            if (updateDisplay) {
                this._refreshSequenceFilterDisplay();
                // Alan 12/15/26 - The open map leaves out tips the sliders hide; tell it they moved.
                window.DikaryaTreeMap?.visibilityChanged?.();
            }
            return stats;
        }

        /**
         * Alan 12/31/26 - "Fold identical": of the tips with no distance between them, keep one
         * per species name and mark the rest folded, so a common species takes one row
         * ("... + 31 identical"). Display only: a folded tip is notshown like a filtered one,
         * but __foldedInto keeps it in the Newick download, the map and the filter counts.
         * Types, the sequence of interest and suspected dirty reads always keep their own row.
         */
        _foldIdenticalTips(leaves) {
            this._foldableTipCount = 0;
            leaves.forEach((leaf) => { leaf.__foldedInto = null; leaf.__foldedCount = 0; });
            const seen = new Set();
            for (const leaf of leaves) {
                if (leaf.notshown || seen.has(leaf)) continue;
                const component = this._zeroLengthPolytomyForTip(leaf);
                if (!component) continue;
                component.tips.forEach((tip) => seen.add(tip));
                const members = new Set(component.tips);
                const rows = new Map();
                for (const tip of leaves) {
                    if (!members.has(tip) || tip.notshown || tip.__typeSpecimen || tip.__dirtyRead
                        || this._getNodeId(tip) === this.focalTipName) continue;
                    const name = this._foldName(tip);
                    if (!name) continue;  // no species in the label: these may be anything
                    if (!rows.has(name)) rows.set(name, []);
                    rows.get(name).push(tip);
                }
                rows.forEach(([first, ...others]) => {
                    this._foldableTipCount += others.length;
                    if (!this.options.foldIdentical || !others.length
                        || this._unfoldedTips?.has(this._getNodeId(first))) return;
                    first.__foldedCount = others.length;
                    others.forEach((tip) => { tip.notshown = true; tip.__foldedInto = first; });
                });
            }
        }

        // Alan 12/31/26 - The species name in a tip label; tips are folded only with their namesakes.
        _foldName(tip) {
            const label = String((tip.data || tip).name || '');
            const extract = this.options.speciesNameOf;
            return (typeof extract === 'function' && extract(label)) || '';
        }

        // Alan 12/31/26 - Turn folding on or off. Off also forgets groups opened one at a time.
        setFoldIdentical(on) {
            this.options.foldIdentical = Boolean(on);
            this._unfoldedTips = new Set();
            return this._applySequenceFilters({ updateDisplay: true });
        }

        // Alan 12/31/26 - How many tips folding hides, or would hide.
        getFoldableTipCount() {
            return this._foldableTipCount || 0;
        }

        // Alan 12/31/26 - "+ 31 identical" after a folded row's label; clicking it opens that group.
        _decorateFoldedTips(element, node) {
            const group = element && typeof element.node === 'function' ? element.node() : null;
            const label = group?.querySelector?.('text.phylotree-node-text');
            if (!label) return;
            let badge = label.querySelector('tspan.fold-badge');
            const count = (node && node.__foldedCount) || 0;
            if (!count || !label.textContent) {
                badge?.remove();
                return;
            }
            if (!badge) {
                badge = document.createElementNS(SVG_NS, 'tspan');
                badge.setAttribute('class', 'fold-badge');
                badge.setAttribute('dx', '0.4em');
                badge.style.setProperty('font-weight', '700', 'important');
                badge.style.setProperty('fill', 'var(--fold-badge, #1d4ed8)', 'important');
                badge.style.setProperty('cursor', 'pointer');
                // The label selects its tip on click, so the badge keeps its own events.
                ['mousedown', 'pointerdown', 'dblclick'].forEach((type) =>
                    badge.addEventListener(type, (event) => event.stopPropagation()));
            }
            badge.onclick = (event) => {
                event.preventDefault();
                event.stopPropagation();
                this._unfoldedTips = this._unfoldedTips || new Set();
                this._unfoldedTips.add(this._getNodeId(node));
                this._applySequenceFilters({ updateDisplay: true });
                this.callbacks.onFoldChange?.();
            };
            const text = `+ ${count} identical`;
            if (badge.textContent !== text) badge.textContent = text;
            // Last in the label, after a type or dirty-read badge added this pass.
            if (label.lastElementChild !== badge) label.appendChild(badge);
        }

        // Alan 5/9/26 - Refresh the rendered SVG after sequence metric filters change.
        _refreshSequenceFilterDisplay() {
            const display = this.tree?.display;
            if (display && typeof display.update === 'function') {
                display.update();
                this._addSupportLabels();
                this._attachEventHandlers();
                this._updateNodeStylesOnly();
                this._applyTextSizingFromZoom();
            } else {
                this._draw();
            }
        }

        // Alan 5/12/26 - Treat hidden current-selection members as deselected without touching color groups.
        _isVisibleSelection(id) {
            return Boolean(id && this.currentSelectionIds.has(id) && !this.hiddenSelectionIds.has(id));
        }

        // Alan 5/12/26 - Toggle clicks through temporary action selection without changing color groups.
        _toggleVisibleSelection(id) {
            if (!id) return false;
            if (this.hiddenSelectionIds.has(id)) {
                this.hiddenSelectionIds.delete(id);
                return true;
            }
            if (this.currentSelectionIds.has(id)) {
                this.currentSelectionIds.delete(id);
                return false;
            }
            this.currentSelectionIds.add(id);
            return true;
        }

        // Alan 5/12/26 - Return visible temporary selections for action buttons and local Deselect behavior.
        _getVisibleSelectionIds() {
            this._trimSelectionSetsToCurrentTree();
            return Array.from(this.currentSelectionIds).filter(id => !this.hiddenSelectionIds.has(id));
        }

        // Alan 7/17/26 - Use multiple selected tips as context-menu prune targets, falling back to the right-clicked node.
        // Alan 12/3/26 - The selected tips a right-click acts on: the selection only when the
        // clicked node is part of it, as in a file manager. Every menu action used to act on any
        // selection wherever the click landed, so right-clicking one tip and choosing "Copy
        // sequence name" copied a different, earlier-clicked tip (job d73m), and Prune could
        // remove tips other than the one clicked. Rename already worked this way.
        _getContextSelectedLeaves(node) {
            const selectedNodes = this.getSelectedNodes();
            const clickedId = this._getNodeId(node);
            if (!clickedId || !selectedNodes.some(selected => this._getNodeId(selected) === clickedId)) return [];
            return selectedNodes.filter((selectedNode) => {
                const children = selectedNode?.children || selectedNode?.data?.children || [];
                return !children || children.length === 0;
            });
        }

        _getContextPruneNodes(node) {
            // Alan 7/17/26 - Limit bulk context pruning to terminal sequences, as requested for multi-tip selections.
            // Alan 12/3/26 - Only when the clicked node is one of the selected ones.
            const selectedLeaves = this._getContextSelectedLeaves(node);
            // Alan 7/17/26 - Preserve the existing clicked-node behavior unless more than one tip is selected.
            return selectedLeaves.length > 1 ? selectedLeaves : [node];
        }

        // Alan 7/17/26 - Count terminal sequences beneath resolved prune targets so the label reflects actual removals.
        _getContextPruneCount(node) {
            // Alan 7/17/26 - Track visited tips to avoid double-counting overlapping targets.
            const tipIds = new Set();
            // Alan 7/17/26 - Walk each target subtree and collect its terminal node IDs.
            const visit = (current) => {
                // Alan 7/17/26 - Ignore missing nodes defensively when building the context-menu count.
                if (!current) return;
                // Alan 7/17/26 - Read children from either the rendered node or its wrapped data object.
                const children = current.children || current.data?.children || [];
                // Alan 7/17/26 - Count only terminal sequences because those are what pruning removes.
                if (!children || children.length === 0) {
                    // Alan 7/17/26 - Prefer the stable viewer ID, with the object as a safe last-resort identity.
                    const id = this._getNodeId(current) || current;
                    // Alan 7/17/26 - Deduplicate each terminal sequence across all resolved targets.
                    tipIds.add(id);
                    // Alan 7/17/26 - Stop descending after reaching a terminal sequence.
                    return;
                }
                // Alan 7/17/26 - Include every terminal descendant of an internal prune target.
                children.forEach(visit);
            };
            // Alan 7/17/26 - Count the exact target set that the click handler will send to the controller.
            this._getContextPruneNodes(node).forEach(visit);
            // Alan 7/17/26 - Return the unique terminal-sequence count for label pluralization.
            return tipIds.size;
        }

        // Alan 7/17/26 - Render singular or plural prune wording from the exact context-menu target count.
        _getPruneMenuLabel(node) {
            // Alan 7/17/26 - Calculate the removal count when the menu opens so current selections are reflected.
            const count = this._getContextPruneCount(node);
            // Alan 7/17/26 - Match the requested "Prune 1 node" and "Prune 28 nodes" wording.
            return `Prune ${count} node${count === 1 ? '' : 's'}`;
        }

        // Alan 8/13/26 - Rename the right-clicked tip with no selection, or the sole selected tip when it is clicked.
        _getContextRenameNode(node) {
            const selectedNodes = this.getSelectedNodes();
            if (selectedNodes.length === 0) return node;
            if (selectedNodes.length !== 1) return null;
            const selectedNode = selectedNodes[0];
            const children = selectedNode?.children || selectedNode?.data?.children || [];
            if (children && children.length > 0) return null;
            return this._getNodeId(selectedNode) === this._getNodeId(node) ? selectedNode : null;
        }

        // Alan 7/14/26 - Use visible selected leaf sequences for name copying, falling back to the right-clicked tip.
        _getContextSequenceNameNodes(node) {
            // Alan 12/3/26 - Copy the selection only when the clicked tip is part of it.
            const selectedLeaves = this._getContextSelectedLeaves(node);
            const candidates = selectedLeaves.length ? selectedLeaves : [node];
            return candidates.filter((candidate) => {
                const children = candidate?.children || candidate?.data?.children || [];
                return (!children || children.length === 0) && Boolean(candidate?.data?.name || candidate?.name);
            });
        }

        // Alan 7/14/26 - Pluralize the copy-name menu item when it targets multiple selected sequence names.
        _getSequenceNameCopyMenuLabel(node) {
            return this._getContextSequenceNameNodes(node).length > 1 ? 'Copy sequence names' : 'Copy sequence name';
        }

        // Alan 6/25/26 - Extract an iNaturalist observation number through phylotree's shared label parser.
        _getInaturalistObservationNumber(node) {
            const parser = window.phylotree?.extractINaturalistObservationNumber;
            return typeof parser === 'function' ? parser(node) : null;
        }

        // Alan 6/25/26 - Keep selected iNaturalist copy targets limited to visible selected leaf sequences.
        _getSelectedLeafInaturalistNumbers() {
            const numbers = [];
            const seen = new Set();
            this.getSelectedNodes().forEach((node) => {
                const children = node?.children || node?.data?.children || [];
                if (children && children.length) return;
                const number = this._getInaturalistObservationNumber(node);
                if (number && !seen.has(number)) {
                    seen.add(number);
                    numbers.push(number);
                }
            });
            return numbers;
        }

        // Alan 6/25/26 - Count selected leaf sequences so active selections can take precedence over a clicked tip.
        _getSelectedLeafCount() {
            return this.getSelectedNodes().filter((node) => {
                const children = node?.children || node?.data?.children || [];
                return !children || children.length === 0;
            }).length;
        }

        // Alan 6/25/26 - Use selected iNaturalist tips when present, otherwise fall back to the right-clicked tip.
        _getContextInaturalistNumbers(node) {
            // Alan 12/3/26 - Use the selection only when the clicked tip is part of it.
            if (this._getContextSelectedLeaves(node).length) return this._getSelectedLeafInaturalistNumbers();
            const number = this._getInaturalistObservationNumber(node);
            return number ? [number] : [];
        }

        // Alan 7/14/26 - Pluralize the menu label from the unique iNaturalist numbers the action will copy.
        _getInaturalistCopyMenuLabel(node) {
            const numberCount = this._getContextInaturalistNumbers(node).length;
            return numberCount > 1 ? 'Copy iNaturalist numbers' : 'Copy iNaturalist number';
        }

        // Alan 7/16/26 - Parse either supported observation platform through phylotree's shared label parser.
        _getMycomapRecordReference(node) {
            const parser = window.phylotree?.extractObservationRecordReference;
            return typeof parser === 'function' ? parser(node) : null;
        }

        // Alan 7/16/26 - Target eligible highlighted tips, falling back to the clicked tip only when nothing is highlighted.
        _getContextMycomapRecordNodes(node) {
            // Alan 12/3/26 - Use the selection only when the clicked tip is part of it.
            const contextLeaves = this._getContextSelectedLeaves(node);
            if (contextLeaves.length) {
                return contextLeaves.filter((selectedNode) => Boolean(this._getMycomapRecordReference(selectedNode)));
            }
            return this._getMycomapRecordReference(node) ? [node] : [];
        }

        // Alan 7/16/26 - Deduplicate references so the menu count matches the Mycomap API work requested.
        _getContextMycomapRecordReferences(node) {
            const references = this._getContextMycomapRecordNodes(node)
                .map((recordNode) => this._getMycomapRecordReference(recordNode)?.reference)
                .filter(Boolean);
            return Array.from(new Set(references));
        }

        // Alan 7/16/26 - Use the requested singular/plural Mycomap wording from the highlighted record count.
        _getMycomapRefreshMenuLabel(node) {
            return this._getContextMycomapRecordNodes(node).length > 1
                ? 'Refresh Mycomap records'
                : 'Refresh Mycomap record';
        }

        // Alan 5/12/26 - Clear temporary current selection without changing persistent color groups.
        deselectCurrentSelection() {
            const visibleIds = this._getVisibleSelectionIds();
            this.currentSelectionIds.clear();
            this.hiddenSelectionIds.clear();
            // Alan 8/24/26 - Deselect drops selected clades along with selected tips. Collapsed
            // clades stay collapsed: this clears the selection, not the display state.
            this.selectedCladeIds.clear();
            this._invalidateCladeSelection();
            // Alan 5/11/26 - Clear phylotree's native selected styling so deselected labels stop looking selected.
            this._clearNativeSelectionForIds(visibleIds);
            this._updateStats();
            this._updateNodeStylesOnly();
            return visibleIds.length;
        }

        // Alan 5/11/26 - Remove native phylotree selected flags/classes for locally deselected nodes only.
        _clearNativeSelectionForIds(ids) {
            const hiddenIds = new Set(ids || []);
            if (!this.tree || hiddenIds.size === 0) return;
            // Alan 5/11/26 - Use phylotree's active selection attribute instead of assuming one fixed property.
            const selectionAttr = this.tree.display?.selection_attribute_name || 'selected';

            this.tree.traverse_and_compute(node => {
                const id = this._getNodeId(node);
                if (!hiddenIds.has(id)) return;
                node[selectionAttr] = false;
                if (node.data) node.data[selectionAttr] = false;
            });

            const links = this.tree.display?.links || [];
            links.forEach(edge => {
                const id = this._getNodeId(edge?.target);
                if (hiddenIds.has(id)) edge[selectionAttr] = false;
            });

            const svg = window.d3v7.select(this.container).select("svg");
            if (svg.empty()) return;
            const self = this;
            svg.selectAll("g.node, g.internal-node").each(function (d) {
                const id = self._getNodeId(d);
                if (hiddenIds.has(id)) window.d3v7.select(this).classed("node-selected", false);
            });
            svg.selectAll(".branch-selected").each(function (d) {
                const id = self._getNodeId(d?.target || d);
                if (hiddenIds.has(id)) window.d3v7.select(this).classed("branch-selected", false);
            });
        }

        _updateNodeStylesOnly() {
            if (!this.tree) return;
            const svg = window.d3v7.select(this.container).select("svg");
            if (svg.empty()) return;
            const self = this;

            svg.selectAll("g.node, g.internal-node").each(function (d) {
                const el = window.d3v7.select(this);
                const id = self._getNodeId(d);
                // Alan 5/11/26 - Restyle the group itself because tip label text inherits stale selected fill from it.
                self._styleNode(el, d);
                if (id && self.hiddenSelectionIds.has(id)) el.classed("node-selected", false);
                // Alan 5/11/26 - Restyle node shapes but clear label inline color so text follows the refreshed group state.
                // Alan 9/23/26 - A polytomy connector keeps the branch stroke, not the group colour.
                el.selectAll("circle,path:not(.polytomy-connector),rect").each(function () {
                    self._styleNode(window.d3v7.select(this), d);
                });
                // Alan 5/12/26 - Track temporary action selection separately from persistent color groups.
                const isCurrentSelection = self._isVisibleSelection(id);
                // Alan 5/12/26 - Mark current action selection on the node group for CSS/debug hooks.
                el.classed("node-current-selected", isCurrentSelection);
                // Alan 5/12/26 - Compute label color explicitly because base CSS no longer lets text inherit group fill.
                const labelColor = self._getNodeDisplayColor(id, d) || (isCurrentSelection ? "#c9a962" : null);
                // Alan 5/12/26 - Keep selected labels colored without adding weight or SVG stroke.
                // Alan 9/24/26 - Type-specimen tips stay bold through selection restyles.
                const labelText = el.selectAll("text.phylotree-node-text")
                    .style("font-weight", n => (n && n.__typeSpecimen ? "700" : "400"), "important")
                    .style("stroke", "none", "important")
                    .style("stroke-width", "0", "important")
                    .style("paint-order", "normal", "important");
                // Alan 5/12/26 - Underline temporary selection so actions are visible without changing color groups.
                labelText.style("text-decoration", isCurrentSelection ? "underline" : null);
                // Alan 5/12/26 - Use important inline fill so selection colors beat dark-mode base label CSS.
                if (labelColor) labelText.style("fill", labelColor, "important");
                // Alan 5/12/26 - Remove inline fill for ordinary labels so light/dark base CSS controls them.
                else labelText.style("fill", null);
            });
            // Alan 9/23/26 - Selection changes arrive here, so re-evaluate which branches are
            // highlighted (full opacity) and which return to their support fade.
            this._applySupportFading();
        }

        /**
         * Alan 9/23/26 - Display class of the branch leading to `node`, or null when that branch
         * is not faded at all: a tip (terminal branches carry no support), the root, a node with
         * no support value, or a tree whose scale cannot be binned (none, mixed).
         */
        _supportFadeInfo(node) {
            if (!node || !node.parent) return null;
            const children = node.children || [];
            if (!children.length) return null;
            const supportType = this.lastStats?.supportType;
            if (supportType === 'ALRT_UFBOOT') {
                const dual = this._extractDualSupport(node);
                if (!dual) return null;
                const level = dualSupportFadeLevel(dual.alrt, dual.ufboot);
                if (!level) return null;
                const a = formatSupportFadeValue(dual.alrt, SUPPORT_FADE_BINS.ALRT);
                const u = formatSupportFadeValue(dual.ufboot, SUPPORT_FADE_BINS.UFBOOT);
                return { level, text: `SH-aLRT/UFBoot: ${a}/${u} \u00b7 display class: ${level}` };
            }
            const bins = SUPPORT_FADE_BINS[supportType];
            if (!bins) return null;
            const value = this._extractSupportValue(node);
            if (value === null) return null;
            const level = supportFadeLevel(value, bins);
            if (!level) return null;
            const label = ((window.SUPPORT_TYPE_INFO || {})[supportType] || {}).label || supportType;
            return {
                level,
                text: `${label}: ${formatSupportFadeValue(value, bins)} \u00b7 display class: ${level}`
            };
        }

        /**
         * Alan 9/23/26 - Apply (or clear) the support fade on one rendered branch.
         *
         * User styling always wins: a branch that is selected, tagged or hovered is restored by
         * the !important rules in tree_viewer.css, and one leading to a selected clade, carrying
         * a branch annotation, or given an explicit stroke colour is simply never faded here.
         * Everything is recomputed on each call, so when a highlight goes away the fade returns.
         */
        _styleBranchSupport(element, edge) {
            // phylotree's refresh() calls the edge styler with select(<display object>) rather
            // than the path element, so anything without setAttribute is not a branch.
            const el = element && typeof element.node === 'function' ? element.node() : null;
            if (!el || typeof el.setAttribute !== 'function') return;
            const target = edge?.target;
            // Alan 9/23/26 - Remember the drawn branch so a polytomy connector can mirror its
            // selection/tag state; this styler runs on every redraw and selection change.
            if (target) {
                target.__branchPath = el;
                this._syncPolytomyConnectorState(target);
            }
            const info = this.options.supportFade ? this._supportFadeInfo(target) : null;

            const title = el.querySelector('title');
            if (title) {
                // phylotree writes "Length = x" on every draw; keep only that line and re-append.
                const lengthLine = String(title.textContent || '').split('\n')[0];
                title.textContent = info ? `${lengthLine}\n${info.text}` : lengthLine;
            }

            const highlighted = Boolean(info) && (
                this._supportFadeSelectedClades().has(target)
                || Boolean(this._annotatedBranchNodes && this._annotatedBranchNodes.has(target))
                || Boolean(el.style && el.style.stroke)
            );
            if (!info || highlighted || info.level === 'strong') {
                el.removeAttribute('data-support-fade');
                if (el.style) el.style.removeProperty('stroke-opacity');
                return;
            }
            el.setAttribute('data-support-fade', info.level);
            el.style.setProperty('stroke-opacity', String(SUPPORT_FADE_OPACITY[info.level]));
        }

        // Alan 9/23/26 - Selected clades as a Set of live nodes, rebuilt only when the cached
        // selection array changes, since the edge styler consults it once per branch.
        _supportFadeSelectedClades() {
            const nodes = this.getSelectedCladeNodes();
            if (this._supportFadeSelectionSource !== nodes) {
                this._supportFadeSelectionSource = nodes;
                this._supportFadeSelection = new Set(nodes);
            }
            return this._supportFadeSelection;
        }

        _applySupportFading() {
            if (!this.tree || !this.container) return;
            const svg = window.d3v7.select(this.container).select("svg");
            if (svg.empty()) return;
            const self = this;
            svg.selectAll("path.branch").each(function (edge) {
                self._styleBranchSupport(window.d3v7.select(this), edge);
            });
        }

        /**
         * Alan 8/24/26 - Repaint everything a persistent colour group controls.
         *
         * Group membership, group precedence and group colour all feed BOTH the tip/node
         * styling and the automatic clade-highlight colour. Only the first was being
         * repainted, so recolouring a group turned its labels blue immediately while the
         * band behind them kept its old palette colour until some unrelated redraw happened.
         *
         * The annotation redraw is the existing debounced one and no-ops entirely on trees
         * that have no annotations, so this stays as cheap as the label repaint it replaces.
         * Nothing here rebuilds the tree.
         */
        _refreshPersistentColorVisuals() {
            this._updateNodeStylesOnly();
            this._scheduleAnnotationRedraw();
            // Alan 12/12/26 - Keep the open map's pin colours and legend in step with the groups.
            if (window.DikaryaTreeMap && typeof window.DikaryaTreeMap.groupsChanged === 'function') {
                window.DikaryaTreeMap.groupsChanged();
            }
        }

        // Alan 5/12/26 - Normalize user-provided group colors before saving them.
        _normalizeColor(color, fallback = '#1f77b4') {
            // Alan 5/12/26 - Lowercase string colors so persisted values compare predictably.
            const raw = typeof color === 'string' ? color.trim().toLowerCase() : '';
            // Alan 5/12/26 - Expand shorthand colors accepted by native color inputs in some browsers.
            if (/^#[0-9a-f]{3}$/.test(raw)) return `#${raw[1]}${raw[1]}${raw[2]}${raw[2]}${raw[3]}${raw[3]}`;
            // Alan 5/12/26 - Accept only full hex colors for safe inline SVG styling.
            if (/^#[0-9a-f]{6}$/.test(raw)) return raw;
            // Alan 5/12/26 - Fall back to a known-safe color when restored state is malformed.
            return fallback;
        }

        // Alan 5/12/26 - Ensure every restored color group has a stable editable color.
        _ensureSelectionSetColors() {
            // Alan 5/12/26 - Iterate current groups so old saved states get palette-backed colors.
            Object.keys(this.selectionSets).forEach((name, index) => {
                // Alan 5/12/26 - Pick the saved color first, otherwise use the old deterministic palette.
                const fallback = this._selectionColors[index % this._selectionColors.length] || '#1f77b4';
                // Alan 5/12/26 - Store normalized colors for every known group.
                this.selectionSetColors[name] = this._normalizeColor(this.selectionSetColors[name], fallback);
            });
            // Alan 5/12/26 - Drop colors for deleted groups so the payload stays compact.
            Object.keys(this.selectionSetColors).forEach(name => {
                // Alan 5/12/26 - Remove stale color metadata when its group no longer exists.
                if (!this.selectionSets[name]) delete this.selectionSetColors[name];
            });
        }

        // Alan 5/12/26 - Keep each tip in at most one persistent color group.
        _enforceSingleColorMembership() {
            // Alan 5/12/26 - Prefer the active group, then existing object order, when old data has duplicates.
            const orderedNames = [this.activeSelectionSet, ...Object.keys(this.selectionSets).filter(name => name !== this.activeSelectionSet)];
            // Alan 5/12/26 - Track the first group that claims each tip.
            const ownerById = new Map();
            // Alan 5/12/26 - Remove duplicate memberships from lower-priority groups.
            orderedNames.forEach(name => {
                // Alan 5/12/26 - Skip missing or malformed groups defensively.
                const memberSet = this.selectionSets[name];
                // Alan 5/12/26 - Ignore invalid restored values that are not Sets.
                if (!(memberSet instanceof Set)) return;
                // Alan 5/12/26 - Review a copy so deletion during iteration stays predictable.
                Array.from(memberSet).forEach(id => {
                    // Alan 5/12/26 - First owner keeps the visible color.
                    if (!ownerById.has(id)) {
                        ownerById.set(id, name);
                        return;
                    }
                    // Alan 5/12/26 - Later duplicate owners are removed.
                    memberSet.delete(id);
                });
            });
        }

        // Alan 5/12/26 - Remove selected IDs from all color groups before assigning or clearing color.
        _removeIdsFromAllColorGroups(ids) {
            // Alan 5/12/26 - Normalize the caller's IDs once for consistent membership cleanup.
            const targetIds = new Set(Array.isArray(ids) ? ids.filter(Boolean) : []);
            // Alan 5/12/26 - Track how many actual memberships were removed.
            let removed = 0;
            // Alan 5/12/26 - Visit every persistent color group.
            for (const memberSet of Object.values(this.selectionSets)) {
                // Alan 5/12/26 - Ignore malformed restored groups defensively.
                if (!(memberSet instanceof Set)) continue;
                // Alan 5/12/26 - Delete each selected tip from this group.
                for (const id of targetIds) {
                    // Alan 5/12/26 - Count real removals for status messaging.
                    if (memberSet.delete(id)) removed += 1;
                }
            }
            // Alan 5/12/26 - Return the number of removed memberships.
            return removed;
        }

        // Alan 5/12/26 - Resolve the display color for selected/search-matched nodes without changing text weight.
        _getNodeDisplayColor(id, node) {
            // Alan 5/12/26 - Missing IDs cannot belong to selection sets.
            if (!id) return null;
            // Alan 8/24/26 - Group membership now resolves in one place, shared with the
            // automatic clade-highlight colour, so a highlight and the labels it sits behind
            // can never disagree about which group a tip belongs to.
            const matchingSetName = this._persistentGroupNameForTip(id);
            // Alan 8/26/26 - Every colour leaving here is a DRAWN colour, so each one goes
            // through the dark-mode lift. This is the one place both the node marks and the
            // label text resolve through, so they cannot disagree about the adjustment.
            // Alan 5/12/26 - Return selection-set color when membership is visible.
            if (matchingSetName) {
                return this._displayColorForTheme(this.getSelectionSetColor(matchingSetName));
            }
            // Alan 5/12/26 - Search matches remain blue when no selection set controls the color.
            if (node?.__search_match) return this._displayColorForTheme("#0EA5E9");
            // Alan 6/2/26 - Focal/sequence-of-interest tip highlights blue directly from state,
            // so a user-set SOI shows without mutating the user's Default color group.
            if (this.focalTipName && id === this.focalTipName) {
                return this._displayColorForTheme("#1f77b4");
            }
            // Alan 5/12/26 - Ordinary labels should use CSS light/dark colors.
            return null;
        }

        _styleNode(element, node) {
            // Logic: Check all selection sets for membership, apply set-specific color
            // Search Match = Blue highlight (lower priority than selection)
            const id = this._getNodeId(node);
            if (!id) {
                element.style("fill", "").style("stroke", "");
                return;
            }

            // Alan 5/12/26 - Use one shared color resolver for node marks and label text.
            const color = this._getNodeDisplayColor(id, node);
            // Alan 5/12/26 - Apply selected/search colors to node marks and groups.
            if (color) {
                element.style("fill", color).style("stroke", color);
            } else {
                element.style("fill", "").style("stroke", "");
            }
        }

        // Alan 8/4/26 - IQ-TREE run with both -alrt and -B labels nodes "SH-aLRT/UFBoot"
        // (e.g. "82.7/87"). Every existing extractor here expects a bare number, so such
        // trees previously rendered with no support values at all. Returns {alrt, ufboot}
        // or null. Both halves are percentages on a 0-100 scale.
        _extractDualSupport(node) {
            const candidates = [
                node?.data?.confidence, node?.data?.bootstrap, node?.data?.support,
                node?.confidence, node?.bootstrap, node?.support,
                node?.data?.bootstrap_values, node?.bootstrap_values,
                node?.data?.name, node?.name,
            ];

            for (const v of candidates) {
                if (v === undefined || v === null || v === "") continue;
                const s = String(v).trim();
                // Tolerate a "Node_12_" prefix, as the single-value path below does.
                const m = s.match(/^(?:Node_\d+_)?(\d+(?:\.\d+)?)\/(\d+(?:\.\d+)?)$/);
                if (m) {
                    return { alrt: Number(m[1]), ufboot: Number(m[2]) };
                }
            }
            return null;
        }

        _extractSupportValue(node) {
            // Alan 8/4/26 - Dual SH-aLRT/UFBoot labels resolve to the UFBoot half so the
            // existing 0-100 bootstrap thresholding keeps working unchanged; the label
            // renderer shows both numbers.
            const dual = this._extractDualSupport(node);
            if (dual) return dual.ufboot;

            // 1) Direct numeric fields (preferred)
            const direct = [
                node?.data?.confidence, node?.data?.bootstrap, node?.data?.support,
                node?.confidence, node?.bootstrap, node?.support,
            ];

            for (const v of direct) {
                if (v === 0) return 0;
                if (v === undefined || v === null || v === "") continue;
                const num = Number(v);
                if (!Number.isNaN(num)) return num;
            }

            // 2) bootstrap_values ONLY if it is numeric (FastTree/phylotree often puts "Node_..." here)
            const bv = node?.data?.bootstrap_values ?? node?.bootstrap_values;
            if (bv !== undefined && bv !== null) {
                const s = String(bv).trim();
                if (/^\d+(\.\d+)?$/.test(s)) return Number(s);
            }

            // 3) Fallback: parse from name ("0.97" OR "Node_12_0.97")
            const name = node?.data?.name ?? node?.name;
            if (name !== undefined && name !== null) {
                const s = String(name).trim();
                if (/^\d+(\.\d+)?$/.test(s)) return Number(s);

                const m = s.match(/^Node_\d+_(\d+(?:\.\d+)?)$/);
                if (m) return Number(m[1]);
            }

            return null;
        }

        // Alan 10/3/26 - `nodes` lets the support-collapse pass classify the tree before the
        // node cache exists; every other caller uses the cache.
        _computeSupportStats(nodes = this.allNodes) {
            if (!nodes || !nodes.length) return { maxSupport: 0, supportType: 'none' };

            let maxSupport = 0;
            let supportValues = [];

            // Fast Iteration over Cached Nodes
            // Leaf counts are already pre-computed in _cacheNodes()

            // Support value extraction
            for (const node of nodes) {
                if (!node.children || node.children.length === 0) continue; // Skip tips for support

                const val = this._extractSupportValue(node);
                if (val !== null) {
                    supportValues.push(val);
                    maxSupport = Math.max(maxSupport, val);
                }
            }

            // Alan 8/4/26 - Dual SH-aLRT/UFBoot labels take priority: they are their own
            // scale (two 0-100 percentages) and must not be reported as plain bootstrap.
            const hasDual = nodes.some(
                n => n.children && n.children.length > 0 && this._extractDualSupport(n)
            );

            // Alan 8/21/26 - Shared method-first rules, kept in one place so the badge, the
            // node labels and the backend review cannot drift apart.
            const supportType = window.classifySupportType(
                supportValues, hasDual, this.options.treeMethod,
                { alrtOnly: !!this.options.alrtOnly }
            );
            return { maxSupport, supportType };
        }

        _addSupportLabels() {
            const svg = window.d3v7.select(this.container).select("svg");
            if (svg.empty()) return;

            // Find zoom group
            const zoomGroup = this._findZoomGroup(svg);
            this.cachedZoomNode = zoomGroup.node() || svg.node();
            this._attachZoomObserverTo(this.cachedZoomNode);

            if (!this.options.showSupport) {
                svg.selectAll("text.node-support-value").remove();
                this._applyTextSizingFromZoom();
                // Alan 8/15/26 - Support labels are re-added after every layout change, so this
                // is also the right moment to recompute annotation geometry.
                this._scheduleAnnotationRedraw();
                return;
            }

            const { maxSupport, supportType } = this.lastStats;
            // Alan 8/4/26 - Resolve the support-scale tooltip once per redraw so every node
            // label can carry a hover note distinguishing SH-like / bootstrap / posterior.
            const supportInfo = (window.SUPPORT_TYPE_INFO || {})[supportType] || null;
            const supportTooltip = supportInfo ? supportInfo.tooltip : '';
            const ppThreshold = this.options.ppThreshold;
            const bootThreshold = this.options.bootstrapThreshold;
            const minTips = this.options.minTips;

            // Tip Zone calculation
            // In radial layout, Y is radius/angle and 'tip zone' concept based on max depth doesn't apply linearly.
            let tipZoneStart = Infinity; // Default: disable tip zone

            if (this.options.layout !== 'radial') {
                let maxY = 0;
                svg.selectAll("g.node, g.internal-node").each(d => {
                    if (d && typeof d.y === "number" && d.y > maxY) maxY = d.y;
                });
                tipZoneStart = 0.85 * maxY;
            }

            const self = this;
            svg.selectAll("g.node, g.internal-node").filter(d => d && d.children && d.children.length > 0)
                .each(function (d) {
                    const group = window.d3v7.select(this);

                    // Min Tips (Optimized)
                    if (minTips > 0) {
                        // Use precomputed __leafCount if available, else 0 (safeguard)
                        const count = (typeof d.__leafCount === 'number') ? d.__leafCount : 9999;
                        if (count < minTips) {
                            group.select("text.node-support-value").remove();
                            return;
                        }
                    }

                    // Alan 9/23/26 - No label on an effectively zero-length branch (same floor as
                    // the polytomy contraction); only the root's children can still have one.
                    if (d.parent && self._hasZeroLengthIncomingBranch(d)) {
                        group.select("text.node-support-value").remove();
                        return;
                    }

                    const numVal = self._extractSupportValue(d);
                    if (numVal === null) {
                        group.select("text.node-support-value").remove();
                        return;
                    }
                    let rawLabel = "";

                    // Threshold Filter - decide PP vs bootstrap vs SH by value magnitude / type
                    const EPS = 1e-9;

                    // Alan 8/4/26 - Dual SH-aLRT/UFBoot nodes render both halves ("83/97").
                    // numVal is the UFBoot half, so the existing 0-100 bootstrap threshold
                    // applies to it directly.
                    const dualVal = (supportType === 'ALRT_UFBOOT') ? self._extractDualSupport(d) : null;
                    if (dualVal) {
                        if (numVal + EPS < bootThreshold) { group.select("text.node-support-value").remove(); return; }
                        const fmt = v => (Number.isInteger(v) ? String(v) : v.toFixed(1));
                        rawLabel = `${fmt(dualVal.alrt)}/${fmt(dualVal.ufboot)}`;
                    }
                    // Alan 8/21/26 - Threshold and formatting now follow the declared scale
                    // rather than the magnitude of the value. A RAxML tree whose bootstraps
                    // are all 0 or 1 is a tree with 0-1% support, and filtering it against
                    // the 0-1 posterior threshold displayed those as well-supported nodes.
                    else if (supportType === 'SH' || supportType === 'PP') {
                        // 0-1 scales: filter and format as a proportion.
                        if (numVal + EPS < ppThreshold) { group.select("text.node-support-value").remove(); return; }
                        rawLabel = numVal.toFixed(2);
                    }
                    // Alan 8/22/26 - UFBoot and SH-aLRT are 0-100 scales like bootstrap, so they
                    // format and threshold the same way even though they mean different things.
                    else if (supportType === 'BS' || supportType === 'UFBOOT' || supportType === 'ALRT') {
                        if (numVal + EPS < bootThreshold) { group.select("text.node-support-value").remove(); return; }
                        rawLabel = Math.round(numVal).toString();
                    }
                    else if (numVal <= 1.0) {
                        // Unknown or mixed scale: the value's own magnitude is all there is.
                        if (numVal + EPS < ppThreshold) { group.select("text.node-support-value").remove(); return; }
                        rawLabel = numVal.toFixed(2);
                    } else {
                        if (numVal + EPS < bootThreshold) { group.select("text.node-support-value").remove(); return; }
                        rawLabel = Math.round(numVal).toString();
                    }

                    // Alan 9/23/26 - Omit a label that displays as zero. Checked on the formatted
                    // label so a 0.004 printed as "0" is caught too. A dual label is dropped only
                    // at "0/0": "0/95" says the two tests disagree, which is worth showing.
                    const isZeroLabel = dualVal
                        ? /^0(\.0+)?\/0(\.0+)?$/.test(rawLabel)
                        : Number(rawLabel) === 0;
                    if (isZeroLabel) {
                        group.select("text.node-support-value").remove();
                        return;
                    }

                    // Append Text
                    let text = group.select("text.node-support-value");
                    if (text.empty()) text = group.append("text").attr("class", "node-support-value");

                    // Vector Math logic ...
                    // Re-calculate vector info if missing (e.g. after sort)
                    let ux = 0, uy = 0, px = 0, py = 1;
                    let textAnchor = "end";
                    // Alan 8/4/26 - Rectangular ("linear") trees are drawn by phylotree with a
                    // stepBefore curve, so the branch arriving at a node is always a HORIZONTAL
                    // segment. The old code aimed the label along the straight diagonal to the
                    // parent, which for a node whose parent sits far away vertically flung the
                    // number well off its own branch and on top of a neighbouring tip label.
                    // Aim along the drawn segment instead: toward the root is exactly -x, and
                    // the label sits just above that segment.
                    const isRadialLayout = (self.options.layout === 'radial');
                    if (!isRadialLayout) {
                        ux = -1; uy = 0;
                        px = 0; py = -1;
                        textAnchor = 'end';
                    } else if (d.parent) {
                        const vx = d.parent.y - d.y;
                        const vy = d.parent.x - d.x;
                        const len = Math.hypot(vx, vy);
                        if (len > 0) {
                            ux = vx / len; uy = vy / len;
                            px = -uy; py = ux;
                            if (py < 0) { px = -px; py = -py; }
                            if (ux < -0.2) textAnchor = 'end';
                            else if (ux > 0.2) textAnchor = 'start';
                            else textAnchor = 'middle';
                        }
                    }
                    d.__supportVec = {
                        ux, uy, px, py, textAnchor,
                        isTipZone: (d.y > tipZoneStart),
                        linear: !isRadialLayout
                    };

                    text.attr("text-anchor", textAnchor)
                        // Alan 8/4/26 - Alphabetic baseline in linear layout so the number rests
                        // on top of the horizontal branch instead of hanging down across it.
                        .attr("dominant-baseline", isRadialLayout ? "hanging" : "auto")
                        // Alan 8/4/26 - Was pointer-events:none, which blocked hover. Labels need
                        // to be hoverable to surface the support-scale note below. Clicks still
                        // bubble to the parent node <g>, so selection and zoom/pan are unchanged.
                        .style("pointer-events", supportTooltip ? "auto" : "none")
                        .text(rawLabel);

                    // Alan 8/4/26 - Appended after .text(), which replaces child nodes and would
                    // otherwise wipe the <title>. Explains which scale the number is on so a
                    // FastTree 1.00 is not misread as a Bayesian posterior probability.
                    if (supportTooltip) {
                        text.append("title")
                            .text(`${supportInfo.label}: ${rawLabel}\n\n${supportTooltip}`);
                    }
                });

            this._applyTextSizingFromZoom();
            // Alan 8/15/26 - Recompute annotation geometry after the tip labels have their
            // final size, since the bracket is placed just right of the drawn tip labels.
            this._scheduleAnnotationRedraw();
            // Alan 10/20/26 - Tip labels are at their final font only now; re-check the fit.
            this._scheduleFitCheck();
        }

        // Alan 11/11/26 - Per-node half of _applyTextSizingFromZoom, called from the node-styler
        // with the factors that pass last computed, so a relayout keeps the saved tip font
        // without a second full restyle of every label.
        _sizeTipLabel(element, node) {
            const sizing = this._tipTextSizing;
            if (!sizing || !node || (node.children && node.children.length)) return;
            const group = element && typeof element.node === 'function' ? element.node() : null;
            const label = group && typeof group.querySelector === 'function'
                ? group.querySelector('text.phylotree-node-text') : null;
            if (!label) return;
            label.style.fontSize = `${sizing.fontPx}px`;
            label.setAttribute('dx', String(this._tipLabelDx(node, sizing.visualK)));
            // Alan 12/15/26 - The baseline nudge shrinks with the font (rowFit), as in the zoom pass.
            label.setAttribute('dy', String(sizing.dyPx));
        }

        _applyTextSizingFromZoom() {
            if (!this.cachedZoomNode) return;
            const { k } = this._getSvgAndZoomGroup();
            // Alan 8/28/26 - Coarse-pointer users expect the complete tree to zoom like one
            // image. Desktop retains its established counter-scaled labels and annotations.
            // Alan 9/23/26 - A radial tree also zooms like one image: its labels circle the tree,
            // so labels held at a constant screen size while zoomed out to fit it would pile
            // into each other and spill past the pane. Rectangular desktop trees keep them.
            const uniformZoom = window.matchMedia?.('(pointer: coarse)')?.matches
                || this.options.layout === 'radial';
            const visualK = uniformZoom ? 1 : k;

            // Base sizes
            let supportBase = this.options.supportBasePx;
            let tipBase = this.options.tipBasePx;
            // Let inputs override if present in DOM (live update)
            const sIn = document.getElementById("input-support-font");
            const tIn = document.getElementById("input-tip-font");
            if (sIn && !isNaN(sIn.value)) supportBase = Number(sIn.value);
            if (tIn && !isNaN(tIn.value)) tipBase = Number(tIn.value);

            // Limit text size to be readable
            let tipFontSvgPx = Math.max(1, tipBase / visualK);
            // Alan 12/10/26 - Labels are held at a constant screen size while the camera zooms,
            // so zooming out only pulled the rows together until the names ran into each other
            // (three clicks of - on a 136-tip tree). Once a row is shorter on screen than the
            // label, shrink the labels with the zoom instead, so they always fit their row.
            // Only when zoomed out, and never below the label's size at 100%, so a large font
            // the reader chose is left as it is.
            let rowFit = 1;
            const rowPitch = uniformZoom || visualK >= 1 ? 0 : Number(this.tree?.display?.spacing_x?.());
            if (rowPitch > 0) {
                const fitted = Math.max(rowPitch * 0.8, tipBase);
                if (tipFontSvgPx > fitted) {
                    rowFit = fitted / tipFontSvgPx;
                    tipFontSvgPx = fitted;
                }
            }
            const supportFontSvgPx = Math.max(1, supportBase / visualK) * rowFit;
            const haloSvgPx = Math.max(0.75, 3 / visualK) * rowFit;
            // Alan 11/11/26 - Remembered for _sizeTipLabel, which re-applies it on each relayout.
            // Alan 12/15/26 - The baseline nudge is scaled by rowFit like the font: unscaled, it
            // reached 13-19 SVG px on a zoomed-out 400-tip tree, most of a row, and set every
            // label on the next tip's branch.
            const tipDySvgPx = (1.9 * rowFit) / visualK;
            this._tipTextSizing = { fontPx: tipFontSvgPx, visualK, dyPx: tipDySvgPx };

            const svg = window.d3v7.select(this.container).select("svg");

            // Alan 10/20/26 - A long-branch break's length reads at the support-value size.
            svg.selectAll("text.branch-break-label").style("font-size", `${supportFontSvgPx}px`);

            // Alan 9/23/26 - Polytomy connectors are held at a fixed screen length by the same
            // factor as the labels; _drawPolytomyConnector and _tipLabelDx both read it.
            // Alan 9/24/26 - Whether a tip needs one is decided when its node is drawn (the
            // node-styler), so a zoom frame only resizes the existing ones, and only when the
            // factor moved -- re-deciding every node each frame was O(n^2) inside a large
            // polytomy, and the label dx it wrote is rewritten by the tip-text pass below.
            if (this._labelVisualK !== visualK) {
                this._labelVisualK = visualK;
                const self = this;
                svg.selectAll("path.polytomy-connector").each(function () {
                    const node = this.parentNode && this.parentNode.__data__;
                    if (node) this.setAttribute('d', self._polytomyConnectorD(node));
                });
            }

            svg.selectAll("text.node-support-value").each(function (d) {
                if (!d || !d.__supportVec) return;
                const { ux, uy, px, py, isTipZone, linear } = d.__supportVec;

                let offRoot = 10, offPerp = 6;
                let finalSize = supportBase;
                if (linear) {
                    // Alan 8/4/26 - Sit the label just left of the node and 2px above its own
                    // horizontal branch. The old perpendicular boost near the tips pushed labels
                    // a whole row down into someone else's tip text; nudging further toward the
                    // root is what actually clears the crowded tip zone.
                    offRoot = 5; offPerp = 2;
                    if (isTipZone) { offRoot += 8; finalSize = Math.max(6, supportBase - 1); }
                } else if (isTipZone) { offRoot += 20; offPerp += 14; finalSize = Math.max(6, supportBase - 1); }

                // Alan 12/10/26 - Support values shrink with the tip labels when rows get tight.
                const sz = Math.max(1, finalSize / visualK) * rowFit;
                // Alan 12/15/26 - Their offsets from the node shrink with them, or a 2px lift held
                // at screen size climbs into the row above once rows are tighter than the label.
                const xOff = ((ux * offRoot + px * offPerp) * rowFit) / visualK;
                // Vertical adjust
                const yOff = ((uy * offRoot + py * offPerp) * rowFit) / visualK;

                window.d3v7.select(this)
                    .attr("x", xOff).attr("y", yOff)
                    .style("font-size", `${sz}px`)
                    .style("stroke-width", `${haloSvgPx}px`)
                    .style("stroke-linejoin", "round")
                    .style("paint-order", "stroke");
            });

            svg.selectAll("text.phylotree-node-text")
                .style("font-size", `${tipFontSvgPx}px`)
                // Alan 8/17/26 - Preserve phylotree's outward sign for end-aligned radial labels.
                .attr("dx", d => this._tipLabelDx(d, visualK))
                // Alan 12/15/26 - Scaled by rowFit with the font (see tipDySvgPx above).
                .attr("dy", tipDySvgPx);

            // Alan 8/28/26 - Desktop labels keep a constant screen size; coarse-pointer labels
            // zoom uniformly. Either way annotations follow the final label geometry on the
            // same trailing debounce; trees without annotations no-op here.
            this._scheduleAnnotationRedraw();
        }

        _attachEventHandlers() {
            // Panic Drag Stop
            const self = this;
            const kDrag = (e) => {
                if (e.target.closest('.node, .internal-node')) e.stopPropagation();
            };
            if (!this.container.__killDragAttached) {
                this.container.__killDragAttached = true;
                this.container.addEventListener('mousedown', kDrag, true);
                this.container.addEventListener('pointerdown', kDrag, true);
            }

            // Click Handlers
            window.d3v7.select(this.container).selectAll(".node").on("click", function (event, d) {
                event.stopPropagation();
                // Toggle Selection using ID
                const id = self._getNodeId(d);
                if (!id) return;

                // Alan 5/11/26 - Toggle visible selection state without treating hidden Deselect state as set deletion.
                const selected = self._toggleVisibleSelection(id);
                // Alan 11/1/26 - Register the clicked clade like the capture-phase handler does;
                // getSelectedNodes() now reports an internal node only from this registry.
                self._syncCladeSelection(d, selected);

                self._updateNodeStylesOnly();
                // Fire callback with full node details, but state is now in Viewer
                if (self.callbacks.onTipClick) {
                    self.callbacks.onTipClick({
                        name: id,
                        display_name: d.data.name || id,
                        is_leaf: !d.children || !d.children.length,
                        selected
                    });
                }
                self._updateStats();
            });
        }

        _updateStats() {
            // Alan 5/11/26 - Report only visible active selections so Deselect disables edit actions.
            // Alan 11/8/26 - Same count as getSelectionCount(), so the toolbar matches Prune.
            const selCount = this.getSelectionCount();
            if (this.callbacks.onSelectionChange) this.callbacks.onSelectionChange(selCount);
        }

        /**
         * Hook into phylotree's native selection system.
         * Syncs phylotree selections with our selection sets.
         */
        _hookPhylotreeSelection() {
            if (!this.tree || !this.tree.display) return;

            const self = this;
            const display = this.tree.display;

            // Set selection callback to sync with our selection sets
            if (typeof display.selectionCallback === 'function') {
                display.selectionCallback((selectedNodes) => {
                    // Sync phylotree's selection to our active set
                    // selectedNodes is an array of nodes that phylotree considers selected
                    selectedNodes.forEach(node => {
                        const id = self._getNodeId(node);
                        if (id) {
                            // Alan 5/11/26 - Native phylotree selections should make locally hidden nodes visible again.
                            self.hiddenSelectionIds.delete(id);
                            self.selectedIds.add(id);
                        }
                        // Alan 8/24/26 - "All internal branches" and friends hand over real node
                        // objects, so register their stable clade IDs here too.
                        self._syncCladeSelection(node, true);
                    });

                    // Update our styling
                    self._updateNodeStylesOnly();
                    self._updateStats();
                });
            }

            // Also try the event-based approach if available
            if (typeof display.on === 'function') {
                display.on('selectionChange', (selectedNodes) => {
                    selectedNodes.forEach(node => {
                        const id = self._getNodeId(node);
                        if (id) {
                            // Alan 5/11/26 - Native selection-change events should reveal nodes hidden by Deselect.
                            self.hiddenSelectionIds.delete(id);
                            self.selectedIds.add(id);
                        }
                        // Alan 8/24/26 - Keep the stable clade registry in step with native selection events.
                        self._syncCladeSelection(node, true);
                    });
                    self._updateNodeStylesOnly();
                    self._updateStats();
                });
            }
        }

        /**
         * Robust click handling using Native DOM Capture Phase.
         * Intercepts clicks BEFORE phylotree sees them.
         */
        // Alan 8/17/26 - Resolve a node-menu target from either a node element or a rendered
        // branch edge. phylotree binds path.branch to {source,target}; the distal target owns
        // the branch's canonical descendant set regardless of where along the path was clicked.
        _getContextMenuNode(target) {
            if (!target || typeof target.closest !== 'function') return null;
            const nodeElement = target.closest('.node, .internal-node');
            const branchElement = target.closest('path.branch');
            let node = window.d3v7.select(target).datum()
                || (nodeElement ? window.d3v7.select(nodeElement).datum() : null);
            if (branchElement) {
                const edge = window.d3v7.select(branchElement).datum();
                if (edge?.target) node = edge.target;
            }
            return node || null;
        }

        _overrideClickBehavior() {
            const self = this;

            // Remove any existing listeners to prevent duplicates
            if (this._clickListener) {
                this.container.removeEventListener('click', this._clickListener, true);
            }
            if (this._contextMenuListener) {
                this.container.removeEventListener('contextmenu', this._contextMenuListener);
            }

            // Define click listener (for selection)
            this._clickListener = function (event) {
                // Alan 8/30/26 - Native node-menu items are controls, not tree selection
                // gestures. In Navigate mode the touch click guard below must not swallow
                // their D3 callbacks (Prune, Rename, Collapse, and so on) before they bubble
                // to the menu item. The pointer bookkeeping has the same exemption.
                // Alan 1/2/27 - So is the "+ 31 identical" badge of a folded row.
                const target = event.target;
                if (target?.closest?.('.phylotree-context-menu, .fold-badge')) return;

                // Only intercept Left Click without modifiers (simple select)
                const isSimpleClick = event.button === 0 && !event.shiftKey && !event.ctrlKey && !event.metaKey && !event.altKey;

                // Ctrl/Cmd-click on a record link is the browser's open-in-new-tab, not a
                // selection: keep it from phylotree's label handler and the node handler.
                if (!isSimpleClick && (event.ctrlKey || event.metaKey)
                    && target?.closest?.('a.tip-record-link')) {
                    event.stopPropagation();
                    return;
                }

                if (!isSimpleClick) return; // Let phylotree handle shift+click, etc.

                // Alan 8/28/26 - Touch selection is handled from pointerup after movement is measured.
                // This blocks both navigate-mode taps and the compatibility click following a
                // select-mode tap without changing genuine mouse clicks.
                const touchState = self.mobileTouchState;
                const touchGenerated = event.pointerType === 'touch'
                    || Boolean(event.sourceCapabilities?.firesTouchEvents);
                const suppressedTarget = touchState?.suppressClickTarget;
                const sameSuppressedTarget = suppressedTarget && (
                    event.target === suppressedTarget
                    || suppressedTarget.contains?.(event.target)
                    || event.target.contains?.(suppressedTarget)
                );
                const recentTouchOnSameTarget = Date.now() < (touchState?.suppressClickUntil || 0)
                    && sameSuppressedTarget;
                if ((touchGenerated && self.mobileInteractionMode !== 'select')
                    || recentTouchOnSameTarget) {
                    event.preventDefault();
                    event.stopPropagation();
                    return;
                }

                // Alan 12/3/26 - A record-number link in a tip label opens its page in a new tab
                // (the browser's default action, left alone) instead of selecting the tip or
                // reaching phylotree's label handler. After the touch guard on purpose: on a
                // touch screen a tap on a label stays the select/menu gesture it always was.
                if (target?.closest?.('a.tip-record-link')) {
                    event.stopPropagation();
                    // Alan 12/3/26 - Do not leave the link focused once its tab is open: a focused
                    // or visited SVG link is what browsers and dark-mode extensions restyle, and
                    // one clicked MycoMap id was left drawn as a black box (job d73m).
                    const anchor = target.closest('a.tip-record-link');
                    setTimeout(() => anchor.blur?.(), 0);
                    return;
                }

                // Check if target is a node text or part of a node
                if (target.classList.contains('phylotree-node-text') || target.tagName === 'circle') {

                    // Stop phylotree directly!
                    event.stopPropagation();
                    event.preventDefault();

                    // Get D3 data
                    const d = window.d3v7.select(target).datum();

                    const id = self._getNodeId(d);
                    if (id) {
                        // Alan 5/11/26 - Toggle visible selection state while preserving Deselect-hidden set membership.
                        const nowSelected = self._toggleVisibleSelection(id);
                        // Alan 8/24/26 - Mirror internal-node clicks into the stable clade registry
                        // so bulk collapse targets exactly the clades that were clicked, not every
                        // clade that happens to share this one's support label.
                        self._syncCladeSelection(d, nowSelected);
                        self._updateNodeStylesOnly();
                        self._updateStats();
                    }
                }
            };

            // Define context menu listener (for Right Click)
            this._contextMenuListener = function (event) {
                const target = event.target;
                // Alan 8/17/26 - Resolve both node and incoming-branch right clicks to a distal node.
                const d = self._getContextMenuNode(target);
                if (d && (target.classList.contains('phylotree-node-text')
                    || target.tagName === 'circle'
                    || target.closest('.node, .internal-node, path.branch'))) {
                    event.preventDefault(); // Stop Chrome menu
                    event.stopPropagation();

                    // Alan 8/17/26 - Dispatch the already-resolved distal node to phylotree's menu.
                    if (self.tree && self.tree.display) {
                        self.tree.display.handle_node_click(d, event);
                    }
                }
            };

            // Attach listeners
            this.container.addEventListener('click', this._clickListener, true);
            this.container.addEventListener('contextmenu', this._contextMenuListener);
        }

        // Alan 8/16/26 - Attach background pointer handlers for left-drag box-select (right-drag pans instead).
        _attachBoxSelectHandlers() {
            // Alan 5/11/26 - Keep box-select inert until an SVG has rendered.
            if (!this.container || !window.d3v7) return;
            // Alan 5/11/26 - Remove stale handlers before redraws attach fresh ones.
            if (this.boxSelectState.pointerDownListener) this.container.removeEventListener('pointerdown', this.boxSelectState.pointerDownListener, true);
            // Alan 5/11/26 - Remove stale context-menu suppression before redraws attach fresh ones.
            if (this.boxSelectState.contextMenuListener) this.container.removeEventListener('contextmenu', this.boxSelectState.contextMenuListener, true);
            // Alan 5/11/26 - Remove stale keydown tracking before redraws attach fresh modifier listeners.
            if (this.boxSelectState.modifierKeyDownListener) window.removeEventListener('keydown', this.boxSelectState.modifierKeyDownListener, true);
            // Alan 5/11/26 - Remove stale keyup tracking before redraws attach fresh modifier listeners.
            if (this.boxSelectState.modifierKeyUpListener) window.removeEventListener('keyup', this.boxSelectState.modifierKeyUpListener, true);
            // Alan 5/11/26 - Keep the overlay positioned relative to the tree container.
            if (getComputedStyle(this.container).position === 'static') this.container.style.position = 'relative';
            // Alan 5/11/26 - Capture pointerdown early so background box-select does not trigger phylotree pan.
            this.boxSelectState.pointerDownListener = (event) => this._handleBoxSelectPointerDown(event);
            // Alan 5/11/26 - Suppress the browser context menu only after a right-drag selection gesture.
            this.boxSelectState.contextMenuListener = (event) => this._handleBoxSelectContextMenu(event);
            // Alan 5/11/26 - Track Alt/Ctrl/Cmd directly because some right-button pointer events omit modifier state.
            this.boxSelectState.modifierKeyDownListener = (event) => this._syncBoxSelectModifiers(event);
            // Alan 5/11/26 - Clear modifier state when keys are released after or during a drag.
            this.boxSelectState.modifierKeyUpListener = (event) => this._syncBoxSelectModifiers(event);
            // Alan 5/11/26 - Use capture so background box-select wins before D3 zoom handlers.
            this.container.addEventListener('pointerdown', this.boxSelectState.pointerDownListener, true);
            // Alan 5/11/26 - Use capture so right-drag cleanup can block the native context menu.
            this.container.addEventListener('contextmenu', this.boxSelectState.contextMenuListener, true);
            // Alan 5/11/26 - Listen on window so modifier state is available before the pointer gesture starts.
            window.addEventListener('keydown', this.boxSelectState.modifierKeyDownListener, true);
            // Alan 5/11/26 - Listen on window so Alt/Ctrl/Cmd release state stays current.
            window.addEventListener('keyup', this.boxSelectState.modifierKeyUpListener, true);
        }

        // Alan 8/28/26 - Track touch pointers independently of D3. Navigate gestures pass through untouched;
        // Select-mode node gestures are measured here so a drag can never become a tap.
        _attachTouchInteractionHandlers() {
            const state = this.mobileTouchState;
            if (!this.container || !state) return;
            if (state.pointerDownListener) this.container.removeEventListener('pointerdown', state.pointerDownListener, true);
            if (state.pointerMoveListener) window.removeEventListener('pointermove', state.pointerMoveListener, true);
            if (state.pointerUpListener) window.removeEventListener('pointerup', state.pointerUpListener, true);
            if (state.pointerCancelListener) window.removeEventListener('pointercancel', state.pointerCancelListener, true);

            state.pointers.clear();
            state.pointerDownListener = (event) => this._handleTouchPointerDown(event);
            state.pointerMoveListener = (event) => this._handleTouchPointerMove(event);
            state.pointerUpListener = (event) => this._handleTouchPointerEnd(event, false);
            state.pointerCancelListener = (event) => this._handleTouchPointerEnd(event, true);
            this.container.addEventListener('pointerdown', state.pointerDownListener, true);
            window.addEventListener('pointermove', state.pointerMoveListener, true);
            window.addEventListener('pointerup', state.pointerUpListener, true);
            window.addEventListener('pointercancel', state.pointerCancelListener, true);
        }

        _handleTouchPointerDown(event) {
            if (event.pointerType !== 'touch' || !this.mobileTouchState) return;
            // Alan 8/28/26 - The native action menu is inside the tree container, but its taps
            // are controls, not tree gestures. Tracking them used to suppress the compatibility
            // click before phylotree's shared Prune/Copy/Collapse callback could execute.
            if (event.target?.closest?.('.phylotree-context-menu, .fold-badge')) return;
            const node = this._getContextMenuNode(event.target);
            const pointer = {
                pointerId: event.pointerId,
                startX: event.clientX,
                startY: event.clientY,
                moved: false,
                target: event.target,
                node,
                boxSelecting: Boolean(this.boxSelectState.drag?.pointerId === event.pointerId)
            };
            this.mobileTouchState.pointers.set(event.pointerId, pointer);
            if (this.mobileTouchState.pointers.size > 1) {
                this.mobileTouchState.pointers.forEach(active => { active.moved = true; });
            }
            // Alan 8/28/26 - Empty-background Select gestures belong to the box selector. Node
            // gestures are owned here; phylotree's zoom filter also rejects Select-mode touch.
            if (this.mobileInteractionMode === 'select' && node) {
                event.preventDefault();
                event.stopPropagation();
                try { this.container.setPointerCapture(event.pointerId); } catch (_) { }
            }
        }

        _handleTouchPointerMove(event) {
            if (event.pointerType !== 'touch' || !this.mobileTouchState) return;
            const pointer = this.mobileTouchState.pointers.get(event.pointerId);
            if (!pointer) return;
            if (Math.hypot(event.clientX - pointer.startX, event.clientY - pointer.startY) >= 9) {
                pointer.moved = true;
            }
            if (this.mobileTouchState.pointers.size > 1) {
                this.mobileTouchState.pointers.forEach(active => { active.moved = true; });
            }
            if (this.mobileInteractionMode === 'select' && pointer.node) {
                event.preventDefault();
                event.stopPropagation();
            }
        }

        _handleTouchPointerEnd(event, cancelled) {
            if (event.pointerType !== 'touch' || !this.mobileTouchState) return;
            const state = this.mobileTouchState;
            const pointer = state.pointers.get(event.pointerId);
            if (!pointer) return;
            if (Math.hypot(event.clientX - pointer.startX, event.clientY - pointer.startY) >= 9) {
                pointer.moved = true;
            }
            const wasMultiTouch = state.pointers.size > 1;
            state.pointers.delete(event.pointerId);
            state.suppressClickUntil = Date.now() + 700;
            state.suppressClickTarget = pointer.target;

            if (!cancelled && !wasMultiTouch && !pointer.moved
                && this.mobileInteractionMode === 'select' && pointer.node) {
                const id = this._getNodeId(pointer.node);
                if (id) {
                    const nowSelected = this._toggleVisibleSelection(id);
                    this._syncCladeSelection(pointer.node, nowSelected);
                    state.lastTargetNode = pointer.node;
                    this._updateNodeStylesOnly();
                    this._updateStats();
                    this.container.dispatchEvent(new CustomEvent('dikarya:mobile-target-change', {
                        detail: { available: true }
                    }));
                }
            }
            if (this.mobileInteractionMode === 'select' && pointer.node) {
                event.preventDefault();
                event.stopPropagation();
            }
            try { this.container.releasePointerCapture(event.pointerId); } catch (_) { }
        }

        // Alan 5/11/26 - Start box-select only from empty tree background or toolbar mode.
        _handleBoxSelectPointerDown(event) {
            // Alan 5/11/26 - Leave node right-click and normal node selection behavior untouched.
            if (!this._isBoxSelectBackgroundTarget(event.target)) return;
            // Alan 8/28/26 - Touch navigation belongs to D3. Only explicit Select mode may claim
            // a touch background drag for a selection rectangle.
            if (event.pointerType === 'touch' && this.mobileInteractionMode !== 'select') return;
            // Alan 8/16/26 - Mouse buttons swapped: left-drag on empty background now draws the
            // selection box, and panning moved to the right button (see the zoom filter in phylotree.js).
            const leftDrag = event.button === 0;
            // Alan 8/16/26 - Ignore middle-click, right-button pan, and other pointer starts.
            if (!leftDrag) return;
            // Alan 5/11/26 - Stop D3 pan/zoom from seeing the selection gesture.
            event.preventDefault();
            // Alan 5/11/26 - Stop downstream SVG handlers while the rectangle gesture starts.
            event.stopPropagation();
            // Alan 8/16/26 - Box select is a left-button gesture now, so no right-button bookkeeping is needed.
            this._startBoxSelectDrag(event, false);
        }

        // Alan 5/11/26 - Prevent browser menus for background right-drag box-select gestures.
        _handleBoxSelectContextMenu(event) {
            // Alan 5/11/26 - Suppress context menus during or just after any right-drag box gesture, even over nodes.
            if (this.boxSelectState.drag?.rightButton || Date.now() < (this.boxSelectState.suppressContextMenuUntil || 0)) {
                // Alan 5/11/26 - Keep the browser or phylotree menu from covering a completed box gesture.
                event.preventDefault();
                // Alan 5/11/26 - Stop later context-menu listeners on the same container from opening node menus.
                event.stopImmediatePropagation();
                // Alan 5/11/26 - Context menu handling is complete for suppressed box gestures.
                return;
            }
            // Alan 8/17/26 - Preserve node and incoming-branch context menus. Branch paths are bound to
            // {source,target}; the bubble-phase listener resolves their distal target.
            // Alan 8/25/26 - A drawn annotation's own right-click-to-edit target has to be let
            // through here too. This listener is on the CONTAINER in the capture phase, so its
            // stopPropagation() ran before the event ever reached the g.clade-annotation the
            // edit handler is attached to -- right-clicking a bracket, label or branch bubble
            // did nothing at all, not even open the browser menu.
            if (event.target?.closest?.('.node, .internal-node, path.branch, .clade-annotation')) return;
            // Alan 8/16/26 - Background right-drag now pans the tree, so the browser menu must stay closed.
            event.preventDefault();
            // Alan 5/11/26 - Keep background context clicks from bubbling into unrelated handlers.
            event.stopPropagation();
        }

        // Alan 5/11/26 - Keep a direct modifier snapshot for browsers that omit Alt on right-button pointer events.
        _syncBoxSelectModifiers(event) {
            // Alan 5/12/26 - Normalize key identity because Option/Alt can vary across browsers and platforms.
            const isAltKey = event.key === 'Alt' || event.key === 'Option' || event.code === 'AltLeft' || event.code === 'AltRight';
            // Alan 5/12/26 - Normalize Ctrl identity for the same reason as Alt.
            const isCtrlKey = event.key === 'Control' || event.code === 'ControlLeft' || event.code === 'ControlRight';
            // Alan 5/12/26 - Normalize Cmd/Meta identity for macOS keyboard events.
            const isMetaKey = event.key === 'Meta' || event.code === 'MetaLeft' || event.code === 'MetaRight';
            // Alan 5/12/26 - Store whether this key event is a press rather than a release.
            const isKeyDown = event.type === 'keydown';
            // Alan 5/12/26 - Store Alt/Option state from both explicit key events and aggregate modifier flags.
            this.boxSelectState.modifiers.alt = Boolean(event.altKey || (isAltKey && isKeyDown));
            // Alan 5/12/26 - Store Ctrl state from both explicit key events and aggregate modifier flags.
            this.boxSelectState.modifiers.ctrl = Boolean(event.ctrlKey || (isCtrlKey && isKeyDown));
            // Alan 5/12/26 - Store Cmd/Meta state from both explicit key events and aggregate modifier flags.
            this.boxSelectState.modifiers.meta = Boolean(event.metaKey || (isMetaKey && isKeyDown));
            // Alan 5/12/26 - Remember recent Alt presses so right-button events that omit altKey still remove.
            if (isAltKey && isKeyDown) this.boxSelectState.modifiers.lastAltDownAt = Date.now();
            // Alan 5/12/26 - Clear recent Alt memory immediately when the browser does deliver keyup.
            if (isAltKey && !isKeyDown) this.boxSelectState.modifiers.lastAltDownAt = 0;
            // Alan 5/12/26 - Remember recent Ctrl presses for toggle mode on browsers that omit ctrlKey.
            if (isCtrlKey && isKeyDown) this.boxSelectState.modifiers.lastCtrlDownAt = Date.now();
            // Alan 5/12/26 - Clear recent Ctrl memory immediately when keyup is delivered.
            if (isCtrlKey && !isKeyDown) this.boxSelectState.modifiers.lastCtrlDownAt = 0;
            // Alan 5/12/26 - Remember recent Meta presses for toggle mode on browsers that omit metaKey.
            if (isMetaKey && isKeyDown) this.boxSelectState.modifiers.lastMetaDownAt = Date.now();
            // Alan 5/12/26 - Clear recent Meta memory immediately when keyup is delivered.
            if (isMetaKey && !isKeyDown) this.boxSelectState.modifiers.lastMetaDownAt = 0;
        }

        // Alan 5/11/26 - Treat non-node SVG/container areas as valid box-select start targets.
        _isBoxSelectBackgroundTarget(target) {
            // Alan 5/11/26 - Defensive guard for non-element event targets.
            if (!target || typeof target.closest !== 'function') return false;
            // Alan 8/17/26 - Keep tip, internal-node, and incoming-branch context menus out of box select.
            if (target.closest('.node, .internal-node, path.branch')) return false;
            // Alan 5/11/26 - Avoid hijacking toolbar or form controls if they bubble through the container.
            if (target.closest('button, a, input, select, textarea, label')) return false;
            // Alan 5/11/26 - Allow empty SVG background and the surrounding tree container.
            return Boolean(target.closest('svg') || target === this.container || this.container.contains(target));
        }

        // Alan 5/11/26 - Create the drag state and overlay for a box-select gesture.
        _startBoxSelectDrag(event, rightButton) {
            // Alan 5/11/26 - Cancel any previous incomplete drag before starting a new one.
            this._cancelBoxSelectDrag();
            // Alan 5/11/26 - Create a lightweight DOM overlay rather than changing the SVG scene.
            const overlay = this._createBoxSelectOverlay();
            // Alan 5/11/26 - Store viewport coordinates so DOM hit testing stays correct under zoom/pan.
            const drag = {
                pointerId: event.pointerId,
                startX: event.clientX,
                startY: event.clientY,
                currentX: event.clientX,
                currentY: event.clientY,
                moved: false,
                rightButton,
                mode: this._boxSelectModeFromEvent(event),
                overlay,
                moveListener: null,
                upListener: null,
                // Alan 8/28/26 - Pointer cancellation must share the drag's idempotent cleanup path.
                cancelListener: null,
                keyListener: null
            };
            // Alan 5/11/26 - Store the active drag so movement, release, and Esc can coordinate.
            this.boxSelectState.drag = drag;
            // Alan 5/12/26 - Color the rectangle according to add/remove/toggle mode before first paint.
            this._styleBoxSelectOverlay(drag);
            // Alan 5/11/26 - Update the overlay immediately so slow drags feel responsive.
            this._positionBoxSelectOverlay(drag);
            // Alan 5/11/26 - Track movement on window so the pointer can leave the SVG during drag.
            drag.moveListener = (moveEvent) => this._updateBoxSelectDrag(moveEvent);
            // Alan 5/11/26 - Finish on pointerup anywhere in the viewport.
            drag.upListener = (upEvent) => this._finishBoxSelectDrag(upEvent);
            // Alan 8/28/26 - Abort a box selection when the browser cancels its touch pointer.
            drag.cancelListener = (cancelEvent) => {
                if (cancelEvent.pointerId === drag.pointerId) this._cancelBoxSelectDrag();
            };
            // Alan 5/11/26 - Let Escape cancel a rectangle before it changes selection.
            drag.keyListener = (keyEvent) => {
                // Alan 5/11/26 - Cancel only the active box-select drag on Escape.
                if (keyEvent.key === 'Escape') this._cancelBoxSelectDrag();
            };
            // Alan 5/11/26 - Register temporary drag listeners for the gesture lifetime only.
            window.addEventListener('pointermove', drag.moveListener, true);
            // Alan 5/11/26 - Register temporary pointerup listener for cleanup and selection.
            window.addEventListener('pointerup', drag.upListener, true);
            // Alan 8/28/26 - Listen for browser gesture cancellation for the lifetime of this drag only.
            window.addEventListener('pointercancel', drag.cancelListener, true);
            // Alan 5/11/26 - Register temporary Escape listener for keyboard cancellation.
            window.addEventListener('keydown', drag.keyListener, true);
            // Alan 5/11/26 - Capture the pointer when possible to keep drag updates steady.
            try { this.container.setPointerCapture(event.pointerId); } catch (_) { }
        }

        // Alan 5/11/26 - Update drag bounds and reveal the rectangle once the user moves far enough.
        _updateBoxSelectDrag(event) {
            // Alan 5/11/26 - Ignore movement if no box-select gesture is active.
            const drag = this.boxSelectState.drag;
            // Alan 5/11/26 - Ignore unrelated pointer streams.
            if (!drag || event.pointerId !== drag.pointerId) return;
            // Alan 5/11/26 - Stop D3 pan/zoom while resizing the box.
            event.preventDefault();
            // Alan 5/11/26 - Stop downstream handlers while resizing the box.
            event.stopPropagation();
            // Alan 5/11/26 - Track the latest viewport pointer position.
            drag.currentX = event.clientX;
            // Alan 5/11/26 - Track the latest viewport pointer position.
            drag.currentY = event.clientY;
            // Alan 5/12/26 - Preserve remove/toggle once seen so pointerup cannot downgrade the gesture to add.
            drag.mode = this._mergeBoxSelectMode(drag.mode, this._boxSelectModeFromEvent(event));
            // Alan 5/12/26 - Recolor the rectangle if the user presses Alt/Ctrl during the drag.
            this._styleBoxSelectOverlay(drag);
            // Alan 5/11/26 - Treat tiny pointer drift as a click, not a selection rectangle.
            drag.moved = drag.moved || Math.hypot(drag.currentX - drag.startX, drag.currentY - drag.startY) >= 5;
            // Alan 5/11/26 - Keep the visual rectangle synced with the pointer.
            this._positionBoxSelectOverlay(drag);
        }

        // Alan 5/11/26 - Finalize a box-select drag and apply membership changes.
        _finishBoxSelectDrag(event) {
            // Alan 5/11/26 - Ignore pointerup if no box-select gesture is active.
            const drag = this.boxSelectState.drag;
            // Alan 5/11/26 - Ignore unrelated pointer streams.
            if (!drag || event.pointerId !== drag.pointerId) return;
            // Alan 5/11/26 - Stop the release from triggering phylotree pan or browser context behavior.
            event.preventDefault();
            // Alan 5/11/26 - Stop downstream handlers on selection release.
            event.stopPropagation();
            // Alan 5/11/26 - Use the release coordinates for the final rectangle.
            drag.currentX = event.clientX;
            // Alan 5/11/26 - Use the release coordinates for the final rectangle.
            drag.currentY = event.clientY;
            // Alan 5/12/26 - Merge final modifiers without losing an earlier Alt/Ctrl/Cmd drag mode.
            drag.mode = this._mergeBoxSelectMode(drag.mode, this._boxSelectModeFromEvent(event));
            // Alan 5/11/26 - Compute before cleanup because cleanup removes the overlay state.
            const rect = this._boxSelectViewportRect(drag);
            // Alan 5/11/26 - Record whether the gesture was large enough to select nodes.
            const shouldSelect = drag.moved && rect.width >= 3 && rect.height >= 3;
            // Alan 5/11/26 - Suppress the upcoming browser context menu after any background right-drag gesture.
            if (drag.rightButton) this.boxSelectState.suppressContextMenuUntil = Date.now() + 500;
            // Alan 5/11/26 - Remove overlay and temporary listeners before applying selection.
            this._cancelBoxSelectDrag();
            // Alan 5/11/26 - Avoid changing selection on accidental taps or tiny drags.
            if (!shouldSelect) {
                // Alan 5/12/26 - Clear modifier memory after tiny right-drags so Alt cannot stick.
                this._resetBoxSelectModifierMemory();
                // Alan 5/12/26 - Finish without changing selection for accidental tiny drags.
                return;
            }
            // Alan 5/11/26 - Apply the rectangle to visible leaf sequences only.
            const result = this._applyBoxSelection(rect, drag.mode);
            // Alan 5/12/26 - Clear modifier memory after every completed gesture so plain right-drag keeps adding.
            this._resetBoxSelectModifierMemory();
            // Alan 5/11/26 - Notify the controller for optional status feedback.
            if (this.callbacks.onBoxSelect) this.callbacks.onBoxSelect(result);
        }

        // Alan 5/11/26 - Cancel active drag visuals and temporary listeners without changing selection.
        _cancelBoxSelectDrag() {
            // Alan 5/11/26 - Read the active drag once so cleanup can be idempotent.
            const drag = this.boxSelectState.drag;
            // Alan 5/11/26 - Clear active state even if no drag existed.
            this.boxSelectState.drag = null;
            // Alan 5/11/26 - Nothing else to remove when there is no active drag.
            if (!drag) return;
            // Alan 5/11/26 - Remove the visual rectangle from the tree container.
            if (drag.overlay?.parentNode) drag.overlay.parentNode.removeChild(drag.overlay);
            // Alan 5/11/26 - Remove the temporary pointermove listener.
            if (drag.moveListener) window.removeEventListener('pointermove', drag.moveListener, true);
            // Alan 5/11/26 - Remove the temporary pointerup listener.
            if (drag.upListener) window.removeEventListener('pointerup', drag.upListener, true);
            // Alan 8/28/26 - Remove the temporary cancel listener with the rest of the drag listeners.
            if (drag.cancelListener) window.removeEventListener('pointercancel', drag.cancelListener, true);
            // Alan 5/11/26 - Remove the temporary Escape listener.
            if (drag.keyListener) window.removeEventListener('keydown', drag.keyListener, true);
            // Alan 5/11/26 - Release pointer capture if the browser accepted it.
            try { this.container.releasePointerCapture(drag.pointerId); } catch (_) { }
        }

        // Alan 5/11/26 - Build the translucent rectangle that follows the box-select drag.
        _createBoxSelectOverlay() {
            // Alan 5/11/26 - Use HTML overlay styling so it stays readable above any SVG theme.
            const overlay = document.createElement('div');
            // Alan 5/11/26 - Keep the overlay non-interactive so pointer events stay with the drag.
            overlay.style.pointerEvents = 'none';
            // Alan 5/11/26 - Position the overlay relative to the tree container.
            overlay.style.position = 'absolute';
            // Alan 5/11/26 - Place the selection box above the SVG.
            overlay.style.zIndex = '20';
            // Alan 5/11/26 - Use the journal gold selection color for consistency.
            overlay.style.border = '1px solid rgba(201,169,98,.95)';
            // Alan 5/11/26 - Use a faint fill so selected area is visible without hiding labels.
            overlay.style.background = 'rgba(201,169,98,.16)';
            // Alan 5/11/26 - Add a subtle inset to make the box visible on light and dark backgrounds.
            overlay.style.boxShadow = 'inset 0 0 0 1px rgba(255,255,255,.18)';
            // Alan 5/11/26 - Hide until movement passes the drag threshold.
            overlay.style.display = 'none';
            // Alan 5/11/26 - Append to the container so the overlay follows container scroll/position.
            this.container.appendChild(overlay);
            // Alan 5/11/26 - Return the overlay so drag state can update and remove it.
            return overlay;
        }

        // Alan 5/12/26 - Color box-select rectangles so delete mode is clearly distinct from add mode.
        _styleBoxSelectOverlay(drag) {
            // Alan 5/12/26 - Skip styling if cleanup already removed the overlay.
            if (!drag?.overlay) return;
            // Alan 5/12/26 - Use red for Alt/remove mode so deletion gestures are visually explicit.
            const palette = drag.mode === 'remove'
                ? { border: 'rgba(220,38,38,.95)', background: 'rgba(220,38,38,.14)', inset: 'rgba(254,202,202,.35)' }
                : drag.mode === 'toggle'
                    ? { border: 'rgba(59,130,246,.95)', background: 'rgba(59,130,246,.14)', inset: 'rgba(191,219,254,.35)' }
                    : { border: 'rgba(201,169,98,.95)', background: 'rgba(201,169,98,.16)', inset: 'rgba(255,255,255,.18)' };
            // Alan 5/12/26 - Apply the mode-specific rectangle border.
            drag.overlay.style.border = `1px solid ${palette.border}`;
            // Alan 5/12/26 - Apply the mode-specific translucent fill.
            drag.overlay.style.background = palette.background;
            // Alan 5/12/26 - Apply a subtle inset that matches the current mode color.
            drag.overlay.style.boxShadow = `inset 0 0 0 1px ${palette.inset}`;
        }

        // Alan 5/11/26 - Position the visual rectangle inside the tree container.
        _positionBoxSelectOverlay(drag) {
            // Alan 5/11/26 - Bail if cleanup already removed the overlay.
            if (!drag?.overlay || !this.container) return;
            // Alan 5/11/26 - Keep tiny click drift invisible until it becomes a real drag.
            drag.overlay.style.display = drag.moved ? 'block' : 'none';
            // Alan 5/11/26 - Convert viewport coordinates to container-relative overlay coordinates.
            const containerRect = this.container.getBoundingClientRect();
            // Alan 5/11/26 - Normalize left/top regardless of drag direction.
            const left = Math.min(drag.startX, drag.currentX) - containerRect.left + this.container.scrollLeft;
            // Alan 5/11/26 - Normalize left/top regardless of drag direction.
            const top = Math.min(drag.startY, drag.currentY) - containerRect.top + this.container.scrollTop;
            // Alan 5/11/26 - Normalize width regardless of drag direction.
            const width = Math.abs(drag.currentX - drag.startX);
            // Alan 5/11/26 - Normalize height regardless of drag direction.
            const height = Math.abs(drag.currentY - drag.startY);
            // Alan 5/11/26 - Apply pixel geometry directly for smooth drag updates.
            drag.overlay.style.left = `${left}px`;
            // Alan 5/11/26 - Apply pixel geometry directly for smooth drag updates.
            drag.overlay.style.top = `${top}px`;
            // Alan 5/11/26 - Apply pixel geometry directly for smooth drag updates.
            drag.overlay.style.width = `${width}px`;
            // Alan 5/11/26 - Apply pixel geometry directly for smooth drag updates.
            drag.overlay.style.height = `${height}px`;
        }

        // Alan 5/11/26 - Convert drag state to a viewport rectangle for DOM hit testing.
        _boxSelectViewportRect(drag) {
            // Alan 5/11/26 - Normalize viewport bounds regardless of drag direction.
            const left = Math.min(drag.startX, drag.currentX);
            // Alan 5/11/26 - Normalize viewport bounds regardless of drag direction.
            const right = Math.max(drag.startX, drag.currentX);
            // Alan 5/11/26 - Normalize viewport bounds regardless of drag direction.
            const top = Math.min(drag.startY, drag.currentY);
            // Alan 5/11/26 - Normalize viewport bounds regardless of drag direction.
            const bottom = Math.max(drag.startY, drag.currentY);
            // Alan 5/11/26 - Return both edges and dimensions for selection thresholds.
            return { left, right, top, bottom, width: right - left, height: bottom - top };
        }

        // Alan 5/11/26 - Decide whether box-select adds, removes, or toggles selected sequences.
        _boxSelectModeFromEvent(event) {
            // Alan 5/12/26 - Read modifier memory once so right-button gestures can use recent keydown fallback.
            const modifiers = this.boxSelectState.modifiers || {};
            // Alan 8/16/26 - Box select is a left-button gesture now, so apply the recent-key fallback to any
            // box drag rather than only right-button ones. This helper is only ever called during a box gesture.
            // Alan 5/12/26 - Treat only a currently remembered recent Alt keydown as remove mode.
            const recentAlt = modifiers.alt && Date.now() - (modifiers.lastAltDownAt || 0) < 1500;
            // Alan 5/12/26 - Treat only currently remembered recent Ctrl/Cmd keydowns as toggle mode.
            const recentToggle = (modifiers.ctrl && Date.now() - (modifiers.lastCtrlDownAt || 0) < 1500) || (modifiers.meta && Date.now() - (modifiers.lastMetaDownAt || 0) < 1500);
            // Alan 5/11/26 - Alt/Option drag removes sequences from the active set.
            if (event.altKey || event.getModifierState?.('Alt') || event.getModifierState?.('AltGraph') || recentAlt) return 'remove';
            // Alan 5/11/26 - Ctrl/Cmd drag toggles sequence membership.
            if (event.ctrlKey || event.metaKey || event.getModifierState?.('Control') || event.getModifierState?.('Meta') || recentToggle) return 'toggle';
            // Alan 5/11/26 - Plain drag adds sequences to the active set.
            return 'add';
        }

        // Alan 8/16/26 - Clear remembered modifier keys after a box gesture so later left-drags select normally.
        _resetBoxSelectModifierMemory() {
            // Alan 5/12/26 - Clear remembered Alt state that browsers may fail to keyup after right-button drags.
            this.boxSelectState.modifiers.alt = false;
            // Alan 5/12/26 - Clear remembered Ctrl state for the same reason.
            this.boxSelectState.modifiers.ctrl = false;
            // Alan 5/12/26 - Clear remembered Meta state for the same reason.
            this.boxSelectState.modifiers.meta = false;
            // Alan 5/12/26 - Clear recent Alt timestamp so it cannot affect a later plain drag.
            this.boxSelectState.modifiers.lastAltDownAt = 0;
            // Alan 5/12/26 - Clear recent Ctrl timestamp so it cannot affect a later plain drag.
            this.boxSelectState.modifiers.lastCtrlDownAt = 0;
            // Alan 5/12/26 - Clear recent Meta timestamp so it cannot affect a later plain drag.
            this.boxSelectState.modifiers.lastMetaDownAt = 0;
        }

        // Alan 5/12/26 - Keep destructive modifier modes sticky for the life of one box-select drag.
        _mergeBoxSelectMode(currentMode, eventMode) {
            // Alan 5/12/26 - Remove has highest priority because Alt-drag should never become add on mouse release.
            if (currentMode === 'remove' || eventMode === 'remove') return 'remove';
            // Alan 5/12/26 - Toggle stays sticky unless Alt/remove appears later in the gesture.
            if (currentMode === 'toggle' || eventMode === 'toggle') return 'toggle';
            // Alan 5/12/26 - Fall back to normal add mode when no modifier was observed.
            return 'add';
        }

        // Alan 5/11/26 - Apply a viewport rectangle to visible terminal labels/sequences.
        _applyBoxSelection(rect, mode) {
            // Alan 5/11/26 - Collect visible leaf IDs whose rendered labels or markers intersect the box.
            const ids = this._leafIdsIntersectingViewportRect(rect);
            // Alan 8/16/26 - Alt/left-drag is a prune request; let the controller run the backend prune action.
            if (mode === 'remove') return { matched: ids.length, changed: ids.length, mode, ids };
            // Alan 5/11/26 - Track actual membership changes for status feedback.
            let changed = 0;
            // Alan 5/12/26 - Update temporary action selection according to the gesture mode.
            ids.forEach(id => { if (this._applyBoxSelectionToId(id, mode)) changed += 1; });
            // Alan 5/11/26 - Clear native phylotree selection flags when box gestures remove or toggle tips.
            if (mode === 'remove' || mode === 'toggle') this._clearNativeSelectionForIds(ids);
            // Alan 5/11/26 - Refresh action buttons and persist via the existing selection-change callback.
            this._updateStats();
            // Alan 5/11/26 - Repaint selected labels after the bulk update.
            this._updateNodeStylesOnly();
            // Alan 5/12/26 - Return useful counts and IDs for controller status messages and future actions.
            return { matched: ids.length, changed, mode, ids };
        }

        // Alan 5/11/26 - Update one sequence ID for a box-select gesture.
        _applyBoxSelectionToId(id, mode) {
            // Alan 5/11/26 - Guard against empty DOM IDs from unexpected nodes.
            if (!id) return false;
            // Alan 5/12/26 - Remove mode clears temporary action selection without editing color groups.
            if (mode === 'remove') {
                // Alan 5/12/26 - Delete from temporary current selection.
                const removedSelected = this.currentSelectionIds.delete(id);
                // Alan 5/11/26 - Also clear any transient Deselect mask for the same sequence.
                const removedHidden = this.hiddenSelectionIds.delete(id);
                // Alan 5/11/26 - Return whether membership changed for status counts.
                return removedSelected || removedHidden;
            }
            // Alan 5/11/26 - Toggle mode uses the same visible-selection semantics as single clicks.
            if (mode === 'toggle') {
                // Alan 5/11/26 - Toggle mode always changes visible membership for a valid ID.
                this._toggleVisibleSelection(id);
                // Alan 5/11/26 - Report the toggle as a change.
                return true;
            }
            // Alan 5/11/26 - Add mode should also reveal IDs hidden by the Deselect button.
            const wasVisible = this._isVisibleSelection(id);
            // Alan 5/11/26 - Remove transient Deselect masking before adding the ID.
            this.hiddenSelectionIds.delete(id);
            // Alan 5/12/26 - Add the ID to temporary action selection, not a color group.
            this.selectedIds.add(id);
            // Alan 5/11/26 - Report a change only when the sequence was not already visible.
            return !wasVisible;
        }

        // Alan 5/11/26 - Return visible leaf node IDs intersecting a viewport rectangle.
        _leafIdsIntersectingViewportRect(rect) {
            // Alan 5/11/26 - Locate the rendered SVG each time because phylotree redraws it.
            const svg = window.d3v7.select(this.container).select("svg");
            // Alan 5/11/26 - No rendered SVG means there is nothing to select.
            if (svg.empty()) return [];
            // Alan 5/11/26 - Preserve DOM order while avoiding duplicate IDs.
            const ids = [];
            // Alan 5/11/26 - Track duplicate IDs so repeated labels do not double-count.
            const seen = new Set();
            // Alan 5/11/26 - Use the viewer instance inside the D3 each callback.
            const self = this;
            // Alan 5/11/26 - Inspect only rendered tip groups, not internal nodes.
            svg.selectAll("g.node").each(function (d) {
                // Alan 5/11/26 - Skip internal nodes so box select targets sequences only.
                if (d?.children && d.children.length) return;
                // Alan 5/11/26 - Skip tips hidden by metric filters or phylotree display rules.
                if (d?.notshown) return;
                // Alan 5/11/26 - Skip DOM nodes with no rendered footprint.
                const bounds = this.getBoundingClientRect();
                // Alan 5/11/26 - Ignore invisible or collapsed groups.
                if (!bounds.width && !bounds.height) return;
                // Alan 5/11/26 - Use rectangle intersection in viewport coordinates.
                const intersects = bounds.right >= rect.left && bounds.left <= rect.right && bounds.bottom >= rect.top && bounds.top <= rect.bottom;
                // Alan 5/11/26 - Ignore labels outside the selection rectangle.
                if (!intersects) return;
                // Alan 5/11/26 - Convert the datum to the stable original sequence ID.
                const id = self._getNodeId(d);
                // Alan 5/11/26 - Add each ID once in DOM order.
                if (id && !seen.has(id)) {
                    // Alan 5/11/26 - Mark the ID seen before storing it.
                    seen.add(id);
                    // Alan 5/11/26 - Store the selectable leaf ID.
                    ids.push(id);
                }
            });
            // Alan 5/11/26 - Return the matching leaf IDs to the bulk selection operation.
            return ids;
        }

        // --- SELECTION STATE MANAGEMENT ---

        _getNodeId(node) {
            // Robust ID extraction that handles multiple data structures:
            // 1. Tree traversal nodes: node.data.name, node.data.__original_name
            // 2. D3 datums: node.name directly, or nested differently
            if (!node) return null;

            // Try nested data first (tree traversal structure)
            if (node.data) {
                if (node.data.__original_name) return node.data.__original_name;
                if (node.data.name) return node.data.name;
            }

            // Try direct properties (D3 datum structure)
            if (node.__original_name) return node.__original_name;
            if (node.name) return node.name;
            if (node.id) return node.id;

            return null;
        }

        // Alan 5/10/26 - Build the rendered node ID set so restored selections can drop pruned nodes.
        _getCurrentNodeIdSet() {
            const ids = new Set();
            if (!this.tree) return ids;
            this.tree.traverse_and_compute(n => {
                const id = this._getNodeId(n);
                if (id) ids.add(id);
            });
            return ids;
        }

        // Alan 5/10/26 - Remove selection IDs that no longer exist after prune or recompute reloads.
        _trimSelectionSetsToCurrentTree() {
            const currentIds = this._getCurrentNodeIdSet();
            if (currentIds.size === 0) return false;
            let changed = false;
            for (const memberSet of Object.values(this.selectionSets)) {
                if (!(memberSet instanceof Set)) continue;
                for (const id of Array.from(memberSet)) {
                    if (!currentIds.has(id)) {
                        memberSet.delete(id);
                        changed = true;
                    }
                }
            }
            // Alan 5/12/26 - Drop temporary action selections for nodes no longer present after pruning/reload.
            for (const id of Array.from(this.currentSelectionIds)) {
                if (!currentIds.has(id)) {
                    // Alan 5/12/26 - Remove stale temporary selection IDs after structural tree changes.
                    this.currentSelectionIds.delete(id);
                    // Alan 5/12/26 - Mark state changed when temporary selection was trimmed.
                    changed = true;
                }
            }
            // Alan 5/11/26 - Keep transient hidden selections limited to active IDs still present in the tree.
            for (const id of Array.from(this.hiddenSelectionIds)) {
                if (!currentIds.has(id) || !this.currentSelectionIds.has(id)) {
                    this.hiddenSelectionIds.delete(id);
                }
            }
            return changed;
        }

        /**
         * Clear temporary action selection while preserving persistent color groups.
         * Use after backend mutations when node references become stale.
         */
        clearSelection() {
            // Alan 5/12/26 - Clear only temporary action selection, not saved color-group membership.
            this.currentSelectionIds.clear();
            // Alan 5/12/26 - Clear transient Deselect state when current selection is removed.
            this.hiddenSelectionIds.clear();
            // Alan 8/24/26 - Selected clades are part of the same transient selection.
            this.selectedCladeIds.clear();
            this._invalidateCladeSelection();
            this._updateStats();
            this._updateNodeStylesOnly();
        }

        // Alan 5/12/26 - Remove only pruned tips from selection sets so unrelated color annotations survive pruning.
        removeIdsFromSelectionSets(ids) {
            // Alan 5/12/26 - Normalize the input once so callers can pass arrays safely.
            const removedIds = new Set(Array.isArray(ids) ? ids.filter(Boolean) : []);
            // Alan 5/12/26 - Nothing to remove when the prune action had no boxed names.
            if (removedIds.size === 0) return 0;
            // Alan 5/12/26 - Track membership removals for callers that want diagnostics.
            let removedCount = 0;
            // Alan 5/12/26 - Remove each pruned tip from every saved selection/color set.
            for (const memberSet of Object.values(this.selectionSets)) {
                // Alan 5/12/26 - Ignore malformed persisted set values defensively.
                if (!(memberSet instanceof Set)) continue;
                // Alan 5/12/26 - Delete every pruned ID from this set without touching other members.
                for (const id of removedIds) {
                    // Alan 5/12/26 - Count actual membership changes.
                    if (memberSet.delete(id)) removedCount += 1;
                }
            }
            // Alan 5/12/26 - Clear transient hidden-selection masks for pruned tips only.
            for (const id of removedIds) this.hiddenSelectionIds.delete(id);
            // Alan 5/12/26 - Clear temporary action selections for pruned tips only.
            for (const id of removedIds) this.currentSelectionIds.delete(id);
            // Alan 5/12/26 - Refresh labels so remaining set colors stay visible.
            // Alan 8/24/26 - Also repaints automatic highlights derived from this group.
            this._refreshPersistentColorVisuals();
            // Alan 5/12/26 - Refresh toolbar counts after pruning selection memberships.
            this._updateStats();
            // Alan 5/12/26 - Return how many saved set memberships were removed.
            return removedCount;
        }

        // Alan 5/12/26 - Apply the active color group to the current temporary selection.
        addCurrentSelectionToActiveColorGroup() {
            // Alan 5/12/26 - Resolve the active persistent color group defensively.
            const group = this.selectionSets[this.activeSelectionSet];
            // Alan 5/12/26 - No active group means no color can be applied.
            if (!(group instanceof Set)) return 0;
            // Alan 5/12/26 - Use visible temporary action selections as the color target.
            const ids = this._getVisibleSelectionIds();
            // Alan 5/12/26 - Remove selected tips from every other group so each tip has one color.
            this._removeIdsFromAllColorGroups(ids);
            // Alan 5/12/26 - Track how many selected tips receive this group color.
            let changed = 0;
            // Alan 5/12/26 - Add each currently selected node to the active color group.
            ids.forEach(id => {
                // Alan 5/12/26 - Add after clearing previous color ownership.
                group.add(id);
                // Alan 5/12/26 - Count selected tips colored by this action.
                changed += 1;
            });
            // Alan 5/12/26 - Repaint labels so applied color is visible immediately.
            // Alan 8/24/26 - Also repaints automatic highlights derived from this group.
            this._refreshPersistentColorVisuals();
            // Alan 5/12/26 - Keep action button counts synchronized.
            this._updateStats();
            // Alan 5/12/26 - Return new membership count for status text.
            return changed;
        }

        // Alan 5/12/26 - Clear current temporary selections from every color group.
        clearCurrentSelectionColorGroups() {
            // Alan 5/12/26 - Use visible temporary action selections as the clear-color target.
            const ids = this._getVisibleSelectionIds();
            // Alan 5/12/26 - Remove selected tips from all groups because colors are mutually exclusive.
            const changed = this._removeIdsFromAllColorGroups(ids);
            // Alan 5/12/26 - Repaint labels so cleared colors disappear immediately.
            // Alan 8/24/26 - Also repaints automatic highlights derived from this group.
            this._refreshPersistentColorVisuals();
            // Alan 5/12/26 - Keep action button counts synchronized.
            this._updateStats();
            // Alan 5/12/26 - Return removed membership count for status text.
            return changed;
        }

        // Alan 5/12/26 - Keep legacy callers working by treating active uncolor as clear-color.
        removeCurrentSelectionFromActiveColorGroup() {
            // Alan 5/12/26 - Delegate to the one-color-per-tip clear operation.
            return this.clearCurrentSelectionColorGroups();
        }

        selectionAction(action, filteredNodesPredicate = null) {
            if (!this.tree) return;

            const DEBUG_MODE = new URLSearchParams(window.location.search).has('debug');
            if (DEBUG_MODE) console.log('selectionAction called:', action, 'active set:', this.activeSelectionSet);

            // Alan 5/11/26 - Bulk selection actions intentionally replace local Deselect state.
            this.hiddenSelectionIds.clear();

            if (action === 'all') {
                let firstNode = true;
                this.tree.traverse_and_compute(n => {
                    const id = this._getNodeId(n);
                    if (DEBUG_MODE && firstNode) {
                        console.log('First traversal node:', n);
                        console.log('n.data:', n?.data);
                        console.log('n.name:', n?.name);
                        console.log('_getNodeId(n) returns:', id);
                        firstNode = false;
                    }
                    if (id) this.selectedIds.add(id);
                    // Alan 11/8/26 - getSelectedNodes() counts an internal node only through the
                    // clade registry; without this, Prune acted on fewer nodes than it showed.
                    if (id && n.children && n.children.length) this._syncCladeSelection(n, true);
                });
            } else if (action === 'none') {
                this.selectedIds.clear();
                // Alan 11/8/26 - Clear the clade registry with the ids it mirrors.
                this.selectedCladeIds.clear();
                this._invalidateCladeSelection();
            } else if (action === 'all-internal') {
                this.tree.traverse_and_compute(n => {
                    if (n.children && n.children.length) {
                        const id = this._getNodeId(n);
                        if (id) this.selectedIds.add(id);
                        // Alan 11/8/26 - Register the clade too (see 'all').
                        if (id) this._syncCladeSelection(n, true);
                    }
                });
            } else if (action === 'all-leaves') {
                this.tree.traverse_and_compute(n => {
                    if (!n.children || !n.children.length) {
                        const id = this._getNodeId(n);
                        if (id) this.selectedIds.add(id);
                    }
                });
            } else if (action === 'inverse') {
                // Alan 11/8/26 - Invert internal nodes by clade, not by id: an internal id is its
                // support label, shared by many clades ("100"), so toggling the id once per node
                // flipped it back and forth. A label stays selected while any clade carrying it
                // is selected; tips still toggle by name.
                const wasClade = new Set(this.selectedCladeIds);
                const internalIds = new Map();
                this.tree.traverse_and_compute(n => {
                    const id = this._getNodeId(n);
                    if (!id) return;
                    if (n.children && n.children.length) {
                        const cladeId = this._getCladeId(n);
                        const nowSelected = !(cladeId && wasClade.has(cladeId));
                        this._syncCladeSelection(n, nowSelected);
                        internalIds.set(id, internalIds.get(id) || nowSelected);
                        return;
                    }
                    if (this.selectedIds.has(id)) this.selectedIds.delete(id);
                    else this.selectedIds.add(id);
                });
                internalIds.forEach((selected, id) => {
                    if (selected) this.selectedIds.add(id);
                    else this.selectedIds.delete(id);
                });
            } else if (action === 'select-filtered') {
                const predicate = filteredNodesPredicate || ((n) => n.__search_match);
                this.tree.traverse_and_compute(n => {
                    if (predicate(n)) {
                        const id = this._getNodeId(n);
                        if (id) this.selectedIds.add(id);
                        // Alan 11/8/26 - Register a matched clade (see 'all').
                        if (id && n.children && n.children.length) this._syncCladeSelection(n, true);
                    }
                });
            }

            if (DEBUG_MODE) console.log('Selection count after action:', this.selectedIds.size);

            this._updateStats();
            this._updateNodeStylesOnly();
        }

        /**
         * Select the Most Recent Common Ancestor (MRCA) and all nodes connecting
         * the currently selected nodes via Max Parsimony logic.
         * 
         * Note: this.tree.maxParsimony exists but is for character state optimization,
         * not MRCA selection. We implement manual parent traversal instead.
         */
        selectMaxParsimony() {
            if (!this.tree) return;

            const selectedNodes = this.getSelectedNodes();
            if (selectedNodes.length === 0) return;
            if (selectedNodes.length === 1) {
                // Single node: just keep it selected
                return;
            }

            // Step 1: For each selected node, collect all ancestors (path to root)
            // Alan 11/1/26 - Collect the ancestor NODES, not their IDs. An internal node's ID is
            // its support label, so two unrelated "100" clades intersected as a common ancestor
            // and the deepest of them was picked as the MRCA.
            const getAncestorsSet = (node) => {
                const ancestors = new Set();
                let current = node;
                while (current) {
                    ancestors.add(current);
                    current = current.parent;
                }
                return ancestors;
            };

            // Step 2: Find common ancestors (intersection of all ancestor sets)
            let commonAncestors = null;
            for (const node of selectedNodes) {
                const ancestors = getAncestorsSet(node);
                if (commonAncestors === null) {
                    commonAncestors = ancestors;
                } else {
                    // Intersection
                    commonAncestors = new Set([...commonAncestors].filter(n => ancestors.has(n)));
                }
            }

            if (!commonAncestors || commonAncestors.size === 0) return;

            // Step 3: Find the MRCA (deepest common ancestor = closest to tips)
            // Alan 11/1/26 - The common ancestors form one chain to the root, so the first of them
            // met walking up from any selected node is the deepest one. Continuing up to the first
            // node with an ID keeps the old rule that only a labelled node can be selected.
            let mrca = selectedNodes[0];
            while (mrca && !commonAncestors.has(mrca)) mrca = mrca.parent;
            while (mrca && !this._getNodeId(mrca)) mrca = mrca.parent;

            if (!mrca) return;

            // Step 4: Select MRCA and all nodes on paths from MRCA to selected nodes
            const mrcaId = this._getNodeId(mrca);
            // Alan 5/11/26 - Nodes explicitly added by derived selection should be visible after Deselect.
            this.hiddenSelectionIds.delete(mrcaId);
            this.selectedIds.add(mrcaId);
            // Alan 11/1/26 - Register the MRCA as an exact clade so actions use it, not its label.
            this._syncCladeSelection(mrca, true);

            // For each selected node, walk up to MRCA and select the path
            for (const node of selectedNodes) {
                let current = node;
                while (current) {
                    const id = this._getNodeId(current);
                    if (id) {
                        // Alan 5/11/26 - Reveal path nodes that this action explicitly selects.
                        this.hiddenSelectionIds.delete(id);
                        this.selectedIds.add(id);
                        // Alan 11/1/26 - Path clades join the exact registry too, and the walk stops
                        // at the MRCA node itself rather than at the first node sharing its label.
                        this._syncCladeSelection(current, true);
                    }
                    if (current === mrca) break; // Stop at MRCA
                    current = current.parent;
                }
            }

            this._updateStats();
            this._updateNodeStylesOnly();
        }

        /**
         * Expand current selection to include all descendants (children/leaves)
         * of the currently selected nodes.
         */
        selectAllDescendants() {
            if (!this.tree) return;

            const selectedNodes = this.getSelectedNodes();
            if (selectedNodes.length === 0) return;

            // Recursive helper to add all descendants
            const addDescendants = (node) => {
                const id = this._getNodeId(node);
                if (id) {
                    // Alan 5/11/26 - Reveal descendants that this action explicitly selects.
                    this.hiddenSelectionIds.delete(id);
                    this.selectedIds.add(id);
                }
                // Alan 8/24/26 - Register internal descendants as selected clades too.
                this._syncCladeSelection(node, true);

                if (node.children && node.children.length) {
                    for (const child of node.children) {
                        addDescendants(child);
                    }
                }
            };

            // For each currently selected node, add all its descendants
            for (const node of selectedNodes) {
                addDescendants(node);
            }

            this._updateStats();
            this._updateNodeStylesOnly();
        }

        getSelectedNodes() {
            if (!this.tree) return [];
            const selected = [];
            // Alan 11/1/26 - An internal node's ID is its support label, so a label match alone
            // returned every clade sharing that value, and Prune / Select descendants acted on
            // all of them (job 5pzo has 45 clades labelled "0" and 16 labelled "100"; its four
            // refused prunes were dozens of internal IDs whose union was the whole tree).
            // Internal nodes now count only when that exact clade is in the stable clade
            // registry; tips still match by name exactly as before.
            const pickedClades = new Set(this.getSelectedCladeNodes());
            this.tree.traverse_and_compute(n => {
                const id = this._getNodeId(n);
                // Alan 5/11/26 - Backend actions should only use visible active selections after Deselect.
                if (!id || !this._isVisibleSelection(id)) return;
                if (n.children && n.children.length && !pickedClades.has(n)) return;
                selected.push(n);
            });
            return selected;
        }

        getSelectionCount() {
            // Alan 5/11/26 - Count only visible active selections that still exist in the rendered tree.
            // Alan 11/8/26 - Count the nodes an action will act on (getSelectedNodes), not distinct
            // ids: an internal id is its support label, so two selected clades labelled "100"
            // counted as one while Prune targeted both. The trim keeps the old side effect.
            this._trimSelectionSetsToCurrentTree();
            return this.getSelectedNodes().length;
        }

        // Alan 5/13/26 - Expose rendered, unpruned tip order so the Alignment Viewer can default to tree order.
        // Alan 1/2/27 - With the folded tips: folding is display only, and the alignment has them too.
        getVisibleTipOrder() {
            if (!this.tree) return [];
            const names = [];
            const seen = new Set();
            this.tree.traverse_and_compute(n => {
                if (n.children && n.children.length) return;
                if (n.notshown && !n.__foldedInto) return;
                const id = this._getNodeId(n);
                if (id && !seen.has(id)) {
                    seen.add(id);
                    names.push(id);
                }
            });
            return names;
        }

        /**
         * Alan 9/9/26 - The highlight colour behind each tip label, keyed by canonical tip id.
         *
         * Filled by the annotation renderer from the bands it actually painted, so hidden
         * layers, annotations the current rooting cannot resolve, and nesting order are all
         * already accounted for. The Alignment Viewer uses it to back the sequence names with
         * the same colour as their clade.
         */
        getTipHighlightStyles() {
            return this._tipHighlightStyles instanceof Map
                ? new Map(this._tipHighlightStyles) : new Map();
        }

        // Alan 12/31/26 - The tip Share centers its picture on: the one selected last, because
        // clicks add to the selection and an earlier pick is often still in it.
        getLastSelectedTipName() {
            const tips = new Set(this.getSelectedTipNames());
            return this._getVisibleSelectionIds().reverse().find(id => tips.has(id)) || null;
        }

        // Alan 5/13/26 - Expose visible selected tip names so the Alignment Viewer can default to selection.
        getSelectedTipNames() {
            const selected = this.getSelectedNodes();
            const names = [];
            const seen = new Set();
            for (const node of selected) {
                if (node.children && node.children.length) continue;
                if (node.notshown && !node.__foldedInto) continue;
                const id = this._getNodeId(node);
                if (id && !seen.has(id)) {
                    seen.add(id);
                    names.push(id);
                }
            }
            return names;
        }

        // ==================================================================
        // Alan 8/24/26 - CLADE COLLAPSE (viewer-only, never persisted)
        //
        // Collapsing folds a monophyletic group into a wedge. It is purely a
        // display state (phylotree's transient `node.collapsed`): every tip,
        // branch length and support value stays in the model, nothing is written
        // to tree_state.json, no tree-edit API is called, and the edited FASTA is
        // untouched. It is therefore NOT persisted across a page reload.
        // ==================================================================

        // Is this a collapsible clade? Leaves are not, and neither is a unary
        // pass-through node, whose descendant tip set -- and therefore stable ID --
        // is identical to its only child's.
        _isCollapsibleClade(node) {
            const children = node?.children || node?.data?.children || [];
            return Boolean(children && children.length >= 2);
        }

        // Stable ID for an internal node, or null for anything that is not a
        // collapsible clade.
        _getCladeId(node) {
            if (!this._isCollapsibleClade(node)) return null;
            const tipIds = this.getDescendantLeafIds(node);
            if (!tipIds.length) return null;
            return stableCladeIdFromTipNames(tipIds);
        }

        // Keep the clade registry in step with a selection change made against a
        // real node object. Called from every place that selects/deselects one.
        _syncCladeSelection(node, selected) {
            const cladeId = this._getCladeId(node);
            if (!cladeId) return;
            const before = this.selectedCladeIds.size;
            if (selected) this.selectedCladeIds.add(cladeId);
            else this.selectedCladeIds.delete(cladeId);
            if (this.selectedCladeIds.size !== before) this._invalidateCladeSelection();
        }

        // Called wherever the selected-clade set or the parsed tree changes.
        _invalidateCladeSelection() {
            this._cladeSelectionRevision = (this._cladeSelectionRevision || 0) + 1;
            this._cladeNodeCache = null;
        }

        // Resolve the registry back to live nodes in the CURRENT tree, dropping
        // IDs whose clade no longer exists (after a prune, say). The root is
        // excluded: collapsing it would blank the whole tree, and no bulk action
        // should ever be able to do that by accident.
        getSelectedCladeNodes() {
            if (!this.tree || this.selectedCladeIds.size === 0) return [];
            if (this._cladeNodeCache
                && this._cladeNodeCache.revision === this._cladeSelectionRevision) {
                return this._cladeNodeCache.nodes;
            }
            const wanted = new Set(this.selectedCladeIds);
            const found = new Map();
            this.tree.traverse_and_compute((node) => {
                if (node.parent === undefined || node.parent === null) return;
                const cladeId = this._getCladeId(node);
                if (cladeId && wanted.has(cladeId) && !found.has(cladeId)) {
                    found.set(cladeId, node);
                }
            });
            const nodes = Array.from(found.values());
            // Cached by object identity, not by collapsed state: the callers below
            // re-read node.collapsed on every call, so a collapse never needs to
            // invalidate this.
            this._cladeNodeCache = { revision: this._cladeSelectionRevision, nodes };
            return nodes;
        }

        // Reduce a set of clades to the MAXIMAL non-overlapping ones: a clade with
        // a selected ancestor in the same set is dropped. Selecting a clade and one
        // of its descendants and asking to collapse both means one visible collapse,
        // not two, and the descendant would vanish under the ancestor's wedge anyway.
        _maximalClades(nodes) {
            const members = new Set(nodes);
            const hasSelectedAncestor = (node) => {
                let cursor = node.parent;
                while (cursor) {
                    if (members.has(cursor)) return true;
                    cursor = cursor.parent;
                }
                return false;
            };
            return nodes.filter((node) => !hasSelectedAncestor(node));
        }

        // What a bulk collapse would fold: maximal selected clades not already
        // collapsed. Deliberately deterministic and order-preserving.
        getBulkCollapseTargets() {
            const selected = this.getSelectedCladeNodes();
            if (selected.length === 0) return [];
            return this._maximalClades(selected).filter((node) => !node.collapsed);
        }

        // What a bulk expand would unfold: every selected clade that is collapsed,
        // WITHOUT the maximal-clade reduction. Expanding is idempotent and cannot
        // hide anything, and reducing here would strand a nested collapsed clade
        // permanently behind its expanded ancestor.
        getBulkExpandTargets() {
            return this.getSelectedCladeNodes().filter((node) => Boolean(node.collapsed));
        }

        // Count of clades a bulk action currently has to work with, for menu labels.
        getSelectedCladeCount() {
            return this.getSelectedCladeNodes().length;
        }

        // Repaint after a collapse change. phylotree's own menu item only calls
        // update(), which leaves Dikarya's support labels, event handlers and
        // selection colors describing the pre-collapse SVG.
        _refreshAfterCollapse() {
            const display = this.tree?.display;
            if (!display || typeof display.update !== 'function') {
                this._draw();
                return;
            }
            display.update();
            this._addSupportLabels();
            this._attachEventHandlers();
            this._updateNodeStylesOnly();
            this._applyTextSizingFromZoom();
            this._scheduleAnnotationRedraw();
        }

        // Record the one-slot undo entry and tell the controller a collapse happened.
        // `collapsed` is the direction the action moved in, so the controller can word
        // its message without parsing the undo label.
        _recordCollapseUndo(entries, label, collapsed) {
            if (!entries.length) return;
            this._collapseUndo = { entries, label };
            if (typeof this.callbacks.onCollapseChange === 'function') {
                this.callbacks.onCollapseChange({ label, count: entries.length, collapsed });
            }
        }

        // Apply one collapsed state to a list of clades in a single repaint.
        // Returns the number of clades actually changed.
        _setCladesCollapsed(nodes, collapsed, label) {
            const display = this.tree?.display;
            if (!display || typeof display.toggleCollapse !== 'function') return 0;
            const changed = nodes.filter((node) => Boolean(node.collapsed) !== collapsed);
            if (changed.length === 0) return 0;
            this._bulkCollapseInProgress = true;
            try {
                changed.forEach((node) => display.toggleCollapse(node));
            } finally {
                this._bulkCollapseInProgress = false;
            }
            this._refreshAfterCollapse();
            this._recordCollapseUndo(
                changed.map((node) => ({ node, collapsed: !collapsed })),
                label || `${collapsed ? 'collapse' : 'expand'} of ${changed.length} clade${changed.length === 1 ? '' : 's'}`,
                collapsed
            );
            return changed.length;
        }

        // Collapse the current bulk target set. Returns how many clades folded.
        collapseSelectedClades() {
            const targets = this.getBulkCollapseTargets();
            const count = targets.length;
            return this._setCladesCollapsed(
                targets, true,
                `collapse of ${count} clade${count === 1 ? '' : 's'}`
            );
        }

        // Expand every selected clade that is currently collapsed.
        expandSelectedClades() {
            const targets = this.getBulkExpandTargets();
            const count = targets.length;
            return this._setCladesCollapsed(
                targets, false,
                `expand of ${count} clade${count === 1 ? '' : 's'}`
            );
        }

        // Is a collapse/expand available to undo?
        hasCollapseUndo() {
            return Boolean(this._collapseUndo && this._collapseUndo.entries.length);
        }

        // Label for the pending collapse undo, e.g. "collapse of 4 clades".
        getCollapseUndoLabel() {
            return this._collapseUndo ? this._collapseUndo.label : null;
        }

        // Restore the collapse state captured before the last collapse/expand and
        // consume the entry. Returns the label of what was undone, or null.
        undoLastCollapseChange() {
            if (!this.hasCollapseUndo()) return null;
            const { entries, label } = this._collapseUndo;
            this._collapseUndo = null;
            const display = this.tree?.display;
            if (!display || typeof display.toggleCollapse !== 'function') return null;
            this._bulkCollapseInProgress = true;
            try {
                entries.forEach(({ node, collapsed }) => {
                    if (Boolean(node.collapsed) !== Boolean(collapsed)) display.toggleCollapse(node);
                });
            } finally {
                this._bulkCollapseInProgress = false;
            }
            this._refreshAfterCollapse();
            return label;
        }

        // Forget the pending collapse undo (the tree it referred to is gone).
        clearCollapseUndo() {
            this._collapseUndo = null;
        }

        // Watch phylotree's own collapse item so a single "Collapse Clade" from the
        // context menu is undoable too. The event carries the node and its NEW
        // state, so the previous state is simply its negation.
        _hookNativeCollapseEvents() {
            const display = this.tree?.display;
            if (!display || typeof display.on !== 'function') return;
            if (this._nativeCollapseHandler) display.off?.('collapsed', this._nativeCollapseHandler);
            this._nativeCollapseHandler = (node, collapsed) => {
                if (this._bulkCollapseInProgress) return;
                this._recordCollapseUndo(
                    [{ node, collapsed: !collapsed }],
                    collapsed ? 'collapse of 1 clade' : 'expand of 1 clade',
                    collapsed
                );
                // toggleCollapse() emits BEFORE phylotree's own menu handler calls
                // update(), so refreshing inline would rebuild support labels and
                // event handlers against the pre-collapse SVG and then have them
                // wiped by that update. Deferring one turn puts this last.
                if (this._nativeCollapseRefreshTimer) clearTimeout(this._nativeCollapseRefreshTimer);
                this._nativeCollapseRefreshTimer = setTimeout(() => {
                    this._nativeCollapseRefreshTimer = null;
                    this._refreshAfterCollapse();
                }, 0);
            };
            display.on('collapsed', this._nativeCollapseHandler);
        }

        // --- SELECTION SET MANAGEMENT (CRUD) ---

        /**
         * Create a new named selection set.
         * @param {string} name - Name for the new set
         * @returns {boolean} - True if created, false if name already exists or invalid
         */
        createSelectionSet(name, color = null) {
            if (!name || typeof name !== 'string') return false;
            const trimmed = name.trim();
            if (!trimmed || this.selectionSets[trimmed]) return false;

            // Alan 5/12/26 - Create the persistent color group membership bucket.
            this.selectionSets[trimmed] = new Set();
            // Alan 5/12/26 - Store the user-chosen group color or a suggested fallback.
            this.selectionSetColors[trimmed] = this._normalizeColor(color, this.suggestSelectionSetColor());
            return true;
        }

        /**
         * Delete a named selection set.
         * @param {string} name - Name of set to delete
         * @returns {boolean} - True if deleted, false if protected ('Default') or doesn't exist
         */
        deleteSelectionSet(name) {
            if (name === 'Default') return false; // Protected
            if (!this.selectionSets[name]) return false;

            delete this.selectionSets[name];
            // Alan 5/12/26 - Remove deleted group color metadata with the group.
            delete this.selectionSetColors[name];

            // If we deleted the active set, switch back to Default
            if (this.activeSelectionSet === name) {
                this.activeSelectionSet = 'Default';
            }

            // Alan 5/12/26 - Deleting a color group should preserve temporary action selection.
            // Alan 8/24/26 - Also repaints automatic highlights derived from this group.
            this._refreshPersistentColorVisuals();
            this._updateStats();
            return true;
        }

        /**
         * Set the active selection set (for editing).
         * @param {string} name - Name of set to activate
         * @returns {boolean} - True if activated, false if set doesn't exist
         */
        setActiveSelectionSet(name) {
            if (!this.selectionSets[name]) return false;
            this.activeSelectionSet = name;
            // Alan 5/12/26 - Switching color groups should not clear temporary action selection.
            // Alan 5/12/26 - Repaint immediately because active set membership now controls color priority.
            // Alan 8/24/26 - Also repaints automatic highlights derived from this group.
            this._refreshPersistentColorVisuals();
            this._updateStats();
            return true;
        }

        /**
         * Get array of all selection set names.
         * @returns {string[]}
         */
        getSelectionSetNames() {
            return Object.keys(this.selectionSets);
        }

        /**
         * Get the color assigned to a selection set.
         * @param {string} name - Set name
         * @returns {string|null} - CSS color or null if set doesn't exist
         */
        getSelectionSetColor(name) {
            // Alan 5/12/26 - Ensure old saved groups have color metadata before returning.
            this._ensureSelectionSetColors();
            // Alan 5/12/26 - Return user-selected color metadata when available.
            if (this.selectionSetColors[name]) return this.selectionSetColors[name];
            const names = Object.keys(this.selectionSets);
            const index = names.indexOf(name);
            if (index < 0) return null;
            return this._selectionColors[index % this._selectionColors.length];
        }

        // Alan 5/12/26 - Update a persistent color group's user-selected color.
        setSelectionSetColor(name, color) {
            // Alan 5/12/26 - Reject color changes for missing groups.
            if (!this.selectionSets[name]) return false;
            // Alan 5/12/26 - Normalize before storing so inline styles stay safe.
            this.selectionSetColors[name] = this._normalizeColor(color, this.getSelectionSetColor(name) || '#1f77b4');
            // Alan 5/12/26 - Repaint labels immediately after a color edit.
            // Alan 8/24/26 - Also repaints automatic highlights derived from this group.
            this._refreshPersistentColorVisuals();
            // Alan 5/12/26 - Report a successful color edit.
            return true;
        }

        // Alan 5/12/26 - Suggest the next palette color for newly created groups.
        suggestSelectionSetColor() {
            // Alan 5/12/26 - Use group count to rotate through the existing palette.
            const index = Object.keys(this.selectionSets).length % this._selectionColors.length;
            // Alan 5/12/26 - Return a normalized palette color for native color inputs.
            return this._normalizeColor(this._selectionColors[index], '#1f77b4');
        }

        /**
         * Get the currently active selection set name.
         * @returns {string}
         */
        getActiveSelectionSet() {
            return this.activeSelectionSet;
        }

        // Alan 5/8/26 - Serialize/restore selection sets for persistence across page reloads.
        getSelectionSetsData() {
            const sets = {};
            for (const [name, memberSet] of Object.entries(this.selectionSets)) {
                sets[name] = Array.from(memberSet);
            }
            // Alan 5/12/26 - Ensure color metadata exists before serializing color groups.
            this._ensureSelectionSetColors();
            // Alan 5/12/26 - Persist colors additively while keeping the old sets/active payload shape.
            return { sets, active: this.activeSelectionSet, colors: { ...this.selectionSetColors } };
        }

        restoreSelectionSets(data) {
            if (!data || !data.sets) return;
            for (const name of Object.keys(this.selectionSets)) {
                if (name !== 'Default') delete this.selectionSets[name];
            }
            this.selectionSets['Default'].clear();
            // Alan 5/12/26 - Reset color metadata before restoring saved colors.
            this.selectionSetColors = { 'Default': '#1f77b4' };
            for (const [name, ids] of Object.entries(data.sets)) {
                if (name === 'Default') {
                    this.selectionSets['Default'] = new Set(ids);
                } else {
                    this.selectionSets[name] = new Set(ids);
                }
            }
            if (data.active && this.selectionSets[data.active]) {
                this.activeSelectionSet = data.active;
            }
            // Alan 5/12/26 - Restore user-selected colors when newer tree states include them.
            if (data.colors && typeof data.colors === 'object') {
                // Alan 5/12/26 - Copy only colors for groups that still exist.
                Object.entries(data.colors).forEach(([name, color]) => {
                    // Alan 5/12/26 - Ignore color metadata for missing groups.
                    if (!this.selectionSets[name]) return;
                    // Alan 5/12/26 - Normalize restored colors before using them in SVG styles.
                    this.selectionSetColors[name] = this._normalizeColor(color, this.selectionSetColors[name]);
                });
            }
            // Alan 5/12/26 - Backfill colors for old jobs and remove stale color metadata.
            this._ensureSelectionSetColors();
            // Alan 5/12/26 - Normalize old multi-group data to one persistent color per tip.
            this._enforceSingleColorMembership();
            // Alan 5/11/26 - Restored selection sets should not inherit a prior local Deselect state.
            this.hiddenSelectionIds.clear();
            // Alan 5/10/26 - Do not restore saved selections for nodes removed by pruning.
            this._trimSelectionSetsToCurrentTree();
            // Alan 8/24/26 - Restored groups change automatic highlight colours too.
            this._refreshPersistentColorVisuals();
            this._updateStats();
        }

        /**
         * Clear only the temporary action selection, not persistent color groups.
         */
        clearActiveSelection() {
            // Alan 5/12/26 - selectedIds getter now references temporary action selection.
            this.selectedIds.clear();
            // Alan 5/12/26 - Clear transient hidden IDs when temporary selection is emptied.
            this.hiddenSelectionIds.clear();
            this._updateStats();
            this._updateNodeStylesOnly();
        }

        // ==================================================================
        // Alan 8/15/26 - LAYERED CLADE ANNOTATIONS
        //
        // Persisted state carries only canonical leaf IDs and style; every
        // coordinate below is derived from the live SVG on each redraw, so
        // rotation, spacing, pruning and rerooting need no coordinate fixups.
        // ==================================================================

        // Alan 8/15/26 - Replace the whole annotation configuration and repaint.
        setCladeAnnotations(layers, annotations) {
            this.annotationLayers = Array.isArray(layers) ? layers : [];
            this.cladeAnnotations = Array.isArray(annotations) ? annotations : [];
            this._renderCladeAnnotations();
            this._applySupportFading();
            // Alan 12/3/26 - Refit now, as settleLayoutNow() does on load: an annotation added
            // with N (job d9a0) sits right of labels already fitted to the pane, so without a
            // refit it was drawn past the pane's edge until the next reload. Synchronous, so the
            // tree narrows in the same frame the annotation appears.
            if (this._fitCheckTimer) {
                clearTimeout(this._fitCheckTimer);
                this._fitCheckTimer = null;
            }
            if (this._runFitCheck()) {
                this._renderCladeAnnotations();
                this._applySupportFading();
            }
        }

        // Alan 8/15/26 - Give the controller the current configuration for saving.
        getCladeAnnotations() {
            return { layers: this.annotationLayers, annotations: this.cladeAnnotations };
        }

        // Alan 8/15/26 - Report which annotations still describe exactly one clade in the
        // current topology, so the manager can flag the rest without deleting them.
        getCladeAnnotationValidity() {
            return this.annotationValidity;
        }

        // Alan 8/15/26 - Collect the canonical leaf IDs beneath any rendered node. Used by the
        // context menu and by "Annotate selected clade"; never returns rendered positions.
        getDescendantLeafIds(node) {
            const ids = [];
            const seen = new Set();
            const visit = (current) => {
                if (!current) return;
                const children = current.children || current.data?.children || [];
                if (!children || children.length === 0) {
                    const id = this._getNodeId(current);
                    if (id && !seen.has(id)) {
                        seen.add(id);
                        ids.push(id);
                    }
                    return;
                }
                children.forEach(visit);
            };
            visit(node);
            return ids;
        }

        /**
         * Alan 8/26/26 - Resolve canonical leaf IDs to the labels currently ON SCREEN.
         * The annotation editor uses these to suggest a default label, and a tip the user has
         * renamed should contribute the name they gave it, not the original FASTA header.
         * IDs with no matching tip (a pruned member of a stale annotation) are skipped.
         */
        getDisplayLabelsForLeafIds(ids) {
            const wanted = new Set(Array.isArray(ids) ? ids.filter(Boolean) : []);
            if (!wanted.size || !Array.isArray(this.allNodes)) return [];
            const labels = [];
            this.allNodes.forEach((node) => {
                const children = node.children || node.data?.children || [];
                if (children && children.length) return;
                const id = this._getNodeId(node);
                if (!id || !wanted.has(id)) return;
                const label = node.data?.name || node.name || id;
                if (label) labels.push(String(label));
            });
            return labels;
        }

        /**
         * Alan 10/5/26 - The type-specimen tips among canonical leaf IDs, as
         * {label, info} pairs (label is the on-screen name, info the type record).
         * The annotation editor prefers a type's name when suggesting a clade label.
         */
        getTypeSpecimensForLeafIds(ids) {
            const wanted = new Set(Array.isArray(ids) ? ids.filter(Boolean) : []);
            if (!wanted.size || !Array.isArray(this.allNodes)) return [];
            const types = [];
            this.allNodes.forEach((node) => {
                const children = node.children || node.data?.children || [];
                if (children && children.length) return;
                const info = node.__typeSpecimen;
                if (!info) return;
                const id = this._getNodeId(node);
                if (!id || !wanted.has(id)) return;
                types.push({ label: String(node.data?.name || node.name || id), info });
            });
            return types;
        }

        // Alan 8/17/26 - Compare annotations by canonical descendant membership rather than
        // display order, so rotation and renaming cannot turn Edit into an accidental Add.
        _annotationMembershipKey(ids) {
            return Array.from(new Set(Array.isArray(ids) ? ids.filter(Boolean) : []))
                .sort().join('\u0000');
        }

        // Alan 8/17/26 - Reuse exact membership lookup for both branch context menus and the
        // selected-clade workflow.
        getAnnotationsForMemberIds(memberIds) {
            const key = this._annotationMembershipKey(memberIds);
            if (!key) return [];
            return this.cladeAnnotations.filter((annotation) =>
                annotation && this._annotationMembershipKey(annotation.member_tip_ids) === key
            );
        }

        // Alan 8/17/26 - Distinguish a clade from an annotatable incoming branch. The root
        // is a valid whole-tree clade but deliberately returns false here.
        hasIncomingBranchForMemberIds(memberIds) {
            const key = this._annotationMembershipKey(memberIds);
            if (!key) return false;
            // Alan 8/17/26 - Reject different-sized candidates via the cached leaf count before
            // walking descendants; whole-tree membership now performs no subtree traversals.
            const memberCount = new Set(memberIds.filter(Boolean)).size;
            return this.allNodes.some((node) => node?.parent
                && node.__leafCount === memberCount
                && this._annotationMembershipKey(this.getDescendantLeafIds(node)) === key);
        }

        // Alan 8/17/26 - Resolve a clicked node to the annotations already attached to its
        // exact descendant set. The root has no context-menu annotation action.
        getAnnotationsForNode(node) {
            if (!node?.parent) return [];
            return this.getAnnotationsForMemberIds(this.getDescendantLeafIds(node));
        }

        // Alan 8/21/26 - Count the selected TIPS only, so internal-node selections do not
        // change what the annotation menu offers.
        getSelectedLeafCount() {
            return this.getSelectedNodes().filter((node) => {
                const children = node?.children || node?.data?.children || [];
                return !children || children.length === 0;
            }).length;
        }

        /**
         * Alan 8/21/26 - Resolve which tips a context-menu annotation should cover.
         *
         * Normally that is the clicked branch's descendants. The exception is right-clicking
         * a TIP that belongs to a multi-tip selection: the
         * user has already said what group they mean, so annotate that group rather than the
         * single tip under the cursor. Requiring the clicked tip to be inside the selection
         * keeps a click on an unrelated branch acting on that branch, and restricting this to
         * tips keeps a click on an inner branch meaning that inner branch.
         */
        getAnnotationTargetLeafIds(node) {
            return this._selectionAnnotationLeafIds(node) || this.getDescendantLeafIds(node);
        }

        // Alan 8/21/26 - The selected clade when it should stand in for the clicked tip, else null.
        _selectionAnnotationLeafIds(node) {
            const children = node?.children || [];
            if (children.length || this.getSelectedLeafCount() < 2) return null;
            const id = this._getNodeId(node);
            if (!id) return null;
            const selectedClade = this.getSelectedAnnotationLeafIds();
            if (!selectedClade || selectedClade.length < 2) return null;
            return selectedClade.includes(id) ? selectedClade : null;
        }

        // Alan 8/21/26 - True when the context menu will annotate the selection, not the click.
        _isSelectionAnnotationTarget(node) {
            return Boolean(this._selectionAnnotationLeafIds(node));
        }

        getSelectedAnnotationLeafIds() {
            return Array.from(new Set(this.getSelectedNodes()
                .filter(node => !(node?.children || node?.data?.children || []).length)
                .map(node => this._getNodeId(node)).filter(Boolean)));
        }

        // Cover precisely the requested tips with maximal complete clades. Separate
        // clades receive the same label without enclosing unselected neighbours.
        getAnnotationMemberGroups(memberIds) {
            const wanted = new Set(memberIds);
            const polytomy = this._zeroLengthPolytomyForMemberIds(memberIds);
            if (polytomy) {
                const order = this.getVisibleTipOrder();
                const indices = order.map((id, index) => wanted.has(id) ? index : -1)
                    .filter(index => index >= 0);
                if (indices.length === wanted.size
                    && indices[indices.length - 1] - indices[0] + 1 === wanted.size) {
                    return [memberIds.slice()];
                }
            }
            const candidates = this.allNodes.map(node => ({
                node, ids: this.getDescendantLeafIds(node)
            })).filter(({ ids }) => ids.length && ids.every(id => wanted.has(id)))
                .sort((a, b) => b.ids.length - a.ids.length);
            const covered = new Set();
            const groups = [];
            for (const { ids } of candidates) {
                if (ids.some(id => covered.has(id))) continue;
                groups.push(ids);
                ids.forEach(id => covered.add(id));
            }
            return groups;
        }

        /**
         * Alan 8/21/26 - Pick the annotation type the editor should open with.
         * A group of tips gets the right-hand bracket; a lone tip gets branch text. Reading
         * this off the RESOLVED membership is what makes a multi-tip selection default to
         * Clade line instead of stacking a single-tip label over the branch labels.
         */
        getDefaultAnnotationType(node, memberIds = null) {
            const children = node?.children || [];
            if (children.length) return 'clade_line';
            const ids = memberIds || this.getAnnotationTargetLeafIds(node);
            return ids.length > 1 ? 'clade_line' : 'branch_text';
        }

        /**
         * Alan 8/15/26 - Resolve the current selection into a clade.
         * Returns the descendant leaf IDs when the selected leaves are exactly the
         * descendants of one node, otherwise null. Refusing the inexact case is what
         * stops a bracket from being drawn across unrelated intervening tips.
         */
        getSelectedCladeLeafIds() {
            const selectedLeafIds = new Set(
                this.getSelectedNodes()
                    .filter((node) => {
                        const children = node?.children || node?.data?.children || [];
                        return !children || children.length === 0;
                    })
                    .map((node) => this._getNodeId(node))
                    .filter(Boolean)
            );
            if (selectedLeafIds.size === 0) return null;

            for (const node of this.allNodes) {
                const children = node.children || node.data?.children || [];
                if (!children || children.length === 0) continue;
                // __leafCount is precomputed by _cacheNodes, so the expensive descendant walk
                // only runs for the handful of nodes that could possibly match.
                if (node.__leafCount !== selectedLeafIds.size) continue;
                const ids = this.getDescendantLeafIds(node);
                if (ids.length === selectedLeafIds.size && ids.every((id) => selectedLeafIds.has(id))) {
                    return ids;
                }
            }
            // A FastTree soft polytomy is still one unresolved clade to the user even though
            // its Newick representation contains arbitrary near-zero binary edges. Honor the
            // selection only when it is the COMPLETE zero-length component and its tips have
            // been made adjacent, so unrelated partial/non-contiguous selections stay invalid.
            const polytomy = this._zeroLengthPolytomyForMemberIds(Array.from(selectedLeafIds));
            if (polytomy) {
                const visibleOrder = this.getVisibleTipOrder();
                const indices = visibleOrder
                    .map((id, index) => selectedLeafIds.has(id) ? index : -1)
                    .filter((index) => index >= 0);
                if (indices.length === selectedLeafIds.size
                    && indices[indices.length - 1] - indices[0] + 1 === indices.length) {
                    return visibleOrder.slice(indices[0], indices[indices.length - 1] + 1);
                }
            }
            // A single selected tip is its own (one-member) clade.
            if (selectedLeafIds.size === 1) return Array.from(selectedLeafIds);
            return null;
        }

        // Alan 8/15/26 - Replace the current selection with the given leaf IDs, so the
        // Annotation Manager can highlight an annotation's members using the existing
        // selection mechanism instead of introducing a second highlight system.
        selectLeafIds(ids) {
            const wanted = new Set(Array.isArray(ids) ? ids.filter(Boolean) : []);
            this.currentSelectionIds.clear();
            this.hiddenSelectionIds.clear();
            // Alan 8/24/26 - This REPLACES the selection with a leaf set, so no clade stays selected.
            this.selectedCladeIds.clear();
            this._invalidateCladeSelection();
            let matched = 0;
            for (const node of this.allNodes) {
                const id = this._getNodeId(node);
                if (id && wanted.has(id)) {
                    this.currentSelectionIds.add(id);
                    matched += 1;
                }
            }
            this._updateNodeStylesOnly();
            this._updateStats();
            return matched;
        }

        // Alan 8/15/26 - Coalesce layout/zoom bursts into one annotation repaint. Trees with no
        // annotations never touch the DOM here, so they carry no measurable cost.
        _scheduleAnnotationRedraw() {
            if (!this.cladeAnnotations.length && !this._annotationsDrawn) return;
            if (this.annotationRedrawTimer) clearTimeout(this.annotationRedrawTimer);
            this.annotationRedrawTimer = setTimeout(() => {
                this.annotationRedrawTimer = null;
                this._renderCladeAnnotations();
                this._applySupportFading();
                // Alan 10/20/26 - Annotations sit right of the labels, so they count in the fit.
                this._scheduleFitCheck();
            }, 60);
        }

        // Alan 8/15/26 - Resolve one style property through the annotation, then its layer,
        // then the shared default. Layer defaults are never copied into annotations, so a layer
        // edit restyles every annotation that has no override for that property.
        _resolveAnnotationStyle(annotation, layer, field) {
            return this._resolveAnnotationStyleEntry(annotation, layer, field).value;
        }

        // Alan 8/17/26 - Resolve a style property AND report whether the value was inherited
        // rather than chosen. Dark mode lightens untouched default ink, and that decision used
        // to be made by comparing the resolved colour with #1f2937 -- which also caught a user
        // who deliberately picked that exact colour and then saw dark mode change it. The
        // decision now follows inheritance: an annotation-level override is always honoured
        // verbatim, whatever its value.
        _resolveAnnotationStyleEntry(annotation, layer, field) {
            const defaults = window.DikaryaCladeAnnotations.DEFAULTS;
            const own = annotation ? annotation[field] : null;
            if (own !== null && own !== undefined && own !== '') {
                return { value: own, isDefault: false };
            }
            const inherited = layer ? layer['default_' + field] : null;
            if (inherited !== null && inherited !== undefined && inherited !== '') {
                // Alan 8/24/26 - A layer that stores this field at all has had it chosen: the
                // server leaves it absent otherwise. No value-as-sentinel, so a user who types
                // the shared default gets exactly that and not the automatic value.
                if (ANNOTATION_OPTIONAL_LAYER_STYLE_FIELDS.has(field)) {
                    return { value: inherited, isDefault: false };
                }
                // Every other layer field always stores a concrete value (the server fills the
                // shared default in when none was sent), so "the layer still carries the shared
                // default" is the closest thing to "untouched" that exists at layer level.
                return { value: inherited, isDefault: inherited === defaults[field] };
            }
            return { value: defaults[field], isDefault: true };
        }

        // Alan 8/17/26 - Split a stored label into the lines the SVG will actually draw. The
        // editor is a textarea and the validator preserves newlines, but a plain <text> node
        // collapses them, so multiline labels used to render as one run-on line.
        _annotationLabelLines(label) {
            const text = String(label === null || label === undefined ? '' : label);
            // Alan 8/17/26 - Normalize tabs and cap lines exactly as the server validator does.
            const lines = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n')
                .replace(/\t/g, '    ').split('\n');
            // Keep interior blank lines (they are deliberate spacing) but never let a
            // trailing newline add an empty row that shifts the block off-centre.
            while (lines.length > 1 && lines[lines.length - 1].trim() === '') lines.pop();
            return (lines.length ? lines : ['']).slice(0, 10);
        }

        // Alan 8/17/26 - Read old missing/short-lived type values lazily without rewriting state.
        _annotationType(annotation) {
            const type = annotation?.annotation_type;
            if (type === 'branch_text') return 'branch_text';
            if (type === 'branch_bubble' || type === 'bubble') return 'branch_bubble';
            // Alan 8/24/26 - Highlights are a clade annotation, so they keep the clade lane,
            // the bracket and the label, and add a band behind the clade.
            if (type === 'clade_highlight') return 'clade_highlight';
            return 'clade_line';
        }

        // ==================================================================
        // Alan 8/24/26 - AUTOMATIC HIGHLIGHT COLOURS
        //
        // A clade highlight that the user has not styled does not fall back to one shared
        // colour. It resolves, in order, to:
        //   1. the persistent colour group its tips already belong to, softened for use as a
        //      large translucent area;
        //   2. a palette colour chosen so successive highlights differ from one another.
        //
        // Everything here is a pure function of the saved annotations plus the existing
        // selection-set state, so the same tree always produces the same colours, and the
        // editor preview can show exactly what the figure will draw before anything is saved.
        // ==================================================================

        _hexToRgb(hex) {
            const value = typeof hex === 'string' ? hex.trim() : '';
            if (!/^#[0-9a-fA-F]{6}$/.test(value)) return null;
            return {
                r: parseInt(value.slice(1, 3), 16),
                g: parseInt(value.slice(3, 5), 16),
                b: parseInt(value.slice(5, 7), 16)
            };
        }

        _rgbToHex(r, g, b) {
            const channel = (v) => Math.max(0, Math.min(255, Math.round(v)))
                .toString(16).padStart(2, '0');
            return `#${channel(r)}${channel(g)}${channel(b)}`;
        }

        // Alan 8/24/26 - Standard sRGB <-> HSL, kept local so softening a group colour needs
        // no colour library and stays byte-for-byte reproducible across browsers.
        _hexToHsl(hex) {
            const rgb = this._hexToRgb(hex);
            if (!rgb) return null;
            const r = rgb.r / 255, g = rgb.g / 255, b = rgb.b / 255;
            const max = Math.max(r, g, b), min = Math.min(r, g, b);
            const l = (max + min) / 2;
            const d = max - min;
            if (d === 0) return { h: 0, s: 0, l };
            const s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
            let h;
            if (max === r) h = ((g - b) / d + (g < b ? 6 : 0)) / 6;
            else if (max === g) h = ((b - r) / d + 2) / 6;
            else h = ((r - g) / d + 4) / 6;
            return { h, s, l };
        }

        _hslToHex(h, s, l) {
            if (s === 0) return this._rgbToHex(l * 255, l * 255, l * 255);
            const q = l < 0.5 ? l * (1 + s) : l + s - l * s;
            const p = 2 * l - q;
            const toChannel = (t) => {
                let value = t;
                if (value < 0) value += 1;
                if (value > 1) value -= 1;
                if (value < 1 / 6) return p + (q - p) * 6 * value;
                if (value < 1 / 2) return q;
                if (value < 2 / 3) return p + (q - p) * (2 / 3 - value) * 6;
                return p;
            };
            return this._rgbToHex(
                toChannel(h + 1 / 3) * 255, toChannel(h) * 255, toChannel(h - 1 / 3) * 255
            );
        }

        /**
         * Alan 8/24/26 - Turn a group's line colour into a background of the same hue.
         *
         * The categorical colours the colour groups use are picked to be legible as thin
         * marks; spread over a whole clade at any useful opacity they read as neon. Keeping
         * the hue and capping saturation and lightness gives an area fill that is recognisably
         * "the blue group" without shouting. Deterministic, so the same group always softens
         * to the same fill.
         */
        _softenHighlightColor(hex) {
            const hsl = this._hexToHsl(hex);
            if (!hsl) return null;
            return this._hslToHex(hsl.h, Math.min(hsl.s, 0.5), 0.45);
        }

        /**
         * Alan 8/26/26 - The colour a group mark or tip label is actually PAINTED with.
         *
         * Hue and saturation are kept, so a tip still reads as "the blue group"; only lightness
         * is floored, and only in dark mode. Light mode is untouched.
         *
         * Deliberately NOT folded into getSelectionSetColor(): that value is the user's stored
         * choice and has to keep flowing unchanged to the swatches, the group editor and
         * _persistentGroupColorForTips(), which derives clade-highlight fills from it. Lifting
         * it there would make saved state and highlight fills drift with the theme.
         *
         * Resolved here and written inline by the caller, never as a CSS override, for the same
         * reason the highlight styles are: the export path clones the live SVG without the
         * page stylesheet, so a themed CSS rule would make the exported figure differ from the
         * one on screen.
         */
        _displayColorForTheme(hex) {
            if (!hex || !this._isDarkTheme()) return hex;
            const hsl = this._hexToHsl(hex);
            if (!hsl) return hex;
            if (hsl.l >= DARK_LABEL_MIN_LIGHTNESS) return hex;
            return this._hslToHex(hsl.h, hsl.s, DARK_LABEL_MIN_LIGHTNESS);
        }

        /**
         * Alan 8/24/26 - Which persistent colour group owns this tip, or null.
         *
         * Split out of _getNodeDisplayColor so the highlight and the tip label agree about
         * group membership by construction. Deliberately stops before that method's search-match
         * and sequence-of-interest colours: those are transient view state, not a statement that
         * these taxa are a group, and a highlight derived from them would change colour when the
         * user typed in the search box.
         */
        _persistentGroupNameForTip(id) {
            if (!id || !this.selectionSets) return null;
            const setNames = Object.keys(this.selectionSets);
            // The active group wins, so adding a tip to a group visibly recolours it.
            if (setNames.includes(this.activeSelectionSet)
                && this.selectionSets[this.activeSelectionSet]?.has(id)) {
                return this.activeSelectionSet;
            }
            for (const name of setNames) {
                if (name === this.activeSelectionSet) continue;
                if (this.selectionSets[name]?.has(id)) return name;
            }
            return null;
        }

        /**
         * Alan 8/24/26 - The shared group colour for a whole clade, or null.
         *
         * Requires EVERY member to be in the same group. A clade of 18 blue tips and 5 orange
         * ones has no single group colour, and averaging them would invent a muddy brown that
         * corresponds to nothing in the figure, so mixed membership falls through to the
         * palette instead.
         */
        _persistentGroupColorForTips(memberIds) {
            const ids = Array.isArray(memberIds) ? memberIds.filter(Boolean) : [];
            if (!ids.length) return null;
            let groupName = null;
            for (const id of ids) {
                const name = this._persistentGroupNameForTip(id);
                if (!name) return null;
                if (groupName === null) groupName = name;
                else if (groupName !== name) return null;
            }
            const color = groupName ? this.getSelectionSetColor(groupName) : null;
            return color ? this._softenHighlightColor(color) : null;
        }

        /**
         * Alan 8/24/26 - Is this highlight's colour chosen, or worked out from the tree?
         *
         * An annotation-level colour is always a choice. Otherwise the stored mode decides,
         * annotation first and then layer. When neither carries a mode -- state saved before
         * the field existed -- fall back to the old rule that a layer still holding the shared
         * default gold was never styled, so those keep behaving exactly as they did.
         */
        _resolveHighlightColorIntent(annotation, layer) {
            const defaults = window.DikaryaCladeAnnotations.DEFAULTS;
            const own = annotation ? annotation.highlight_color : null;
            if (own !== null && own !== undefined && own !== '') {
                return { mode: 'fixed', color: own };
            }
            const layerColor = layer ? layer.default_highlight_color : null;
            const fixedColor = (layerColor !== null && layerColor !== undefined && layerColor !== '')
                ? layerColor : defaults.highlight_color;

            const ownMode = annotation ? annotation.highlight_color_mode : null;
            if (ownMode === 'fixed') return { mode: 'fixed', color: fixedColor };
            if (ownMode === 'auto') return { mode: 'auto', color: null };

            const layerMode = layer ? layer.default_highlight_color_mode : null;
            if (layerMode === 'fixed') return { mode: 'fixed', color: fixedColor };
            if (layerMode === 'auto') return { mode: 'auto', color: null };

            // No mode stored anywhere: the legacy reading of the colour value.
            return (layerColor === null || layerColor === undefined || layerColor === ''
                || layerColor === defaults.highlight_color)
                ? { mode: 'auto', color: null }
                : { mode: 'fixed', color: layerColor };
        }

        _highlightColorIsAutomatic(annotation, layer) {
            return this._resolveHighlightColorIntent(annotation, layer).mode === 'auto';
        }

        /**
         * Alan 8/24/26 - Are two candidate band colours close enough to read as the same wash?
         *
         * Spread over a clade at 0.2 opacity, two colours 10 degrees of hue apart are simply
         * one colour with a wobble -- which is what a softened group blue (#397dac) and the
         * first palette blue (#3b6fb6) were. Compares hue first, but only calls it a clash when
         * lightness and saturation are also close, so a deliberately pale and a deliberately
         * deep version of one hue still read as two regions. Near-greys have no usable hue and
         * are compared on lightness alone.
         */
        _highlightColorsAreTooClose(a, b) {
            const x = this._hexToHsl(a);
            const y = this._hexToHsl(b);
            if (!x || !y) return false;
            const dl = Math.abs(x.l - y.l);
            const ds = Math.abs(x.s - y.s);
            if (x.s < 0.12 || y.s < 0.12) return dl < 0.15 && ds < 0.2;
            let dh = Math.abs(x.h - y.h);
            if (dh > 0.5) dh = 1 - dh;
            // 0.055 of the hue circle is about 20 degrees.
            return dh < 0.055 && dl < 0.25 && ds < 0.4;
        }

        /**
         * Alan 8/24/26 - Work out the fill for every clade highlight in one pass.
         *
         * Two passes, because a colour that is already decided must be visible to a colour
         * that is still being chosen:
         *
         *   Pass 1 places everything whose colour is already settled -- a colour the user
         *   fixed, a colour derived from the clade's persistent colour group, and a palette
         *   slot that was stored when the annotation was first saved. These are never changed.
         *
         *   Pass 2 chooses palette colours for the rest, avoiding any colour that would read
         *   as the same wash as a neighbouring band, whichever pass placed it. Fixed and
         *   derived colours therefore take part in clash avoidance without consuming a palette
         *   slot -- the palette exists for clades with no colour of their own.
         *
         * Every clade_highlight is walked, including ones the current rooting cannot resolve
         * and ones on hidden layers, so neither a reroot nor a hidden layer can renumber the
         * colours of anything else.
         *
         * @param {Map} positions   canonical leaf id -> {index}, for the adjacency rule. Optional.
         * @param {Object} pending  an unsaved annotation being previewed, appended at the end.
         * @returns {{colors: Map, slots: Map}} id -> hex, and id -> palette index for the
         *          highlights that were given one in pass 2.
         */
        _automaticHighlightAssignments(positions = null, pending = null) {
            const layerById = new Map();
            for (const layer of this.annotationLayers || []) {
                if (layer && layer.id) layerById.set(layer.id, layer);
            }

            const entries = [];
            for (const annotation of this.cladeAnnotations || []) {
                if (!annotation || !annotation.id) continue;
                if (this._annotationType(annotation) !== 'clade_highlight') continue;
                const layer = layerById.get(annotation.layer_id) || null;
                const intent = this._resolveHighlightColorIntent(annotation, layer);
                entries.push({
                    id: annotation.id,
                    members: annotation.member_tip_ids || [],
                    intent,
                    slot: Number.isInteger(annotation.automatic_highlight_slot)
                        ? annotation.automatic_highlight_slot : null
                });
            }
            if (pending && (pending.id || pending.annotation?.id)) {
                // Alan 8/24/26 - A draft may arrive either as the bare (id, members, slot)
                // triple the swatch asks with, or as the whole annotation object the editor is
                // about to save. When the object is given, its OWN colour intent, membership
                // and slot are used, because those -- not the pre-edit ones still sitting in
                // this.cladeAnnotations -- are what the save will write.
                const draftAnnotation = pending.annotation || null;
                const draftLayer = draftAnnotation
                    ? (pending.layer || layerById.get(draftAnnotation.layer_id) || null)
                    : null;
                const draftId = pending.id || draftAnnotation.id;
                const draftMembers = pending.memberIds
                    || (draftAnnotation && draftAnnotation.member_tip_ids) || [];
                const draftSlot = Number.isInteger(pending.slot)
                    ? pending.slot
                    : (draftAnnotation
                        && Number.isInteger(draftAnnotation.automatic_highlight_slot)
                        ? draftAnnotation.automatic_highlight_slot : null);
                const draft = {
                    id: draftId,
                    members: draftMembers,
                    intent: draftAnnotation
                        ? this._resolveHighlightColorIntent(draftAnnotation, draftLayer)
                        : { mode: 'auto', color: null },
                    // A slot the editor is reserving is one the annotation does not hold yet,
                    // so forcing the palette path also means ignoring any stored slot; that is
                    // what lets the editor ask for the slot a clade would get even while it
                    // derives a group colour.
                    slot: pending.forcePalette ? null : draftSlot,
                    forcePalette: !!pending.forcePalette
                };
                // Alan 8/24/26 - In edit mode the pending id names an annotation that is
                // already saved. The edited membership and colour intent are what the user is
                // looking at, so they REPLACE the saved entry instead of being discarded --
                // dropping them made the preview resolve against the pre-edit annotation and
                // show a colour the save would not produce.
                const index = entries.findIndex((entry) => entry.id === draftId);
                if (index >= 0) entries[index] = draft;
                else entries.push(draft);
            }

            const span = (members) => {
                if (!positions) return null;
                let min = Infinity;
                let max = -Infinity;
                for (const member of members) {
                    const entry = positions.get(member);
                    if (!entry) continue;
                    if (entry.index < min) min = entry.index;
                    if (entry.index > max) max = entry.index;
                }
                return min === Infinity ? null : { min, max };
            };
            // Touching counts as adjacent, so two clades stacked one directly above the other
            // do not come out the same colour.
            const touches = (a, b) => !!a && !!b && a.min <= b.max + 1 && b.min <= a.max + 1;

            const colors = new Map();
            const slots = new Map();
            const placed = [];
            const useCount = HIGHLIGHT_PALETTE.map(() => 0);
            const deferred = [];

            for (const entry of entries) {
                entry.span = span(entry.members);
                if (entry.intent.mode === 'fixed') {
                    // Never altered, but still blocks a neighbour from picking its twin.
                    placed.push({ color: entry.intent.color, span: entry.span });
                    continue;
                }
                const group = entry.forcePalette
                    ? null : this._persistentGroupColorForTips(entry.members);
                if (group) {
                    colors.set(entry.id, group);
                    placed.push({ color: group, span: entry.span });
                    continue;
                }
                if (entry.slot !== null) {
                    const index = ((entry.slot % HIGHLIGHT_PALETTE.length)
                        + HIGHLIGHT_PALETTE.length) % HIGHLIGHT_PALETTE.length;
                    const color = HIGHLIGHT_PALETTE[index];
                    colors.set(entry.id, color);
                    slots.set(entry.id, entry.slot);
                    useCount[index] += 1;
                    placed.push({ color, span: entry.span });
                    continue;
                }
                deferred.push(entry);
            }

            for (const entry of deferred) {
                const neighbourColors = placed
                    .filter((other) => touches(entry.span, other.span))
                    .map((other) => other.color);
                const order = HIGHLIGHT_PALETTE
                    .map((_, index) => index)
                    .sort((a, b) => (useCount[a] - useCount[b]) || (a - b));
                let chosen = order.find((index) => !neighbourColors.some(
                    (color) => this._highlightColorsAreTooClose(HIGHLIGHT_PALETTE[index], color)
                ));
                // Every colour clashes with something next door: take the least-used one, so
                // the outcome is still deterministic rather than arbitrary.
                if (chosen === undefined) chosen = order[0];
                useCount[chosen] += 1;
                colors.set(entry.id, HIGHLIGHT_PALETTE[chosen]);
                slots.set(entry.id, chosen);
                placed.push({ color: HIGHLIGHT_PALETTE[chosen], span: entry.span });
            }

            return { colors, slots };
        }

        /**
         * Alan 8/24/26 - The colour one highlight would receive with nothing chosen for it.
         *
         * Used by the renderer and by the editor's live preview, so what the user sees before
         * saving is what gets drawn. `annotationId` may name an annotation that does not exist
         * yet; it is then assigned last, which is where saving will put it.
         */
        resolveAutomaticHighlightColor(annotationId, memberIds, slot = null, draft = null) {
            const { colors } = this._automaticHighlightAssignments(
                this._lastAnnotationPositions || null,
                { id: annotationId, memberIds, slot,
                  annotation: draft?.annotation || null, layer: draft?.layer || null }
            );
            return colors.get(annotationId) || HIGHLIGHT_PALETTE[0];
        }

        /**
         * Alan 8/24/26 - The colour a DRAFT highlight would be painted with, resolved from the
         * draft itself rather than from whatever is currently saved under the same id.
         *
         * The editor mutates a copy: while "Fixed red" is being switched to "Automatic", the
         * saved annotation still says fixed. Feeding the saved object into the assignment made
         * the preview and the swatch show a colour the save would not produce, because a fixed
         * entry takes no palette slot and a draft that is now automatic needs one. The draft
         * carries its own id, membership, layer, colour, mode and stored slot, so it can stand
         * in for the future saved state exactly -- and it REPLACES the saved entry rather than
         * being appended, so the annotation is never counted twice.
         */
        resolveDraftHighlightColor(annotation, layer = null) {
            if (!annotation || !annotation.id) return HIGHLIGHT_PALETTE[0];
            const { colors } = this._automaticHighlightAssignments(
                this._lastAnnotationPositions || null, { annotation, layer }
            );
            return colors.get(annotation.id) || HIGHLIGHT_PALETTE[0];
        }

        /**
         * Alan 8/24/26 - The palette slot a new automatic highlight should be saved with.
         *
         * Stored on the annotation so its colour survives other annotations being deleted or
         * added. Deliberately computed as if the clade had no colour group: a clade that is in
         * one today takes its fill from the group, but if it later leaves the group the stored
         * slot is what stops it jumping to whatever colour is free at that moment.
         */
        reserveAutomaticHighlightSlot(annotationId, memberIds) {
            const { slots } = this._automaticHighlightAssignments(
                this._lastAnnotationPositions || null,
                { id: annotationId, memberIds, forcePalette: true }
            );
            const slot = slots.get(annotationId);
            // Alan 8/24/26 - No slot means "nothing was reserved", which must NOT collapse to
            // 0: 0 is a real palette slot, and a stored slot beats the clash-avoidance pass, so
            // returning it here used to pin the highlight to the first palette blue forever --
            // even directly beside another blue band. Null lets the renderer choose each time.
            return Number.isInteger(slot) ? slot : null;
        }

        // Alan 8/24/26 - True when the page is in dark mode. Guarded: the annotation code also
        // runs under Node in the regression harness, which has no documentElement.
        _isDarkTheme() {
            try {
                return !!document.documentElement?.classList?.contains('dark');
            } catch (_) {
                return false;
            }
        }

        /**
         * Alan 8/24/26 - The colour and opacity a highlight is actually drawn with.
         *
         * Both are resolved here and written inline by the caller. Nothing about a highlight's
         * appearance may live in a stylesheet: the export path clones the live SVG without the
         * page's CSS, so a themed CSS override would silently make the exported figure differ
         * from the one the user was looking at.
         */
        _effectiveHighlightStyle(item, assignments = null) {
            const style = item.style || {};
            const intent = this._resolveHighlightColorIntent(item.annotation, item.layer);
            const color = intent.mode === 'fixed'
                ? intent.color
                : ((assignments && assignments.get(item.annotation?.id))
                    // Alan 8/24/26 - No precomputed assignment means this is a one-off
                    // resolution -- the editor preview. Resolve it from the item's OWN
                    // annotation and layer, which in the editor is the unsaved draft.
                    || this.resolveDraftHighlightColor(item.annotation, item.layer));
            // An opacity the user picked is theirs in both themes; only the automatic one
            // adapts, because a wash tuned for white is invisible on black.
            const opacity = style.highlight_opacity_is_default
                ? (this._isDarkTheme() ? AUTO_HIGHLIGHT_OPACITY.dark : AUTO_HIGHLIGHT_OPACITY.light)
                : style.highlight_opacity;
            return { color, opacity };
        }

        // Alan 8/24/26 - Automatic highlight opacity depends on the theme, and the theme can be
        // toggled while a tree is on screen, so repaint when the class changes. One observer per
        // viewer; harmless where there is no DOM to observe.
        // Alan 8/26/26 - Group mark/label colours are theme-dependent too now
        // (_displayColorForTheme), and they are written inline, so a toggle has to restyle the
        // nodes as well or the labels keep the previous theme's colours until an unrelated
        // redraw. Guarded on this.tree the same way the other out-of-band callers are.
        _watchThemeChanges() {
            if (this._themeObserver || typeof MutationObserver !== 'function') return;
            try {
                const root = document.documentElement;
                if (!root) return;
                this._themeObserver = new MutationObserver(() => {
                    if (this.tree && typeof this._updateNodeStylesOnly === 'function') {
                        this._updateNodeStylesOnly();
                    }
                    this._scheduleAnnotationRedraw();
                });
                this._themeObserver.observe(root, {
                    attributes: true, attributeFilter: ['class']
                });
            } catch (_) { /* no DOM to watch; inline styles are still correct as drawn */ }
        }

        // Alan 8/24/26 - True for the types that annotate a clade as a whole rather than one
        // incoming branch. These are the ones that occupy a right-hand lane and that remain
        // valid on the root, which has no incoming branch to hang a label on.
        _isCladeAnnotationType(type) {
            return type === 'clade_line' || type === 'clade_highlight';
        }

        // Alan 8/15/26 - Measure rendered label width with a throwaway <text> in the live SVG,
        // cached by text+font so long lists of annotations do not re-measure every redraw.
        _measureAnnotationText(svgNode, text, style) {
            const key = `${style.font_family}|${style.font_size}|${style.font_style}|${style.font_weight}|${text}`;
            const cached = this.annotationTextWidthCache.get(key);
            if (cached !== undefined) return cached;

            const probe = document.createElementNS('http://www.w3.org/2000/svg', 'text');
            probe.setAttribute('visibility', 'hidden');
            probe.style.fontFamily = annotationFontStack(style.font_family);
            probe.style.fontSize = `${style.font_size}px`;
            probe.style.fontStyle = style.font_style;
            probe.style.fontWeight = style.font_weight;
            probe.textContent = text;
            svgNode.appendChild(probe);
            let width = 0;
            try { width = probe.getComputedTextLength(); } catch (_) { width = text.length * style.font_size * 0.55; }
            svgNode.removeChild(probe);

            // Alan 10/5/26 - A hidden SVG (the editor preview before its dialog is shown, which
            // is always the case for the N hotkey) measures every string as 0. Caching that
            // gave the saved annotation a zero-width label and a right-click target covering
            // only its bracket, until a reload cleared the cache.
            if (width === 0 && text.trim()) return width;

            // Bound the cache so a user typing in the editor cannot grow it without limit.
            if (this.annotationTextWidthCache.size > 2000) this.annotationTextWidthCache.clear();
            this.annotationTextWidthCache.set(key, width);
            return width;
        }

        // Alan 8/17/26 - A multiline label is as wide as its WIDEST line, not as wide as the
        // whole string with newlines in it, so the lane reserves the right amount of space.
        _measureAnnotationLabel(svgNode, lines, style) {
            let width = 0;
            for (const line of lines) {
                width = Math.max(width, this._measureAnnotationText(svgNode, line, style));
            }
            return width;
        }

        /**
         * Alan 8/15/26 - One pass over the rendered leaves producing everything the
         * annotation layout needs: vertical position per canonical leaf ID, the tip order
         * used for contiguity/clade tests, the right edge of the drawn tip labels, and the
         * row pitch used to size single-tip ticks.
         */
        _buildAnnotationGeometry(svg) {
            const positions = new Map();
            const leaves = [];
            let labelRight = -Infinity;
            const self = this;

            svg.selectAll('g.node, g.internal-node').each(function (d) {
                if (!d) return;
                const children = d.children || d.data?.children || [];
                if (children && children.length) return;
                const x = (typeof d.screen_x === 'number') ? d.screen_x : d.y;
                const y = (typeof d.screen_y === 'number') ? d.screen_y : d.x;
                if (typeof x !== 'number' || typeof y !== 'number') return;
                const right = self._tipLabelRightEdge(this, x);
                if (Number.isFinite(right) && right > labelRight) labelRight = right;
                leaves.push({ node: d, y, right });
            });

            if (!leaves.length) return null;

            leaves.sort((a, b) => a.y - b.y);
            const tipOrder = [];
            // Alan 8/24/26 - The right edge of EACH row's own label, in tip order. A clade
            // annotation is placed from the labels of its own descendants, so one very long
            // name elsewhere in the tree cannot push a small local annotation across the page.
            const tipRights = [];
            leaves.forEach((leaf, index) => {
                const id = self._getNodeId(leaf.node);
                if (!id) return;
                // A duplicated canonical name cannot address one leaf; the server refuses
                // membership for it, so the first occurrence here is never load-bearing.
                if (!positions.has(id)) positions.set(id, { y: leaf.y, index: tipOrder.length });
                tipOrder.push(id);
                tipRights.push(Number.isFinite(leaf.right) ? leaf.right : null);
            });

            // Row pitch from the median gap, so uneven spacing does not produce silly ticks.
            const gaps = [];
            for (let i = 1; i < leaves.length; i += 1) gaps.push(leaves[i].y - leaves[i - 1].y);
            gaps.sort((a, b) => a - b);
            const rowPitch = gaps.length ? (gaps[Math.floor(gaps.length / 2)] || 10) : 10;

            // Alan 8/24/26 - Kept so the editor's live preview can work out which automatic
            // colour a not-yet-saved highlight will get, including the adjacency rule, without
            // re-measuring the DOM on every keystroke.
            this._lastAnnotationPositions = positions;

            return {
                positions,
                tipOrder,
                tipRights,
                labelRight: Number.isFinite(labelRight) ? labelRight : 0,
                rowPitch: Math.max(4, rowPitch)
            };
        }

        /**
         * Alan 8/24/26 - The right-hand edge of one leaf's VISIBLE tip label.
         *
         * Was the bounding box of the whole leaf <g>. That box is the union of everything the
         * group happens to contain, which is not only the label: phylotree puts the node bubble
         * in there, and it appends a branch-tracer <line> running all the way out to
         * right_most_leaf when tip alignment is on -- and never removes that line for a leaf
         * when alignment is switched back off. Any of those makes the measured edge far wider
         * than the text, and since this value is where the annotation lane starts, the result
         * was a large empty band between the tip labels and the bracket.
         *
         * Measuring the label element itself is exact whichever of those is responsible. The
         * text carries its own transform when tips are aligned, and getBBox() reports a child's
         * geometry before its own transform, so that translation is added back here. Falls back
         * to the old group measurement for anything without a rendered label.
         */
        _tipLabelRightEdge(groupElement, nodeX) {
            const measure = (element, offsetX) => {
                try {
                    const box = element.getBBox();
                    if (!box || !(box.width > 0)) return null;
                    return nodeX + offsetX + box.x + box.width;
                } catch (_) {
                    return null;
                }
            };

            let label = null;
            try {
                label = groupElement.querySelector('text.phylotree-node-text');
            } catch (_) { /* fall through to the group measurement */ }

            if (label) {
                let offsetX = 0;
                try {
                    // Rectangular layout only translates; radial rotation is out of scope for
                    // annotations, and consolidate() returns null when there is no transform.
                    const matrix = label.transform?.baseVal?.consolidate()?.matrix;
                    if (matrix && Number.isFinite(matrix.e)) offsetX = matrix.e;
                } catch (_) { /* untransformed label */ }
                const right = measure(label, offsetX);
                if (right !== null) return right;
            }

            const fallback = measure(groupElement, 0);
            // A leaf with no drawn label at all still occupies its own branch tip.
            return fallback !== null ? fallback : nodeX;
        }

        /**
         * Alan 8/15/26 - Index every node's descendant leaf block once per redraw.
         * In a rectangular layout a clade's leaves are exactly one contiguous run of the
         * tip order, so "does this member set form one clade?" becomes a set lookup on
         * "firstIndex:lastIndex" instead of a fresh traversal per annotation.
         */
        // Alan 8/17/26 - Build clade and incoming-branch topology indexes together.
        _buildAnnotationTopologyIndexes(positions) {
            const cladeBlocks = new Set();
            const branchNodes = new Map();
            // Alan 8/24/26 - Also keep the node ITSELF for every clade block, root included.
            // A clade highlight starts at its internal node's x coordinate, and the root has
            // no incoming branch, so branchNodes alone cannot supply it.
            const cladeNodes = new Map();
            const visit = (node) => {
                const children = node.children || [];
                if (!children.length) {
                    const id = this._getNodeId(node);
                    const entry = id ? positions.get(id) : null;
                    if (!entry) return null;
                    // Alan 8/17/26 - Index terminal clades while excluding only a root branch target.
                    const key = `${entry.index}:${entry.index}`;
                    cladeBlocks.add(key);
                    if (!cladeNodes.has(key)) cladeNodes.set(key, node);
                    if (node.parent) branchNodes.set(key, node);
                    return { min: entry.index, max: entry.index };
                }
                let min = Infinity;
                let max = -Infinity;
                for (const child of children) {
                    const span = visit(child);
                    if (!span) continue;
                    if (span.min < min) min = span.min;
                    if (span.max > max) max = span.max;
                }
                if (min === Infinity) return null;
                const key = `${min}:${max}`;
                // Alan 8/17/26 - Every node, including the root, is a valid clade block for
                // a publication bracket; only non-root nodes own an incoming branch.
                cladeBlocks.add(key);
                // Alan 8/24/26 - A knuckle (one child) repeats its child's descendant block.
                // Children are visited before this line, so the first writer for a key is
                // always the deepest node carrying it -- the one drawn closest to the clade it
                // labels. An unconditional set() here put the SHALLOWEST node back, which
                // started the band out at the top of the unary chain instead.
                if (!cladeNodes.has(key)) cladeNodes.set(key, node);
                if (node.parent) branchNodes.set(key, node);
                return { min, max };
            };
            for (const root of this.allNodes) {
                if (!root.parent) visit(root);
            }
            return { cladeBlocks, branchNodes, cladeNodes };
        }

        // Alan 8/17/26 - Retain the incoming-branch index helper for renderer compatibility.
        _buildCladeNodeIndex(positions) {
            return this._buildAnnotationTopologyIndexes(positions).branchNodes;
        }

        // Alan 8/17/26 - Retain the clade-block helper for DOM-free geometry callers.
        _buildCladeBlockIndex(positions) {
            return this._buildAnnotationTopologyIndexes(positions).cladeBlocks;
        }

        // Alan 8/15/26 - True when the sorted tip indices occupy one unbroken block of the
        // current tip order. Necessary for a clade but NOT sufficient: a rerooting can leave
        // a member set sitting together on screen while no node has exactly that descendant
        // set, so _resolveAnnotationsForRender also demands a matching clade block.
        _annotationIsContiguous(indices) {
            if (!indices.length) return false;
            return indices[indices.length - 1] - indices[0] + 1 === indices.length;
        }

        /**
         * Alan 8/15/26 - Decide, for every stored annotation, whether it still describes
         * exactly one clade and therefore may be drawn.
         *
         * Split out of _renderCladeAnnotations so the decision is testable without a DOM:
         * it takes the geometry it needs and returns plain data.
         *
         * An annotation that is no longer exactly one clade is reported as invalid and is
         * NOT returned for drawing. Previously a contiguous-but-not-a-clade set was still
         * drawn as one continuous (dashed) vertical bracket, which reads as a taxonomic
         * claim about taxa that no longer form that group. The Annotation Manager keeps
         * showing the warning, the state stays persisted, and rerooting back to a topology
         * where the set is a clade again makes it render again on the next redraw.
         */
        // Alan 8/17/26 - Accept a precomputed incoming-branch index for type-aware resolution.
        // Alan 8/24/26 - Accept the clade-node index too, so a highlight knows where its
        // internal node is drawn. Optional, so existing four-argument callers still work.
        _resolveAnnotationsForRender(positions, cladeBlocks, layerById, branchNodes = null,
                                     cladeNodes = null) {
            const validity = new Map();
            const resolved = [];
            // Alan 8/17/26 - Accept the precomputed branch index, with compatibility fallbacks.
            const incomingBranchNodes = branchNodes
                || (cladeBlocks instanceof Map
                    ? cladeBlocks
                    : this._buildCladeNodeIndex(positions));
            for (const annotation of this.cladeAnnotations) {
                if (!annotation || !annotation.id) continue;
                const layer = layerById.get(annotation.layer_id) || null;
                const members = Array.isArray(annotation.member_tip_ids) ? annotation.member_tip_ids : [];
                const seen = new Set();
                const indices = [];
                for (const member of members) {
                    const entry = positions.get(member);
                    if (!entry || seen.has(entry.index)) continue;
                    seen.add(entry.index);
                    indices.push(entry.index);
                }
                if (!indices.length) {
                    validity.set(annotation.id, { present: 0, valid: false });
                    continue;
                }
                indices.sort((a, b) => a - b);
                // Alan 8/17/26 - Branch text and bubbles additionally require a non-root target.
                const blockKey = `${indices[0]}:${indices[indices.length - 1]}`;
                const annotationType = this._annotationType(annotation);
                const isClade = this._annotationIsContiguous(indices)
                    && cladeBlocks.has(blockKey);
                const softPolytomy = this._annotationIsContiguous(indices)
                    ? this._zeroLengthPolytomyForMemberIds(members) : null;
                const hasIncomingBranch = incomingBranchNodes.has(blockKey);
                // Alan 8/24/26 - Clade lines and clade highlights need only be one clade;
                // the branch types additionally need a branch to sit on.
                const selectedGroup = annotation.membership_mode === 'selection'
                    && this._isCladeAnnotationType(annotationType);
                const valid = selectedGroup || (isClade || Boolean(softPolytomy))
                    && (this._isCladeAnnotationType(annotationType) || hasIncomingBranch);
                validity.set(annotation.id, { present: indices.length, valid });
                // Invalid annotations are kept in state and flagged in the manager, but they
                // are never drawn: any line beside the tips would imply a clade that the
                // current topology does not contain.
                if (!valid) continue;
                // Hidden layers keep their annotations but neither draw nor reserve width.
                if (!layer || layer.visible === false) continue;
                // Alan 8/17/26 - Carry the target node and save order into branch stacking.
                resolved.push({
                    annotation,
                    layer,
                    indices,
                    memberParts: selectedGroup ? this.getAnnotationMemberGroups(members)
                        .map(ids => {
                            const partIndices = ids.map(id => positions.get(id)?.index)
                                .filter(index => index !== undefined).sort((a, b) => a - b);
                            const key = `${partIndices[0]}:${partIndices[partIndices.length - 1]}`;
                            return { indices: partIndices, cladeNode: cladeNodes?.get(key)
                                || incomingBranchNodes.get(key) || null };
                        }).filter(part => part.indices.length) : null,
                    targetNode: incomingBranchNodes.get(blockKey) || null,
                    // Alan 8/24/26 - The node the highlight band starts at. Falls back to the
                    // incoming-branch target, which is the same node everywhere but the root.
                    cladeNode: (cladeNodes && cladeNodes.get(blockKey))
                        || incomingBranchNodes.get(blockKey)
                        || softPolytomy?.anchor || null,
                    savedIndex: this.cladeAnnotations.indexOf(annotation)
                });
            }
            return { validity, resolved };
        }

        /**
         * Alan 8/15/26 - Draw all visible annotations into a dedicated <g> inside phylotree's
         * own container group, so they share the tree's coordinate space and zoom/pan transform.
         */
        _renderCladeAnnotations() {
            // Alan 9/23/26 - Branches carrying a branch annotation are user-styled, so they are
            // exempt from the support fade; refilled below from the branch items actually drawn.
            this._annotatedBranchNodes = new Set();
            // Alan 9/9/26 - Rebuilt on every redraw so the Alignment Viewer's name backgrounds
            // can never outlive the bands they mirror (a deleted, hidden or no-longer-valid
            // highlight leaves nothing behind).
            this._tipHighlightStyles = new Map();
            const svg = window.d3v7.select(this.container).select('svg');
            if (svg.empty()) return;
            const svgNode = svg.node();

            // Annotations belong to phylotree's own container group: it holds the node
            // groups, so the coordinate space matches, and it carries the zoom/pan transform.
            const enclosure = svg.select('g.phylotree-container');
            if (enclosure.empty()) return;

            enclosure.selectAll('g.clade-annotations').remove();
            // Alan 8/24/26 - Highlight bands live in their own group so they can sit BEHIND
            // the branches, node/support labels and tip labels rather than on top of them.
            enclosure.selectAll('g.clade-annotation-highlights').remove();
            this.annotationValidity = new Map();

            // Remember the width phylotree itself wants, so hiding a layer gives the space
            // back. Whenever phylotree writes a fresh width (spacing, sort, layout change) it
            // differs from the value we last wrote, and that fresh value becomes the new base.
            const currentWidth = svgNode.getAttribute('width') || '';
            if (currentWidth !== svgNode.getAttribute('data-annotation-set-width')) {
                svgNode.setAttribute('data-annotation-base-width', currentWidth);
            }
            const baseWidth = parseFloat(svgNode.getAttribute('data-annotation-base-width'));
            // Alan 8/17/26 - Preserve phylotree's own viewBox separately from annotation expansion.
            const currentViewBox = svgNode.getAttribute('viewBox') || '';
            if (currentViewBox !== svgNode.getAttribute('data-annotation-set-viewbox')) {
                svgNode.setAttribute('data-annotation-base-viewbox', currentViewBox);
            }
            const baseViewBox = svgNode.getAttribute('data-annotation-base-viewbox') || '';
            const setWidth = (value) => {
                svgNode.setAttribute('width', String(value));
                svgNode.setAttribute('data-annotation-set-width', String(value));
            };
            const restoreWidth = () => {
                if (Number.isFinite(baseWidth)) setWidth(baseWidth);
                // Alan 8/17/26 - Restore both dimensions of the original viewport with its width.
                if (baseViewBox) svgNode.setAttribute('viewBox', baseViewBox);
                else svgNode.removeAttribute('viewBox');
                svgNode.setAttribute('data-annotation-set-viewbox', baseViewBox);
            };

            const layerById = new Map();
            for (const layer of this.annotationLayers) {
                if (layer && layer.id) layerById.set(layer.id, layer);
            }

            if (!this.cladeAnnotations.length) {
                this._annotationsDrawn = false;
                restoreWidth();
                return;
            }

            // Radial layout is deliberately out of scope: a vertical bracket has no meaning
            // there. State stays persisted and reappears when the tree returns to rectangular.
            if (this.options.layout === 'radial') {
                this._annotationsDrawn = false;
                restoreWidth();
                return;
            }

            // Alan 8/24/26 - Automatic opacity follows the theme, which can be toggled with a
            // tree on screen; repaint when it changes.
            this._watchThemeChanges();
            const geometry = this._buildAnnotationGeometry(svg);
            if (!geometry) { this._annotationsDrawn = false; restoreWidth(); return; }
            const { positions, labelRight, rowPitch } = geometry;
            // Alan 8/17/26 - Build clade validity and incoming-branch targets in the same pass.
            // Alan 8/24/26 - cladeNodes additionally covers the root, which highlights allow.
            const { cladeBlocks, branchNodes, cladeNodes } =
                this._buildAnnotationTopologyIndexes(positions);

            // Scale annotation text with the matching desktop/mobile tip-label behavior so the
            // bracket keeps its relationship to the labels.
            const { k } = this._getSvgAndZoomGroup();
            // Alan 8/28/26 - Match coarse-pointer annotations to the uniform mobile tree zoom;
            // desktop annotations keep following desktop's constant-screen-size labels.
            const uniformMobileZoom = window.matchMedia?.('(pointer: coarse)')?.matches;
            const scale = uniformMobileZoom ? 1 : 1 / (k || 1);

            const {
                GAP_FROM_TREE, GAP_BETWEEN_LANES, LINE_TO_TEXT_GAP,
                LINE_WIDTH, BRANCH_GAP, HIGHLIGHT_PAD_X
            } = this._annotationLaneMetrics(scale);

            // Alan 8/15/26 - Resolve each annotation against the current tree once. Only the
            // ones that are still exactly one clade come back for drawing; the rest are
            // recorded as invalid for the manager's warning and left off the figure.
            // Alan 8/17/26 - Pass the shared incoming-branch index into type-aware validation.
            const { validity, resolved } = this._resolveAnnotationsForRender(
                // Alan 8/17/26 - Reuse branch targets built with the clade-block index.
                positions, cladeBlocks, layerById, branchNodes, cladeNodes
            );
            this.annotationValidity = validity;

            if (!resolved.length) {
                this._annotationsDrawn = false;
                restoreWidth();
                return;
            }

            const group = enclosure.append('g').attr('class', 'clade-annotations');
            // Alan 8/24/26 - Behind EVERYTHING phylotree drew: first child of the same
            // container group, so it shares the tree's coordinate space and zoom transform
            // while painting under the branches. pointer-events is off here as well as in
            // CSS, because an exported/cloned SVG carries no stylesheet.
            const highlightGroup = enclosure.insert('g', ':first-child')
                .attr('class', 'clade-annotation-highlights')
                .style('pointer-events', 'none');

            const orderedLayers = this.annotationLayers
                .filter((layer) => layer && layer.visible !== false && layerById.has(layer.id))
                .slice()
                .sort((a, b) => (a.order || 0) - (b.order || 0));

            const yOf = (index) => {
                const id = geometry.tipOrder[index];
                const entry = id ? positions.get(id) : null;
                return entry ? entry.y : 0;
            };

            // Alan 8/17/26 - Resolve text/style and measure once; both clade lanes and incoming-branch
            // annotations consume this exact item shape and the same SVG text primitive.
            for (const item of resolved) {
                const style = {};
                for (const field of ANNOTATION_STYLE_FIELDS) {
                    const entry = this._resolveAnnotationStyleEntry(item.annotation, item.layer, field);
                    style[field] = ANNOTATION_NUMERIC_STYLE_FIELDS.has(field)
                        ? Number(entry.value) : entry.value;
                    style[field + '_is_default'] = entry.isDefault;
                }
                item.style = style;
                item.lines = this._annotationLabelLines(item.annotation.label);
                item.label = item.lines.join('\n');
                item.type = this._annotationType(item.annotation);
                item.top = yOf(item.indices[0]);
                item.bottom = yOf(item.indices[item.indices.length - 1]);
                if (item.memberParts) item.memberParts.forEach(part => {
                    part.top = yOf(part.indices[0]);
                    part.bottom = yOf(part.indices[part.indices.length - 1]);
                });
                item.textWidth = this._measureAnnotationLabel(svgNode, item.lines, style) * scale;
                item.scaledFontSize = style.font_size * scale;
                item.metrics = this._annotationLayoutMetrics(item, LINE_TO_TEXT_GAP);
            }

            // Alan 8/24/26 - Each clade annotation is placed from ITS OWN descendants' tip
            // labels, not from the longest label anywhere in the tree. One long name in an
            // unrelated part of the figure used to drag every bracket out with it, which is
            // what left a small nested annotation such as "sensu stricto" stranded hundreds of
            // pixels from the sequences it names.
            for (const item of resolved) {
                item.localLabelRight = this._localTipLabelRight(item.indices, geometry);
                item.preferredLaneX = item.localLabelRight + GAP_FROM_TREE;
            }

            // Not seeded from labelRight: the first lane is allowed to sit beside its own
            // clade. Later lanes are pushed out only as far as clearing the earlier ones needs.
            let cursorX = -Infinity;

            for (const layer of orderedLayers) {
                // Alan 8/17/26 - Reserve right-side lanes only for publication-style clade lines.
                // Alan 8/24/26 - Highlights keep the bracket and label, so they share the
                // clade lane with clade lines; only the band behind them is extra.
                const items = resolved.filter((item) => item.layer.id === layer.id
                    && this._isCladeAnnotationType(item.type));
                if (!items.length) continue;

                const placement = this._layoutAnnotationLanes(
                    items, rowPitch, GAP_BETWEEN_LANES, cursorX
                );
                cursorX = placement.cursorX;

                placement.lanes.forEach((lane, laneIndex) => {
                    const laneX = lane.x;
                    // Alan 8/24/26 - Bands are flushed per LANE, not per layer: two lanes are
                    // separate columns, and stretching one out to the other's longest label
                    // smears it across the gap between them.
                    const laneKey = `${layer.id}#${laneIndex}`;
                    for (const item of lane.items) {
                        item.laneX = laneX;
                        // Alan 8/24/26 - The band has to reach past the label it belongs to,
                        // which is only known once the lane this item landed in is placed.
                        item.highlightRight = laneX + item.metrics.laneWidth + HIGHLIGHT_PAD_X;
                        item.highlightLayerId = layer.id;
                        item.highlightLaneId = laneKey;
                        const entry = this._drawOneAnnotation(
                            group, item, laneX, LINE_TO_TEXT_GAP, LINE_WIDTH, rowPitch
                        );
                        // Alan 8/21/26 - Right-click the bracket or its label to edit it.
                        this._attachAnnotationInteraction(entry, item, {
                            x: laneX - LINE_WIDTH,
                            y: item.metrics.renderTop,
                            width: item.metrics.laneWidth + LINE_WIDTH,
                            height: Math.max(
                                item.scaledFontSize,
                                item.metrics.renderBottom - item.metrics.renderTop
                            )
                        });
                    }
                });
            }

            // Alan 8/24/26 - Paint the highlight bands now that every lane is placed, so each
            // band knows how far right its own label reaches. Larger clades are painted first
            // and nested ones on top of them, so a section inside a section stays legible; the
            // order is taken from the descendant span rather than from creation order, which
            // would otherwise make the hierarchy depend on the order the user happened to add
            // the annotations in.
            const highlightItems = this._orderCladeHighlights(resolved);
            this._alignHighlightRightEdges(highlightItems);
            // Alan 8/24/26 - Work the automatic colours out once for the whole tree rather than
            // per band, so the "second highlight gets a different colour" rule can see them all.
            const highlightColors = highlightItems.length
                ? this._automaticHighlightAssignments(positions).colors
                : null;
            for (const item of highlightItems) {
                const fallbackRight = Number.isFinite(item.preferredLaneX)
                    ? item.preferredLaneX : labelRight + GAP_FROM_TREE;
                if (item.memberParts) {
                    const effective = this._effectiveHighlightStyle(item, highlightColors);
                    for (const band of this._selectedGroupHighlightRects(
                        item, rowPitch, HIGHLIGHT_PAD_X, fallbackRight
                    )) {
                        this._appendHighlightRect(highlightGroup, band, effective, item.annotation.id);
                    }
                    continue;
                }
                const { band, label } = this._cladeHighlightRects(
                    item, rowPitch, HIGHLIGHT_PAD_X, fallbackRight
                );
                if (!band) continue;
                // Alan 8/24/26 - Resolve the colour and opacity that are actually visible and
                // write both inline. Nothing themed may be left to CSS: the export clones this
                // SVG without the page stylesheet, so a CSS-only dark-mode opacity used to make
                // the exported figure paler than the one the user was looking at.
                const effective = this._effectiveHighlightStyle(item, highlightColors);
                this._appendHighlightRect(
                    highlightGroup, band, effective, item.annotation.id
                );
                // Alan 8/24/26 - A label taller than its clade gets its own backing piece in
                // the annotation lane, at the same colour and opacity. It never reaches back
                // across the tip labels, so a three-line note on one sequence cannot make the
                // rows above and below it look like members of the clade.
                if (label) {
                    this._appendHighlightRect(
                        highlightGroup, label, effective, item.annotation.id
                    );
                }
            }

            // Alan 9/9/26 - Record the colour each highlighted tip is sitting under, in the
            // same paint order as the bands above, so a nested clade wins exactly as it does
            // on screen. The Alignment Viewer reads this to give the sequence names the same
            // background; it is derived from what was actually drawn rather than recomputed,
            // so the two views cannot disagree about a colour.
            for (const item of highlightItems) {
                const effective = this._effectiveHighlightStyle(item, highlightColors);
                const members = item.annotation?.member_tip_ids || [];
                for (const member of members) {
                    if (!positions.has(member)) continue;
                    this._tipHighlightStyles.set(member, {
                        color: effective.color,
                        opacity: effective.opacity,
                        label: item.annotation?.label || '',
                        annotationId: item.annotation?.id || null
                    });
                }
            }

            // Alan 8/17/26 - Branch annotations are attached to the exact node resolved from the saved
            // descendant set. Layer order affects only stacking on that SAME branch.
            const layerOrder = new Map(orderedLayers.map((layer, index) => [layer.id, index]));
            const branchItems = resolved
                // Alan 8/24/26 - Only the branch types go here; both clade types were already
                // drawn in their lane, and a highlight must not also stack over the branch.
                .filter((item) => !this._isCladeAnnotationType(item.type) && item.targetNode?.parent)
                .sort((a, b) => (layerOrder.get(a.layer.id) - layerOrder.get(b.layer.id))
                    || (a.savedIndex - b.savedIndex));
            const branchCursors = new Map();
            for (const item of branchItems) {
                const node = item.targetNode;
                this._annotatedBranchNodes.add(node);
                const point = this._annotationNodePoint(node);
                const parentPoint = this._annotationNodePoint(node.parent);
                if (!point || !parentPoint) continue;
                const branchKey = item.indices.join(':');
                let bottom = branchCursors.get(branchKey);
                if (!Number.isFinite(bottom)) {
                    bottom = point.y - BRANCH_GAP;
                    const supportBox = this._annotationSupportBox(svg, node, point);
                    if (supportBox) bottom = Math.min(bottom, supportBox.top - BRANCH_GAP);
                }
                const branchMetrics = this._branchAnnotationMetrics(item);
                branchMetrics.midY = bottom - branchMetrics.boxHeight / 2;
                branchMetrics.renderTop = bottom - branchMetrics.boxHeight;
                branchMetrics.renderBottom = bottom;
                item.metrics = branchMetrics;
                const centerX = (parentPoint.x + point.x) / 2;
                const branchEntry = this._drawBranchAnnotation(group, item, centerX, LINE_WIDTH);
                // Alan 8/21/26 - Right-click the branch label or bubble to edit it.
                this._attachAnnotationInteraction(branchEntry, item, {
                    x: centerX - branchMetrics.boxWidth / 2,
                    y: branchMetrics.renderTop,
                    width: branchMetrics.boxWidth,
                    height: branchMetrics.boxHeight
                });
                branchCursors.set(branchKey, branchMetrics.renderTop - BRANCH_GAP);
            }

            this._annotationsDrawn = true;

            // Grow the canvas so long labels and large fonts are never clipped. The tree
            // itself is untouched -- shrinking it to fit would make the biology unreadable.
            let requiredRight = Number.isFinite(cursorX)
                ? cursorX : labelRight + GAP_FROM_TREE;
            // Alan 8/17/26 - Capture the full annotation bounds for width and viewBox expansion.
            let annotationBox = null;
            try {
                // Alan 8/17/26 - Measure once and reuse the same bounds for all viewport axes.
                annotationBox = group.node().getBBox();
                // Alan 8/24/26 - Union in the highlight bands, which extend half a row above
                // the first tip and below the last one and would otherwise be clipped.
                if (highlightItems.length) {
                    const bandBox = highlightGroup.node().getBBox();
                    if (bandBox && bandBox.width && bandBox.height) {
                        const minX = Math.min(annotationBox.x, bandBox.x);
                        const minY = Math.min(annotationBox.y, bandBox.y);
                        const maxX = Math.max(annotationBox.x + annotationBox.width,
                            bandBox.x + bandBox.width);
                        const maxY = Math.max(annotationBox.y + annotationBox.height,
                            bandBox.y + bandBox.height);
                        annotationBox = { x: minX, y: minY, width: maxX - minX, height: maxY - minY };
                    }
                }
                requiredRight = Math.max(requiredRight, annotationBox.x + annotationBox.width);
            } catch (_) { /* fall back to the layout cursor */ }
            // Alan 9/23/26 - Size the canvas in the LAYOUT frame, never the camera's. D3's pan/zoom
            // overwrites the container transform, so reading it here made every right-drag pan
            // grow the viewBox by the pan distance and the browser shrank the whole tree to fit.
            const layoutTranslate = this._annotationLayoutTranslate(enclosure);
            const offsetX = layoutTranslate.x;
            const needed = Math.ceil(offsetX + requiredRight + 24);
            if (Number.isFinite(baseWidth)) {
                setWidth(Math.max(baseWidth, needed));
            } else if (needed > 0) {
                setWidth(needed);
            }
            // Alan 8/17/26 - Branch labels may extend above or left of their short incoming segment. Expand
            // the viewBox instead of shrinking text or clipping the saved/exported figure.
            if (annotationBox) {
                const raw = (baseViewBox || `0 0 ${Number.isFinite(baseWidth) ? baseWidth : needed} ${parseFloat(svgNode.getAttribute('height')) || 800}`)
                    .trim().split(/[\s,]+/).map(Number);
                if (raw.length === 4 && raw.every(Number.isFinite)) {
                    // Alan 9/23/26 - Camera-independent offsets, so panning/zooming leaves the viewBox alone.
                    const tx = layoutTranslate.x;
                    const ty = layoutTranslate.y;
                    const left = tx + annotationBox.x - 12;
                    const top = ty + annotationBox.y - 12;
                    const right = tx + (annotationBox.x + annotationBox.width) + 12;
                    const bottom = ty + (annotationBox.y + annotationBox.height) + 12;
                    const minX = Math.min(raw[0], left);
                    const minY = Math.min(raw[1], top);
                    const maxX = Math.max(raw[0] + raw[2], right, needed);
                    const maxY = Math.max(raw[1] + raw[3], bottom);
                    const nextViewBox = `${minX} ${minY} ${maxX - minX} ${maxY - minY}`;
                    svgNode.setAttribute('viewBox', nextViewBox);
                    svgNode.setAttribute('data-annotation-set-viewbox', nextViewBox);
                    // Alan 9/23/26 - Keep the figure at 1:1. A viewBox larger than the SVG's own
                    // width/height makes the browser shrink everything to fit, which is how a
                    // label or band past the last tip turned every tip label tiny.
                    if (maxX - minX > (parseFloat(svgNode.getAttribute('width')) || 0)) {
                        setWidth(Math.ceil(maxX - minX));
                    }
                    if (maxY - minY > (parseFloat(svgNode.getAttribute('height')) || 0)) {
                        svgNode.setAttribute('height', String(Math.ceil(maxY - minY)));
                    }
                }
            }
        }

        // Alan 9/23/26 - The translate phylotree gives its container at layout time (before any
        // camera move). Prefer the renderer's own values; the attribute is only trusted while
        // the D3 camera is still at identity, since any pan/zoom replaces it.
        _annotationLayoutTranslate(enclosure) {
            const display = this.tree?.display;
            if (display && typeof display.pad_height === 'function' && Array.isArray(display.offsets)) {
                const x = Number(display.offsets[1]) + Number(display.options?.['left-offset'] || 0);
                const y = Number(display.pad_height());
                if (Number.isFinite(x) && Number.isFinite(y)) return { x, y };
            }
            let camera = null;
            try { camera = window.d3v7.zoomTransform(enclosure.node().ownerSVGElement); } catch (_) { }
            if (camera && (camera.k !== 1 || camera.x !== 0 || camera.y !== 0)) return { x: 0, y: 0 };
            // phylotree writes "translate (x,y)" with a space, so allow one before the paren.
            const match = /translate\s*\(\s*(-?[\d.]+)(?:[ ,]+(-?[\d.]+))?/.exec(enclosure.attr('transform') || '');
            return {
                x: match ? (parseFloat(match[1]) || 0) : 0,
                y: match ? (parseFloat(match[2]) || 0) : 0
            };
        }

        /**
         * Alan 8/24/26 - The right edge of the tip labels belonging to ONE clade.
         *
         * This, not the tree-wide `labelRight`, is where that clade's annotation lane wants to
         * begin. A single very long sequence name somewhere else in the figure used to define
         * the lane for every annotation, so a small nested clade with short labels got its
         * bracket pushed across a wide empty band.
         *
         * A label that could not be measured contributes nothing; if none of the clade's rows
         * could be measured at all, the tree-wide edge is used, which is never narrower than
         * this clade's own labels and therefore cannot draw over the tips.
         */
        _localTipLabelRight(indices, geometry) {
            const rights = geometry && geometry.tipRights;
            let right = -Infinity;
            if (Array.isArray(rights)) {
                for (const index of indices || []) {
                    const value = rights[index];
                    if (Number.isFinite(value) && value > right) right = value;
                }
            }
            return Number.isFinite(right)
                ? right
                : ((geometry && Number.isFinite(geometry.labelRight)) ? geometry.labelRight : 0);
        }

        /**
         * Alan 8/24/26 - Pack one layer's clade annotations into non-overlapping lanes.
         *
         * Smallest clade first, so a nested annotation takes the lane NEAREST the tree and its
         * containing clade is the one pushed outward. The other way round (which is what
         * sorting by vertical extent produced) put the outer clade's long label in the inner
         * lane and shoved the short inner label past it -- the "sensu stricto stranded far to
         * the right" case.
         *
         * Overlap is tested against every annotation already in a lane rather than against a
         * running low-water mark, because the order the items arrive in is no longer sorted by
         * vertical position.
         */
        _packAnnotationLanes(items, rowPitch) {
            const ordered = (items || []).slice().sort((a, b) =>
                (a.indices.length - b.indices.length)
                || (a.metrics.renderTop - b.metrics.renderTop)
                || ((a.savedIndex || 0) - (b.savedIndex || 0)));
            const lanes = [];
            for (const item of ordered) {
                // Alan 8/30/26 - A small typographic gap, not a whole row. renderTop/renderBottom
                // already span the label's full line height, so this is only the breathing room
                // BETWEEN two stacked labels; at 0.6 of a row it manufactured collisions between
                // annotations whose labels clear each other easily, and the loser was pushed into
                // a second lane starting past the widest label in the first - which is how a
                // single-tip highlight ended up stranded far to the right of its neighbours.
                const padding = Math.max(item.scaledFontSize || 0, rowPitch) * 0.15;
                const top = item.metrics.renderTop;
                const bottom = item.metrics.renderBottom;
                let placed = null;
                for (const lane of lanes) {
                    const clashes = lane.items.some((other) =>
                        other.metrics.renderTop - padding < bottom
                        && top - padding < other.metrics.renderBottom);
                    if (!clashes) { placed = lane; break; }
                }
                if (placed) placed.items.push(item);
                else lanes.push({ items: [item] });
            }
            return lanes;
        }

        /**
         * Alan 8/24/26 - Pack one layer's clade annotations into lanes and give each lane its
         * horizontal position. Pure, so the placement rule is pinned by a test rather than only
         * by reading the draw loop.
         *
         * A lane begins where the annotations IN IT want it -- just past their own clades' tip
         * labels -- and is moved right only as far as clearing the lanes already placed
         * requires. `cursorX` is that running floor and may be -Infinity for the first lane,
         * which is what lets the innermost lane sit beside its own labels no matter how wide
         * the rest of the figure is.
         */
        _layoutAnnotationLanes(items, rowPitch, gapBetweenLanes, cursorX = -Infinity) {
            const lanes = this._packAnnotationLanes(items, rowPitch);
            let cursor = cursorX;
            lanes.forEach((lane, index) => {
                let laneX = -Infinity;
                let laneWidth = 0;
                for (const item of lane.items) {
                    if (Number.isFinite(item.preferredLaneX)) {
                        laneX = Math.max(laneX, item.preferredLaneX);
                    }
                    laneWidth = Math.max(laneWidth, item.metrics.laneWidth || 0);
                }
                if (Number.isFinite(cursor)) laneX = Math.max(laneX, cursor);
                if (!Number.isFinite(laneX)) laneX = 0;
                lane.index = index;
                lane.x = laneX;
                lane.width = laneWidth;
                cursor = laneX + laneWidth + gapBetweenLanes;
            });
            return { lanes, cursorX: cursor };
        }

        // Alan 8/17/26 - Keep pure multiline clade-line geometry shared by preview and rendering.
        _annotationLayoutMetrics(item, textGap) {
            const fontSize = item.scaledFontSize || 0;
            const lineCount = Math.max(1, (item.lines || ['']).length);
            const lineHeight = fontSize * 1.25;
            const blockHeight = lineCount * lineHeight;
            const midY = (item.top + item.bottom) / 2;
            // Alan 8/17/26 - Branch bubble dimensions now live in _branchAnnotationMetrics.
            // The text block can be taller than the clade it labels (a two-line name on a
            // two-tip clade), so the reserved extent is the union of the two.
            return {
                isBubble: false, lineHeight, blockHeight, midY, padX: 0, padY: 0,
                boxWidth: item.textWidth, boxHeight: blockHeight,
                textX: textGap,
                laneWidth: textGap + item.textWidth,
                renderTop: Math.min(item.top, midY - blockHeight / 2),
                renderBottom: Math.max(item.bottom, midY + blockHeight / 2)
            };
        }

        /**
         * Alan 8/24/26 - The layout constants, converted from screen pixels into the tree's
         * own units for the current zoom.
         *
         * Annotation text is held at a constant SCREEN size, so every gap beside it has to be
         * divided by the zoom factor to keep the same apparent distance. Pulled out of the
         * renderer so the relationship between the lane and the tip labels -- a modest gap
         * after the longest label, not a band of empty figure -- is pinned by a test rather
         * than only by reading the draw code.
         */
        _annotationLaneMetrics(scale) {
            return {
                // Distance from the right edge of the longest DRAWN tip label to the bracket.
                GAP_FROM_TREE: 18 * scale,
                GAP_BETWEEN_LANES: 14 * scale,
                LINE_TO_TEXT_GAP: 6 * scale,
                LINE_WIDTH: Math.max(0.5, 1.5 * scale),
                // Alan 8/17/26 - Keep stacked branch labels clear of their branch and each other.
                BRANCH_GAP: 5 * scale,
                // Alan 8/24/26 - Breathing room around a highlight band, so it reads as a
                // deliberate region rather than a rectangle clipped onto the branch strokes.
                HIGHLIGHT_PAD_X: 8 * scale
            };
        }

        /**
         * Alan 8/24/26 - Append one highlight band. Shared by the tree and the editor preview
         * so they cannot drift apart, and so the drawn attributes can be asserted without a DOM.
         *
         * Square corners on purpose: a rounded rectangle behind a clade reads as a UI card
         * rather than as a region of a figure. No rx attribute is set at all.
         *
         * Colour and opacity arrive already resolved and are written inline, because the export
         * path clones this SVG without the page stylesheet.
         */
        _appendHighlightRect(parent, rect, effective, annotationId) {
            const band = parent.append('rect')
                .attr('class', 'clade-annotation-highlight')
                .attr('x', rect.x)
                .attr('y', rect.y)
                .attr('width', rect.width)
                .attr('height', rect.height)
                .style('fill', effective.color)
                .style('fill-opacity', effective.opacity)
                // No border by default: an outline around a translucent band competes with
                // the branches it is supposed to sit quietly behind.
                .style('stroke', 'none')
                .style('pointer-events', 'none');
            if (annotationId) band.attr('data-annotation-id', annotationId);
            return band;
        }

        /**
         * Alan 8/24/26 - Give every band in one LANE the same right edge.
         *
         * Each band is first sized to clear its OWN label, which left bands sharing a lane
         * ragged: a clade whose name happens to be longer than its neighbour's stuck out past
         * it for no reason the reader can see. Flushing them to the widest edge in the lane
         * restores the publication look and still clears the longest label, so nothing is
         * clipped.
         *
         * Per lane and not per layer. A layer can hold several lanes -- that is how nested
         * annotations avoid each other -- and flushing a whole layer stretched an inner band
         * out to an outer lane's long label, dragging it across the lane in between and
         * undoing exactly the compactness the local lane placement is there to give.
         *
         * The lane identity is ephemeral, assigned while drawing. Nothing about horizontal
         * position is ever persisted: every redraw recomputes it from the live layout.
         */
        _alignHighlightRightEdges(items) {
            const laneKey = (item) => item.highlightLaneId
                || item.highlightLayerId || item.layer?.id || '';
            const widest = new Map();
            for (const item of items || []) {
                if (!Number.isFinite(item.highlightRight)) continue;
                const key = laneKey(item);
                const current = widest.get(key);
                if (current === undefined || item.highlightRight > current) {
                    widest.set(key, item.highlightRight);
                }
            }
            for (const item of items || []) {
                const shared = widest.get(laneKey(item));
                if (Number.isFinite(shared)) item.highlightRight = shared;
            }
            return items;
        }

        /**
         * Alan 8/24/26 - Paint order for the highlight bands: the largest clade first and
         * nested ones over it, so a section inside a section still reads as nested.
         *
         * Deliberately NOT creation order: which annotation the user happened to add first
         * says nothing about the hierarchy, and clade size does, so two trees with the same
         * annotations always paint the same way.
         */
        _orderCladeHighlights(resolved) {
            return (resolved || [])
                .filter((item) => item && item.type === 'clade_highlight')
                .sort((a, b) => (b.indices.length - a.indices.length)
                    || (a.indices[0] - b.indices[0])
                    || (a.savedIndex - b.savedIndex));
        }

        /**
         * Alan 8/24/26 - The band behind one highlighted clade, in the tree's own coordinates.
         *
         * Pure geometry, so it is testable without a DOM. Every input is derived from the
         * live layout on each redraw, exactly like the brackets, which is why rotation,
         * spacing changes, pruning and rerooting need no stored coordinates.
         *
         *   left   the clade's internal node, nudged slightly back so the band does not
         *          clip the node itself. The nudge is capped at a quarter of the incoming
         *          branch: covering that branch would say the ancestral lineage is part of
         *          the highlighted clade, which is a different phylogenetic claim.
         *   top    half a row above the FIRST DESCENDANT TIP.
         *   bottom half a row below the LAST DESCENDANT TIP.
         *   right  past the annotation's own label, so the band covers the clade AND the
         *          thing naming it. Falls back to just outside the tip labels when the item
         *          never got a lane.
         *
         * The vertical extent comes from the descendant rows and from nothing else. It used to
         * be the union of those rows with the annotation TEXT block, which meant a three-line
         * label on a single sequence painted the rows above and below it too -- the band across
         * the tree is a statement about which taxa are in the clade, so a longer caption must
         * never add taxa to it. The text is covered by a separate piece instead; see
         * _cladeHighlightRects.
         */
        _cladeHighlightRect(item, rowPitch, padX, fallbackRight) {
            return this._cladeHighlightRects(item, rowPitch, padX, fallbackRight).band;
        }

        /**
         * Alan 8/24/26 - The one or two rectangles a highlight is drawn from.
         *
         *   band   the biological clade: its height is the descendant tip rows plus about half
         *          a row at each end, whatever the label says.
         *   label  present only when the annotation's text block is taller than that band. It
         *          backs the text in the ANNOTATION LANE only, starting just left of the
         *          bracket, so the two pieces meet edge to edge and read as one stepped region
         *          without ever reaching back across the tip labels.
         *
         * The two never overlap: where a label piece exists the band stops at the lane, so a
         * translucent wash is never painted twice over the same pixels and the drawn colour is
         * exactly the resolved one. With a one-line label there is no second rectangle at all.
         */
        _selectedGroupHighlightRects(item, rowPitch, padX, fallbackRight) {
            const bands = item.memberParts.map(part => this._cladeHighlightRects({
                ...item, ...part,
                metrics: { renderTop: part.top, renderBottom: part.bottom }
            }, rowPitch, padX, fallbackRight).band).filter(Boolean);
            if (!bands.length) return [];
            // One specimen has common horizontal edges, even when its constituent
            // clades start at slightly different branch positions. Merge touching
            // rows into one rectangle to avoid seams and doubled translucent fill.
            const left = Math.min(...bands.map(band => band.x));
            const right = Math.max(...bands.map(band => band.x + band.width));
            bands.sort((a, b) => a.y - b.y);
            const merged = [];
            for (const band of bands) {
                const previous = merged[merged.length - 1];
                if (previous && band.y <= previous.y + previous.height + 0.001) {
                    previous.height = Math.max(previous.y + previous.height,
                        band.y + band.height) - previous.y;
                } else {
                    merged.push({ x: left, y: band.y, width: right - left, height: band.height });
                }
            }
            return merged;
        }

        _cladeHighlightRects(item, rowPitch, padX, fallbackRight) {
            const empty = { band: null, label: null };
            const point = this._annotationNodePoint(item?.cladeNode);
            if (!point) return empty;
            const parentPoint = this._annotationNodePoint(item.cladeNode.parent);
            const backward = parentPoint
                ? Math.max(0, Math.min(padX, (point.x - parentPoint.x) * 0.25))
                : padX;
            const left = point.x - backward;
            const right = Number.isFinite(item.highlightRight) ? item.highlightRight : fallbackRight;
            const metrics = item.metrics || {};
            const padY = rowPitch * 0.5;
            // Biological extent only. renderTop/renderBottom describe the text block and are
            // deliberately not consulted here.
            const top = item.top - padY;
            const bottom = item.bottom + padY;

            const labelTop = Number.isFinite(metrics.renderTop) ? metrics.renderTop : top;
            const labelBottom = Number.isFinite(metrics.renderBottom) ? metrics.renderBottom : bottom;
            // A little air around the text, but a small fraction of a row: the backing sits in
            // the lane, where being generous costs nothing, yet it should still look attached.
            // It is DECORATION on a piece that is already needed -- it must never be what
            // decides the piece exists. Adding it before this comparison made an ordinary
            // one-line label on a single tip (a ~15px text block inside a 20px row) test as
            // overflowing by exactly the padding, so every such highlight was split into two
            // rectangles for no visible reason.
            const labelPadY = padY * 0.5;
            // The actual text bounds against the actual band, with no tolerance: an exact fit
            // (labelTop === top) is a fit, and float noise at that boundary would only decide
            // between two renderings that are within a fraction of a pixel of each other.
            const overflows = labelTop < top || labelBottom > bottom;

            // Where the lane begins. The bracket is drawn at laneX, so backing it from a little
            // left of that is what makes the step touch the band.
            let laneLeft = Number.isFinite(item.laneX) ? item.laneX - padX : NaN;
            if (!Number.isFinite(laneLeft) && Number.isFinite(metrics.laneWidth)) {
                laneLeft = right - metrics.laneWidth - padX;
            }
            const canSplit = overflows && Number.isFinite(laneLeft)
                && laneLeft > left && laneLeft < right;

            const band = {
                x: left,
                y: top,
                // With a label piece the band stops where that piece starts, so the two abut
                // instead of overlapping; otherwise it runs the whole way as before.
                width: Math.max(1, (canSplit ? laneLeft : right) - left),
                height: Math.max(1, bottom - top)
            };
            if (!canSplit) return { band, label: null };

            const labelY = Math.min(top, labelTop - labelPadY);
            const labelEnd = Math.max(bottom, labelBottom + labelPadY);
            return {
                band,
                label: {
                    x: laneLeft,
                    y: labelY,
                    width: Math.max(1, right - laneLeft),
                    height: Math.max(1, labelEnd - labelY)
                }
            };
        }

        // Alan 8/17/26 - Normalize phylotree's rectangular screen coordinates for branch layout.
        _annotationNodePoint(node) {
            if (!node) return null;
            const x = (typeof node.screen_x === 'number') ? node.screen_x : node.y;
            const y = (typeof node.screen_y === 'number') ? node.screen_y : node.x;
            return (Number.isFinite(x) && Number.isFinite(y)) ? { x, y } : null;
        }

        // Alan 8/17/26 - Reserve the rendered support label nearest the incoming branch.
        _annotationSupportBox(svg, node, point) {
            let found = null;
            svg.selectAll('g.node, g.internal-node').each(function (datum) {
                if (found || datum !== node) return;
                const support = this.querySelector('text.node-support-value');
                if (!support) return;
                try {
                    const box = support.getBBox();
                    found = {
                        left: point.x + box.x,
                        right: point.x + box.x + box.width,
                        top: point.y + box.y,
                        bottom: point.y + box.y + box.height
                    };
                } catch (_) { /* detached support label */ }
            });
            return found;
        }

        // Alan 8/17/26 - Share multiline branch text/bubble dimensions with the SVG preview.
        _branchAnnotationMetrics(item) {
            const fontSize = item.scaledFontSize || 0;
            const lineCount = Math.max(1, (item.lines || ['']).length);
            const lineHeight = fontSize * 1.25;
            const blockHeight = lineCount * lineHeight;
            const isBubble = item.type === 'branch_bubble';
            const padX = isBubble ? Math.max(3, fontSize * 0.55) : 0;
            const padY = isBubble ? Math.max(2, fontSize * 0.35) : 0;
            return {
                isBubble,
                lineHeight,
                blockHeight,
                padX,
                padY,
                boxWidth: item.textWidth + padX * 2,
                boxHeight: blockHeight + padY * 2,
                cornerRadius: Math.max(2, fontSize * 0.6)
            };
        }

        // Alan 8/17/26 - Render the label as one <tspan> per logical line, centred as a block
        // on the clade midpoint. A bare <text> node collapses "\n", so the multiline labels the
        // editor accepts used to come out as a single run-on line.
        // Alan 8/17/26 - Accept optional vertical centering and text anchoring from branch labels.
        _appendAnnotationLabel(parent, item, x, cssClass, options = {}) {
            const metrics = item.metrics;
            const lines = item.lines && item.lines.length ? item.lines : [''];
            // Alan 8/17/26 - Allow branch primitives to center labels and choose their anchor.
            const centerY = Number.isFinite(options.midY) ? options.midY : metrics.midY;
            const anchor = options.anchor || 'start';
            const firstY = centerY - ((lines.length - 1) * metrics.lineHeight) / 2;
            const text = parent.append('text')
                .attr('class', cssClass)
                .attr('x', x)
                .attr('y', firstY)
                // Alan 8/17/26 - Apply the caller's start or centered text anchor.
                .attr('text-anchor', anchor)
                .attr('dominant-baseline', 'central')
                .style('font-family', annotationFontStack(item.style.font_family))
                .style('font-size', `${item.scaledFontSize}px`)
                .style('font-style', item.style.font_style)
                .style('font-weight', item.style.font_weight)
                .style('fill', item.style.text_color)
                .style('pointer-events', 'none');
            lines.forEach((line, index) => {
                // .text() and not .html(): a label such as "<svg onload=alert(1)>" must appear
                // literally as characters, here and in the exported SVG.
                text.append('tspan')
                    .attr('x', x)
                    .attr('dy', index === 0 ? 0 : metrics.lineHeight)
                    .text(line);
            });
            return text;
        }

        // Alan 8/17/26 - Draw branch text and bubbles through one live/preview SVG primitive.
        _drawBranchAnnotation(group, item, centerX, lineWidth) {
            const metrics = item.metrics;
            const inkClass = (base, isDefault) =>
                isDefault ? `${base} clade-annotation-default-ink` : base;
            const entry = group.append('g')
                .attr('class', 'clade-annotation branch-annotation')
                .attr('data-annotation-type', item.type)
                .attr('data-annotation-id', item.annotation.id || 'preview');

            if (metrics.isBubble) {
                entry.append('rect')
                    .attr('class', inkClass(
                        'clade-annotation-bubble', item.style.line_color_is_default
                    ))
                    .attr('x', centerX - metrics.boxWidth / 2)
                    .attr('y', metrics.midY - metrics.boxHeight / 2)
                    .attr('width', Math.max(1, metrics.boxWidth))
                    .attr('height', Math.max(1, metrics.boxHeight))
                    .attr('rx', Math.min(metrics.boxHeight / 2, metrics.cornerRadius))
                    .style('fill', item.style.fill_color)
                    .style('fill-opacity', item.style.fill_opacity)
                    .style('stroke', item.style.line_color)
                    .style('stroke-width', `${lineWidth}px`);
            }

            this._appendAnnotationLabel(
                entry,
                item,
                centerX,
                metrics.isBubble
                    ? 'clade-annotation-label clade-annotation-bubble-label'
                    : inkClass(
                        'clade-annotation-label', item.style.text_color_is_default
                    ),
                { anchor: 'middle', midY: metrics.midY }
            );
            return entry;
        }

        /**
         * Alan 8/24/26 - The stand-in clade a highlight preview is drawn over.
         *
         * The preview has no topology, so it invents one -- but it has to invent something the
         * tree could plausibly draw. It used to span the whole preview box (24 .. height-24),
         * i.e. a clade far taller than any label, so a three-line annotation never reached
         * outside the band and the stepped backing the figure would draw was never previewed.
         * A small clade of two rows, centred, shows the difference: a one-line label sits
         * inside the band, a three-line one does not.
         *
         * This is a STYLE preview, not a miniature of the selected clade -- it deliberately
         * knows nothing about the live tree and draws no neighbouring taxa.
         */
        _previewHighlightGeometry(width, height) {
            const rowPitch = 20;
            const midY = height / 2;
            return {
                rowPitch,
                padX: 8,
                // Two tip rows, so the band is rowPitch * 2 tall once padded.
                top: midY - rowPitch / 2,
                bottom: midY + rowPitch / 2,
                nodeX: 12,
                laneX: 24,
                fallbackRight: width - 12
            };
        }

        // Alan 8/17/26 - Render the editor preview with the same primitives used by the tree.
        // Alan 8/24/26 - `options` carries the editor session's membership and annotation id so
        // an unsaved highlight previews the automatic colour it will actually be given.
        renderAnnotationPreview(svgElement, annotation, layer, options = {}) {
            if (!svgElement || !window.d3v7) return;
            const svg = window.d3v7.select(svgElement);
            svg.selectAll('*').remove();
            const width = Math.max(260, svgElement.clientWidth || 420);
            const height = 120;
            svg.attr('viewBox', `0 0 ${width} ${height}`)
                .attr('width', '100%').attr('height', height);
            const style = {};
            for (const field of ANNOTATION_STYLE_FIELDS) {
                const entry = this._resolveAnnotationStyleEntry(annotation, layer, field);
                style[field] = ANNOTATION_NUMERIC_STYLE_FIELDS.has(field)
                    ? Number(entry.value) : entry.value;
                style[field + '_is_default'] = entry.isDefault;
            }
            const lines = this._annotationLabelLines(annotation.label || 'Annotation preview');
            const previewId = options.annotationId || 'preview';
            const previewType = this._annotationType(annotation);
            const geom = previewType === 'clade_highlight'
                ? this._previewHighlightGeometry(width, height) : null;
            const item = {
                annotation: Object.assign({ id: previewId }, annotation, {
                    member_tip_ids: options.memberIds || annotation.member_tip_ids || []
                }),
                // Alan 8/24/26 - The layer is part of the item, not just of `style`:
                // _effectiveHighlightStyle() resolves the colour intent from (annotation,
                // layer), so omitting it here made a layer-level Fixed colour invisible in the
                // preview while the saved figure drew it.
                layer: layer || null,
                style,
                lines,
                type: previewType,
                scaledFontSize: style.font_size,
                textWidth: this._measureAnnotationLabel(svgElement, lines, style),
                top: geom ? geom.top : 24,
                bottom: geom ? geom.bottom : height - 24
            };
            const group = svg.append('g').attr('class', 'clade-annotations annotation-preview-svg');
            const lineWidth = 1.5;
            // Alan 8/24/26 - Highlights preview through the clade-line primitives plus their
            // band, so what the editor shows is what the figure will draw.
            if (this._isCladeAnnotationType(item.type)) {
                item.metrics = this._annotationLayoutMetrics(item, 7);
                if (item.type === 'clade_highlight') {
                    // A stand-in for the clade's internal node; the preview has no topology.
                    item.cladeNode = { screen_x: geom.nodeX, screen_y: (item.top + item.bottom) / 2 };
                    item.laneX = geom.laneX;
                    item.highlightRight = geom.laneX + item.metrics.laneWidth + geom.padX;
                    // Alan 8/24/26 - The same stepped primitive the figure uses, so a multiline
                    // label previews with its own backing piece rather than with one tall band
                    // the tree would never draw.
                    const { band, label } = this._cladeHighlightRects(
                        item, geom.rowPitch, geom.padX, geom.fallbackRight
                    );
                    if (band) {
                        // Alan 8/24/26 - Exactly the resolution the tree uses, so the swatch the
                        // user approves is the fill the figure gets -- automatic group colour,
                        // automatic palette colour, or their own override.
                        const effective = this._effectiveHighlightStyle(item);
                        // Appended before the bracket, so the band is behind it here too.
                        this._appendHighlightRect(group, band, effective, null);
                        if (label) this._appendHighlightRect(group, label, effective, null);
                    }
                }
                // Alan 8/24/26 - Same lane and row pitch the band above was built from, so a
                // later change to _previewHighlightGeometry() cannot slide the bracket off it.
                this._drawOneAnnotation(
                    group, item, geom ? geom.laneX : 24, 7, lineWidth,
                    geom ? geom.rowPitch : 20
                );
            } else {
                const branchY = height - 20;
                group.append('line')
                    .attr('x1', 24).attr('x2', width - 24)
                    .attr('y1', branchY).attr('y2', branchY)
                    .style('stroke', '#9ca3af').style('stroke-width', '1px');
                item.metrics = this._branchAnnotationMetrics(item);
                item.metrics.midY = branchY - 8 - item.metrics.boxHeight / 2;
                item.metrics.renderTop = item.metrics.midY - item.metrics.boxHeight / 2;
                item.metrics.renderBottom = item.metrics.midY + item.metrics.boxHeight / 2;
                this._drawBranchAnnotation(group, item, width / 2, lineWidth);
            }
        }

        // Alan 8/17/26 - Draw the publication-style clade bracket beside its complete descendant-tip span.
        _drawOneAnnotation(group, item, laneX, textGap, lineWidth, rowPitch) {
            const metrics = item.metrics || this._annotationLayoutMetrics(item, textGap);
            const tickHalf = Math.max(1, rowPitch * 0.4);
            const entry = group.append('g')
                .attr('class', 'clade-annotation')
                .attr('data-annotation-type', item.type || 'line')
                .attr('data-annotation-id', item.annotation.id);

            // Alan 8/17/26 - Tag ink that was INHERITED rather than chosen, so dark mode can
            // lighten it. Comparing the resolved colour with the default used to relabel an
            // explicit #1f2937 as "untouched"; a colour the user actually picked is now left
            // exactly as chosen, because that is what the exported figure has to reproduce.
            const inkClass = (base, isDefault) =>
                isDefault ? `${base} clade-annotation-default-ink` : base;

            // Alan 11/11/26 - One bracket segment per contiguous run of member rows. A selection
            // annotation whose members are not adjacent (job cewq: three tips plus one 16 rows
            // down) used to get a single line across every unrelated tip in between, reading as
            // if they were members too. A contiguous annotation is one run, drawn as before.
            const runs = this._annotationBracketRuns(item);
            for (const run of runs) {
                const singleTip = run.top === run.bottom;
                entry.append('line')
                    .attr('class', inkClass('clade-annotation-line', item.style.line_color_is_default))
                    .attr('x1', laneX).attr('x2', laneX)
                    .attr('y1', singleTip ? run.top - tickHalf : run.top)
                    .attr('y2', singleTip ? run.bottom + tickHalf : run.bottom)
                    .style('stroke', item.style.line_color)
                    .style('stroke-width', `${lineWidth}px`)
                    .style('stroke-linecap', 'round');
            }

            // Alan 8/17/26 - Clade-line labels always use inherited ink without bubble handling.
            // Alan 11/11/26 - With split runs the label sits beside the largest run (the first
            // on a tie) rather than at the midpoint of the whole span, which can be a gap.
            const labelRun = runs.length > 1
                ? runs.reduce((best, run) => (run.size > best.size ? run : best), runs[0])
                : null;
            this._appendAnnotationLabel(
                entry, item, laneX + metrics.textX,
                // Alan 8/17/26 - Use the clade-line text class after bubble drawing moved out.
                inkClass('clade-annotation-label', item.style.text_color_is_default),
                labelRun ? { midY: (labelRun.top + labelRun.bottom) / 2 } : {}
            );
            return entry;
        }

        /**
         * Alan 11/11/26 - Contiguous row runs of a clade annotation's bracket, top to bottom.
         * Only a selection-mode annotation carries memberParts; its parts are complete clades,
         * and parts whose rows touch are merged so adjacent sibling clades share one segment.
         * Everything else (and the editor preview) is a single run from top to bottom.
         */
        _annotationBracketRuns(item) {
            const whole = [{ top: item.top, bottom: item.bottom, size: (item.indices || []).length || 1 }];
            const parts = Array.isArray(item.memberParts) ? item.memberParts
                .filter(part => part.indices?.length && Number.isFinite(part.top) && Number.isFinite(part.bottom))
                .slice().sort((a, b) => a.indices[0] - b.indices[0]) : [];
            if (parts.length < 2) return whole;
            const runs = [];
            for (const part of parts) {
                const first = part.indices[0];
                const last = part.indices[part.indices.length - 1];
                const prev = runs[runs.length - 1];
                if (prev && first <= prev.lastIndex + 1) {
                    prev.lastIndex = Math.max(prev.lastIndex, last);
                    prev.bottom = Math.max(prev.bottom, part.bottom);
                    prev.size += part.indices.length;
                } else {
                    runs.push({ top: part.top, bottom: part.bottom, lastIndex: last, size: part.indices.length });
                }
            }
            return runs;
        }

        /**
         * Alan 8/21/26 - Make one drawn annotation right-clickable so it can be edited where
         * the user is looking at it, instead of only through its branch menu or the manager.
         *
         * The whole g.clade-annotations group is pointer-events: none so annotations never
         * intercept clicks meant for the tree, and the label text sets it explicitly too. The
         * hit target is therefore an invisible rect covering just this annotation's own drawn
         * extent, added behind the ink. It is stripped from export clones.
         */
        _attachAnnotationInteraction(entry, item, bounds) {
            if (!entry || entry.empty?.() || window.VIEW_ONLY) return;
            const annotationId = item?.annotation?.id;
            if (!annotationId || annotationId === 'preview') return;
            if (!bounds || !Number.isFinite(bounds.x) || !Number.isFinite(bounds.y)) return;

            entry.insert('rect', ':first-child')
                .attr('class', 'clade-annotation-hit')
                .attr('x', bounds.x)
                .attr('y', bounds.y)
                .attr('width', Math.max(1, bounds.width))
                .attr('height', Math.max(1, bounds.height))
                .style('fill', 'transparent')
                .style('stroke', 'none')
                .style('pointer-events', 'all')
                .style('cursor', 'context-menu');

            const node = entry.node();
            if (!node) return;
            node.addEventListener('contextmenu', (event) => {
                if (typeof this._onEditCladeAnnotation !== 'function') return;
                event.preventDefault();
                event.stopPropagation();
                this._onEditCladeAnnotation(annotationId, item.annotation);
            });
        }

        _getSvgAndZoomGroup() {
            const svg = window.d3v7.select(this.container).select("svg");
            if (svg.empty()) return { svg, k: 1 };
            const z = this.cachedZoomNode || svg.node();
            // If z is detached, zoomTransform might fail or return identity.
            let t = { k: 1 };
            try { t = window.d3v7.zoomTransform(z); } catch (_) { }
            return { svg, k: t.k || 1 };
        }

        _findZoomGroup(svg) {
            // Robust logic: prefer group containing nodes. 
            // If multiple transform groups, find the one wrapping .node
            const nodes = svg.selectAll(".node").nodes();
            if (nodes.length > 0) {
                // Return the parent of the first node. Usually nodes are in a dedicated group.
                return window.d3v7.select(nodes[0].parentNode);
            }
            // Fallback
            const c = svg.selectAll("g[transform]").nodes();
            if (c.length) return window.d3v7.select(c[0]);
            return svg;
        }

        _cleanupZoomObserver() {
            if (this.zoomDebounceTimer) { clearTimeout(this.zoomDebounceTimer); this.zoomDebounceTimer = null; }
            if (this.zoomObserver) {
                try { this.zoomObserver.disconnect(); } catch (_) { }
            }
            this.zoomObservedNodes = [];
            // Do NOT clear cachedZoomNode here, as it breaks re-attachment logic
        }

        _attachZoomObserverTo(node) {
            this._cleanupZoomObserver();
            if (!node) return;

            if (!this.zoomObserver) {
                this.zoomObserver = new MutationObserver(() => {
                    if (this.rafPending) return;

                    // Throttle: If timer is running, we wait.
                    if (this.zoomDebounceTimer) return;

                    this.rafPending = true;
                    this.zoomDebounceTimer = setTimeout(() => {
                        requestAnimationFrame(() => {
                            this.rafPending = false;
                            this.zoomDebounceTimer = null;
                            this._applyTextSizingFromZoom();
                        });
                    }, 16); // ~1 frame delay
                });
            }

            this.zoomObserver.observe(node, { attributes: true, attributeFilter: ["transform"] });
            this.zoomObservedNodes.push(node);

            // Also observe parent SVG for global zoom
            const svg = node.closest('svg');
            if (svg && svg !== node) {
                this.zoomObserver.observe(svg, { attributes: true, attributeFilter: ["transform"] });
                this.zoomObservedNodes.push(svg);
            }
        }
    }

    // Expose Global Class
    window.DikaryaTreeViewer = DikaryaTreeViewer;

})();
