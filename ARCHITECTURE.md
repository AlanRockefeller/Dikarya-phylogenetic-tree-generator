# Application Architecture

## High-Level Overview
This is a Flask-based bioinformatics application designed to handle sequence analysis jobs. It uses an asynchronous architecture to process long-running tasks like sequence alignment and phylogenetic tree building.

## Technology Stack

### Core Frameworks
- **Web Framework**: Flask
- **WSGI Server**: Gunicorn
- **Language**: Python 3

### Data & State
- **Database**: PostgreSQL (via `psycopg2-binary`)
- **ORM**: Flask-SQLAlchemy
- **Migrations**: Flask-Migrate (Alembic)
- **Queue/Cache**: Redis

### Asynchronous Processing
- **Queue Manager**: RQ (Redis Queue)
- **Monitoring**: `psutil` (system resource monitoring)

### Bioinformatics
- **Library**: Biopython
- **Job Types**:
    - Sequence Orientation (auto-fix reversed ITS sequences)
    - Sequence Alignment (supported methods: MAFFT, MUSCLE, ClustalO, etc.)
    - Tree Building (supported methods: NJ, RAxML, IQ-TREE, MrBayes)
    - Trimming (supported methods: trimAl, BMGE)

### Authentication
- **Library**: Flask-Login
- **Security**: Werkzeug password hashing

## Database Schema
The application uses a relational database model defined in `app/models.py`.

### Models
- **User**
    - `id`: Primary Key
    - `email`: Unique identifier
    - `password_hash`: Hashed password
    - `created_at`: Timestamp
    - *Relationships*: One-to-Many with `Job`

- **Job**
    - `id`: Primary Key (String, likely UUID)
    - `user_id`: Foreign Key to `User`
    - `status`: Job state (e.g., "queued", "running", "completed", "failed")
    - `input_type`: Type of input data
    - `job_dir`: File system path to job results
    - `metrics`: JSON field for storing job-specific metrics
    - `created_at` / `updated_at`: Timestamps

### Data Classes
The application also defines several `dataclass` structures for handling job parameters (not stored directly as separate tables, likely serialized or used for validation):
- `AlignmentParams`
- `TrimmingParams`
- `TreeBuilderParams`
- `JobParams`

## Application Structure (`app/`)
The application follows a modular factory pattern. Below is a detailed breakdown of the file structure:

### 1. Configuration & Core
- `app/__init__.py`: **Application Factory**. Initializes the Flask app, registers extensions and blueprints.
- `app/config.py`: Configuration classes (Development, Production) loading settings from environment variables.
- `app/extensions.py`: Initialization of Flask extensions (`db`, `login_manager`, `migrate`, `redis_client`).
- `app/cli.py`: Custom Flask CLI commands (e.g., `flask run-worker`, `flask run-metrics`).
- `app/models.py`: Database models (`User`, `Job`) and data classes (`AlignmentParams`, etc.).

### 2. Blueprints (Route Logic)
Each blueprint encapsulates a domain of the application:
- **`app/main/`**: Core application logic.
    - `routes.py`: General routes (landing page, static pages).
- **`app/auth/`**: Authentication.
    - `routes.py`: Login, logout, registration flows.
- **`app/user/`**: User-centric views.
    - `routes.py`: User dashboard, job list (`/user/jobs`).
- **`app/api/`**: REST API for frontend interactions.
    - `routes.py`: Endpoints for job status, data download, and tree operations.
- **`app/monitoring/`**: System health.
    - `services.py`: Logic for collecting system metrics (`psutil`).
    - `routes.py`: Dashboard for viewing system load.

### 3. Services (Business Logic)
Encapsulates complex logic, separated from route handlers:
- `app/services/alignment_service.py`: Handles sequence alignment (MAFFT, MUSCLE, etc.).
- `app/services/tree_builder_service.py`: Handles phylogenetic tree inference (RAxML, IQ-TREE).
- `app/services/trimming_service.py`: Sequence trimming (trimAl).
- `app/services/tree_edit_service.py`: Tree manipulation logic (rerooting, pruning, node renaming).
- `app/services/blast_service.py`: Integration with BLAST tools.
- `app/services/subprocess_utils.py`: Utilities for safely execution shell commands.

### 4. Background Workers (`app/workers/`)
Handles asynchronous task processing using Redis Queue (RQ):
- `tasks.py`: Entry points for background jobs (e.g., `run_alignment`, `run_tree_building`).
- `queue.py`: Helper functions to enqueue jobs.
- `worker_monitor.py`: Logic to monitor worker health and heartbeat.

### 5. Frontend (`app/templates/` & `app/static/`)
#### Templates (Jinja2)
- **Base Layouts**:
    - `base.html`: Main layout wrapper.
    - `index.html`: Home page.
- **Job Views**:
    - `user_jobs.html`: List of user's submitted jobs.
    - `job_viewer.html`: Detailed view of a specific job (results).
    - `job_status.html`: Current status of a running job.
- **Partials**:
    - `partials/viewer_controls.html`: Control panel for tree viewers.
    - `partials/phylotree_viewer.html`: Container for Phylotree.js.
- **Admin**:
    - `admin/monitoring.html`: System metrics dashboard.

#### Static Assets
- **CSS** (`app/static/css/`):
    - `style.css`: Global styles.
    - `tree_viewer.css`: Specific styles for the tree visualization.
- **JavaScript** (`app/static/js/`):
    - `tree_viewer_controller.js`: **Main Controller**. Orchestrates the tree viewer UI.
    - `tree_viewer_api.js`: Handles AJAX requests to module API.
    - `tree_edit_actions.js`: Bridges UI actions to API calls (prune, reroot).
    - `phylotree.js` / `tree_viewer_phylotree_v2.js`: D3-based tree rendering logic.

## Voucher Sync

A standalone tool at `/voucher-sync` (login required) ported from the desktop
app `inat-voucher-sync`. It reads a printed voucher label from the **last
photo** of each of the user's iNaturalist observations and reconciles the
decoded ID with an observation field (default "Personal voucher number", id
1907).

**Flow**

1. `GET /voucher-sync/oauth/connect` -> iNaturalist consent ->
   `/tree/oauth/callback`, the app's one registered redirect URI (iNaturalist
   allows only one), which sees the `inat_vs_oauth_state` session key and hands
   off to `voucher_sync_oauth_callback()`. That exchanges the code (confidential
   client, `INAT_CLIENT_ID/SECRET`, same redirect URI), mints
   a JWT, reads `/v1/users/me`, and stores the grant in `inat_user_credential`
   (Fernet-encrypted access token + cached JWT, one row per user).
2. `POST /api/voucher-sync/scan` validates the form
   (`voucher_sync_service.validate_scan_params`), creates a `voucher_sync_run`
   (`kind=scan`) and enqueues `run_voucher_scan_job(run_id)` on the
   `voucher_sync` queue. Only the run id crosses Redis.
3. The worker (`app/workers/voucher_sync_tasks.py`) loads the user's JWT,
   verifies the token belongs to the connected login, pages
   `/v1/observations` (capped at `VOUCHER_SYNC_MAX_OBSERVATIONS`), then scans
   photos with a `ThreadPoolExecutor(VOUCHER_SYNC_SCAN_WORKERS)`:
   OpenCV `QRCodeDetector` over image variants and deskewed label crops, then
   RapidOCR over the same crops when no QR decodes. Each row is `RPUSH`ed to
   `voucher_sync:run:<id>:rows` (+ a log line) and progress is committed to
   the DB; the page polls with a cursor. On completion rows and a summary are
   persisted on the run.
4. `POST /api/voucher-sync/runs/<id>/apply` re-reads the server-held rows,
   filters to `action=update` (and the selected ids), requires
   `confirm_overwrite` when any target field is populated, creates a child
   run (`kind=apply`) and enqueues `run_voucher_apply_job`. The worker
   re-reads *every* selected target first (batched by id, see
   `_revalidate_targets`), not only the ones the preview saw as populated: a
   field filled in between preview and apply would otherwise be overwritten
   from stale data without the confirmation the overwrite gate requires. Rows
   that changed, or that cannot be re-read, are skipped and logged. It then
   writes serially with a pause and writes the results back into the parent
   preview.

**Decision matrix** (`build_row`): `field_empty` / `already_correct` /
`overwrite_existing` / `value_conflict` for QR. The OCR fallback reaches the
same four outcomes under its own names -- `ocr_fallback`, `already_correct`
(shared with the QR path), `ocr_fallback_overwrite`, `ocr_value_conflict` --
so the `ocr_` prefix is neither uniform nor present on all of them. Otherwise:
`no_photos`, `unexpected_qr_data`, `no_qr_detected`, `ocr_no_match`,
`photo_download_failed`, `scan_error`, `pattern_timeout` (a voucher pattern
match exceeded `VOUCHER_MATCH_TIMEOUT_SECONDS`; patterns are compiled with the
`regex` module so every match is time-limited). The page
colours rows green (update), grey (skip), amber (flag); OCR updates are
labelled "Update (OCR)" rather than coloured differently.

**Models**: `InatUserCredential`, `VoucherSyncRun` (see `app/models.py`);
migration `b7d4e2f1a9c3`. **Config**: `INAT_VOUCHER_OAUTH_REDIRECT_URI`,
`INAT_TOKEN_ENCRYPTION_KEY`, `VOUCHER_SYNC_*`. **Why not `Job`/SSE**: see the
Voucher Sync section of `AGENTS.md`.

## Embedded Alkaloid Content Estimator (`/test/embed`)

The estimator at `/test` also exists without the Dikarya shell at
`/test/embed`, for an iframe on novel-health.com. `templates/dosage_embed.html`
is a standalone page (no `base_modern.html`) that runs the same
`static/js/dosage_calculator.js` against the same `/api/dosage/*` endpoints,
so the two pages must carry the same element IDs;
`test_both_pages_carry_every_element_the_script_uses` checks that.

**Look.** It loads the vendored Tailwind runtime with novel-health.com's
palette (taken from its Elementor kit: `#1b2a2d` teal, `#203232`, `#d85820`
orange, `#89a9af` sage, `#af7ca2` mauve, `#eeecdf` cream) and self-hosted
Poppins (`css/dosage_embed.css`). The `journal-*` colour names, Tailwind's
gray/green/blue/amber and the `lg`/`xl` radii are *remapped* rather than
replaced, because the script writes those classes into the results it
renders. Body background is transparent so the frame takes the host
section's colour; `?header=0` drops the page's own title for a host page that
has one.

**Comparison chart.** Each reported alkaloid gets a chart of where this
selection's sources sit among every published single-value measurement of
that alkaloid in the database. `calculate()` returns these values as
`distribution` (from `_reference_distribution()` in `app/dosage/service.py`),
already in mg for the amount and material state entered. Excluded: public
lab aggregation and other combined "overall potency" rows, and mycelium.
Range-only rows are not dots, because the dataset stores no midpoints. The
"typical" band (middle half) and the verdict sentence appear only at 20 or
more values (`DISTRIBUTION_MIN_VALUES`). The chart compares against
published measurements only, never against dose thresholds.

**Strength scale (embed only).** Above the results, "How strong might this
feel?" places the selection on a 1-10 scale with an 11 above it, in Novel's
brand palette and with a Cormorant Garamond stand-in for its commercial
fonts. `calculate()` returns `strength` (from `_strength()`) and
`strength_scale` (`STRENGTH_SCALE`, milligrams of psilocybin equivalent per
level). The typical value is the median of one figure per source: the
source's single value, the median of its values, or the middle of its range.
The likely band is the middle half of those figures when there are at least
four sources (`STRENGTH_MIN_SOURCES_FOR_QUARTILES`), and otherwise the full
range the sources reported. Calibration: 3.5 g of dried *P. cubensis* comes
out at 7 and 5 g at 9. `/test` has no `#dosage-strength` element, so the
script draws nothing there.

**Framing.** Every other page sends `X-Frame-Options: DENY`. This one sends
`Content-Security-Policy: frame-ancestors 'self' <origins>` instead, from
`DOSAGE_EMBED_FRAME_ANCESTORS` (default `https://novel-health.com
https://www.novel-health.com`; anything that is not a bare https origin is
dropped), and `_set_security_headers()` skips its DENY whenever a response
already names frame-ancestors. Change the env var to allow another site; no
deploy needed beyond a web restart.

**Host-page snippet.** The frame reports its content height and, when a `[n]`
reference link is clicked, the offset to scroll to, via `postMessage`
(`dikarya-dosage:height`, `dikarya-dosage:scroll`). Without the listener it
still works, at a fixed height with its own scrollbar. Paste this into an
Elementor HTML widget:

```html
<iframe id="dikarya-dosage-calculator" src="https://dikarya.us/test/embed"
  title="Alkaloid Content Estimator" loading="lazy"
  style="display:block;width:100%;height:1100px;border:0;"></iframe>
<script>
(function () {
  var frame = document.getElementById('dikarya-dosage-calculator');
  window.addEventListener('message', function (event) {
    if (event.origin !== 'https://dikarya.us' || event.source !== frame.contentWindow) return;
    var data = event.data || {};
    if (data.type === 'dikarya-dosage:height' && data.height > 0) {
      frame.style.height = data.height + 'px';
    } else if (data.type === 'dikarya-dosage:scroll' && data.top >= 0) {
      var top = frame.getBoundingClientRect().top + window.pageYOffset + data.top - 100;
      window.scrollTo({ top: top, behavior: 'smooth' });
    }
  });
})();
</script>
```

Testing it from this host needs Chromium's
`--disable-features=LocalNetworkAccessChecks`: `/etc/hosts` maps dikarya.us to
127.0.0.1, so a public page framing it is blocked as a local-network request.
Real visitors are unaffected.

## Tip record cards and the collection map

Added 2026-12-12 at a user's request: hover a tip that names an iNaturalist
observation, a Mushroom Observer observation or a GenBank accession and a card
shows the photo, species, observer or collector, date, place, coordinates and
(GenBank) the paper; a Map button opens the tips' collection sites beside the
tree.

**Data flow.**

1. Page render: `tip_record_service.tip_refs_for_job()` reads the job's input
   headers and `sequence_metadata` and returns `{names: {header: [ref, ...]}}`
   (`inat:N`, `mo:N`, `gb:ACC`; at most 4 per tip, 3,000 per job). No network.
   Injected as `window.TIP_RECORD_REFS`, fail-open like `TYPE_SPECIMENS`.
2. First hover, or opening the map: the viewer calls
   `GET /api/job/<id>/tip-records` (view access, 40/min). The route recomputes
   the references from the job (it never trusts ids from the request) and
   `resolve_tip_records()` answers from the cache, fetching what is missing or
   stale within an 8 s budget under a per-job Redis lock (30 s). The answer is
   `{names, records, pending, unavailable, stats}`; the viewer polls every 3 s
   while `pending` is non-empty (at most 45 polls).
3. Sources, each batched and deadline-bounded:
   - iNaturalist: v2 `/observations?id=...&fields=(...)`, 100 per request, on
     the shared Redis pacer; first photo rewritten from `square` to `medium`.
   - Mushroom Observer: API2 `observations?id=a,b,...&detail=high`, 50 per
     request. GPS when present and not hidden, else the centre of the named
     location's box (`approximate`, radius = half its diagonal).
   - GenBank: annotation-only efetch (`fetch_annotation_records`, 100 per
     batch), `lat_lon` parsed by `parse_lat_lon`, collector, voucher, type
     material and references (published first, else the Direct Submission).
     MycoMap.org's curated name replaces GenBank's organism when it answers.
4. Cache: `cache/tip_records/<source>/<last two chars>/<id>.json`, written
   atomically with `default_file_mode()`. Lifetimes 7 d (iNat, MO), 90 d
   (GenBank), 1 d (not found). One line per call that fetched anything:
   `event=tip_records.fetched job= refs= cached= inat= mo= genbank= pending=
   unavailable= elapsed_ms=`.

**Front end.** `tree_tip_records.js` owns the references, the record store,
the poll loop and the card (one delegated hover listener on `#tree-container`;
cards pinned from the node menu or a map click). `tree_map_view.js` lazy-loads
MapLibre, builds a clustered GeoJSON source from the tips currently in the tree
(location priority iNat > MO > GenBank), colours pins by the tip's colour group
or by source, rings inexact points and draws their uncertainty circle on hover,
and links both ways: hovering a tip highlights its pin, hovering a pin shows
the card and underlines the tip, clicking a pin scrolls to and flashes the tip.
"Show clade on map" filters the map to a clade until "Show all". The map panel
also downloads the mapped tips as GeoJSON. Tree generation is untouched: none of
this runs in the pipeline or the worker.

## Tree state concurrency (`tree_state.json`)

Every viewer edit — prune, rename, reroot, selection sets, clade annotations —
is a read/modify/write of one whole JSON document, and several of them can be in
flight at once (two tabs, the worker's post-completion hooks, a recompute).
`tree_state_lock(job_dir)` in `tree_edit_service.py` serializes them: an
`flock` on a separate `.tree_state.lock` file, so it survives the atomic replace
of `tree_state.json` and coordinates across Gunicorn processes. It is re-entrant
per thread, so a nested `save_tree_state()` inside a locked block is safe.

Two rules keep it useful:

1. **Load and save inside the same lock.** A load outside the lock produces a
   snapshot that another writer can overtake; saving it later silently reverts
   their edit. Read-only paths (the state GET, the FASTA downloads) need no lock.
2. **Never hold the lock across slow work** — no HTTP, no MAFFT/RAxML, no
   subprocess. Long operations use *reload-at-commit* instead: do the expensive
   work unlocked, then take the lock, reload the latest state, merge in only what
   the operation owns, and save.

`commit_recompute_tree_state()` is the reference implementation of rule 2.
Recompute owns `tree_structure`, `current_tree` and the rooting reapplied to the
new topology; renames, pruned taxa, selection sets and their colours,
`sequence_of_interest`, annotation layers and annotations all come from the
latest state, and annotations are reconciled against the new tree with
`restrict_annotations_to_current_leaves()` (members whose tips vanished are
dropped; one-member annotations and annotations that no longer form a clade are
kept and flagged by the viewer). The MycoMap record refresh and the
iNaturalist/Mushroom Observer source-tip highlighters follow the same pattern:
the remote lookup happens first, the state is read and written under the lock
afterwards.

## Single-level undo of a tree edit (`tree_undo_service.py`)

The viewer's **Undo** button and Ctrl/Cmd+Z take back the last change. There are
two kinds, sharing one visible slot in the toolbar:

**Viewer-only.** Collapsing and expanding clades is phylotree's transient
`node.collapsed` and nothing else. `tree_viewer_phylotree_v2.js` keeps a
one-entry record of the clades a collapse/expand changed and restores it
locally. Nothing reaches the server, and collapse is deliberately **not**
persisted — a reload shows the whole tree again.

**Persisted.** Prune, rename, rotate, every rooting change and annotation
edits are undone by
restoring a file snapshot taken immediately before them. Those operations write
exactly three files:

```text
tree_state.json
tree/tree_pruned.newick
tree/tree_pruned.nexus
```

and everything the viewer shows — topology, pruned membership, renames, rooting,
selection colours, annotations — is derived from them, including the Edited FASTA
download, which `build_edited_fasta_text()` generates on demand from the ORIGINAL
input plus `tree_state.json`. Copying those three files back therefore restores
the whole visible state, and cannot get a branch length wrong the way inverting a
prune (whose unifurcations were spliced out by `_collapse_unifurcations()`) would.

**If you add a file that a tree edit writes, add it to `SNAPSHOT_PATHS`.** An
edit that writes a fourth file would otherwise be half-undone, which is worse
than not being undoable at all. `tests/test_tree_undo.py` pins the list.

Rules the implementation depends on:

- The checkpoint is captured **after** `load_tree_state()` (which may initialize
  and midpoint-root a job that has none yet) and **before** the mutation, and it
  only replaces the previous checkpoint if the mutation succeeded and the handler
  called `checkpoint.commit()`. A failed or no-op edit leaves the earlier, still
  useful checkpoint alone.
- Undo restores the whole snapshot, so any operation that writes tree state and is
  *not* undoable must call `clear_undo_checkpoint()` rather than let a later Undo
  silently revert it. The MycoMap label refresh, the focal sequence, every
  `/api/v1` tree mutation and recompute all do.
- **Annotation saves are undoable** (since 2026-10-20; they used to clear the
  checkpoint). The viewer sends an `undo_kind` (`add`, `delete`, `members`,
  `layer_order`, ...) and the server picks the label from
  `ANNOTATION_UNDO_LABELS`, so annotation text never becomes a label. A save
  that changes nothing keeps the earlier checkpoint. The debounced kinds
  (`layer_style`, `layer_rename`) coalesce: a save of the same kind within
  `COALESCE_WINDOW_SECONDS` of the previous one extends the checkpoint rather
  than replacing it, so one colour-picker drag undoes as a unit. The viewer
  flushes a pending or in-flight annotation save before applying Undo, so a
  late save cannot re-apply what was just undone.
  `/tree/selection_sets` deliberately does not: the viewer saves selections
  automatically right after every prune, so clearing there would disable Undo the
  instant it became useful.
- Recompute is never undoable. It clears the checkpoint when a run is created and
  again in `commit_recompute_tree_state()`, because the new topology is no longer
  the tree the snapshot describes.
- `GET /api/job/<id>/tree/undo` reports `available` (a checkpoint exists) and
  `can_undo` (this caller may apply it) separately, so a read-only visitor is
  never shown an Undo that promises a persisted edit they cannot make. `POST` is
  `mode="edit"`, i.e. the same ownership check as prune.
- One checkpoint per job, consumed on use, expired after seven days on the next
  read. There is no redo.

The Rename modal posts every changed name in **one** request (`{"renames": {...}}`)
for this reason: one request per name would put the checkpoint between the
renames, so undoing "Rename 3 sequences" would give back one of them.

## Claude Review of a Finished Tree

`app/services/tree_analysis_service.py` backs the tree viewer's **Analyze with
Claude** button (`POST /api/job/<id>/analysis/review`). It answers one question
for the user: is this tree worth trusting?

The design point is that **the model does not see the alignment**. Every number —
gap fraction, column occupancy, parsimony-informative count, mean pairwise
identity, support distribution, long-branch outliers — is computed here from
`alignment/alignment_trimmed.fasta` and the current Newick, and only that
summary (median 40 KB, p95 46 KB over an 80-job sample) goes to the API. The
summary is bounded by construction — every list in it is capped at TOP_N — so
prompt size does not grow with alignment size. Counting is work
code does exactly and a language model does slowly; the model is used only for
the judgement of reading those numbers together.

Three blocks beyond the raw statistics carry that judgement further, and each
has its own section in `SYSTEM_PROMPT`; a block and its prompt section must be
changed together.

- **`tree.clade_structure` — which tips group with which.** Without it the
  review could report that a tree was well supported but never say *what* it
  supported, which is the question the user opened the viewer to ask. It lists
  strongly supported clades, outermost first so none contains another, each
  with its support, subtending branch length and up to `CLADE_TIP_LIMIT`
  members. Because that member list is truncated, each group also carries a
  `taxon_label_composition` counted over **all** its tips whenever it is not
  label-homogeneous — a 19-tip clade published eight names, all *Inocybe*,
  while its 15th tip was labelled *Psathyrellaceae*, and nothing in the digest
  said so. Higher-rank labels are counted but marked `above_genus`, because
  *Inocybaceae* inside an *Inocybe* clade is an imprecise label and
  *Psathyrellaceae* is a different family; the code has no hierarchy to tell
  those apart, so it publishes the counts and the prompt asks the reviewer to
  judge. Across 60 jobs, 15% of supported groups are mixed and 69 of those 73
  carry two genus-rank labels rather than one dismissible higher-rank one.
  A group holding more than half the tree is reopened into the
  supported clades inside it: a 2409-tip FastTree job otherwise reduced to one
  group of 2383 tips, true and useless. `one_clade_held_most_of_the_tree`
  records that this happened, so the reviewer knows the groups are
  subdivisions of one clade rather than separate lineages. Reopening costs coverage — tips in no
  supported subclade become unplaced — so the bar is high, and `basis` reports
  which rule produced the groups. A tree with nothing above its support
  threshold falls back to `basis: "topology_only"`, and the prompt forbids
  describing those groups as clades the tree establishes.
- **`provenance` — where each sequence came from.** Read from
  `input_info.json["sequence_metadata"]`, which already records source
  (a user's own read, MycoMap, NCBI), accession, taxon label, locality, and for
  retrieved records the `identity` of the search that pulled them in. Joined
  onto every list that names a sequence, so "three tips have long terminal
  branches" can become "the three long-branch tips are the only user-submitted
  collections in the job". `identity` is a search statistic, **not** a distance
  on this alignment, and taxon labels are unverified: the reviewer may report
  that the dataset's labels and its tree disagree
  (`taxon_labels_in_multiple_groups`, computed over determinate binomials only —
  a `sp.`/`cf.` label in two clades means nothing), but never resolve which is
  right. Absent metadata is reported as absent rather than guessed from names.
  Both label checks read each group's full membership, not its published
  sample; keying them on `tip_names` silently excluded every large clade,
  which is exactly where a mixed label hides.
- **`alignment.excerpts` — the one place residues are sent.** At most two
  windows of at most `EXCERPT_MAX_COLUMNS` columns, cut around the largest
  interior gap of the most internally gapped rows, with clean neighbours beside
  them for contrast. `internal_gap_percent` can say a row has interior gaps;
  nothing computable here says whether they fall at a plausible indel or whether
  the row has slipped out of register against its neighbours, and the advice
  differs. The prompt allows that one judgement and forbids counting,
  estimating or generalising anything from the window.

Three consequences follow:

- **Response time is independent of alignment size.** Metric assembly is ~2 s on
  the largest job in `var/jobs` (2400 sequences x 3300 columns) and a median of
  0.08 s; everything after that is model latency. The clade digest reads tip
  membership in one post-order pass (`_tip_names_by_clade`) rather than calling
  `get_terminals()` per node, which on that tree would be four million
  operations inside a request slot. Alignments past ~12M cells switch to evenly spaced
  column sampling, reported as `column_sampling_applied`.
- **The alignment is restricted to the tips currently in the tree**, so a review
  of a pruned tree does not report statistics for sequences the user removed.
  Viewer renames are passed through so the review names what is on screen.
- **Reviews are cached on a fingerprint of the metrics**, at
  `var/jobs/<id>/analysis/claude_review.json`. Re-opening the viewer replays the
  stored review; only a real change to the tree or alignment, or an explicit
  Re-run, costs a call. A live review of a 119-tip job took **96 s** end to end
  and cost about $0.55 — comfortably inside the 240 s wrapper timeout, but
  above the 60–90 s this document used to quote, so budget accordingly when
  changing the timeout chain.

Support values are classified with the same rules as the viewer's support badge
(`tree_viewer_phylotree_v2.js`), including resolving IQ-TREE's dual
`SH-aLRT/UFBoot` labels, so the review and the badge can never disagree about a
node. Both sides read the *same resolved builder*: `resolve_tree_support_context()`
is what fills `window.TREE_METHOD`, so a recomputed job whose displayed tree was
rebuilt by a different builder cannot classify one way on the badge and another
in the review. The classification is **method-first**: the builder that wrote the file
decides the scale, and the magnitude of the values is consulted only for a
builder neither side recognises. RAxML-NG writes bootstrap values of `0`, `1`
and `0.95` for badly supported clades, and the older "everything ≤ 1 must be a
posterior" rule relabelled those trees as Bayesian. The scale's meaning is sent
with the numbers — FastTree's 0–1 SH-like support in particular is neither a
bootstrap proportion nor a posterior probability, and is routinely misread as
one.

The two implementations are pinned to one another by
`tests/fixtures/support_classification_cases.json`.
`tests/test_tree_analysis_metrics.py` runs every case against `_classify_support()`
in Python and, under `node`, against `window.classifySupportType()` from the
viewer file, so the pair cannot drift apart silently. Add a case there rather
than to either implementation alone.

### Metric contracts worth knowing

- **Column tallies are exact only when the whole alignment was scored.** Past
  `MAX_ALIGNMENT_CELLS` the columns are sampled, and the bare counts
  (`parsimony_informative_columns`, `columns_below_50_percent_occupancy`,
  `all_gap_columns`) are then *absent* — replaced by `*_estimated` siblings
  scaled from the sample, with `column_metrics_are_estimates: true` covering the
  lot. A name without the suffix therefore always means an exact count. The
  viewer's facts strip follows the same rule and labels an estimate as one.
- **Occupancy is non-gap occupancy.** An ambiguous base such as `N` occupies its
  column but contributes no state to the parsimony-informative test, so 100%
  occupancy is not 100% confidently called bases. The ambiguity fields carry
  that separately, and `alignment.occupancy_definition` says so in the prompt.
- **Rooting comes from `tree_state.json`, not from topology.** Dikarya
  midpoint-roots by default, so neither a null `outgroup` nor a root of degree 3
  means the tree is unrooted. `tree.rooting` reports `root_mode`, `root_target`
  and `is_midpoint_rooted`. Two different negatives are kept apart:
  `state_known: false` means the file could not be read, and
  `rooting_known: false` means it was read but carries no rooting information --
  which every rename and prune produces, and which the old code reported as
  *explicitly unrooted*. Only an explicit mode, or an explicit
  `is_midpoint_rooted: true`, licenses a statement about the rooting. The root is
  likewise never counted as a polytomy, and the Newick root's degree is reported
  separately as `file_root_degree` (renamed from `root_degree`, which read as the
  viewer's rooting state).
- **Internal nodes are informative splits, not Newick nodes.** An unrooted binary
  tree written through a rooted Newick root has an artificial root whose two
  children are the two sides of one bipartition. They are merged into a single
  edge, with the two half-lengths summed and the one support label that either
  side carries -- previously they were two nodes, one of them a phantom
  unsupported one, and the edge appeared in the quantiles at half its length.
  `artificial_root_edge_merged` says whether that happened.
- **Long-branch outliers are cut from the positive terminal branches only.** The
  rule is `max(Q3 + 3*IQR, 5*median)` over those, published verbatim as
  `outlier_rule`. On a tree dominated by zero-length tips -- the common shape
  here -- the old quartiles were both zero, the cut collapsed to zero, and a
  40x branch was reported as no outlier at all; the 5x-median floor stops the
  opposite failure, where a tight cluster of tiny lengths makes every slightly
  longer branch a false suspect. Quantiles and branch lengths below 1e-4 keep
  three significant figures rather than rounding to six decimals, for the same
  reason `write_tree_file()` exists.
- **The alignment says what it is.** `alignment_is_tree_builder_input`,
  `alignment_is_trim_output` and `alignment_restricted_to_current_tips` are
  reported rather than assumed. After a recompute the displayed tree came from
  `alignment_pruned_trimmed.fasta`, not from `alignment_trimmed.fasta`, and
  `alignment_pruned_aligned.fasta` is realigned rather than trimmed --
  `columns_removed_by_trimming` is published only for a genuine trim pair (named
  in `trimming_measured_from`) with `trimming_method != none`. When the row set
  was restricted to the displayed tips, `scope_note` says so and says that
  support was estimated on the full builder alignment.
- **IQ-TREE has three support scales, not one.** `UFBOOT` (ultrafast bootstrap,
  strong at 95 and with no conventional moderate band -- the classical 70 does
  not apply), `ALRT` (SH-aLRT only, when `-alrt` ran without `-B`, strong at 80)
  and `ALRT_UFBOOT` (the dual label). `moderate_support_threshold` is null for
  scales with no middle band, and no `at_least_moderate_percent` is published for
  them.
- **Support is stratified by the branch it sits on.**
  `support_by_subtending_branch_length` splits scored splits at `NEAR_ZERO_BRANCH_LENGTH` (1e-5), so weak
  support inside a cluster of near-identical sequences is distinguishable from a
  weakly supported backbone without the model doing the partition itself.
- **A missing branch length is not a zero one.** `zero_length_terminal_branches`
  counts tips whose length is present and non-positive;
  `tips_missing_branch_length` counts tips with no length at all, and those are
  excluded from the quantiles, the total, the outlier cut and the longest-tip
  ranking rather than entered as zeros.
- **Truncated lists carry their totals.** `outlier_tip_count`,
  `identical_sequence_group_count` and `sequences_in_identical_groups_total` are
  computed before the `TOP_N` slice, and each identical-sequence group keeps its
  own `count` plus a `names_truncated` flag.
- **`_validate_review()` enforces the contract, not just key presence.** Ratings
  and severities must be in their `RESPONSE_SCHEMA` enums and every field must
  have its declared type before a reply is cached or rendered. It also enforces
  the 140-character headline, that every `sequences_to_inspect[].name` resolves
  to a tip the viewer is currently showing, and the two rating/severity
  combinations the prompt rules out (`strong` with a high-severity concern,
  `unreliable` with none). A failure here raises `TreeAnalysisUpstreamError` and
  the endpoint answers **502**: the browser's request was fine, the model's reply
  was not. A dataset with nothing to review is still 400. The viewer's
  fallback for an unexpected rating is a neutral grey *Unrated* chip — never the
  "Usable" styling, which would dress a malformed answer up as a favourable one.

### Backends

`CLAUDE_REVIEW_BACKEND` selects how the call is made. Both produce the same
schema-validated review; only the transport differs.

**`cli` (default)** — shells out to the `tree` account's Claude Code CLI. No API
key. The web app runs as `dikarya` and `tree`'s credentials are mode 600, so it
goes through a root-owned sudo wrapper.

The wrapper (`scripts/dikarya-claude-review`) **takes no arguments at all**. It
is called by a process handling untrusted internet input, so every `claude` flag
is pinned inside a file `dikarya` cannot edit — forwarding `"$@"` would hand that
process `--tools Bash` or `--dangerously-skip-permissions`, which is arbitrary
code execution as `tree`. Same reasoning as `dikarya-journal` not forwarding
arguments to `journalctl`. The prompt arrives on stdin, where it can only be
data; the sudoers entry ends in `""` so sudo permits no arguments either.

The pinned invocation is `--tools ""` (no tools — this is one inference call, not
an agent), `--safe-mode` (no CLAUDE.md, skills, plugins, hooks, MCP),
`--strict-mcp-config`, `--disable-slash-commands`, `--no-session-persistence`,
plus `--system-prompt` and `--json-schema` read from root-owned files in
`/etc/dikarya-claude-review/`, and `--max-budget-usd` as a hard spend stop. It
runs from an empty scratch directory so there is no project config to discover
in the first place. Model, effort, timeout and budget arrive as environment
variables and are checked against allowlists before reaching the CLI.

**`api`** — calls the Anthropic API directly with `ANTHROPIC_API_KEY`, using
streaming, adaptive thinking, and `output_config.format` for the same schema.
Faster and cheaper per review; needs a key.

Measured on a 147-sequence job, `cli` backend, Claude Opus 5:

| Effort | Wall clock | Cost | Verdict |
|---|---|---|---|
| `low` (default) | 69–136 s | $0.24–$0.48 | same |
| `medium` | ~200 s | ~$0.39 | same |

Measured end-to-end through the installed wrapper. The spread tracks prompt
size; the high end of each row is a ~27 KB prompt, at or above the largest seen
in a 500-job sample. `medium` at that size leaves only ~40 s under the wrapper's
240 s cap, which is why `low` is the default and why the wrapper's own fallback
was changed to match it — if `env_keep` ever stops propagating
`DIKARYA_CLAUDE_EFFORT`, the fallback must be the path that fits.

Gunicorn's `--timeout 120` does **not** abort these. That timeout is a worker
heartbeat, and the `gthread` worker keeps notifying the arbiter while a request
occupies a thread — `POST /tree/recompute` has returned 200 after 1751 s in this
deployment. The binding limits are the ones in the chain above.

`low` is the default because the request is synchronous and nginx's
`proxy_read_timeout` for `location /` is 300 s. The CLI also carries ~17–28 K
tokens of Claude Code harness context per invocation, cached after the first
call — this is why the `api` backend is cheaper if a key is available.

**Usage accounting.** Every *billed* review appends one JSON line to
`var/logs/claude_reviews.jsonl` (`_append_usage_log()`); cache hits never reach
it, so the totals are what the feature actually consumed rather than how often
the button was pressed. `/admin/monitoring` aggregates the last 30 days from it
via `get_ai_usage()` in `app/monitoring/services.py`. Writing the log is
best-effort and every failure is swallowed — a monitoring line must never cost a
user their review.

A Redis counter enforces a site-wide allowance of 25 new reviews per UTC day;
cache hits do not consume it. The dated key is seeded from the usage log when it
is first created, so deploying the guard partway through a day or restarting
Redis does not reset completed usage. Reservations are not refunded after a
model failure because a timeout or unusable reply may still have incurred cost.
If Redis cannot verify the counter, new reviews fail closed while cached reviews
remain available.

`scripts/dikarya_backfill_review_usage.py` replays reviews already cached on
disk into the log, keyed on `(job_id, ts)` so it is safe to re-run. It writes to
`var/logs`, which is dikarya-owned, so agents cannot run it:

```bash
sudo -u dikarya /var/www/dikarya/.venv/bin/python \
    /var/www/dikarya/scripts/dikarya_backfill_review_usage.py --dry-run
```

Note `/admin/monitoring` is unauthenticated, so these usage totals are public.
They expose no job or user data, but they do reveal how much the feature is
being used.

**Configuration** (unconfigured → button not rendered, endpoint answers 503):

| Variable | Default | Purpose |
|---|---|---|
| `CLAUDE_REVIEW_BACKEND` | `cli` | `cli` or `api` |
| `CLAUDE_REVIEW_WRAPPER` | `/usr/local/sbin/dikarya-claude-review` | Sudo wrapper path (`cli`) |
| `ANTHROPIC_API_KEY` | — | Required by `api` only |
| `CLAUDE_REVIEW_MODEL` | `claude-opus-5` | Model id |
| `CLAUDE_REVIEW_EFFORT` | `low` | `low`–`max` |
| `CLAUDE_REVIEW_MAX_TOKENS` | `32000` | Thinking + output ceiling (`api`) |
| `CLAUDE_REVIEW_MAX_BUDGET_USD` | `1.00` | Per-invocation spend stop (`cli`); capped at `2.00`, see below |
| `CLAUDE_REVIEW_TIMEOUT_SECONDS` | `240` | Hard cap; must stay under nginx's 300 s |
| `CLAUDE_REVIEW_MAX_CONCURRENT` | `2` | Global in-flight ceiling |
| `CLAUDE_REVIEW_MAX_DAILY` | `25` | Site-wide new reviews per UTC day; cache hits excluded |

#### The `$2.00` budget hard cap

`CLAUDE_REVIEW_MAX_BUDGET_USD` is configurable, but not without limit. The value
reaches the CLI through an environment variable that an internet-facing process
sets, so if it could be set to any magnitude then `--max-budget-usd` — the one
control that stops a runaway review from billing without bound — could simply be
configured away. Both layers therefore refuse anything above **$2.00**:

* `CLAUDE_REVIEW_MAX_BUDGET_HARD_CAP_USD` in `app/config.py` (unprivileged;
  canonicalizes the value and falls back to the default with a logged warning),
* `MAX_BUDGET_HARD_CENTS` in `scripts/dikarya-claude-review` (privileged; the
  actual enforcement boundary, which exits 64 rather than falling back).

The two must stay equal; `tests/test_maintenance_script_safety.py` asserts it.

$2.00 is derived rather than chosen for roundness:

* twice the shipped default of `1.00`, so the budget can still be raised
  deliberately for a higher effort setting or an unusually large tree;
* roughly six times the measured cost of a real review — low effort $0.25,
  medium $0.35 on a 147-sequence job;
* and it bounds worst-case site-wide spend at `CLAUDE_REVIEW_MAX_DAILY` × $2.00
  = **$50 per UTC day**, which is the number to re-derive if either value moves.

The two layers do not implement the same grammar and are not meant to. The app
canonicalizes — it tolerates surrounding whitespace and any accepted precision,
and always emits the two-decimal form — while the wrapper accepts only that
canonical form. The invariant is one-directional: everything the app can emit,
the wrapper accepts, so a legal configuration can never fail inside `sudo`.

### Installing the `cli` backend (root)

```bash
install -o root -g root -m 0755 \
    /var/www/dikarya/scripts/dikarya-claude-review /usr/local/sbin/
install -o root -g root -m 0440 \
    /var/www/dikarya/ops/sudoers/dikarya-claude /etc/sudoers.d/dikarya-claude
visudo -c

mkdir -p /etc/dikarya-claude-review
chmod 0755 /etc/dikarya-claude-review
cd /var/www/dikarya
.venv/bin/python scripts/dikarya_export_review_prompt.py system \
    > /etc/dikarya-claude-review/system_prompt.txt
.venv/bin/python scripts/dikarya_export_review_prompt.py schema \
    > /etc/dikarya-claude-review/schema.json
chmod 0444 /etc/dikarya-claude-review/*

sudo /usr/local/sbin/restart-dikarya-web
```

The system prompt and schema live in `/etc` rather than the repo so the web
process cannot rewrite the reviewer's own instructions. They sit in their own
top-level directory rather than under `/etc/dikarya/`, because that directory is
`drwx------ root root` — it holds `dikarya.environment.live` — and the wrapper
runs as `tree`, which cannot traverse it. Loosening the mode on the secrets
directory to fix that would be the wrong trade; a separate directory costs
nothing and leaves it untouched. That makes them a copy,
and copies go stale — `dikarya_export_review_prompt.py --check` compares them
against the code and exits non-zero on drift. Run it after any change to
`SYSTEM_PROMPT` or `RESPONSE_SCHEMA`.

The review runs inside a Gunicorn request slot, and there are only
`4 workers x 2 threads = 8` of them. Flask-Limiter caps one client but cannot
stop eight different users from taking every slot, so Redis enforces a global
ceiling and returns 503 past it. The registry (`dikarya:claude_review:in_flight`)
is a **sorted set of request tokens scored by acquisition time**, not a counter:
entries older than the worst-case transport time plus a 30 s grace are dropped
before the ceiling is checked, so a worker killed mid-review leaks its slot for
one timeout
rather than until a shared expiry, a *rejected* request can no longer postpone
that expiry by touching the key, and there is no counter to drive negative when a
release races an expiry.

A second guard stops the same review being bought twice.
`dikarya:claude_review:lock:<fingerprint>` is taken with `SET NX` before the slot
and before the daily reservation, and released with a delete-if-owned script, so
a double click, a reload mid-call, or two people on a shared link produce one
Claude call and one charge; the duplicate gets **409** with `Retry-After`.

Both lifetimes come from `_max_transport_seconds()`, which is the timeout for the
CLI backend and `(CLAUDE_API_MAX_RETRIES + 1) x` the timeout for the API one. The
Anthropic SDK applies its timeout **per attempt**, so an API review that retries a
529 can legitimately run for two full timeouts; a lifetime of one timeout expired
underneath it and let the next request take the same fingerprint lock and buy the
same review twice -- the one thing this guard exists to prevent. Both
guards degrade to "unlimited" if Redis is unreachable, matching the existing
fail-safe intent -- only the daily spending guard fails closed.

## Runtime & Deployment
- **Environment**: Remote Linux Server
- **Virtual Environment**: `/var/www/dikarya/.venv`
- **Entry Point**: `wsgi.py`
- **System Services (Systemd)**:
    - `dikarya-web.service`: The web application server
    - `dikarya-worker.service`: Asynchronous task worker
    - **Note**: Service runs on `https://127.0.0.1:8000`

## Development Workflow

### Web Application
To run the app in development mode with hot-reloading:

```bash
export FLASK_APP=wsgi.py
export FLASK_ENV=development
flask run --port=5000
```

### Worker
To run the worker in development mode:

```bash
rq worker -u redis://localhost:6379 dikarya-tasks
```

## Debugging & Logging

### Logs
- **Failures (WARNING+)**: `/var/www/dikarya/var/logs/errors.log` — start here.
- **Error Log**: `/var/www/dikarya/var/logs/error.log`
- **Access Log**: `/var/www/dikarya/var/logs/access.log`

`app/services/request_diagnostics.py` records `event=http.request_failed` for
4xx responses on registered application routes and all 5xx responses. Each
record includes method, route template, status, reason code, handler duration,
request size, and the existing request/user/job context. Unknown scanner routes
and static misses are excluded. Collector rejections retain their reason codes,
including CSRF failures before the collector handler runs. It never reads request
or response bodies, query strings, cookies, or authorization headers, and never
consumes streaming responses. Duration covers the handler through response
creation; Gunicorn and the existing SSE events record stream lifetimes.

The browser collector refreshes its CSRF token once through the rate-limited,
non-cacheable `/api/log/client/csrf` endpoint after a 400, then retries the same
bounded report. Persistent delivery failures back off without recursively
reporting themselves. CSRF protection remains enabled on the collector.

The missing-route limiter increments and expires its Redis counter atomically.
A bounded per-process counter provides weaker local protection during Redis
failures. Limiter-generated 429s carry `X-Dikarya-Noise: scanner`, recorded as
`noise=scanner` in Gunicorn access logs so the digest can separate them from
rate limits on real product endpoints without relying on user agents.

Reason codes default to the HTTP status name. CSRF failures distinguish missing,
expired, mismatched, and invalid tokens; v1 errors retain their structured code;
submission validation distinguishes invalid DNA FASTA and IQ-TREE bootstrap
counts. New rejection paths can call `note_request_failure("stable_reason")`
before returning. Pass only developer-defined codes, never exception messages
or submitted values. Both submission endpoints bind the newly minted job id
before database persistence and enqueueing, so failures there remain traceable.

`event=auth.login_failed` and `event=auth.registration_failed` expose failures
that return 200 or redirect instead of an HTTP error. Known login accounts use
their internal id; submitted email/password values are not logged. Successful
sign-ins and registrations have corresponding INFO events.

Browser reports include `server_request_id` from a failed same-origin API
response's `X-Request-Id`, separately from the collector request's `req`. Search
that id in `errors.log` and `access.log` to link the browser and server failures.
They also carry `client_release`, HTTP method/status, elapsed milliseconds,
browser-reported online state and page visibility. These are bounded,
untrusted diagnostic hints; `online=true` does not prove server reachability.
The existing expected-4xx exclusions remain in the browser collector because
the server now records those outcomes. Deduplication is scoped to the client,
failed request and page release, so one user's error cannot suppress another
user's report (anonymous clients sharing an IP still share a dedup scope).

### Troubleshooting
- **500 Server Errors**: Check the error log for stack traces.
- **Route Changes**: If you add or modify routes (e.g., adding `user.clear_jobs`), you **MUST** reload the Gunicorn server for changes to take effect.
    - Find the Master PID: `ps aux | grep gunicorn`
    - Send HUP signal: `kill -HUP <MASTER_PID>`
