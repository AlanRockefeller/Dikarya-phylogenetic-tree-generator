# AGENTS.md

This file provides guidance to coding agents, including Claude Code (claude.ai/code),
when working with code in this repository. `CLAUDE.md` is a local symlink to this file.

## What This Is

Dikarya is a Flask web application for fungal phylogenetic analysis. Users submit DNA sequences (FASTA or GenBank accessions), which are run through a configurable bioinformatics pipeline (alignment → trimming → tree building) via background workers, with real-time status updates via Server-Sent Events. Results are displayed in an interactive tree viewer.

## Commands

```bash
# Activate the virtual environment first
source .venv/bin/activate

# Tests: always invoke pytest through the project interpreter. Calling
# .venv/bin/pytest directly can omit the repository root from sys.path and make
# collection fail with "ModuleNotFoundError: No module named 'app'".
.venv/bin/python -m pytest

# Database migrations
flask db migrate -m "description"
flask db upgrade

# Run web app (dev)
export FLASK_APP=wsgi.py
export FLASK_ENV=development
flask run --port=5000

# Start background worker (required for job processing)
flask run-worker

# Start metrics collector
flask run-metrics

# Check whether any job is running BEFORE restarting the worker (which kills them).
# Exits 1 and lists the jobs if any are in flight.
flask jobs-in-flight

# Reconcile Postgres against RQ, then mark long-abandoned jobs as failed. Each
# stuck job keeps an SSE stream alive, and every open stream holds one of the
# (workers x threads) request slots, so leaving them can make the site stop
# responding. Always dry-run first. Connects to production PostgreSQL
# (escalated/outside-sandbox).
flask reap-stuck-jobs --older-than-days 1 --dry-run
flask reap-stuck-jobs --older-than-days 1

# After explicit user approval only: add a What's New changelog entry.
# This connects to production PostgreSQL, so run it with escalated/outside-sandbox
# permissions on the first attempt rather than trying it in the sandbox first.
source .venv/bin/activate && scripts/dikarya_whats_new.py add --title "Title here" --body "Description of what changed." --category feature
# Categories: feature, fix, improvement, update

# List existing What's New entries (also requires production PostgreSQL access,
# so use escalated/outside-sandbox permissions on the first attempt)
source .venv/bin/activate && scripts/dikarya_whats_new.py list
```

Production runs under systemd as `dikarya-web.service` (Gunicorn) and `dikarya-worker.service` (RQ worker). Agents can restart these services via the sudo wrappers documented in the "Restarting Dikarya services" section below — do not ask for permission, just run the appropriate wrapper after changes that require it. **Restarting the web service is safe; restarting the worker kills any job that is currently running — check first (see "Restarting Dikarya services").**

## Architecture

### Pipeline Steps (in order)

`INPUT → ORIENT → BLAST → ALIGN → TRIM → TREE → POST`

ORIENT (sequence orientation), BLAST (homolog search), and TRIM are optional. The tree viewer at `/job/<id>/view` allows post-hoc pruning, rerooting, and renaming.

### Services (`app/services/`)

Each bioinformatics step has its own service module. All external tool invocations go through `subprocess_utils.py`. Input validation and path safety live in `security_utils.py`. The `access_control.py` module enforces job ownership.

### Job Parameters

`app/models.py` defines the dataclasses: `JobParams`, `AlignmentParams`, `TreeBuilderParams`, `TrimmingParams`. These are serialized to `var/jobs/{job_id}/input_info.json`.

### File Layout on Disk

Verified against all ~10,900 job directories. The previous version of this block
listed `aligned.fasta`, `trimmed.fasta`, `tree/tree.nexus` and a root-level
`blast_results.json`, none of which the pipeline has ever written — the v1 API's
artifact map had copied the same wrong paths and those downloads always 404'd.

```
var/jobs/{job_id}/
  input_info.json          submitted params + the ORIGINAL submitted FASTA
  tree_state.json          viewer state: pruning, renames, rooting
  input/input_raw.fasta    the PROCESSED input (deduped/oriented/BLAST-augmented)
  blast/blast_results.json
  alignment/alignment_raw.fasta          aligned, untrimmed
            alignment_trimmed.fasta      what the tree builder consumed
            alignment_trimmed_report.html   trimAl -htmlout (gzipped at rest)
            alignment_pruned*.fasta      recompute's derived set
  tree/tree_original.{newick,nexus}
       tree_pruned.{newick,nexus}
       tree_metadata.json
  logs/{pipeline,alignment,tree_builder}.log
  social/preview.json, preview-<key>.png   link-preview cache (safe to delete)
```

**`input_info.json["sequence"]` is not a duplicate of `input/input_raw.fasta`.**
The first is exactly what the user submitted; the second is what the pipeline
derived from it after dedup, orientation and BLAST augmentation. They differ in
43% of jobs (records both added and removed). Recompute and the
restore-removed-duplicates endpoint both need the original, so do not "dedupe"
these against each other.

### Compressed artifacts

Large cold artifacts are stored gzipped. **Never `open()` a job artifact
directly** — go through `app/services/artifact_storage.py`, which resolves
`foo.fasta` to `foo.fasta.gz` transparently:

| Instead of | Use |
|---|---|
| `open(p)` | `open_artifact(p, "rt")` |
| `p.is_file()` | `artifact_exists(p)` |
| `p.stat().st_size` | `artifact_size(p)` (uncompressed size) |
| `p.read_bytes()` | `read_artifact_bytes(p)` |
| `send_file(p)` | resolve first; send decompressed bytes for a `.gz` |

The plain file always wins when both forms exist, so a step that rewrites an
artifact just writes plain as before — call `discard_gzipped_form(p)` first so
the stale archive does not linger. Currently gzipped: the trimAl HTML reports
and the aligned/trimmed FASTAs. Deliberately left plain: `input_raw.fasta`,
`tree_state.json` and `input_info.json`, because each is rewritten in place by a
normal user action (add sequences, every viewer edit, recompute).

`scripts/dikarya_reclaim_job_space.py` applies all of this retroactively and
runs weekly from `ops/cron/dikarya-reclaim-job-space`:

```bash
.venv/bin/python scripts/dikarya_reclaim_job_space.py --dry-run   # always first
.venv/bin/python scripts/dikarya_reclaim_job_space.py --apply
```

Jobs touched within `--min-age-hours` (default 24) are skipped, so a live run is
never disturbed. The passes (`scratch`, `logs`, `json`, `reports`, `alignments`)
are independent and individually selectable with `--passes`.

### Writing to var/jobs

`var/jobs` is `dikarya`-owned but **group-writable**, and the `tree` account is
in the `dikarya` group, so agents can run maintenance scripts against it
directly. Two things make that hold:

- Directories carry setgid (`chmod g+ws`), so a new job directory inherits group
  `dikarya` rather than the creating process's primary group.
- `dikarya-web`, `dikarya-worker` and `dikarya-metrics` run with `UMask=0002`
  via `/etc/systemd/system/<unit>.service.d/umask.conf` (source:
  `scripts/dikarya-umask.conf`), so the files they create are 0664 / 2775
  instead of 0644 / 0755. Without it a chmod pass would be undone by the next
  thing the pipeline wrote.

**A session that predates the group grant will still be denied.** Supplementary
groups are stamped at login, so an agent started from an older shell inherits
the old set — restarting the CLI inside that shell changes nothing, it takes a
fresh login. Check with `id` before concluding the permissions are wrong.

Code that writes a job artifact atomically (mkstemp → `os.replace`) must set the
mode explicitly, because mkstemp creates 0600. Preserve the target's existing
mode when it has one and fall back to `default_file_mode()` from
`app/services/artifact_storage.py` when it does not — never a hardcoded 0644.
`tree_state.json` is the cautionary tale: its creation path hardcoded 0644 and
every later save *preserved* that, so the one file every viewer edit rewrites
stayed group-unwritable in a job directory where everything else was 0664.

## Restarting Dikarya services

### Guarded worker wrapper (installed 2026-09-28)

`scripts/WORKER_RESTART.md` documents the root-owned guarded wrapper and the
graceful-shutdown drop-in. Both are installed for all three workers
(`dikarya-worker`, `dikarya-worker-high2`, `dikarya-worker-bulk`), so
`restart-dikarya-worker` no longer SIGKILLs blindly: an idle queue restarts at
once and a busy one gets the report below. The Redis pre-check further down is
still a cheap first look. The separately granted `restart-dikarya-worker-bulk`
handles bulk jobs. The installed wrapper is a copy: after editing
`scripts/restart-dikarya-worker`, a human must re-install it (both
`/usr/local/sbin/restart-dikarya-worker` and
`/usr/local/libexec/dikarya-worker-restart`) before the change takes effect.

The guarded wrapper prints JSON with owners, job details, elapsed time and a
timeout budget (not an ETA). Exit 75 means **show the report to the user and ask
whether to interrupt or wait**. Do not automatically confirm. Only after the
user explicitly approves losing those jobs' current work, send the exact
printed `INTERRUPT <job-ids>` line on stdin. Changed IDs require a fresh choice.
Exit 78 means a failed safety/configuration check (including a high2 or
voucher worker that is still `deactivating`/`activating`); do not bypass it. A
unit that is `activating` only because it is crash-looping (SubState
`auto-restart`) holds no job and does not block the restart. Exit 70 after an
approved interrupt means some kills failed: the printed `interrupted` units
lost their jobs, the `kill_failed` ones may still be running theirs, and
nothing was restarted -- report both lists to the user. Exit 70 with
`thaw_failed` means those units may still be frozen (their jobs stalled);
report it and have a human run the printed `systemctl thaw`. Exit 0
means restart requested, not necessarily finished: verify worker state/logs.
An idle-check race drains the newly started job safely in the background.

For a requested restart **after the current bulk job**, use
`sudo /usr/local/sbin/restart-dikarya-worker-bulk-when-idle` once installed
(see `scripts/WORKER_RESTART.md`). It schedules a graceful systemd restart,
returns immediately, and never authorizes interrupting work. Queued jobs resume
after restart. Its exit 75 means another scheduling request is being checked,
not a request for interruption approval. Exit 0 means scheduled or an existing
service operation is pending; verify the new MainPID and worker startup logs.
Do not repeatedly signal a draining RQ worker: its second SIGTERM forces exit.

Agents may restart the Dikarya systemd services when needed after making changes. The `tree` user has limited passwordless sudo access to three root-owned wrapper scripts only:

```bash
sudo /usr/local/sbin/restart-dikarya-web
sudo /usr/local/sbin/restart-dikarya-worker
sudo /usr/local/sbin/restart-dikarya-metrics
```

Use these wrappers instead of running sudo systemctl restart ... directly.

The most commonly needed restart is:

sudo /usr/local/sbin/restart-dikarya-web

Run this after changes that affect the web application runtime, routes, views/templates, Python application code, configuration read by the web process, dependencies, or other behavior served by the Dikarya web app.

Use the worker or metrics restart wrappers only when the change affects those specific background services.

### Always check the restart wrapper's exit code

`restart-dikarya-web` does not just restart the unit — it then polls
`http://127.0.0.1:8000/health` until the app actually serves, and **exits
non-zero if it does not**. That check exists because `systemctl restart` returns
when *systemd* is satisfied, which is not the same as Dikarya being able to
answer a request: Gunicorn does not import the application until traffic
arrives, so a module that fails to import survives a "successful" restart (this
is the 2026-08-14 incident described below). The wrapper's curl forces that
first import while you are still watching.

A non-zero exit means **the site may be down right now**. Do not move on, and do
not simply re-run it:

| Exit | Meaning | What to do |
|---|---|---|
| 0 | Restarted and healthy | Continue. |
| 64 | Arguments were passed | The wrapper takes none, by design. |
| 69 | Restarted but never became healthy | **The site is down.** Read the journal lines the wrapper printed, then `sudo /usr/local/sbin/dikarya-journal web 200`. Usually an import error or a bad config value — fix it and restart again. |
| 70 | `systemctl restart` itself failed | systemd refused or failed the restart; read the `systemctl status` lines the wrapper printed, then `sudo /usr/local/sbin/dikarya-journal web 200`. (A missing `sudo` is exit 77, not this.) |
| 75 | Serving, but `/health` reports 503 | The restart worked and the code imported; a dependency (database, filesystem) is unhealthy. Restarting again will not fix it. |
| 77 | Not run as root | Re-run as `sudo /usr/local/sbin/restart-dikarya-web`. |

Do not mask the exit code — no `|| true`, and if you pipe the output, keep
stderr and check `${PIPESTATUS[0]}`.


### Run the preflight import check before any restart

```bash
scripts/dikarya-preflight && sudo /usr/local/sbin/restart-dikarya-web
```

It imports the modules the web and worker processes need and exits 1 with the
traceback if any of them fails. Gunicorn does not import worker code until a
request arrives, so an import error survives a "successful" restart and only
appears when a user hits it.

This is not hypothetical: on 2026-08-14 `app/workers/tasks.py` was deployed
importing a name `app/services/log_context.py` did not define yet. Because
`enqueue_job()` imports the task module inside the request handler, `POST
/api/job` returned 500 for 3.5 hours and seven queued jobs died in the worker
with RQ's misleading `ValueError: Invalid attribute name: run_phylo_job` — which
is what `import_attribute()` reports when the module behind the name will not
import. The preflight catches exactly this, and costs about a second.

Add new must-import modules to the list inside the script rather than replacing
it. The script deliberately does not call `create_app()`, which needs the
root-only `SECRET_KEY`, so it runs fine as `tree`.

### Restarting the worker kills running jobs

`restart-dikarya-worker` SIGKILLs the RQ work horse. Any job mid-run loses its work
— a user's alignment or tree simply dies partway through, and the killed process
never reaches the `except` block that would mark it failed, so its database row is
left stranded. This has really happened: on 2026-07-28 two agent-initiated worker
restarts killed two jobs mid-MAFFT (0-byte `alignment_raw.fasta`), and they sat at
`running` for nine days.

**Always check before restarting the worker:**

```bash
flask jobs-in-flight    # exits 1 and lists them if any job is live
```

**Agents usually cannot run that command.** It calls `create_app()`, which
requires `SECRET_KEY` from `/etc/dikarya/dikarya.environment.live` — a root-only
file. Use the equivalent Redis check instead; all six must print `0` before you
restart the worker. Redis requires a password (since
`ops/deploy/2026-11-11-redis-auth-nginx-buffers.sh`: RQ unpickles queued jobs,
so an open Redis meant code execution as `dikarya` for every shell user), so
load the tree account's copy first; a `NOAUTH` error means you skipped it:

```bash
set -a; . ~/.dikarya/redis.env; set +a     # REDIS_URL + REDISCLI_AUTH
redis-cli LLEN rq:queue:phylo_high   ; redis-cli ZCARD rq:wip:phylo_high
redis-cli LLEN rq:queue:phylo_bulk   ; redis-cli ZCARD rq:wip:phylo_bulk
redis-cli LLEN rq:queue:voucher_sync ; redis-cli ZCARD rq:wip:voucher_sync
```

`voucher_sync` is served only by `dikarya-worker-voucher`
(`scripts/dikarya-worker-voucher.service`, own `var/logs/worker-voucher.log`),
which is `PartOf=dikarya-worker.service`, so `restart-dikarya-worker` restarts
it too. Since 2026-11-11 the installed guarded wrapper includes `voucher_sync`
in its report and consent whenever that unit is running (each job carries a
`queue` field), and the unit has the graceful drop-in (`KillMode=mixed`,
`TimeoutStopSec=infinity`), so a restart drains a running scan instead of
killing it. The wrapper refuses (78) if that drop-in is ever removed.

`rq:queue:<name>` is the pending queue and `rq:wip:<name>` is RQ's
StartedJobRegistry, so a non-zero `wip` means a job is executing *right now* and
restarting will kill it.

**phylo_high has two workers**: `dikarya-worker` and `dikarya-worker-high2`
(`scripts/dikarya-worker-high2.service`, 1 thread, its own
`var/logs/worker-high2.log`). The second is `PartOf=dikarya-worker.service`, so
`restart-dikarya-worker` restarts both and neither can keep running stale code
after a deploy. The check above is per queue, so it already covers both, and
`rq:wip:phylo_high` can now read 2. Re-run the check immediately before the restart, not
once at the start of a long task — a job can arrive in between.

If anything is in flight, wait for it to finish unless the user has accepted
losing that work. The web wrapper needs no such check — restarting Gunicorn only
drops in-progress HTTP requests (and briefly returns 502).

As a backstop, the worker reconciles Postgres against RQ on startup
(`app/services/job_reconcile_service.py`), so a job killed this way is marked
failed on the next boot rather than stranded forever. That limits the damage; it
does not give the user their tree back.

Do not attempt to use sudo for anything else. The tree user is intentionally restricted and should not be able to open a root shell, run arbitrary systemctl commands, edit sudoers, or restart unrelated services.

## Running a MycoMap BLAST yourself (agents)

For sequence-identification work, **use MycoMap BLAST rather than NCBI BLAST
directly**. MycoMap.org returns MycoMap's own database (iNaturalist/Mushroom
Observer sequences, many never deposited in GenBank) *and* an NCBI search in
one result, and NCBI's own URL API can sit in `WAITING` for half an hour.

The `tree` account has its own copy of the MycoMap.org key in
`~/.dikarya/mycomap_org.env` (mode 600, one line `MYCOMAP_ORG_API_KEY=...`;
added 2026-12-17). The production copy in
`/etc/dikarya/dikarya.environment.live` is root-only. Load the key into the
environment and call the same service function the Tree Builder uses. Never
echo, log or paste the key:

```bash
set -a; . ~/.dikarya/mycomap_org.env; set +a
.venv/bin/python - query.fasta <<'EOF'
import sys, json; sys.path.insert(0, '.')
from app.services.mycomap_org_service import search_from_query
r = search_from_query(open(sys.argv[1]).read(), min_identity=75, max_sequences=250,
                      time_budget=300)
print(r['result_url'], r['local_count'], r['ncbi_count'], r['pending_sources'], r['errors'])
json.dump(r, open('hits.json', 'w'), default=str)
EOF
```

- One query sequence per call, 50-20,000 bp. `max_sequences` is rounded up
  to 50/100/250/500.
- Each hit in `r['sequences']` has `name`, `sequence`, `hit_source` (`local`
  or `ncbi`), `accession`, `identity`, `query_cover`, `taxon` and `location`.
  `identity` is BLAST identity over the aligned region only, so read it
  together with `query_cover`.
  `r['result_url']` is the mycomap.org page for the same search.
- Inside the sandbox, list `mycomap.org` and `eutils.ncbi.nlm.nih.gov` in
  `allowed_domains`.
- A `DEGRADED ncbi_pacing_unavailable` warning only means Redis is
  unreachable from the sandbox. It falls back to local pacing and is harmless.
- `search_availability()` refuses for 10 minutes after a 401/403. If the key
  is refused, it has been revoked or disabled at mycomap.org/admin/api-keys.
  Tell the user; do not retry in a loop.

## What's New / Changelog System

The "What's New" page at `/whats-new` shows changelog entries stored in PostgreSQL, linked from the global bar's What's New menu and the footer (both defined in `app/navigation.py`; see "Site navigation" below).

**When you (an agent) make a major user-visible change, draft a What's New entry but do not add it yet.** Do not add an entry for minor changes. Draft the title, body, and category, then ask the user exactly: **"Add this to What's New?"** Only after explicit approval, add it — see the `whats-new` skill for the exact command, categories, and troubleshooting.

If the user directly asks to "add," "update," "publish," or "announce" something in What's New, that request itself is explicit approval. Do not ask for a second confirmation; choose the appropriate title, body, and category, then publish the entry.

The add and list commands connect to the production PostgreSQL database and require escalated/outside-sandbox permissions on the first attempt — see the `whats-new` skill for the exact invocation and verification steps.

## Site navigation

Both layouts render one shared shell: a global bar (Journal | Workbench switcher, What's New, My Jobs, account menu), a tab row for the active section, and a footer. `journal/base_journal.html` is plain CSS and `base_modern.html` is Tailwind, but the shell is the same in both:

- `app/navigation.py` defines the structure.
- `templates/partials/site_{global_bar,local_nav,footer,theme}.html` holds the markup.
- `static/css/site_shell.css` holds the styles.

- **Add a tool or page in `app/navigation.py`, not in a template.**
  - `JOURNAL_NAV` and `WORKBENCH_NAV` drive the tabs.
  - `FOOTER_COLUMNS` drives the footer.
  - A Workbench item also needs a `description` and an `icon`, because `workbench_tools()` turns the same list into the cards on `/workbench`.
- **Items name endpoints, not URLs.** An item whose endpoint is not registered falls back to its `fallback` or is left out, so the config can name a page before it exists.
- **A page Flask does not serve gets a `url` instead of an `endpoint`.** The iNaturalist Label Generator at `/labels` is a separate app, not another name for Voucher Labels; it appears as Herbarium Labels. A `url` item is never marked active. Do not add a Flask route at `/labels`.
- **An item with `children` is a menu tab**, such as Label Tools (Herbarium Labels, Voucher Labels and Voucher Sync). It is a button, not a link, and a mouse opens it on hover. It is marked `aria-current="true"` when one of its children is the current page, and each child still gets its own Workbench card. Its panel sits in the nav row outside the scrolling tab strip, which would clip it. `site_local_nav.html` places the panel under its tab, and the global bar's menu script handles opening and closing.
- **Active state is computed on the server.**
  - The section comes from the blueprint: `journal`, otherwise Workbench.
  - The tab comes from the endpoint plus the item's `also` list.
  - `aria-current` is `"page"` on the item's own page and `"true"` on a page it owns through `also`.
  - Do not reintroduce per-template `nav_*` or `subtitle` blocks. The layouts do not declare them, so Jinja would silently ignore them.
- **`site_nav` is a callable cached on `g`**, so pages that do not render the shell never run the My Jobs count query. The badge counts queued or running jobs from the last 7 days, so a stranded job cannot pin it, and it fails open like the What's New badge.
- **`site_shell.css` is plain CSS because Journal pages do not load Tailwind.**
  - Every class is `dk-` prefixed.
  - Resets are wrapped in `:where()` so component rules win.
  - Dark mode is keyed on both `.dark` (Tailwind) and `[data-theme="dark"]` (journal.css).
  - Bump its `?v=` in both layouts whenever it changes. Static files are cached, and the same goes for `journal.css`.
- **`partials/site_theme.html` must come first in `<head>`.** It sets both `.dark` and `data-theme` before first paint, and exposes `window.dikaryaTheme`. `localStorage['theme']` only ever holds `"light"` or `"dark"`; System means the key is absent. Never store `"system"`, because a page cached from before the shell reads any non-`"dark"` value as light.
- **The account menu (signed in) and the signed-out menu share** the `theme_group()` and `help_and_updates()` macros in `site_global_bar.html`. Change them there so the two menus cannot drift apart. On phones both menus also carry What's New, whose bar button is hidden below 768px.
- **Gold is reserved** for the active switcher segment, the active-tab underline and badges. Nothing in the navigation is a gold button.
- **The shell stays below modals.** `.dk-header` is `z-index: 45`: above the tree viewer's sticky status dock (40), below the `z-50`/`z-[60]` modals and the expanded tree view (990). The Label Tools panel is page-level at 46. Do not raise either above 49, or the bar covers the top of every modal and stays clickable behind it.

## Error pages and outages

Since 2026-12-08 Dikarya answers its own errors (before that, Werkzeug's bare
"Internal Server Error" page and nginx's "502 Bad Gateway").

- **`app/error_pages.py`** handles 404/500/503 for the whole app: JSON under
  `/api/` (the v1 envelope under `/api/v1/`), `templates/errors/error.html` for
  a browser, one line of text otherwise. The page is **standalone on purpose**:
  no layout, no site shell (its My Jobs badge queries the database), no
  `url_for()`, because the 503 case is exactly when PostgreSQL is gone. A 404
  renders the same page for every path, so a honeytoken still looks ordinary.
- **A database outage is a 503, not a 500.** `is_database_unavailable()` in
  `app/services/error_responses.py` recognises PostgreSQL being unreachable
  (connection refused, restarting, shutting down) -- and deliberately *not* a
  statement timeout or deadlock, which stay 500s. Both the app-level handler
  and the API's `_server_error()` use it, answering `code: database_unavailable`
  with `Retry-After`, logged at WARNING (`EXPECTED_SERVER_FAILURE_CODES`). Job
  40ck's submission failed this way during a package upgrade.
- **The Tree Builder retries a job submission only on that code**
  (`fetchJobSubmission()` in `sequence_entry.html`, up to 4 minutes, with a
  countdown). It is safe because the job row is the first write and a refused
  connection means it never committed. Never extend the retry to 502/504: those
  may have reached the server first, and a retry would duplicate the job.
- **The 404 page is an interactive simulation**, not an illustration:
  `static/js/mycelium_sim.js` grows a dark-field mycelium (tip growth,
  branching behind septa, anastomosis, nuclear migration, clamp connections
  after Sci. Rep. 13:10132), loaded only when `kind == 'not_found'`. Its
  headline is drawn per request from `NOT_FOUND_TITLES` in `app/error_pages.py`.
  The page stays standalone: the script needs no API and no database.
- **A plain `abort(503)` is not a database outage** (dosage data missing, a
  Redis lock): it gets the "busy" page, which never auto-reloads -- `/health`
  would be fine and the page would reload in a loop.
- **nginx serves `app/static/errors/unavailable.{html,json}` for 502/504** on
  `location /` only (`ops/nginx/dikarya`: a `map` on `$uri` picks JSON under
  `/api/`). nginx cannot render Jinja, so that page is the same design by hand:
  change it with `errors/error.html`. Both share `static/css/error_pages.css`
  and `static/js/error_pages.js` (bump `?v=` in both pages), which nginx serves
  itself, so they load while Gunicorn is down. The outage pages poll `/health`
  and reload when it answers 200.

## Claude Review ("Analyze with Claude")

The tree viewer's **Analyze with Claude** button posts to
`/api/job/<id>/analysis/review`, backed by
`app/services/tree_analysis_service.py`. Design details are in
`ARCHITECTURE.md`; the rules that matter when editing it:

- **Never send the alignment itself to the API.** Every statistic is computed in
  `summarize_alignment()` / `summarize_tree()` and only that summary is sent.
  This is what keeps the call fast and the numbers correct — do not "simplify"
  it by pasting FASTA into the prompt.

  The one sanctioned exception is `build_alignment_excerpt()`: at most two
  windows of at most `EXCERPT_MAX_COLUMNS` columns, cut around the largest
  interior gap of the most internally gapped rows, with a few clean neighbours
  beside them. It exists because no statistic separates a real indel from a row
  that has slipped out of register, and the fix differs. It is bounded on
  purpose and the prompt forbids counting anything from it — widening it into
  "just send the whole alignment" is the change this rule is here to prevent.
- **The review sees more than statistics now, and each extra block has a rule
  attached.** `tree.clade_structure` is the only thing that says which tips
  group together (strongly supported clades, outermost first, with a
  shape-only fallback that must never be described as supported), and
  `provenance` carries each sequence's origin from
  `input_info.json["sequence_metadata"]` — including the `identity` of the
  search that retrieved a reference, which is **not** a distance on this
  alignment. Taxon labels there are unverified: the reviewer may report that
  the labels and the tree disagree, never resolve which is right. If you change
  what these blocks contain, change the matching section of `SYSTEM_PROMPT`
  in the same edit.
- **Support classification must stay in step with the viewer.**
  `_classify_support()` mirrors `window.classifySupportType()` in
  `tree_viewer_phylotree_v2.js`. Change one and you must change the other, or
  the review and the on-screen support badge will disagree about the same tree.
  Both are driven by the tree-building method first and by the value shape only
  for an unrecognised method, both take the same `alrt_only` flag (IQ-TREE run
  with `-alrt` and no `-B` writes single SH-aLRT values, not UFBoot ones), and
  both are run over `tests/fixtures/support_classification_cases.json` by
  `tests/test_tree_analysis_metrics.py` — add a case there. `iqtree_fast` is
  declared `ALRT` outright rather than relying on that flag, because it can
  never produce a UFBoot value. The builder itself
  is resolved once, by `resolve_tree_support_context()`, which is what fills
  `window.TREE_METHOD`; do not resolve it separately in the template.
- **The `pipeline` block reports what the builder DID, not what was asked.**
  Four fields are deliberately not bare numbers, and each has a matching
  paragraph under "WHAT THE RUN ACTUALLY DID" in `SYSTEM_PROMPT`:
  `substitution_model` is the model that was *fit* (`model_selected`), with the
  request published beside it as `substitution_model_requested` only when the
  two differ — citing the request reported "MFP", which names no model, and
  called a GTR+G job GTR+G when it ran as GTR+F+G4. `tree_search` plus
  `tree_search_note` declare a deliberately limited search; the note is written
  self-contained so it still steers a review when the installed prompt copy is
  older than the field. `bootstrap_replicates` is a sentence whenever the
  builder did not run the requested count. For RAxML-NG, it reports the exact
  number of replicate trees written and whether AutoMRE declared convergence;
  old jobs recover both from `raxml_run.raxml.bootstraps` and `.log`.
  `bootstrap_metrics` names every metric computed, but only the
  first one's values are in the context, so the transfer-bootstrap numbers must
  never be quoted.
- **Bump `REVIEW_SCHEMA_VERSION`** whenever the prompt or the metric set changes
  in a way that makes an already-stored review misleading. Cached reviews at a
  different version are ignored rather than shown.
- **`scripts/dikarya-claude-review` must never forward arguments to `claude`.**
  It is invoked by a process handling untrusted internet input; `"$@"` there
  means `--tools Bash` and arbitrary code execution as `tree`. Every flag is
  pinned in the wrapper, the prompt comes in on stdin, and the sudoers entry
  ends in `""` so sudo permits no arguments either. If you need a new knob, add
  an environment variable with an allowlist check — do not add a parameter.
- **Sampled column metrics must never be published under an exact-count name.**
  When `column_metrics_are_estimates` is true the bare counts are omitted and
  only `*_estimated` fields are sent. Do not "restore" the plain names for
  convenience — the whole point is that a name without the suffix is always an
  exact tally.
- **Rooting comes from `tree_state.json`, never from topology.** A root of
  degree 3 and a null `outgroup` are both perfectly normal on a midpoint-rooted
  tree, which is the Dikarya default. If the state cannot be read, report the
  rooting as unknown.
- **Re-export the prompt files after editing `SYSTEM_PROMPT` or
  `RESPONSE_SCHEMA`.** The wrapper reads them from `/etc/dikarya-claude-review/`
  (root-owned, so the web process cannot rewrite the reviewer's instructions),
  which means they are a copy that can drift. `scripts/dikarya_export_review_prompt.py
  --check` fails on drift; re-run the two export commands in `ARCHITECTURE.md`.
- The default backend is `cli` (no API key; needs the root-owned wrapper
  installed). `CLAUDE_REVIEW_BACKEND=api` uses `ANTHROPIC_API_KEY` instead —
  put that in `/etc/dikarya/dikarya.environment.live`, **not** in a `.env` at
  the repo root, which crashes Gunicorn.
- The call is synchronous and holds a Gunicorn request slot for ~90–100s (a
  measured 119-tip review took 96s), inside
  nginx's `proxy_read_timeout 300`. The timeout chain (wrapper 240s < subprocess
  260s < nginx 300s) and the Redis concurrency ceiling are load-bearing. Do not
  remove them or raise the timeout past nginx.
- **A full ceiling answers 503 with `Retry-After`** (`TreeAnalysisBusy`: when the
  oldest running review should finish, 10-60 s), and a duplicate answers 409
  with one; the viewer waits either out and asks again by itself, with a
  countdown, for up to 4 minutes. Those waits do not count against the
  4-per-minute/40-per-hour limit (`deduct_when`), only against a 120-per-hour
  ceiling, and the busy 503 logs at WARNING (`reason=claude_review_busy`, in
  `EXPECTED_SERVER_FAILURE_CODES`), not ERROR. Every internal `/api/` rate-limit
  breach answers JSON with `Retry-After` (`on_breach` in `app/extensions.py`);
  Flask-Limiter's own HTML 429 surfaced as "Review failed: 429".

## Embedded estimator (`/test/embed`)

`/test/embed` is the Alkaloid Content Estimator without the Dikarya shell,
styled to match novel-health.com, which frames it. Details and the host-page
snippet are in `ARCHITECTURE.md`. Rules that matter when editing it:

- **It is the only page that may be framed.** It sends CSP `frame-ancestors`
  from `DOSAGE_EMBED_FRAME_ANCESTORS`, and `_set_security_headers()` drops
  `X-Frame-Options: DENY` only for a response that names frame-ancestors. Do
  not widen this to other routes or put `*` in the list.
- **`test.html` and `dosage_embed.html` share `dosage_calculator.js`**, so an
  element ID added to one must be added to the other (a test fails otherwise).
  The one exception is `#dosage-strength`, which only the embed has.
- **The comparison chart is descriptive, never dosing.** It places the
  result among published measurements (`_reference_distribution()` in
  `app/dosage/service.py`); do not add dose thresholds or "effects" bands to
  it, and do not plot range-only rows as midpoints.
- **The strength scale is the only part that turns milligrams into an
  experience, and it is on the embed only.** Novel Health asked for "How
  strong might this feel?" on 2026-12-09: levels 1 (microdose) to 10 (the
  strong end of common use), plus 11 (likely unpleasant). The cut-offs and
  wording are in `STRENGTH_SCALE` in `app/dosage/service.py`, and
  `dosage_calculator.js` only draws them. `/test` has no `#dosage-strength`,
  so the script skips the card there. Keep it that way unless the owner asks
  otherwise.
- **The full data table has two pages, one partial.** `/test/data` (Dikarya
  shell) and `/test/embed/data` (Novel Health look, linked from the embed and
  opened in a new tab, so it keeps `X-Frame-Options: DENY`) both render
  `partials/dosage_data_table.html` from `service.all_measurements()`. The
  embed head (Tailwind palette remap, fonts) is shared through
  `partials/dosage_embed_head.html`.
- **Restyle it through the palette remap, not the script.** The page's
  `tailwind.config` maps `journal-*`, gray/green/blue/amber and the `lg`/`xl`
  radii to Novel Health's look; `dosage_calculator.js` keeps writing the same
  classes for both pages.

## Voucher Sync (`/voucher-sync`)

Reads specimen voucher IDs (QR code, OCR fallback) from the last photo of a
user's iNaturalist observations and writes them to an observation field. Ported
from the desktop tool at https://github.com/bthorson1029/inat-voucher-sync.
Rules that matter when editing it:

- **Per-user iNaturalist grants, not the site-wide one.** `/tree/oauth/*` is
  the single admin account that posts tree links. Voucher Sync writes to *each
  user's own* observations, so every user connects their own account
  (`/voucher-sync/oauth/connect`). Grants live in `inat_user_credential`,
  Fernet-encrypted (`INAT_TOKEN_ENCRYPTION_KEY`, required in production; only
  debug/testing derive one from `SECRET_KEY`) via `app/services/inat_user_credential_service.py`. Never read
  the `*_enc` columns directly and never put a token in a job argument, RQ
  description, JSON response or log line -- the worker loads it from the DB by
  `run_id`.
- **Runs are `voucher_sync_run` rows, not `Job` rows.** `Job` is the phylo
  pipeline (job_dir, /user/jobs, SSE, reconcile). Live progress streams through
  Redis lists (`voucher_sync:run:<id>:rows|log|cancel`) and the page polls
  `GET /api/voucher-sync/runs/<id>?cursor=N` every 2 s -- deliberately no SSE,
  which holds a Gunicorn slot per stream. Finished rows/summary are persisted
  on the row so Apply re-reads the *server-held* preview; the browser only
  sends observation ids and `confirm_overwrite`.
- **Scans run on the dedicated `dikarya-worker-voucher`** (`voucher_sync`
  queue only; the phylo worker checks do not cover it). OpenCV/RapidOCR are lazy-imported inside
  `app/services/voucher_sync_service.py`, so the web process never loads them;
  `scripts/dikarya-preflight` checks they import. `rapidocr-onnxruntime`
  requires the *full* `opencv-python`, which needs `libgl1` and `libglib2.0-0`
  on the host.
- **Writes are gated.** Scans are locked to the connected iNat login; one
  active run per user (checked under a row lock on the user); Apply requires a
  finished preview, re-reads every selected target before writing, paces
  writes at `VOUCHER_SYNC_WRITE_PAUSE_SECONDS`, and refuses overwrites unless
  `confirm_overwrite` is set. The confirmation covers only the value the
  preview showed: a target that was empty then, or holds a different value
  now, is skipped rather than overwritten.

## Key Conventions & UI Patterns

### Updating the browser iNaturalist Observation Finder

The browser port is rendered by `app/templates/inat_finder.html`; its vanilla
JavaScript lives in `app/static/js/inat_finder.js`. The upstream CLI is
`https://github.com/AlanRockefeller/inat.finder.py` and evolves independently.
When a new CLI version is published:

1. Compare the released CLI source, changelog, and tests with the browser port.
   Port the behavior intentionally rather than copying Python request/UI code.
   **The upstream default branch is `Main`, with a capital M** — a `raw.
   githubusercontent.com` fetch from `main` or `master` 404s. The vendored
   `inat_finder.py` is 1.8.1 and byte-identical to `Main`.
2. Preserve the browser security boundary: requests go directly from the browser
   to `https://api.inaturalist.org/v1`; Flask must not proxy or store searches.
3. Keep API-derived DOM content on `textContent`/`createElement` paths, and retain
   cancellation, request timeouts, retry delays, progress, dark mode, and mobile
   behavior when changing the search flow.
4. Update the version credited in the page footer only after the matching browser
   behavior has been implemented and checked. Update the focused Node coverage in
   `tests/js/inat_finder_variation_limit.test.js` for changed parsing, matching,
   variation, or request behavior, and `tests/js/inat_finder_auto_mode.test.js`
   for anything in the auto-mode ladder.
5. **The auto-mode candidate ladder is pinned to the CLI by fixture.**
   `tests/fixtures/inat_finder_candidate_parity.json` carries each stage's totals,
   label and a SHA-256 of its *ordered* candidate sequence, generated from the
   vendored `inat_finder.py` by `scripts/dikarya_export_finder_parity.py`. Order is
   load-bearing, not incidental: a paused deep search continues from where it
   stopped, so a JS plan that yields the same set in a different order silently
   skips or repeats candidates. After syncing `inat_finder.py`, re-run the export
   and expect `app/static/js/inat_finder.js` to change in the same commit if the
   hashes move — `tests/test_inat_finder.py` fails if the fixture and the vendored
   CLI disagree.
6. The browser sections the Node harnesses slice are delimited by
   `// ---- section:<name> ----` banners in `inat_finder.js`. Renaming one breaks
   the harness with "Finder section was not found", so move the banner with the
   code rather than deleting it.
7. Run `.venv/bin/python -m pytest tests/test_inat_finder.py`, run
   `node --check app/static/js/inat_finder.js` and
   `npx --no-install eslint app/static/js/inat_finder.js`, and spot-check the
   affected modes against live iNaturalist API responses before deploying.

- Flask app factory in `app/__init__.py`; extensions initialized in `app/extensions.py`.
- All API responses use JSON; the frontend is a SPA-style UI talking to `/api/` endpoints.
- FASTA sequence headers are sanitized on input and restored on download/display (see `fasta_utils.py`).
- RAxML-NG jobs use named presets (`fast_good`, `standard`, `publication`, `maximum`) defined in `tree_builder_service.py`.
- **`MAFFT_DIRECTION_MODE` chooses which direction check the normal alignment
  runs**: `fast` (`--adjustdirection`, the default), `accurate`
  (`--adjustdirectionaccurately`) or `off` (no flag). It is validated at import
  time and an unrecognised value falls back to `fast` with a warning -- never
  to `off`, which would silently disable direction correction. It does not
  override the per-job `fix_orientation` setting: false there still means no
  direction flag whatever the mode is. `accurate` exists so the change can be
  rolled back in production by setting one environment variable, without a
  deploy. Deliberately scoped to `_run_mafft()`; `fix_direction_with_mafft()`,
  the direction-only pre-pass MUSCLE/Clustal Omega/IQ-TREE depend on, stays on
  the accurate check because there MAFFT's answer is the only direction signal
  there is. Every invocation logs `event=alignment.mafft_completed` with its own
  elapsed time, `outcome` (`success`/`failed`) and `_R_` count. Emitted from a
  `finally` around the subprocess only, so: a veto rerun is measured
  separately; a run that times out having produced nothing -- the one whose
  duration matters most -- is still recorded as `outcome=failed`; a MAFFT run
  whose `_R_` markers then fail to parse is recorded as `outcome=success` with
  `aligner_reversed_count=unknown` (never `0`, which would read as "reversed
  nothing"); and a `publish_command` failure records nothing, because MAFFT
  never started.
- **`MAFFT_DEFAULT_STRATEGY` chooses the strategy for jobs that set none**:
  `auto` (`--auto`, the default) or `linsi` (`--localpair --maxiterate 1000`
  below `MAFFT_LINSI_MAX_SEQUENCES`=200 sequences with every sequence under
  `MAFFT_LINSI_MAX_LENGTH`=3000 bp, `--auto` otherwise). `--auto` gives full
  L-INS-i only below 100 sequences; at 100-199 it runs local-pair with 2
  refinement rounds, and one sequence of 1,000 bp or more drops the whole job
  to FFT-NS-i. Only enable `linsi` together with the opt5 MAFFT build at
  `MAFFT_BINARY`; on stock MAFFT it roughly doubles alignment time. Every
  `event=alignment.mafft_completed` line carries `strategy=`.
  Separately, `MAFFT_LINSI_TREE_METHODS` (default
  `iqtree,raxml,mrbayes,iqtree_fast`) gives full L-INS-i, within the same
  limits, to jobs with those tree methods regardless of
  `MAFFT_DEFAULT_STRATEGY`; FastTree and NJ keep `--auto`. The measurement behind it is in the comment in
  `app/config.py`. Empty string turns it off.
- **ORIENT-vs-MAFFT disagreement is header-matched, not count-matched.** MAFFT
  names the records it reversed through its `_R_` headers, so the disagreement
  is `flipped - orient_uncertain - orient_never_saw` over sets, published as
  `aligner_reversed_count` / `orient_uncertain_count` /
  `aligner_orientation_disagreement_count`. Only a genuine contradiction is a
  `DEGRADED`; a flip of a record ORIENT declined to call is an INFO line. When
  the ORIENT headers were not persisted the answer is reported as unknown
  (`disagreement=None`, `basis=counts`) rather than guessed from two totals.
- **MAFFT's direction check is anchored on a confidently forward record.**
  MAFFT keeps the first record's direction and turns the rest to match it.
  When a job's first record was a reversed barcode ORIENT could not call, the
  whole alignment came out reverse-complemented (14 jobs, e.g. y4y8, i7yl).
  `_write_direction_anchored_input()` therefore hands MAFFT a scratch copy
  (`input_raw.direction_anchor.fasta`, deleted afterwards) with the first
  record ORIENT calls forward moved to the front. `_run_mafft` moves that row
  back afterwards, so the output order is unchanged, and the line is logged as
  `event=alignment.direction_anchor`. The anchor is the first record with a
  forward 5.8S core that ORIENT calls forward; when no record has one (a
  non-ITS marker, e.g. 18S jobs pm5n/olsl), it is the first record ORIENT calls
  forward with its best forward hit within `CORE_MAX_MM` and no reverse hit
  that good -- never a lone 4-mismatch hit, because ITS1-F matches its own
  reverse complement one base along at exactly 4 mismatches. A job whose first
  record is already forward, or with no such record, runs exactly as before. ORIENT
  itself also calls a record reverse on a strong reverse-strand 5.8S core when
  the forward strand has no motif at all, without needing a primer-site flank.
- **Quick Tree refuses individual sequences over
  `QUICK_TREE_MAX_SEQUENCE_BP` (10,000 bp).** The constant and the
  preset-detection live in `app/services/tree_parameter_validation.py`; the
  browser mirrors it in `sequence_entry.html` and the two are asserted equal by
  `tests/test_quick_tree_limits.py`. Which submissions are capped is decided by
  the explicit `submission_mode` the Tree Builder posts -- both Quick Tree
  buttons send `"quick_tree"`, the advanced form sends `"advanced"` -- with an
  exact match of `QUICK_TREE_PRESET` as the fallback for a body that carries no
  marker, or one nobody recognises (a cached page, a script, a typo -- falling
  back rather than failing open is deliberate, since a mistyped marker would
  otherwise switch the guardrail off silently). Only an explicit `"advanced"`
  opts out. "Uses the preset's tree method" is **not** the test: a
  deliberate limited IQ-TREE + MUSCLE + no-trimming request is an advanced
  submission, and the advanced form can reproduce the preset's four values by
  hand, which is why the marker exists.

  **It is a guardrail, not an abuse boundary.** A caller who declares
  `advanced` is not capped, deliberately: the advanced builder has always
  accepted a 150 kb locus, so declaring advanced mode opens nothing that was
  not already open. What the cap prevents is the accident -- a genome pasted
  into the two-click preset meant for barcode reads. A real ceiling on pipeline
  cost would have to be tied to the work itself (total bases x sequence count
  against the aligner that will run), not to which button was pressed. The v1
  API is untouched.
- **Build Thorough Tree is the advanced form's IQ-TREE defaults behind one
  click** (added 2026-12-14, queue footer of the Tree Builder): MAFFT, trimAl
  gap-threshold, `-m MFP`, the full search, `-B 1000 --bnni` and `--alrt 1000`.
  It adds no pipeline code; keep its payload equal to what Advanced sends with
  IQ-TREE selected and nothing else touched. It posts `submission_mode:
  "thorough_tree"`, which is not Quick Tree (`submission_is_quick_tree()` is
  false) but carries the same 10 kb per-sequence cap through
  `capped_preset_label()`. The time shown under the button is
  `thoroughTreeEstimateSeconds()` in `sequence_entry.html`, `0.113 * n^1.43`
  seconds for n queued sequences, fitted to the 57 full IQ-TREE jobs run on the
  build live since 2026-10-28 and displayed as 0.5x-2x; refit it when the
  IQ-TREE build or those flags change. What the button buys is mainly support
  (UFBoot beside SH-aLRT, under a fitted model): in 91 full runs under 200
  sequences the long search beat its own first five iterations by more than 2
  log-likelihood units 22 times, so do not word it as a better topology.

  **Every one-click tree button has a Thorough Tree twin, four in all**: the
  queue footer, and the MycoMap, iNaturalist and Mushroom Observer panels. Each
  pair shares one handler that takes a `thorough` flag
  (`runMycomapOneClickTree`, `runInaturalistOneClickTree`,
  `runMushroomObserverOneClickTree`); do not fork a second copy. The two
  browser-built payloads take the engine from `thoroughTreeEnginePayload()`;
  the two server-built flows post `thorough_tree: true`, which is stored in the
  job's `_inat_tree_preparation` / `_mo_tree_preparation` block and read back by
  the worker, and take it from `THOROUGH_TREE_PARAMS` /
  `one_click_tree_engine_params()` in `inaturalist_tree_service.py`. A test
  asserts the browser and server engines are equal. The iNaturalist twin is
  for a single observation only: a username or project batch stays Quick Tree
  (the route answers 422), and the button follows One-Click Tree's hidden and
  disabled state through a MutationObserver rather than repeating its state
  machine. The time estimate is live only in the queue footer; the three
  panels show a fixed "usually 1-4 minutes" because the sequence count is not
  known before the fetch.
- **Every path that searches with one sequence must flag it as the BLAST
  query.** `blast_query: true` on a queue record is what makes the worker set
  the tree's sequence of interest (`apply_blast_query_sequence_of_interest()`),
  and the observation dedup carries the flag to the record it keeps. The Tree
  Builder's BLAST panels set it with `markBlastQueryInQueue()`; the iNaturalist
  panel's NCBI BLAST and Mycomap BLAST buttons set it with
  `flagInaturalistObservationAsBlastQuery()`, which looks for the observation
  among the hits (exact sequence, then its `iNat<id>` label) and fetches its
  record only when the hits lack it. Before 2026-12-14 those two buttons
  flagged nothing, so their trees had no highlighted tip (job y4z2).
- **Quick Tree runs `iqtree_fast`, not FastTree.** Since 2026-09-17 the preset
  is IQ-TREE 3 `-n 5 --alrt 1000` under a fixed GTR+G, run by `_run_iqtree(…,
  fast=True)` — on real job alignments it finds trees 10 to 200 log-likelihood
  units better than FastTree at the same wall time (2-40 s). Node labels are
  SH-aLRT **percentages (0-100)**, not FastTree's 0-1 SH-like values, so a
  reader who assumes the old scale is off by two orders of magnitude.
  `fasttree` remains a selectable advanced method and is unchanged.
- **Quick Tree deliberately omits UFBoot.** `_run_iqtree` forces `bootstrap = 0`
  in Quick Tree mode rather than trusting the caller, and the SH-aLRT count is the fixed
  `IQTREE_FAST_ALRT_REPLICATES` rather than `params.alrt_replicates`, because
  the preset has no support control to read one from.
- **Quick Tree sends no `bootstrap`.** Neither engine can run one: FastTree
  ignores it (`_run_fasttree` hardcodes `-boot FASTTREE_SH_RESAMPLES`, which is
  SH-like local support, not bootstrap proportions) and the `iqtree_fast`
  preset omits it. `tree_builder_service` records `bootstrap: None` for
  both, with `support_type: "sh_like"` and `"alrt"` respectively. `create_job`
  drops an unsent bootstrap for either method rather than persisting the
  generic 1000 default; an explicitly submitted one is still stored.
- **The IQ-TREE binary is `/usr/local/bin/iqtree3` (3.1.4).** `/usr/bin/iqtree2`
  is 2.0.7 and must not be used. `_run_iqtree` uses the version 3 spellings
  (`-T`, `--prefix`, `--seed`, `--redo`, `-B`, `--alrt`); 3.1.4 still accepts
  the 2.x short forms but nothing here should. Every place that normalises
  `iqtree2` to `iqtree` also normalises `iqtree3`: the method maps in
  `tree_analysis_service.py` and `tree_viewer_phylotree_v2.js`, and the tool
  regex in `security_events.py`. A non-fast run always pairs `-B` with
  `--bnni`, recorded as `bnni: true`.

  `ops/iqtree/` holds an exact-speedup build, **3.1.4-dikarya1** (installed
  into `/opt/iqtree-3.1.4-dikarya1` by `ops/iqtree/install-iqtree-dikarya.sh`,
  selected by `IQTREE_BINARY`, which production points at since 2026-10-08):
  the official 3.1.4 plus patches that skip
  redundant work, with byte-identical results at `-T 1`. A job's
  `logs/tree_builder.log` banner says which binary ran. Rebuild it only with
  that script -- the release is clang 22 + static glibc, and a gcc build fuses
  FMAs differently and does not reproduce it. `-T 2` runs are not reproducible
  run to run in any build, stock included.

  **IQ-TREE always runs with `-T 1`** (`IQTREE_THREADS` in
  `tree_builder_service.py`), not the worker's `DIKARYA_WORKER_THREADS`
  budget, which MAFFT, RAxML and MrBayes still use. On real production jobs a
  second thread gained 1.02x on Quick Tree and cost ~20% on UFBoot (see
  `ops/iqtree/README.md`), and one thread makes every tree reproducible from
  its seed. Measure before raising it.
- **RAxML-NG bootstrapping computes two support metrics, not one.**
  `_get_raxml_cmd` passes `--bs-metric fbp,tbe`, so RAxML writes
  `<prefix>.raxml.supportFBP` and `.supportTBE` and **no** bare
  `.raxml.support`. The Felsenstein tree is the one served as
  `tree_original.newick`, so the viewer's Bootstrap badge still means what it
  always did; the transfer-bootstrap tree is copied beside it as
  `tree_original_tbe.newick` (`tree_pruned_tbe.newick` after a recompute) and
  nothing displays it by default. `tree_metadata.json` records
  `bootstrap_metrics: ["fbp", "tbe"]` and `tbe_tree`. The bare `.raxml.support`
  name is kept as a fallback for a binary that ignores the flag — do not delete
  that branch. **The two files are on different scales**: RAxML writes FBP as a
  percentage (`93`) and TBE as a proportion (`0.930000`), so anything that ever
  displays the TBE tree must say which it is rather than reusing the bootstrap
  badge's reading.
- **RAxML-NG's AutoMRE cutoff defaults to 0.07, not RAxML-NG's own 0.03.**
  `_get_raxml_cmd` always passes `--bs-cutoff`. The value is the job's
  `bootstrap_cutoff` (the Advanced panel offers 0.03/0.04/0.07/0.10 as
  Slowest/Slow/Medium/Fast; `raxml_validator` accepts 0.01-0.10 and defaults
  to `DEFAULT_BOOTSTRAP_CUTOFF`). A job stored without the key ran 0.03, so a
  recompute of it passes `LEGACY_BOOTSTRAP_CUTOFF` (the same rule as
  `mcmc_stop_early`), and the Advanced panel prefills 0.03 for it.
  `tree_metadata.json` records `bootstrap_cutoff`. The replay behind the
  default is in `ops/raxml/README.md`.
- **Long tree runs leave identical sequences out and add them back.**
  `run_tree_builder` hands RAxML-NG and the advanced IQ-TREE method
  (`COLLAPSE_METHODS` in `app/services/identical_sequences.py`) an alignment
  with one record per group of rows identical over the *trimmed* alignment
  (exact match after upper-casing, as RAxML-NG and `validate_pipeline_outputs`
  test; recorded as `basis: "trimmed_alignment"`). **MrBayes is not collapsed
  (since 2026-12-13)**: a posterior on the reduced taxon set is not the
  full-set posterior, so re-added tips would sit under clade probabilities they
  never took part in. Do not add it back for speed; MrBayes jobs collapsed
  before that date stay readable. The
  builders never see the full set. Afterwards, each group goes back onto
  `tree_original.newick` and the TBE tree as a zero-length polytomy with no
  support label, edited as text by `tree_io.expand_newick_tips`, and the stored
  NEXUS is regenerated from that Newick. Quick Tree, FastTree and NJ run on
  the full alignment. The outgroup is always the record kept, because RAxML-NG
  roots on it before the others are re-added. The collapse is skipped (the job
  runs exactly as before) when two records share a name, when fewer than 4
  distinct sequences would remain, or when the outgroup does not name exactly
  one record. The raw builder files (`raxml_run.*`, `iqtree_run.*`, and for
  older collapsed MrBayes jobs the `.nex.*` files and `sequence_names.tsv`)
  cover only the kept records. `tree_metadata.json["identical_sequences"]` lists each group.
- **Link previews (Open Graph) for `/job/<id>/view` are server-rendered.**
  `app/services/social_preview_service.py` supplies the page `<title>`
  ("<Genus> phylogenetic tree — Dikarya", else "Phylogenetic tree — Dikarya"),
  the fixed description and the og/twitter tags in `job_viewer.html`; crawlers
  run no JavaScript, so never move these client-side. The og:image is
  `/job/<id>/social-preview.png?v=<key>`: a 1200x630 Pillow drawing of the
  actual tree around `sequence_of_interest` (resolved with
  `resolve_sequence_of_interest()`, as the viewer does), at most ~22 tips --
  whole sister groups while they fit, then nearest tips by patristic distance
  (edge count without branch lengths), then one tip per deeper level as
  context. It reads `tree_pruned.newick`/`tree_original.newick` and
  `tree_state.json` read-only (it never creates state) and caches under
  `var/jobs/<id>/social/`, keyed on those files' mtime/size plus
  `RENDER_VERSION` -- bump that when the drawing or the selection changes. A
  job it cannot draw gets the committed `static/img/social-preview-default.png`
  (regenerate it with `render_generic_png()` if the look changes; a test pins
  them equal). `robots.txt` has a link-preview-bot group that opens only the
  view page and this image: Twitterbot honours robots.txt, so without it no
  tree link showed a card on X. Inspect or redraw one job's card with
  `scripts/dikarya_social_preview.py <job_id> [--out f.png | --force]`.
- **Comment images (added 2026-12-17) are frozen, not cached.**
  `app/services/comment_image_service.py` draws a 900 px-wide PNG of the tree
  around one tip (the link preview's tip selection, about 25 tips) for pasting
  into an iNaturalist (Markdown) or Mushroom Observer (Textile) comment; both
  sites hot-link it and shrink it to their column, so legibility is the label
  size as a share of the width (`LABEL_WIDTH_SHARE`), not pixels. It breaks
  long branches earlier than the viewer (15% / 4x, tuned on 400 recent trees);
  the viewer's 25% / 6x stays as it is. Images live in
  `var/jobs/<id>/comment_images/comment-<key>.png`, keyed on the tree state
  plus focal tip, are never redrawn or pruned, and are served immutable from
  `/job/<id>/comment-image/<key>.png`; unlike `social/` they are **not** safe
  to delete, because posted comments point at them. `GET
  /api/job/<id>/comment-image?tip=` (view access) returns the URL and both
  snippets; the viewer's modal is `partials/comment_image_modal.html`, opened
  from the tip node menu, Download -> Share, and a hint on one-click
  single-observation trees. Dikarya never posts to iNaturalist; the only
  comment it posts is the existing automatic one on a one-click Mushroom
  Observer tree, which now carries the image (`_comment_image_url()`, best
  effort, `DEGRADED mo_comment_image_failed` without it). Bump
  `COMMENT_RENDER_VERSION` when the drawing changes; old images keep theirs.
- **MycoMap BLAST can be limited to MycoMap.com projects** (the optional
  project box in the Tree Builder's MycoMap BLAST panel, added 2026-12-06).
  `app/services/mycomap_project_blast_service.py` resolves names/IDs against
  `GET /projects/all` (names are not unique, so an ambiguous one is refused
  with the candidate IDs), downloads each project's sequences into a local
  BLAST database under `Config.MYCOMAP_PROJECT_CACHE_DIR`
  (`cache/mycomap_projects`, tree:dikarya 2775, rebuilt after 24 h, a stale
  build used when MycoMap.com is down), and runs `blastn` here; routes are
  `POST /api/mycomap/projects/resolve` and `POST /api/mycomap/project-blast`.
  MycoMap.com wants HTTP Basic auth (key as username) -- `X-API-Key` alone is
  answered `NO_API_KEY`. Only sequences whose own `projects` list names the
  project are kept (an observation can have sequences outside it), GenBank
  records come from NCBI, and projects over `MAX_PROJECT_RECORDS` (30,000) are
  refused. **Never pass MycoMap.com's project/member objects to the browser**:
  they carry owner and member e-mail addresses; only `id` and `name` leave.
- **MycoMap's names always override GenBank's.** MycoMap.org is curated on
  top of GenBank, and a misidentified GenBank record can only be corrected
  there (OP739129 is filed as *Podaxis pistillaris* and is the *P. inyoensis*
  holotype). `fetch_fasta_for_accessions()` in `blast_service.py` -- the one
  path every GenBank-fetched label goes through: the Tree Builder's accession
  box, the viewer's Add Sequences, v1 `tools/genbank`, Dikarya's own NCBI BLAST
  hits -- swaps the organism for the `scientificName` from MycoMap.org's public
  `POST /api/mycoblast/genbank-curation`, as the mycomap.org BLAST import
  already did. Best effort, capped at `MYCOMAP_CURATION_BUDGET_SECONDS`; GenBank's
  name stands if MycoMap.org cannot answer. `tests/conftest.py` stubs the
  lookup out, so the suite never reaches mycomap.org.
  **`genbank-curation` is rate-limited per client** (~30 requests per 10
  minutes from this host; a 429 says "Too many GenBank lookups" with a
  `Retry-After` of several minutes). A 429 sets the Redis key
  `CURATION_PAUSE_KEY` for that long and every process skips the lookup until
  it expires, so live labels fall back to GenBank's names during the wait.
  MycoMap.org PR #17 gives a key an admin has marked at `/admin/api-keys` a
  raised limit (Dikarya's is marked since 2026-11-11): 600 requests per 10
  minutes per key, one running at a time with up to 20 waiting (past that a
  429 with `Retry-After: 5`). `curated_genbank_rows()` sends
  `MYCOMAP_ORG_API_KEY` in `X-API-Key` whenever
  the process has it (web and worker units do; the refresh script run as
  `tree` does not, so its `curation` pass stays anonymous and paced), and a marked answer
  carries `X-MycoMap-Rate-Limit: raised` (the PR text says `exempt`; that was
  changed before merge). `event=mycomap_org.genbank_curation_raised` /
  `_not_raised` log when that header appears or disappears. A 401 (invalid key) or 403
  (pending/disabled) logs `event=mycomap_org.auth_refused`, sets
  `CURATION_KEY_REFUSED_KEY` for 10 minutes and re-asks anonymously -- the key
  is an optimisation, never a reason to lose curated names. MycoMap.org drops
  accessions past 500 per request without an error; Dikarya sends 100.
  Anything that calls it in bulk must pace itself -- the refresh's `curation`
  pass waits `--curation-interval` (30 s) between requests to leave room for
  the live site, and waits out a `Retry-After` instead of writing the batch off.
- **Type-specimen tips are marked from three sources, by exact accession only.**
  `app/services/type_specimen_service.py` merges MycoMap's type list
  (`mycomap_type_specimens.json`, replaced weekly by
  `scripts/dikarya_refresh_type_specimens.py` via
  `ops/cron/dikarya-refresh-type-specimens`) with GenBank's own `/type_material`
  qualifier or RefSeq's "from TYPE material" definition marker
  (`genbank_type_material.jsonl`, appended by `_parse_genbank_xml()` on every
  GenBank fetch and backfilled by the same script) and MycoMap.org's curation
  flag (`isType` from `genbank-curation`, `mycomap_curation_types.jsonl`,
  appended by `curated_genbank_rows()` on every curation lookup). The script's
  `curation` pass, which re-asks about every accession in recent jobs, has not
  been part of the weekly run since 2026-11-18 (25,000 lookups over two hours
  newly marked 50 tips); it runs only with `--passes curation`. So a job whose
  sequences came through the MycoMap.com import, which makes no curation
  lookup, gets its marks from the other two sources only. The third source
  exists because a type a curator designates on MycoMap.org (`typeBasis:
  "manual"`) never reaches the type list -- job cewq held seven of them, none
  marked. Only a positive flag with a basis in `TRUSTED_CURATION_BASES`
  (`manual`, `refseq`, `type_material`, `mycomap`) marks: `isType: false` means
  "not designated on MycoMap" (and a `manual` false is a curator's "Not type"),
  never "not a type" on its own. `typeBasis: "source"` was a bare match on the
  word "type" in GenBank's source qualifiers -- "RFLP type 52", "its type b",
  "type: OTU" -- wrong every time it was checked. MycoMap.org PR #18 rewrites
  `title` and `source` with type-word rules; trust them only once it is
  deployed and its recheck script has been applied to .org's
  `genbank_curation` table. The check runs on read (`curation_marks()`), so
  changing the list also changes entries already recorded. All live in
  `Config.TYPE_SPECIMEN_DIR` (`cache/type_specimens`, tree:dikarya 2775 like
  `cache/blast`). If the processed snapshot is absent on a fresh deployment,
  the app reads and normalizes the committed raw API dump
  (`mycomap-type-specimens.json`) as a fallback; the weekly refresh replaces
  it with the current processed snapshot. MycoMap's list returns
  `typeStatus=type` only, so an accession that leaves it is looked up once in
  the full table (`rescue_undecided_types()`) and kept when MycoMap still
  annotates it as type, with type-material text, in `no_evidence`/`candidate`
  -- "undecided", which dropped 11 real holotypes on 2026-12-14. A
  `not_type` row anywhere is a curator's verdict and is always honoured. Neither
  source contains the other: the MycoMap list holds no
  RefSeq `NR_` records, and 93% of the `NR_` accessions in existing jobs are
  types. Never match on organism name -- that marks every sequence of a species
  as its type -- and resolve accessions through `record_accession()` so a
  Mushroom Observer `MO123456` label is never read as a GenBank accession.
  "reference material" is not type material and is deliberately not marked.
  Resolution happens when the page is served (`type_specimens_for_job()` ->
  `window.TYPE_SPECIMENS`), never written into a job, so old jobs pick up
  markers as the data grows and tree state/undo are untouched.

  Three pairs are mirrors and must change together: `resolve_tip()` /
  `_typeSpecimenForName()`, `append_type_status()` /
  `appendTypeStatusToLabel()`, and `classify_type_material()`, whose statuses
  the viewer shows verbatim. The viewer draws a bold label plus a gold
  superscript "T" `<tspan>` re-added by the node styler after every phylotree
  redraw (which wipes the label's children), with inline styles so image
  exports carry it. The "Type status in labels" Export option (on by default)
  appends `(holotype)` etc. to Current Newick client-side and to Original
  Newick/NEXUS via `?type_labels=1`. That parameter is opt-in on purpose: the
  viewer itself loads `/download/tree/newick` and matches tips by name, so a
  server-side default would break it. The labelled Original Newick is edited
  as text by `tree_io.relabel_newick_text()`, touching only the type tips'
  labels -- a Biopython round trip re-formats every branch length and support
  value (support is written with `%s` since 2026-12-13, so it is no longer
  rounded, but the text still changes), and that download promises the
  builder's own file.
- **The "closest type specimen" callout compares only type tips already in the
  tree.** `app/services/closest_type_service.py` (served by
  `/api/job/<id>/closest-type`, shown in `#notice-closest-type`) computes
  identity on the job's own *untrimmed* alignment, over positions where both
  rows hold an unambiguous base. It is not the BLAST `identity` in
  `sequence_metadata`, and it reads tree state without ever creating or saving
  it.
- **Tip record cards and the map (added 2026-12-12) resolve references on the
  server only.** `app/services/tip_record_service.py` works out which
  `inat:N` / `mo:N` / `gb:ACC` records each input header names
  (`tip_refs_for_job()`, the same header/metadata walk as
  `type_specimens_for_job()`, through `extract_mycomap_observation_references()`
  and `record_accession()` with the compact-MO provenance rule), and the viewer
  gets the result as `window.TIP_RECORD_REFS`. There is deliberately **no JS
  copy of the label patterns**; do not add one. The cards come from
  `GET /api/job/<id>/tip-records`, which resolves only the job's own references
  (never an id from the request), spends at most `REQUEST_BUDGET_SECONDS` (8 s)
  per call, returns the rest as `pending`, and is polled by the viewer. It is
  fetched on the first hover or when the map opens -- never during page load,
  which keeps it off the `render()` -> `settleLayoutNow()` path.
  - Fetchers: iNaturalist v2 through the shared iNat pacer
    (`_take_inat_slot`), Mushroom Observer API2 (`detail=high`), GenBank through
    `fetch_annotation_records()` with the MycoMap curated name overriding
    GenBank's. `_parse_genbank_xml()` now also returns `references`.
  - Cache: one JSON file per record under `Config.TIP_RECORD_CACHE_DIR`
    (`cache/tip_records`, tree:dikarya 2775), shared by every job: 7 days for
    iNat/MO, 90 for GenBank, 1 for not-found. A stale card is served while its
    refresh fails. Bump `CARD_VERSION` when the card shape changes.
  - The browser loads photos directly, so `photo.url` is kept only for
    `PHOTO_HOSTS`. Cards are built with `createElement`/`textContent`
    (`app/static/js/tree_tip_records.js`); record text never goes through
    `innerHTML`. The card is an HTML element outside the SVG, so exports never
    contain it.
  - An obscured iNaturalist point (randomised by iNat) or a Mushroom Observer
    point taken from its location box is always flagged (`obscured` /
    `approximate` with `accuracy_m`), drawn as a hollow ring on the map, and
    labelled in the card. Never present one as an exact collection site.
  - The map (`app/static/js/tree_map_view.js`) is MapLibre GL JS 5.24.1,
    vendored (`static/vendor/maplibre-gl-5.24.1.*`, hashes in
    `VENDORED_HASHES.txt`) and loaded only when the map opens, on OpenFreeMap
    tiles (positron/dark, no key). It sits in `#tree-split` beside the tree
    (below it on narrow screens); open state and width are localStorage
    preferences, not tree state. A map left open restores the split before the
    first render so the tree is fitted once. A pin is coloured by its source
    (iNat green, MO purple, GenBank blue) unless any mapped tip is in a colour
    group; then pins follow the groups and ungrouped ones are grey, because the
    group palette reuses those hues. The key lists only what is on the map.
    `M` toggles it; the node menu has
    "Show record card", "Show on map" and "Show clade on map"; a tip's
    "Show on map" maps the whole selection when the tip is part of a
    multi-tip one, like Prune and Copy.
- **phylotree's built-in "Reroot on this node" stays off (`'reroot': false`).**
  It rerooted only the browser's copy, so every clade on the new root path
  hashed to a stable ID the server's tree lacks and Rotate failed with "Unknown
  internal node" (job 342b8d1f). The node menu's own "Reroot on this node"
  goes through `/tree/reroot`. Any topology change must go through the backend.
- **GenBank accession policy lives in `fasta_utils.GENBANK_ACCESSION_RE`.** The
  large-scale INSDC families (WGS contigs, TSA transcripts, TLS targeted-locus
  records) share one accession structure and the string does not say which is
  which, so Dikarya accepts the syntax rather than the family -- NCBI runs TLS
  projects for ITS/ITS2, so an individual TLS record is often exactly what this
  app is for. The real shapes are 4 letters + 8-10 digits and 6 letters + 9-11
  digits (project code + 2-digit assembly version + contig digits); the
  intermediate counts are valid and were previously rejected.
  `_NON_INSDC_LARGE_SCALE_PREFIXES` excludes `INAT` by name, because "iNat" + 9
  digits is shape-identical to a 4+9 accession and 318,227 records on disk are
  exactly that against three real large-scale accessions ever submitted.
  `is_insdc_master_accession()` recognises a project/master record
  syntactically (every digit after the assembly version is zero); those carry no
  sequence and are refused at the accession entry points with an explanation
  rather than failing later as "NCBI could not resolve this". Per-sequence size
  is bounded by the existing `MAX_CUSTOM_GENBANK_SEQUENCE_BP`, applied on both
  user-facing accession paths -- no accession-family-specific limit.
- **`MO123456` is ambiguous and dedup is destructive.** "MO" is a real INSDC
  prefix, so the compact token is both a Mushroom Observer tip label and a
  valid 2+6 accession. `extract_mycomap_observation_reference(...,
  allow_compact_mo=False)` suppresses only that form; `mo:123456`, `MO #123456`,
  a mushroomobserver.org URL and the spelled-out site name have no accession
  shape and are always honoured, including inside a GenBank record's
  qualifiers. `sequence_dedup_service.record_provenance()` decides which to use
  from `source`/`hit_source` metadata, falling back to the version suffix
  (`MO123456.1` is GenBank; a Mushroom Observer label never carries one).
  `record_accession()` uses the same rule, so a MycoMap local hit's `MO######`
  internal id is never sent to NCBI as an accession.
- **`observation_reference_from_record()` refuses to guess.** It reads every
  trusted field (DEFINITION plus the `OBSERVATION_QUALIFIERS`) and uses the
  answer only when they agree on exactly one observation; two distinct
  references log `event=dedup.genbank_reference_ambiguous` and yield nothing.
  "Distinct" is counted *within* a field as well as across fields, via
  `extract_mycomap_observation_references()` (plural) -- a single `/note`
  reading "sequenced from iNat 280384724; compare iNat 999999999" is exactly
  as undecidable as two fields disagreeing. The whole-record blob is a
  fallback, never an override, and is held to the same rule. The singular
  `extract_mycomap_observation_reference()` stays on the per-record hot path
  and short-circuits; the two share one set of patterns and a test asserts
  `plural[0] == singular`.
- **The observation dedup's NCBI lookup runs in the worker, not in the
  request.** `dedupe_by_observation` / `apply_observation_dedup` default to
  `resolve_genbank_references=False`; `prepare_phylo_job_params` (which runs
  inside `POST /api/job`) keeps the offline grouping and `run_phylo_job` does
  the resolving pass before the INPUT step. `record_dedup_details` accumulates
  across passes, so the second pass cannot erase the first pass's removed
  records -- which the "rebuild including duplicates" action needs.

  **Anything that removes records must then call `apply_input_warnings()`**
  (`app/workers/queue.py`). The degenerate-input warnings depend on the record
  count and quote it in their text, so a pass that collapses three records to
  two both earns a warning and invalidates any existing one. The worker
  refreshes `job_params` *and* the `Job.metrics` copy, because
  `app/main/routes.py` renders the status page from the latter.
- **A tree's link is `/job/<id>` or `/job/<name>`, never `/view` (since
  2026-12-15).** `main.job_page` shows whatever state the job is in: the
  progress page while a build or recompute is `queued`/`running` or no tree
  exists yet (it reloads into the tree when the run finishes), the viewer
  otherwise. The progress page also lives at `/job/<x>/status` ("Run details"
  in the viewer, the only home of the log downloads and input warnings), and
  `/job/<x>/view` 301s to the canonical URL with its query string. Build links
  with `job_path()` / `job_url()` / `current_names()` from
  `app/services/job_name_service.py`, not `url_for('main.job_viewer')`.
  - **Custom names** (`job_name` table) share the `/job/` namespace with ids:
    `A-Z a-z 0-9 - _ .`, 1-80, letter/digit at both ends, no `..`, capitals
    kept but unique case-insensitively (`name_key`). First come first served,
    no word list; refused only when it is a job id (existing, UUID-shaped,
    or the honeytoken) or held/once held by another tree. A retired name (owner
    changed or removed it, or the tree was deleted) is never freed and 301s to
    the tree's current URL -- do not add a "release" path. No foreign key to
    `job` on purpose, so a purge keeps the names reserved.
  - `generate_job_id()` skips claimed names, because `boletus` is valid id
    syntax. Names only ever resolve to an id; a file path still comes from the
    id through `validate_job_id()`.
  - Only the signed-in owner of an owned tree claims a name (20 changes/hour,
    counted from `job_name` rows); anyone who can edit the tree sets its
    `title`. Typing a name only *suggests* a URL (`/custom-url/check`); nothing
    is reserved until `PUT /api/job/<id>/custom-url`.
  - **`job.title` is only ever typed; `job.auto_title` is never typed.**
    `job_title_service.compute_auto_title()`: the observation for iNat/MO
    one-click trees, else the most common genus over every tip (a tip whose
    label names no genus is read through its submitted FASTA header). Written
    by the worker on completion/recompute, by the tip-changing tree edits (an
    `after_request` on the api and api_v1 blueprints), on first view of a tree
    that has none, and by `scripts/dikarya_backfill_auto_titles.py`.
  - A name-shaped miss under `/job/` is scored like a missing id
    (`job_enumeration`), not `job_id_malformed`. robots.txt allows link-preview
    bots the whole `/job/` prefix; every other crawler stays on `Disallow: /job`.
- **Job IDs come in two shapes and both stay valid forever.** Jobs minted
  before 2026-09-09 are UUID4; new ones are a short lowercase base36 string
  (`/job/aq7c/view`), minted by `generate_job_id()` in
  `app/services/job_id_service.py`. Nothing rewrites the ~11.6k UUID jobs on
  disk. Always validate with `validate_job_id()` before using an id in a file
  path — it accepts both and admits neither a dot nor a slash. The JS mirror is
  `JOB_ID_RE` in `sequence_entry.html`; change the two together.
  `generate_job_id()` starts at 4 characters and widens on its own once a
  length gets crowded, so never assume a fixed length.
- **Every path that creates a job must mint through `generate_job_id()`.**
  There are five, not one: `create_job` and the duplicate-rebuild endpoint in
  `app/api/routes.py`, `app/api_v1/routes.py`, and the iNat and Mushroom
  Observer preparation flows in `inaturalist_tree_service.py` /
  `mushroom_observer_service.py`. A path still calling `uuid.uuid4()` keeps
  handing out long URLs and nothing fails, so the miss is invisible until
  someone reads a URL -- which is how the iNat flow shipped long ids after the
  other three were converted. `enqueue_mycomap_blast_refresh_job()` in
  `workers/queue.py` deliberately keeps a UUID: that id is an internal RQ
  handle, never a job directory or a URL.
- **Job ids are not treated as secrets.** A short id is guessable (36**4 =
  1.7M at 4 characters), and that is a deliberate, accepted trade for short
  links: there is no guess-rate limit on the job surface, and `_job_ref()` in
  `app/monitoring/services.py` publishes an 8-character prefix on the
  unauthenticated monitoring views as it always has. Do not add hashing or
  throttling back on the theory that an id is a capability token. The rest of
  the monitoring rules still hold -- no sequence headers, notes, outgroup or
  other submission-derived text on those views.
- **Never call `Phylo.write()` for a file under `var/jobs/<id>/tree`.** Use
  `write_tree_file()` from `app/services/tree_io.py` (still re-exported from
  `tree_edit_service.py`). Biopython gets *two* things wrong here:
  - Its default `"%1.5f"` branch-length format rounds anything under 5e-6 to a
    hard zero, and these trees carry nine decimal places with hundreds of
    branches at 6e-9 — a single prune or reroot used to manufacture
    zero-length branches that read as identical sequences everywhere
    downstream.
  - Its **NEXUS writer** emits `TAXLABELS` unquoted and space-separated, so a
    label containing a space, comma, parenthesis or semicolon — i.e. almost
    every fungal label — produced a file no NEXUS reader could parse.
    `tree_io.write_nexus_tree()` replaces it: labels are quoted by
    `quote_tree_label()` and appear only in `TAXLABELS`/`TRANSLATE`, with the
    tree string referring to taxa by integer (what MrBayes and PAUP* do), so a
    parenthesis in a label cannot break the parse.

  `quote_tree_label()` quotes anything not purely alphanumeric. That is
  stricter than Newick alone needs and deliberately so: the same helper backs
  `restore_tree_names()`, which also rewrites NEXUS files, where `-` and `=`
  are punctuation and a bare `_` reads as a space.
- **Do not add characters to `NEWICK_UNSAFE_TIP_CHARS`.** It holds only
  `\r\n\0` — the characters no download can carry under any quoting, because
  they end a FASTA header and a Newick label outright. Structural punctuation
  is deliberately absent: `quote_tree_label()` carries `()[];,:` and both quote
  characters through Newick and NEXUS, a FASTA header restricts nothing but the
  line break, and the pipeline itself puts all of them into labels (96% of jobs
  on disk have at least one). Banning them only stopped a user from retyping a
  name the tree was already showing. `validate_tip_rename()` folds a pasted tab
  or newline into a space rather than refusing the edit; only an all-control
  name is rejected. The v1 API's `_validate_tip_name` mirrors this and must
  change with it.
- **The NEXUS download is rebuilt, not served off disk** — see
  `build_nexus_download()` in `tree_io.py`, used by both `/api/job/<id>/download/tree/nexus`
  and v1's `tree.nexus`. 82% of the `tree_*.nexus` files in `var/jobs` were
  written by Biopython's TAXLABELS writer and do not parse, and
  `tree_pruned.nexus` exists for only ~5% of the jobs that have a
  `tree_pruned.newick`, so the old code also served the *unpruned* tree under
  the current tree's name. The Newick beside it is the source of truth: the
  `tree_pruned` NEXUS is always regenerated from it, and a stored
  `tree_original.nexus` is used only when it is valid and no older (the MrBayes
  `con.tre` copy carries annotations the writer does not reproduce). The
  `[&R]`/`[&U]` flag comes from `job_tree_is_rooted()` (the viewer's
  `root_mode`/`is_midpoint_rooted`, else a bifurcating root), never from
  Biopython's `tree.rooted`, which flipped with edit history. Nothing is
  written back, so this stays clear of `tree_state` locking and the undo
  snapshot.
- **A format that genuinely cannot hold a label must ship the key.** MrBayes is
  the only one: a NEXUS matrix label is whitespace-delimited, so the run uses
  `SEQnnnnnn` ids from `sanitize_fasta_headers()`. The download bundles
  `sequence_names.tsv` mapping them back — written beside the run by
  `_run_mrbayes`, and reconstructed by position from the alignment
  (`reconstruct_name_map()`) for jobs that predate it. Do not drop a user's
  labels from a download without including a decoder.
- **Any file a tree edit writes must be listed in `SNAPSHOT_PATHS`** in
  `app/services/tree_undo_service.py`. Undo restores a snapshot of
  `tree_state.json` and `tree/tree_pruned.{newick,nexus}` taken before the edit;
  a fourth file left out of that list would be half-undone. Conversely, a NEW
  endpoint that writes tree state but is not undoable must call
  `clear_undo_checkpoint()`, or a later Undo silently reverts it. See the
  "Single-level undo of a tree edit" section of `ARCHITECTURE.md`.
- **A tip whose label says OUTGROUP is the root.** `root_on_labeled_outgroup()`
  in `tree_edit_service.py` matches the whole word `outgroup`/`out-group`
  (case-insensitive, on the tip name or its rename) and roots on it -- several
  such tips as one clade when they form one, else the first with a warning. It
  replaces the build-time midpoint default and is what Auto root does before
  looking for a sequence of interest; it is recorded as `root_mode: "auto"`,
  `reason: "labeled_outgroup"`, so a recompute re-runs Auto and finds it again.
  An explicit `outgroup` job parameter still wins (the builder roots on it).
- Collapsing a clade in the viewer is display state only (phylotree's transient
  `node.collapsed`). It must never prune, persist, or trigger a recompute.
- **A rectangular tree's width is fitted to the pane, not derived from its depth.**
  The viewer sets phylotree's `branch-width` option (added in our `phylotree.js`
  `do_lr`) to (pane width − measured label/annotation width) × `horizontalPercent`;
  Layout → Width steps that percentage and Fit resets it to 100. Before 2026-10-20
  the width was `max_depth × 20px`, which ranged from 60 to 1,700 px across real
  trees. A saved `widthPercent` replaces the old `spacingX` preference, which is
  ignored. "Stretch clade to screen width" (node menu) is a transient
  `horizontalPercent` that is never saved. Radial layout keeps the per-level step.
  The fit must settle before the first paint, and `display.update()` resets every tip
  label to phylotree's 14 px default; read "Layout must settle before the first
  paint" in `app/static/js/CLAUDE.md` before touching the fit, label sizing or the
  load order, and diagnose a flicker with `/job/<id>/view?layout_trace=1`.
- **Long-branch breaks are layout-only.** `_computeLongBranchBreaks()` marks at
  most 3 outlier branches (≥25% of the drawn depth and ≥6× the 90th-percentile
  branch), and phylotree's `display-branch-length` hook draws them shortened with
  a `//` and their true length. Never shorten a branch through
  `branch_length_accessor` or `data.attribute`: those feed Newick export,
  rerooting and the branch tooltip, which must keep the true length.
- Use existing Tailwind utility style patterns from `templates/sequence_entry.html` and `templates/partials/*.html`.
- Reuse modal structure from `templates/partials/add_sequences_modal.html`.
- Support dark mode (`dark:*` classes) for all new UI.
- Reuse existing color/style tokens (`journal-dark`, `journal-gold`, etc.).
- `showStatus()` is global and provided by `templates/base_modern.html`.

## Change Strategy for AI Agents (Minimal Churn)

- **Do NOT use TDD** — just make the requested changes. The human developer will test the code manually.
- Prefer targeted edits and minimal, production-safe modifications over large refactors.
- Prefer small helper functions over large rewrites when adding features.
- Do NOT split large inline scripts into separate JS files unless explicitly requested by the user.
- Preserve existing DOM IDs and event handler wiring whenever possible.
- Preserve queue behavior strictly:
  - Count badge updates.
  - Empty/non-empty state toggles.
  - Clear/remove actions.
  - Outgroup dropdown refresh (`populateOutgroupDropdown`) after queue changes.
  - Duplicate handling in `addSequences(...)`.

## Reading logs

### What may be logged (changed 2026-12-07)

**User-submitted text may be logged whenever it helps troubleshooting** --
labels, tip names, notes, search terms, query strings, and validation messages
that quote them. Only the site owner reads these logs, and the owner has
decided submitted text is not sensitive. The old rule ("never log submission
text, only counts and codes") is retired; do not reintroduce it, and prefer
logging the actual value over a count when the value is what explains a
failure. Every 4xx/5xx `event=http.request_failed` line now carries
`path=`, `query=` and `error=` (the message the client was shown).

Three limits still apply, for safety rather than privacy:

- **Pass submitted text through `sanitize_log_text()`** (`app/services/log_context.py`).
  It strips control characters and line breaks, so a value cannot forge a log
  line, and bounds the length.
- **Credentials are never logged**: passwords, tokens, cookies, API keys,
  OAuth codes. `sanitize_log_text()` redacts the common shapes; do not log a
  field that is a secret by design at all.
- **Do not paste whole FASTA payloads into log lines.** Rejected FASTA is
  already archived in full (see below); a log line needs the record name and
  position, not 30 kb of sequence.

This is about logs only. **The unauthenticated monitoring views
(`/admin/monitoring`, `/health/jobs`) are public pages** and keep their rule:
no submission-derived text there.

The `tree` user cannot read the systemd journal (it is in neither `adm` nor
`systemd-journal`, deliberately — that would grant read access to the whole
journal, including sshd auth records). Use these instead, in this order:

| What you want | Where it is | Readable directly? |
|---|---|---|
| **What is actually broken** | `var/logs/errors.log` (WARNING+ only) | yes |
| Daily summary of failures/degradations | `~/.dikarya/log-digests/<date>.txt` | yes |
| Per-job pipeline detail | `var/jobs/<id>/logs/{pipeline,alignment,tree_builder}.log` | yes |
| Gunicorn access/errors | `var/logs/{access,error}.log` | yes |
| Worker app output | `var/logs/worker.log` and `var/logs/worker-high2.log` (phylo_high), `var/logs/worker-bulk.log` (phylo_bulk), `var/logs/worker-voucher.log` (voucher_sync) | yes |
| Internet-wide scanner sweeps | `var/logs/scanner.log` | yes |
| Weekly type-specimen refresh (stats, each type accession added/removed/reclassified) | `cache/type_specimens/refresh.log` | yes |
| nginx access/error (502/504/499, rate-limit rejections that never reach Gunicorn) | `/var/log/nginx/{access,error}.log*` (0644, mixed with the image hosts), or `sudo /usr/local/sbin/dikarya-nginx-log app-access-all 200000` | yes |
| Unit lifecycle, OOM kills, start failures | journal, via the wrapper below | wrapper only |

**Nothing in `var/logs/` is deleted any more.** `ops/logrotate/dikarya` used to
say `rotate 14` with `maxage 30`, and `rotate 14` was what actually bound: every
stem kept 14 rotations plus the live file, which came to 13 days rather than the
30 the `maxage` implied, because `maxsize 25M` makes a busy day rotate twice and
burn two slots. Thirteen days of *all* of these logs was 3.2 MB compressed
against a 5.3 GB `var/jobs`, so the retention bought nothing and cost history --
`errors.log` alone is 2.8 KB/day, about 1 MB/year. `rotate` is now set past any
reachable value and `maxage` is gone. `var/metrics/system_metrics.jsonl` still
ages out at 30 days on purpose: it is machine telemetry nothing reads back, not
a record of what happened.

### Scanner noise vs probes aimed at this app

About two thirds of this host's requests are 4xx, and nearly all of that is
internet-wide vulnerability sweeps. `app/services/security_events.py` splits
them, and `classify_request_failure()` is the single place that decides:

- **scanner** -- a probe for software this host does not run (`/.env`,
  `/.git/config`, `/wp-admin/...`) or a verb it does not serve. The HTTP method
  reaches `classify_request_failure()` intact (bounded and stripped to A-Z by
  `normalize_method()`, never renamed), so `PROPFIND`, `TRACE` and `CONNECT`
  are reported as `reason=unsupported_method` rather than all collapsing into
  one anonymous bucket -- the verb is the sweep signature. The verb is checked
  before the status, because a PROPFIND sweep answers 405 on nearly every path
  it tries. A scanner classification is filed to `var/logs/scanner.log`
  whether or not a Flask route matched; a matched route still keeps its
  ordinary `http.request_failed` line. Written to `var/logs/scanner.log`
  as `event=security.scanner` on the `dikarya.scanner` logger, which has
  `propagate = False` so this volume can never reach `errors.log` or the worker
  console. Kept rather than dropped: a sweep is evidence when the same IP later
  does something targeted.
- **targeted** -- someone mapping *this* application: path traversal, a null
  byte, an injection marker, a malformed job id, or an unmatched path under
  `/api/` or `/admin/`. Logged at WARNING as `event=security.suspicious`, so it
  lands in `errors.log`. Find them with
  `grep security.suspicious var/logs/errors.log`, or read the digest's
  "App-targeted probes" section.
- **neither** -- an ordinary user 4xx keeps its existing
  `event=http.request_failed` line, unchanged.

`install_scanner_log()` sets the logger's level and `propagate = False`
**before** it touches the filesystem, and re-asserts them on an already
configured logger. They used to be the last two statements, so a read-only or
full `var/logs` raised `OSError` out of `mkdir()` with the logger still
propagating and handler-less -- every scanner record then fell through to the
root logger, which is the WARNING+ `errors.log` mirror. That is the opposite of
the intended fail-safe, and it fires exactly when it hurts most.

The digest counts a `security.suspicious` record **once**, in the App-targeted
probes section. It used to fall through into the generic exception tally as
well, where `meaningful_error_key()` rendered it as an unreadable
`event=security.suspicious method=<...>` row that crowded out real failures.

### Behaviour scoring: catching someone who is good at this

Everything above judges one request by its URL, which is why it catches sweeps
and would never catch anyone competent. Somebody who reads `openapi.json`,
notices job ids are four base36 characters and starts walking
`/api/job/<id>/download/alignment` sends requests that are individually
indistinguishable from a real user's. Three mechanisms cover that, and the
first two share one Redis window (the same short-timeout client the
missing-route gate uses, so a wedged Redis costs 100ms, never a request):

**`app/services/security_actors.py` scores the actor, not the request.** Each
signal is worth little once and a lot repeated -- that is what `free` encodes,
the allowance that scores nothing because that many is ordinary use. One user
hits one missing job; nobody hits nine. One `WARNING`
(`event=security.actor_escalated`) fires when the total crosses
`ESCALATION_THRESHOLD`, then that actor is silent for an hour. After that
hour it alerts again only on a request that actually *raises* its score: the
score stays for the whole 6-hour window, and a zero-weight request (one
`/health` check) used to re-escalate it. Loopback clients are never scored --
behind ProxyFix only traffic that bypassed nginx (the restart wrapper's health
check, an operator's `curl`) has a loopback address.

- Actors are scored per **network** (/24 or /64), not per address, because
  rotation is free otherwise. The exact addresses ride along as the
  zero-weight `client_ips` signal. A large NAT is therefore one actor: accepted,
  since the line is a WARNING whose evidence names the addresses.
- `api_surface_probe` and `admin_probe` **no longer WARN individually** -- they
  fired 61 times in one ordinary day, essentially all `.env` hunting. They are
  weight-1 with a hard cap, arranged so both saturated together stay *below*
  the threshold: a dumb sweep can never escalate on volume alone.
- An escalation line carries signal **counts only**. No path, no query, no
  agent string -- same rule as the monitoring views.
- **A new signal must define `free` deliberately.** `free=0` means "one
  occurrence is an attack", which is true of a honeytoken and false of almost
  everything else. Getting that wrong is how this becomes noise again.
- **`route_breadth` and `health_scrape` count only for clients with no
  browser evidence** (`BrowserWitness`). The evidence that reaches Flask in
  production is `Sec-Fetch-Site: same-origin` on a request one of our pages
  made: nginx serves `/static/` itself, so the static-asset check alone never
  fired, and until 2026-10-08 those two signals escalated ordinary users,
  the site owner included. Being logged in is deliberately *not* evidence --
  accounts are free, and a script with one must still be scored.

**`app/services/security_path_crowd.py` decides what is boring by counting who
asks.** A path requested by ≥`DICTIONARY_CLIENTS` unrelated clients is sweep
vocabulary by definition (`/api/.env` came from nine in a day) and scores
nothing; a path requested by exactly one client, ever, that also looks like
this app's surface, is a guess about *us* and scores. A scanner cannot produce
a singleton, because its dictionary is shared with every other scanner on the
internet. Paths are normalised (ids and digit runs collapsed) and stored only
as a hash. Without Redis the verdict is `emerging` -- no opinion, never
`singleton`, so the failure mode is quiet rather than accusatory.

The expiry **slides**: each observation pushes it a full week out, so a path is
forgotten only after a week in which nobody asked for it. It used to be set
once, at key creation, which wiped every path's history seven days after it was
first seen however busy it was -- a sweep landing just after that reset scored
every app-shaped path as a singleton and escalated (35.189.61.0/24, a plain
`.env` scanner, 2026-11-07). Do not "simplify" the script back to setting the
TTL only when it is missing.

A scanner word in the job-id slot (`/job/.env`) is filed as scanner, not as
`job_id_malformed`: it is a sweep appending its dictionary to a directory it
found on our pages, not a test of the id parser.

So is a placeholder a crawler scraped from our own output, filed as scanner
with `reason=scraped_placeholder`: `/${escapeHtml(url)}` is an href lifted out
of the inline script on `/tree` by something that does not run JavaScript, and
`/api/v1/jobs/$JOB_ID` is the API docs' curl example replayed verbatim. Until
2026-11-16 the first was an `injection_probe` and the second a
`job_id_malformed`, and one pushed an ordinary crawler over the escalation
threshold. The template shape is identifier-only on purpose (`${name}`,
`${a.b}`, `${fn(a.b)}`): `${7*7}` and `${jndi:...}` are still injection probes,
as is anything else suspicious beside a scraped segment.

**`app/services/security_honeytokens.py` plants paths that exist only in our
own output.** A scanner's dictionary was fixed before it ever contacted this
host, so it cannot ask for something it learned here. Three today: a
`Disallow:` line in `robots.txt`, a decoy job id in a `job_viewer.html`
comment, and a deprecated stub in the OpenAPI document. Each is published in
exactly one place, answers an ordinary 404 so a prober cannot tell it tripped
one, and escalates on its own. `DECOY_JOB_ID` is in
`job_id_service.RESERVED_JOB_IDS` and **must stay there** -- minting it for a
real job would report that job's visitors as attackers.
`tests/test_security_honeytokens.py` asserts both the reservation and that each
token is still planted where it is published; a removed plant is a tripwire
that silently stops working.

### Attacks aimed at Dikarya specifically

Four reason codes exist for attacks on *this* app rather than on whatever
answers on port 443, and all four WARN immediately:

- `path_traversal_app_surface` -- traversal that starts from a job artifact
  route rather than the site root. A sweep asks every host for `/etc/passwd`
  (still reported, as plain `path_traversal`); only someone who has looked at
  Dikarya climbs out of `/job/<id>/download/`. The traversal has to start
  *inside* the route (`/static/../`): `/static../` is the stock nginx
  "off-by-slash" alias probe, sent to the same ten directory names on every
  host, and is plain `path_traversal`.
- `artifact_path_probe` -- a request naming the on-disk layout
  (`input_info.json`, `tree_state.json`, `var/jobs/...`). Those names are in
  this repository and in no scanner dictionary anywhere.
- `tool_exploit_probe` -- a request naming the binaries the pipeline executes
  (MAFFT, RAxML-NG, IQ-TREE, trimAl, MrBayes, BLAST) or shaped like an attempt
  to smuggle an argument into one. This is the part of Dikarya that actually
  runs things.
- `path_escape_refused` / `argument_injection_refused` -- reported by the code
  that **refused** the attempt, not by reading a URL. The attacks that matter
  most here are invisible in the request line: a path that only turns out to
  escape `var/jobs` once resolved, a symlink planted in a job directory, a
  model string that would have reached a RAxML `--model` argv as a flag.

The last two are why `note_attack_attempt()` and
`note_tool_argument_refusal()` exist in `request_diagnostics.py`. Anything that
refuses a weaponized value calls one of them; inside a request it becomes an
actor signal, and in the worker (where there is no actor) it is written
straight out as a WARNING with the job and user from the log context. Two rules:

- **The artifact and toolchain checks only run on an UNMATCHED path.** Real
  routes legitimately carry these words -- `/job/<id>/download/mrbayes` is a
  download, `/files/<path:filename>` serves arbitrary names -- so testing a
  matched route would report the app's own traffic as an attack.
- **Report the attempt, not the typo.** `looks_weaponized()` in
  `security_events.py` is the line: a leading dash, a shell metacharacter, a
  traversal sequence, a path separator outside a RAxML brace block. A
  misspelled model name is a user mistake and must stay silent, or the signal
  is worthless. Validators refuse plenty of ordinary errors.

Three rules when editing this:

- **A plain 401/403 on a real route is not a targeted signal.** It is almost
  always an ordinary authorization outcome, and an earlier version that treated
  it as one also *replaced* the normal `http.request_failed` record, so its
  developer reason code (`scope_required`, `csrf_token_missing`) never reached
  any log. The security record only ever adds; it must never short-circuit the
  ordinary diagnostics for a matched route.
- **A valid-shaped job id that 404s is not a probe.** Ids are short and
  guessable by design (see the job-id conventions above); only an id
  `validate_job_id()` refuses is worth reporting.
- **The query string is logged on the `http.request_failed` line** (since
  2026-12-07, through `sanitize_log_text()`, so it cannot inject a log line
  and credentials in it are redacted). `security.suspicious` and
  `scanner.log` lines still write only `request.path`.

The scanner path lists live in `security_events.py` and
`scripts/dikarya_log_digest.py` imports them, so the digest's idea of noise and
the app's cannot drift. The module is deliberately free of Flask imports to keep
that import safe. The lists alone cannot say which paths the app serves, so the
app also writes its verdict into the access log: every request it files to
`scanner.log` as scanner (and every missing-route limiter 429) is logged with
`noise=scanner`, via the WSGI environ key `dikarya.noise` that
`gunicorn.conf.py` reads, and the digest counts those as noise. Targeted
`/api/` and `/admin/` probes are deliberately not marked, so a frontend call to
a missing API route still shows as a product error. A real route must never be
listed in `SCANNER_EXACT_PATHS`, or its users' 4xx are filed as noise (`/todo`
and `/metrics` were, until 2026-10-08).

**RQ's `cleaning registries for queue` heartbeat is filtered out** in
`install_rq_logging()`. It was 400 of 834 lines in `worker.log` -- 48% of the
file -- said only that the worker was alive, and dragged the digest's worker
context coverage down to 60% because RQ's own records carry no job id. A real
maintenance failure logs at WARNING and is unaffected.

**nginx's logs are world-readable** (`create 0644` in
`/etc/logrotate.d/nginx`), so the digest reads `/var/log/nginx` directly
whenever the `dikarya-nginx-log` wrapper is unavailable -- always the case
inside an agent sandbox, where sudo cannot run. Its coverage line says
`source=wrapper` or `source=direct`. The direct read skips rotations that
ended before the window; the wrapper reads all of them.

**Start with `errors.log`, not `error.log`.** Despite its name, `error.log` is
Gunicorn's combined stream and runs ~98% INFO — real failures are buried in it.
`errors.log` receives WARNING and above only. Nothing is removed from
`error.log`, so the full history is still there when you need context around a
failure.

**Failed upstream API responses are retained separately.** Search `errors.log`
for `event=api.response_failed diagnostic=<id>`, then read
`var/logs/api-responses/<UTC-date>/<id>.json.gz` with `gzip -dc`. Each archive
contains the full redacted response body, HTTP status, selected response headers,
timestamp, endpoint (without query credentials), and request/job context.
HTTP 200 responses rejected by observation validation are included, as are failed
HTTP retry attempts. Network failures record that no response body was available.
Credentials are redacted; request bodies and authorization/cookie headers are
never archived. Archives are compressed, not truncated or automatically expired.
They are outside the static/download trees. Do not paste an entire archive into
a public issue; it can contain observation data and account context.

**Rejected FASTA inputs are retained in full.** Find `event=fasta.rejected
diagnostic=<id>` in `errors.log`, then read
`var/logs/fasta-rejections/<UTC-date>/<id>.json.gz` with `gzip -dc`. The archive
contains the original submitted text, source (paste/upload/API/worker), upload
filename when available, request/user/job context, and structured validation
issues with original line, column, record name, sequence position and offending
Unicode code point. The user explicitly authorized retention of sequence data.
Only the displayed issue list is capped at 100; the original text is never
truncated. No credentials or authorization/cookie headers are captured.
`event=fasta.diagnostic_write_failed` reports archive failures without hiding
the validation error. Tests isolate these archives in `tests/conftest.py`.

The Tree Builder calls `/api/fasta/check` before adding pasted/uploaded FASTA.
Formatting with exactly one reading is fixed for the user:
`apply_unambiguous_fasta_repairs()` (a header pasted onto the end of a sequence
line, spreadsheet quotation marks, a missing `>` on a first header followed only
by DNA, a byte-order mark, line endings, and one unbroken block of at least 20
DNA bases with no `>` anywhere, which is named `sequence_1`) runs when the input is invalid, and if
that alone makes it valid the response carries `auto_repair` and the page adds
the repaired records and says what it changed (`event=fasta.auto_repaired`, no
rejection archive). `valid` still describes the text as sent. Everything else
-- dropping line-number tokens or stray text, guessing where a name starts,
naming empty headers -- stays a preview requiring an explicit Apply. Never
silently drop empty records, replace unknown bases, or remove punctuation to
make an invalid sequence pass. Both submission APIs validate before dedup can
discard a malformed record. Keep these checks on `analyze_dna_fasta()` in
`fasta_utils.py`, shared with workers; `parse_fasta_records()` remains the
permissive parser for existing pipeline artifacts.

New upstream calls should use `diagnostic_urlopen` from
`app/services/api_diagnostics.py`, or `record_requests_failure` for requests/httpx
responses. When HTTP succeeds but semantic validation fails later, explicitly
call `record_api_failure` with the response that failed validation. Do not
re-fetch the observation for diagnostics: it may have changed. Archive failures
emit `event=api.diagnostic_write_failed` and must never mask the original error.

Every log line emitted inside a request carries its origin:

```
[2026-08-14 08:01:02] [WARNING] [app.api.routes] ... [req=2abb1286 user=someone@example.com job=5db685aa-...]
```

so "who hit this error, on which job?" is a grep rather than a correlation
exercise against `access.log` plus a database query. Lines logged outside a
request (worker startup, CLI) carry no context suffix.

The suffix also carries `release=git:<sha>`, resolved once when the process
starts. `release=git:<sha>-dirty` means a Python file under `app/` was newer
than that commit at that moment (`_source_edited_since_commit()` in
`log_context.py`, by mtime): the process is running uncommitted edits on top of
`<sha>`, so do not read its behaviour off that commit alone.

**`DEGRADED` marks work that completed with less than was requested** — a tree
built without its NCBI references, rooting that could not be reapplied, subprocess
limits that could not be applied. These previously looked like success in the
logs. Find them with:

```bash
grep DEGRADED var/logs/errors.log
```

Add new ones with `log_degradation()` from `app/services/log_context.py` rather
than a bare `logger.warning`, so they stay countable.

**The digest replaces ad-hoc `awk`.** It reports non-2xx by endpoint, grouped
exceptions with affected users, degradations, 429s, slow endpoints, and the
heaviest clients:

```bash
.venv/bin/python scripts/dikarya_log_digest.py --hours 24
.venv/bin/python scripts/dikarya_log_digest.py --hours 168
# A job is only listed as having no terminal event once it is older than this
# (default 60 minutes), so a running RAxML job is never called orphaned.
.venv/bin/python scripts/dikarya_log_digest.py --hours 24 --unterminated-grace-minutes 240
```

The worker section reads **both** worker streams — `worker.log*` and
`worker-bulk.log*` — merged by timestamp. It globbed `worker.log*` alone until
2026-09-07, so every job that ran on the bulk queue was simply absent from the
digest, successes and stalls alike. A new stream needs adding to `WORKER_STEMS`
in the script.

`retried` counts reattempts; `deferred` counts planned waits, where the task
returned `rq.Retry` on purpose to wait for an upstream result and logged
`event=job.deferred` before doing so (the MycoMap NCBI rerun is the only one
today). Both produce a second `event=job.started`, which is why the marker is
needed to tell them apart — without it a normal MycoMap wait was reported as a
retry. A new deliberate `rq.Retry` must log `event=job.deferred` in the same
edit, or it will be counted as a failure reattempt.

### Reviewing only logs not reviewed before

Repeated agent log reviews use the durable checkpoint at
`.log-review-checkpoint.json`; conversation history, daily digest timestamps,
file mtimes, and log-rotation boundaries are not review checkpoints.

At the start of a review, run:

```bash
.venv/bin/python scripts/dikarya_log_digest.py --since-checkpoint
```

This reads the last successfully reviewed boundary without changing it and
prints an exact half-open UTC window plus a line such as
`checkpoint_candidate=2026-08-22T18:03:00Z`. Investigate and report everything
in that window. Capture the candidate exactly as printed; do not substitute the
time when the investigation finishes, because events arriving during the
review belong to the next review.

**Always report the digest's "Type specimens (weekly refresh)" section to the
user**, even when nothing else in the window is wrong: list every accession
under "New type sequences" (accession, status, organism, source), give the
run's statistics line, and pass on any removals, status changes, failed pass
or stale-refresh WARNING. The section is read from the refresh's own log
(`cache/type_specimens/refresh.log`, written by
`scripts/dikarya_refresh_type_specimens.py` as `event=type_specimens.*` lines),
because the `tree` user that runs the refresh cannot write to `var/logs`. A
first snapshot is summarised, not itemised.

Only after the review has completed successfully, advance the checkpoint:

```bash
.venv/bin/python scripts/dikarya_log_digest.py \
  --mark-reviewed 2026-08-22T18:03:00Z
```

Never advance the checkpoint for a failed, interrupted, partial, or merely
started review. The next run will intentionally cover the same records again.
To audit a particular historical interval without touching the checkpoint, use
`--since <ISO-8601 UTC> --until <ISO-8601 UTC>`. To initialize a missing
checkpoint, complete an initial explicit review, then mark its printed
`checkpoint_candidate`.

The window governs which files are opened, not just which records count: only
the live file, rotations that overlap the window, and the one rotation
immediately before it are read, so a 24-hour report does not decompress two
weeks of history. The coverage footer reports `scanned=` (lines read) separately
from `in-window=` (records inside the window), and percentages use the latter.

A cron entry (`ops/cron/dikarya-log-digest`) writes it daily at 07:05 UTC. Output
goes to `~/.dikarya/log-digests/` because `var/logs/` is `dikarya`-owned and the
`tree` user cannot write there.

The access log records **real client IPs** (via `ProxyFix`; it logged `127.0.0.1`
for everything before) and **request duration in microseconds** as the last field
(via `gunicorn.conf.py`, auto-loaded from the working directory).

```bash
# Scoped, read-only journal access. Usage: <unit-keyword> [lines]
sudo /usr/local/sbin/dikarya-journal worker          # defaults to 200 lines
sudo /usr/local/sbin/dikarya-journal web 1000
sudo /usr/local/sbin/dikarya-journal metrics 500 | grep -i error
```

Only `web`, `worker`, and `metrics` are accepted, and the second argument must be
an integer (capped at 5000). The wrapper deliberately forwards **no other
arguments** — `journalctl` ORs its `-u` flags, so passing arbitrary arguments
would let `-u ssh.service` read the entire journal and defeat the scoping. Filter
with your own `grep`/`awk` pipeline instead; that needs no privilege. Source is
`scripts/dikarya-journal`.

**Reach for the journal specifically when a process died rather than logged.**
systemd's own messages (`Main process exited, code=killed, status=9/KILL`, OOM
kills, drop-in start failures) never appear in application stdout, so
`worker.log` will not show them. A clean `Deactivated successfully` in the
journal means a deliberate restart, not a crash.

Note that a web or worker **restart produces a brief 502** while Gunicorn is
down (~3-4 seconds). A 502 that succeeds on retry, with a matching
`Stopping...`/`Started` pair in the journal, is a restart window and not a bug.
That window stays short only because `post_worker_init` in `gunicorn.conf.py`
makes SIGTERM raise `sse_registry.begin_shutdown()`, which closes open SSE
streams at once. The master closes its listener *before* draining workers, so
without it every restart was a full 30s (`graceful_timeout`) of site-wide 502s.

**Worker and metrics processes get their stdout/stderr handlers from
`app._install_logging()`, not from `logging.basicConfig()`.** The root logger
carries the WARNING-only `errors.log` mirror, which made RQ's
`_has_effective_handler()` skip installing its own handlers and made
`basicConfig()` a no-op that silently left the root logger at WARNING — killing
every INFO record including `event=job.started`. Non-Gunicorn processes now get
an explicit stdout (INFO+) / stderr (ERROR+) pair; Gunicorn processes
deliberately get none, because Gunicorn already owns those streams. If a new
process type stops logging, look there first.

`var/logs/worker.log` is fed by `StandardOutput=append:` in
`/etc/systemd/system/dikarya-worker.service.d/logging.conf` (source:
`scripts/dikarya-worker-logging.conf`). It only captures output from processes
started *after* that drop-in was loaded — if the file is empty while output is
still appearing in the journal, the running worker predates the config and needs
a restart (check for in-flight jobs first). Rotation is handled by
`ops/logrotate/dikarya`; the file must stay `dikarya`-owned so the in-process
logrotate in `app/services/log_rotation.py` can truncate it.

## The monitoring dashboard

`/admin/monitoring` shows live pipeline detail for every running and queued
job: which step each one is on and for how long, the tool's own progress
counter (RAxML bootstrap replicate, IQ-TREE iteration, MrBayes generation),
CPU/RSS of the processes on the worker, the last file the job wrote, how much
of its RQ timeout budget is gone, queue depths and per-worker state. It is
rendered by one JavaScript renderer fed by `/health/jobs`, from an inline
snapshot on first paint and from a 5-second poll after that, so the two views
cannot drift apart.

**The page and `/health/jobs` are unauthenticated, so nothing here may emit
anything derived from a submission**: no sequence headers, no notes, no
`outgroup`, no file contents. Options come from `PUBLIC_JOB_OPTION_KEYS`, a
whitelist rather than a filter, because `input_info.json` holds the submitter's
own text right beside them; progress lines are matched by regexes that capture
numbers only, because the tool logs they come from also contain taxon labels.
Keep new fields on that side of the line.

The job id itself is **not** on that list — ids are not treated as secrets here
(see the job-id conventions above). `_job_ref()` still truncates to 8
characters, but that is a display choice that keeps the table readable, not a
security boundary, so emitting a full id would be untidy rather than a leak.

A queued job has no job directory yet — the worker creates it — so its summary
falls back to the description RQ already stored, which `safe_job_description()`
built from counts and option names for this same reason.

## Ops / Debugging Notes

- Production runs under systemd (Gunicorn web + worker services).
- **nginx's crawler blocklist lives in `ops/nginx/00-bot-blocklist`** (the
  installed `/etc/nginx/sites-available/00-bot-blocklist` is a root-owned copy;
  the install command is in the file's header). Blocked crawlers get a 403 for
  everything except `/robots.txt`, and every bot it blocks must also have a
  `Disallow: /` group in `app/static/robots.txt`, so a compliant one can read
  that and stop instead of retrying against the 403.
- **`/amanitaceae/` is untrusted third-party content on our origin.** It is a
  static mirror (not in git) of Tulloss's amanitaceae.org, built 2026-05-30 from
  archived copies of a CMS that was compromised in 2023-24 (the "Boolka"
  campaign injected a script dropper into its content snippets). nginx serves
  it with a `Content-Security-Policy: sandbox ...` header (in
  `ops/nginx/dikarya`), so its legacy jQuery/xajax/CKEditor code runs in an
  opaque origin and cannot reach dikarya.us cookies, storage or same-origin
  APIs, and cannot load from or send to other hosts. Keep that header, and do
  not add third-party scripts to the mirror; the 2026-11-08 cleanup removed its
  Google Analytics loaders and the inert BeEF clean-up snippets. Backups from
  that cleanup are in `~/.dikarya/backups/`.
- If route changes do not appear in production, Gunicorn reload/restart may be required.
- `127.0.0.1` is not reachable for website tests in this environment; use `https://dikarya.us` for local website testing instead.
- Check app logs for 500 errors before changing code (see "Reading logs" above).
- `py-spy` is installed at `/usr/local/bin/py-spy`. Use it before restarting a hung
  web process, because a restart destroys the evidence:

  ```bash
  # What is every thread of a worker doing right now?
  sudo /usr/local/bin/py-spy dump --pid <gunicorn-worker-pid>
  # Live top-style view
  sudo /usr/local/bin/py-spy top --pid <gunicorn-worker-pid>
  ```

  **Agents cannot run this themselves.** Gunicorn workers run as the `dikarya`
  user, py-spy needs ptrace (root), and the `tree` user's passwordless sudo covers
  only the four wrappers listed above and below. Ask the human to run the dump and
  paste the output (in Claude Code they can prefix the command with `! ` to run it
  in session). If this becomes routine, add a root-owned wrapper following the
  same pattern as `dikarya-journal`, e.g. `/usr/local/sbin/dikarya-pyspy <pid>`,
  validating the PID argument rather than forwarding it blindly.

  Gunicorn runs `--workers 4 --threads 8` (verified against
  `/etc/systemd/system/dikarya-web.service` on 2026-08-24; this file previously
  said `--threads 2`), so **32 requests can be in flight at once**. A hang where workers are alive but idle (low CPU, few established sockets
  on `:8000`) means those slots are held by handlers that are sleeping rather than
  working — dump the threads to find which handler. Long-lived streaming endpoints
  such as `/api/job/<id>/events` (SSE) are the usual suspects.
- Jobs stuck in a non-terminal state (`queued`/`running`) keep SSE streams alive and
  consume request slots. Reap them with `flask reap-stuck-jobs` (see Commands).

## Documentation Split

- **CLAUDE.md** = implementation guidance, conventions, and safe-edit rules.
- **ARCHITECTURE.md** = deeper system design and reference details.

If making substantial changes, consult `ARCHITECTURE.md` for subsystem context, but keep code changes aligned with the conventions in this file.
