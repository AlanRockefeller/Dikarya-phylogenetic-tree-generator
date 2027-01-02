from flask import (
    render_template, redirect, url_for, abort, request, current_app, flash,
    jsonify, session, send_from_directory, send_file, Response,
)
from flask_login import current_user, login_required
from jinja2 import TemplateNotFound
from app.main import bp
from app.services.request_diagnostics import note_request_failure
from app.services.security_utils import (
    safe_next_url, validate_safe_file_path, validate_job_id,
)
from app.services.access_control import check_job_access
from app.extensions import limiter, db
from io import BytesIO
import logging
import os
import re
from collections import deque
from datetime import datetime
from xml.sax.saxutils import escape

logger = logging.getLogger(__name__)


VOUCHER_LABEL_PRESETS = {
    "avery_5160": {
        "name": "Avery 5160 / 8160",
        "page_width": 8.5,
        "page_height": 11,
        "label_width": 2.625,
        "label_height": 1,
        "columns": 3,
        "rows": 10,
        "margin_left": 0.1875,
        "margin_top": 0.5,
        "gap_x": 0.125,
        "gap_y": 0,
    },
    "avery_5167": {
        "name": "Avery 5167 / 8167",
        "page_width": 8.5,
        "page_height": 11,
        "label_width": 1.75,
        "label_height": 0.5,
        "columns": 4,
        "rows": 20,
        "margin_left": 0.3125,
        # 5167 sheets are not symmetric: 0.3125 + 4x1.75 + 3x0.3 leaves 0.2875.
        "margin_right": 0.2875,
        "margin_top": 0.5,
        "gap_x": 0.3,
        "gap_y": 0,
    },
    "letter_auto": {
        "name": "8.5 x 11 letter",
        "page_width": 8.5,
        "page_height": 11,
        "label_width": 2.625,
        "label_height": 1,
        "columns": 3,
        "rows": 10,
        "margin_left": 0.25,
        "margin_top": 0.25,
        "gap_x": 0,
        "gap_y": 0,
        "auto": True,
    },
}

VOUCHER_PDF_FONT_CHOICES = {
    "helvetica": {"name": "Helvetica", "pdf": "Helvetica", "rtf": "Arial", "css": "Arial, Helvetica, sans-serif"},
    "helvetica_bold": {"name": "Helvetica Bold", "pdf": "Helvetica-Bold", "rtf": "Arial", "css": "Arial, Helvetica, sans-serif", "weight": "700"},
    "helvetica_oblique": {"name": "Helvetica Oblique", "pdf": "Helvetica-Oblique", "rtf": "Arial", "css": "Arial, Helvetica, sans-serif", "style": "italic"},
    "helvetica_bold_oblique": {"name": "Helvetica Bold Oblique", "pdf": "Helvetica-BoldOblique", "rtf": "Arial", "css": "Arial, Helvetica, sans-serif", "weight": "700", "style": "italic"},
    "times": {"name": "Times Roman", "pdf": "Times-Roman", "rtf": "Times New Roman", "css": "'Times New Roman', Times, serif"},
    "times_bold": {"name": "Times Bold", "pdf": "Times-Bold", "rtf": "Times New Roman", "css": "'Times New Roman', Times, serif", "weight": "700"},
    "times_italic": {"name": "Times Italic", "pdf": "Times-Italic", "rtf": "Times New Roman", "css": "'Times New Roman', Times, serif", "style": "italic"},
    "times_bold_italic": {"name": "Times Bold Italic", "pdf": "Times-BoldItalic", "rtf": "Times New Roman", "css": "'Times New Roman', Times, serif", "weight": "700", "style": "italic"},
    "courier": {"name": "Courier", "pdf": "Courier", "rtf": "Courier New", "css": "'Courier New', Courier, monospace"},
    "courier_bold": {"name": "Courier Bold", "pdf": "Courier-Bold", "rtf": "Courier New", "css": "'Courier New', Courier, monospace", "weight": "700"},
    "courier_oblique": {"name": "Courier Oblique", "pdf": "Courier-Oblique", "rtf": "Courier New", "css": "'Courier New', Courier, monospace", "style": "italic"},
    "courier_bold_oblique": {"name": "Courier Bold Oblique", "pdf": "Courier-BoldOblique", "rtf": "Courier New", "css": "'Courier New', Courier, monospace", "weight": "700", "style": "italic"},
    "symbol": {"name": "Symbol", "pdf": "Symbol", "rtf": "Symbol", "css": "Symbol, serif"},
    "zapf_dingbats": {"name": "Zapf Dingbats", "pdf": "ZapfDingbats", "rtf": "Zapf Dingbats", "css": "'Zapf Dingbats', serif"},
}

VOUCHER_RTF_FONT_CHOICES = {
    "ibm_plex_sans": {"name": "IBM Plex Sans", "pdf": "Helvetica", "rtf": "IBM Plex Sans", "css": "'IBM Plex Sans', system-ui, sans-serif"},
    "cormorant_garamond": {"name": "Cormorant Garamond", "pdf": "Times-Roman", "rtf": "Cormorant Garamond", "css": "'Cormorant Garamond', Georgia, serif"},
    "jetbrains_mono": {"name": "JetBrains Mono", "pdf": "Courier", "rtf": "JetBrains Mono", "css": "'JetBrains Mono', monospace"},
    "ibm_plex_mono": {"name": "IBM Plex Mono", "pdf": "Courier", "rtf": "IBM Plex Mono", "css": "'IBM Plex Mono', 'JetBrains Mono', monospace"},
    "arial": {"name": "Arial", "pdf": "Helvetica", "rtf": "Arial", "css": "Arial, Helvetica, sans-serif"},
    "calibri": {"name": "Calibri", "pdf": "Helvetica", "rtf": "Calibri", "css": "Calibri, Arial, sans-serif"},
    "cambria": {"name": "Cambria", "pdf": "Times-Roman", "rtf": "Cambria", "css": "Cambria, Georgia, serif"},
    "courier_new": {"name": "Courier New", "pdf": "Courier", "rtf": "Courier New", "css": "'Courier New', Courier, monospace"},
    "georgia": {"name": "Georgia", "pdf": "Times-Roman", "rtf": "Georgia", "css": "Georgia, 'Times New Roman', serif"},
    "symbol": {"name": "Symbol", "pdf": "Symbol", "rtf": "Symbol", "css": "Symbol, serif"},
    "times_new_roman": {"name": "Times New Roman", "pdf": "Times-Roman", "rtf": "Times New Roman", "css": "'Times New Roman', Times, serif"},
    "verdana": {"name": "Verdana", "pdf": "Helvetica", "rtf": "Verdana", "css": "Verdana, Geneva, sans-serif"},
    "wingdings": {"name": "Wingdings", "pdf": "ZapfDingbats", "rtf": "Wingdings", "css": "Wingdings, serif"},
    "zapf_dingbats": {"name": "Zapf Dingbats", "pdf": "ZapfDingbats", "rtf": "Zapf Dingbats", "css": "'Zapf Dingbats', serif"},
}


def can_edit_whats_new():
    if not current_user.is_authenticated:
        return False
    # Read through config, like _require_inat_oauth_admin below, rather than
    # os.environ: the environment is only consulted once at Config import time,
    # so a test (or any caller that sets app.config directly) sees the same
    # answer the request does. Unset means the User.is_admin flag decides,
    # which is the historical behaviour.
    editor_emails = set(current_app.config.get("WHATS_NEW_EDITOR_EMAILS") or ())
    if editor_emails:
        email = (getattr(current_user, "email", "") or "").strip().lower()
        return email in editor_emails
    return bool(getattr(current_user, "is_admin", False))


def require_whats_new_editor(post_only=False):
    if not can_edit_whats_new():
        abort(404)
    if post_only and request.method != "POST":
        # Flask answers a GET to a POST-only route with 405, and a 405 confirms
        # the route exists. /whats-new/edit already 404s for everyone who is not
        # an editor, so the add/edit/delete endpoints beside it were the ones
        # telling scanners where to look -- they are probed regularly. Answer a
        # GET the same way whether or not the caller could have posted.
        abort(404)


def is_todo_admin():
    if not current_user.is_authenticated:
        return False
    admin_emails = set(current_app.config.get("TODO_ADMIN_EMAILS") or ())
    if admin_emails:
        email = (getattr(current_user, "email", "") or "").strip().lower()
        return email in admin_emails
    return bool(getattr(current_user, "is_admin", False))


def _sanitize_todo_input(name, suggestion):
    name = (name or "").strip()[:60]
    suggestion = (suggestion or "").strip()[:1000]

    # Preserve the original public todo character allowlist.
    name = re.sub(r'[^a-zA-Z0-9 ./,:!?\'\-áéíóúüÁÉÍÓÚÜñÑ]', '', name)
    suggestion = re.sub(r'[^a-zA-Z0-9 ./,:!?\'\-áéíóúüÁÉÍÓÚÜñÑ]', '', suggestion)

    name = re.sub(r'\s+', ' ', name).strip()[:60]
    suggestion = re.sub(r'\s+', ' ', suggestion).strip()[:1000]
    return name, suggestion


TODO_COMPLETION_NOTE_MAX = 2000


def _sanitize_todo_completion_note(note):
    """Admin-written note shown publicly on a done suggestion.

    Unlike public suggestions there is no character allowlist (Jinja escapes it
    on output); only control characters other than line breaks are dropped.
    """
    note = (note or "").replace("\r\n", "\n").replace("\r", "\n")
    note = re.sub(r'[\x00-\x09\x0b-\x1f\x7f]', '', note)
    note = re.sub(r'\n{3,}', '\n\n', note).strip()
    return note[:TODO_COMPLETION_NOTE_MAX] or None


# Set once the legacy bootstrap has been shown to be unnecessary in this
# process, so /todo stops issuing the probe query on every single GET. Not a
# cache of the todo list itself -- only of "the one-time import is behind us",
# which cannot become false again.
_LEGACY_TODOS_IMPORTED = False


def _import_legacy_todos_if_needed():
    global _LEGACY_TODOS_IMPORTED
    from app.models import TodoSuggestion

    if _LEGACY_TODOS_IMPORTED:
        return

    if TodoSuggestion.query.first():
        _LEGACY_TODOS_IMPORTED = True
        return

    todo_file = os.path.join(current_app.root_path, 'static', 'todos.txt')
    if not os.path.exists(todo_file):
        return

    legacy_entries = []
    try:
        with open(todo_file, 'r', encoding='utf-8', errors='replace') as f:
            legacy_lines = list(deque((line.strip() for line in f), maxlen=200))
    except OSError:
        return

    for line in legacy_lines:
        if not line:
            continue
        if ': ' in line:
            raw_name, raw_suggestion = line.split(': ', 1)
        elif ':' in line:
            raw_name, raw_suggestion = line.split(':', 1)
        else:
            raw_name, raw_suggestion = "Anonymous", line
        name, suggestion = _sanitize_todo_input(raw_name or "Anonymous", raw_suggestion)
        if not suggestion:
            continue
        legacy_entries.append(TodoSuggestion(name=name or "Anonymous", suggestion=suggestion))

    if legacy_entries:
        db.session.add_all(legacy_entries)
        db.session.commit()
    _LEGACY_TODOS_IMPORTED = True


# Alan 10/7/26 - MycoMap links to /tree?mycomap_url=<blast url>&one_click=1 so
# one click there starts the tree here. The page only fills in the URL and
# waits for a click unless the visitor arrived from MycoMap itself: otherwise
# any website could link visitors into running jobs. The Referer is set by the
# visitor's browser, so another site cannot claim to be MycoMap; a missing
# Referer (privacy settings, rel="noreferrer") just means one more click.
MYCOMAP_REFERRER_HOSTS = frozenset({
    "mycomap.org", "www.mycomap.org", "mycomap.com", "www.mycomap.com",
})


def _referred_by_mycomap():
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(request.referrer or "")
    except ValueError:
        return False
    return parts.scheme == "https" and (parts.hostname or "") in MYCOMAP_REFERRER_HOSTS


@bp.route('/tree')
def sequence_entry():
    from app.services import background_requests
    background_requests.ensure_session_owner()
    return render_template(
        'sequence_entry.html',
        mycomap_one_click_allowed=(
            request.args.get("one_click") == "1" and _referred_by_mycomap()
        ),
    )


@bp.route('/inat.finder.py')
@bp.route('/inat.finder')
@bp.route('/finder')
def inat_finder():
    """Browser-based version of Alan Rockefeller's iNat Finder utility."""
    return render_template('inat_finder.html')


@bp.route('/help')
def help_page():
    return render_template('help.html')


@bp.route('/help/quick-vs-thorough')
def quick_vs_thorough():
    # The 2026-12-16 replay of 60 real Quick Tree jobs built both ways, with an
    # interactive morph of the most different pairs (static/data, short labels).
    return render_template('quick_vs_thorough.html')


@bp.route('/help/trimming')
def trimming_help():
    # The 2026-12-17 measurement of what the default trimming removes, and a
    # rebuild of the 42 worst-hit jobs with and without trimAl's gap filter.
    return render_template('trimming_help.html')


@bp.route('/workbench')
def workbench():
    # Landing page for the Workbench section: one card per tool (from
    # app/navigation.py) plus the signed-in user's latest jobs.
    from app.models import Job
    from app.navigation import workbench_tools
    recent_jobs = []
    if current_user.is_authenticated:
        recent_jobs = (Job.query.filter_by(user_id=current_user.id)
                       .filter(Job.deleted_at.is_(None))
                       .order_by(Job.created_at.desc())
                       .limit(5).all())
    from app.services.job_name_service import current_names
    return render_template('workbench.html', tools=workbench_tools(),
                           recent_jobs=recent_jobs,
                           job_names=current_names(job.id for job in recent_jobs))


# Alan 8/14/26 - The site had no robots.txt at all, so crawlers had nothing telling
# them which paths are worth fetching. nginx serves this file directly when the
# config in ops/nginx/ is installed; this route is the fallback so it works either
# way, and so it stays correct if the vhost is ever rebuilt.
@bp.route('/robots.txt')
def robots_txt():
    return send_from_directory(
        current_app.static_folder, 'robots.txt', mimetype='text/plain'
    )


# Alan 8/14/26 - The public site is only a couple of dozen pages. Listing them
# explicitly lets search engines index everything without crawling the per-job URL
# space, which is unbounded and holds a request slot per fetch.
SITEMAP_ENDPOINTS = (
    ('journal.home', 'weekly', '1.0'),
    ('journal.about', 'monthly', '0.6'),
    ('journal.current_issue', 'weekly', '0.8'),
    ('journal.archive', 'monthly', '0.6'),
    ('journal.submit_manuscript', 'monthly', '0.6'),
    ('journal.ai_policy', 'monthly', '0.6'),
    ('journal.taxonomy', 'monthly', '0.6'),
    ('journal.reviewers', 'monthly', '0.5'),
    ('journal.authors', 'monthly', '0.6'),
    ('journal.resources', 'monthly', '0.5'),
    ('journal.contact', 'monthly', '0.5'),
    ('journal.support', 'monthly', '0.5'),
    ('main.workbench', 'weekly', '0.8'),
    ('main.sequence_entry', 'weekly', '0.9'),
    ('main.inat_finder', 'monthly', '0.7'),
    ('main.help_page', 'monthly', '0.7'),
    ('main.trimming_help', 'monthly', '0.5'),
    ('main.whats_new', 'weekly', '0.7'),
    ('main.voucher_labels', 'monthly', '0.5'),
    ('main.todo', 'monthly', '0.4'),
)

# Alan 12/24/26 - Pages on dikarya.us served by something other than this app,
# so they have no endpoint. /labels is the separate labelmaker app
# (/home/labels/labels) behind nginx; it was missing from the sitemap entirely.
SITEMAP_EXTRA_PATHS = (
    ('/labels', 'monthly', '0.7'),
)


@bp.route('/sitemap.xml')
def sitemap_xml():
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for endpoint, changefreq, priority in SITEMAP_ENDPOINTS:
        try:
            loc = url_for(endpoint, _external=True)
        except Exception:
            # An endpoint that has been renamed or removed should not take the
            # whole sitemap down with it.
            current_app.logger.warning("Sitemap: unknown endpoint %r; skipping", endpoint)
            continue
        lines.append(
            f'  <url><loc>{escape(loc)}</loc>'
            f'<changefreq>{changefreq}</changefreq>'
            f'<priority>{priority}</priority></url>'
        )
    for path, changefreq, priority in SITEMAP_EXTRA_PATHS:
        lines.append(
            f'  <url><loc>{escape(request.host_url.rstrip("/") + path)}</loc>'
            f'<changefreq>{changefreq}</changefreq>'
            f'<priority>{priority}</priority></url>'
        )
    # Taxon pages are files dropped into taxa/, so they are listed from disk
    # rather than from SITEMAP_ENDPOINTS. A failure here must not cost the
    # rest of the sitemap.
    try:
        from app.taxa import list_taxon_pages
        pages = list_taxon_pages()
        lines.append(
            f'  <url><loc>{escape(url_for("taxa.index", _external=True))}</loc>'
            + (f'<lastmod>{max(p.updated for p in pages).date().isoformat()}</lastmod>' if pages else '')
            + '<changefreq>weekly</changefreq><priority>0.8</priority></url>'
        )
        for page in pages:
            loc = url_for('taxa.page', name=page.name, _external=True)
            lines.append(
                f'  <url><loc>{escape(loc)}</loc>'
                f'<lastmod>{page.updated.date().isoformat()}</lastmod>'
                '<changefreq>monthly</changefreq><priority>0.7</priority></url>'
            )
    except Exception:
        current_app.logger.exception("Sitemap: could not list taxon pages")
    lines.append('</urlset>')
    return Response("\n".join(lines) + "\n", mimetype='application/xml')


def _voucher_int(value, default, lo, hi):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _voucher_float(value, default, lo, hi):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _voucher_page_count(form, labels_per_page):
    if form.get("pages") is not None:
        return _voucher_int(form.get("pages"), 1, 1, 100)
    count = _voucher_int(form.get("count"), 30, 1, 1000)
    return max(1, (count + labels_per_page - 1) // labels_per_page)


# One explicit ceiling on the length of a starting number, mirrored by
# startNumberParts() in voucher_labels.html so the browser preview and the
# generated sheet always agree. Nothing is ever truncated: a run longer than
# this is treated as unusable input and the default is used instead, and the
# page says so. The limit is also a real safety bound -- int() itself refuses a
# string past sys.get_int_max_str_digits() (4300 by default), so an unbounded
# parse here was a 500 waiting for someone to paste a wall of digits.
MAX_VOUCHER_NUMBER_DIGITS = 30


def _voucher_number_parts(form):
    prefix = re.sub(r'[\x00-\x1f\x7f]', '', form.get("prefix", "")).strip()[:32]
    start_raw = (form.get("start_number") or "001").strip()
    # fullmatch, not search: the whole field must be digits, mirroring
    # startNumberParts() in voucher_labels.html. Extracting the first digit run
    # made "ABC123" mean 123 -- a number the user never entered, with the
    # letters silently discarded rather than moved to the prefix field.
    start_match = re.fullmatch(r'[0-9]+', start_raw)
    digits = start_match.group(0) if start_match else None
    if not digits or len(digits) > MAX_VOUCHER_NUMBER_DIGITS:
        return prefix, 1, 3
    # Python ints are exact at any size, so the voucher number is preserved
    # verbatim; only the zero-padding width is capped.
    return prefix, int(digits), max(1, min(12, len(digits)))


def _voucher_format_label(prefix, start_number, number_width, offset):
    return f"{prefix}{str(start_number + offset).zfill(number_width)}"


def _voucher_label_values(form, layout):
    prefix, start_number, number_width = _voucher_number_parts(form)
    labels_per_page = max(1, layout["preset"]["columns"] * layout["preset"]["rows"])
    count = _voucher_page_count(form, labels_per_page) * labels_per_page
    return [_voucher_format_label(prefix, start_number, number_width, i) for i in range(count)]


def _voucher_fit_count(usable_size, label_size, gap_size):
    pitch = label_size + gap_size
    if pitch <= 0:
        return 1
    # Small epsilon so a layout that fits exactly is not rounded down by
    # floating point error in the sheet dimensions.
    return max(1, int((usable_size + gap_size + 1e-6) // pitch))


def _apply_auto_voucher_layout(preset, sample_label, font_size, min_gap_x=0, min_gap_y=0):
    page_width = preset["page_width"]
    page_height = preset["page_height"]
    margin_left = preset["margin_left"]
    margin_top = preset["margin_top"]
    usable_width = max(0.5, page_width - (margin_left * 2))
    usable_height = max(0.5, page_height - (margin_top * 2))
    text_width = max(1, len(sample_label or "000")) * font_size * 0.6 / 72
    text_height = font_size / 72
    label_width = min(usable_width, max(0.35, text_width + 0.18))
    label_height = min(usable_height, max(0.22, text_height + 0.12))
    columns = _voucher_fit_count(usable_width, label_width, min_gap_x)
    rows = _voucher_fit_count(usable_height, label_height, min_gap_y)
    gap_x = (usable_width - (columns * label_width)) / (columns - 1) if columns > 1 else 0
    gap_y = (usable_height - (rows * label_height)) / (rows - 1) if rows > 1 else 0
    preset.update({
        "label_width": label_width,
        "label_height": label_height,
        "columns": columns,
        "rows": rows,
        "gap_x": max(0, gap_x),
        "gap_y": max(0, gap_y),
    })
    return preset


def _voucher_font_choices_for_output(output_format):
    if output_format == "rtf":
        return VOUCHER_RTF_FONT_CHOICES
    return VOUCHER_PDF_FONT_CHOICES


def _voucher_layout_from_form(form, sample_label=None, output_format="pdf"):
    preset_key = form.get("label_size") or "avery_5160"
    preset = dict(VOUCHER_LABEL_PRESETS.get(preset_key, VOUCHER_LABEL_PRESETS["avery_5160"]))
    font_choices = _voucher_font_choices_for_output(output_format)
    default_font_key = "ibm_plex_sans" if output_format == "rtf" else "helvetica"
    font_key = form.get("font_family") or default_font_key
    font_size = _voucher_int(form.get("font_size"), 12, 6, 36)
    min_gap_x = _voucher_float(form.get("spacing_x"), 0.1, 0, 2)
    min_gap_y = _voucher_float(form.get("spacing_y"), 0.1, 0, 2)
    if preset_key == "custom":
        label_width = _voucher_float(form.get("custom_width"), 2.625, 0.5, 8.5)
        label_height = _voucher_float(form.get("custom_height"), 1, 0.25, 5)
        columns = _voucher_int(form.get("custom_columns"), 3, 1, 8)
        rows = _voucher_int(form.get("custom_rows"), 10, 1, 40)
        margin_left = _voucher_float(form.get("custom_margin_left"), 0.25, 0, 4)
        margin_top = _voucher_float(form.get("custom_margin_top"), 0.5, 0, 4)
        gap_x = _voucher_float(form.get("custom_gap_x"), 0.125, 0, 2)
        gap_y = _voucher_float(form.get("custom_gap_y"), 0, 0, 2)
        # Every other branch clamps the grid to what the sheet can hold; the
        # custom branch did not, so a request such as width 8.5 x 2 columns
        # printed labels past the edge of the page while still reporting the
        # full count per page. The custom form has no right/bottom margin field
        # and the renderer lays labels out from margin_left/margin_top to the
        # page edge, so the usable extent subtracts the leading margin only --
        # subtracting it twice would wrongly reject the 3-column default.
        usable_width = max(0.0, 8.5 - margin_left)
        usable_height = max(0.0, 11 - margin_top)
        # Clamp the label itself to the printable extent before fitting the
        # grid. _voucher_fit_count always returns at least one column, so a
        # label wider than the page minus its margin produced a single column
        # that still ran off the sheet -- the grid fit cannot rescue a cell that
        # does not fit on its own. Clamping first also means the stored layout
        # dimensions describe what is actually printed.
        if usable_width > 0:
            label_width = min(label_width, usable_width)
        if usable_height > 0:
            label_height = min(label_height, usable_height)
        columns = min(columns, _voucher_fit_count(usable_width, label_width, gap_x))
        rows = min(rows, _voucher_fit_count(usable_height, label_height, gap_y))
        preset.update({
            "name": "Custom",
            "page_width": 8.5,
            "page_height": 11,
            "label_width": label_width,
            "label_height": label_height,
            "columns": columns,
            "rows": rows,
            "margin_left": margin_left,
            "margin_top": margin_top,
            "gap_x": gap_x,
            "gap_y": gap_y,
        })
    elif preset.get("auto"):
        prefix, start_number, number_width = _voucher_number_parts(form)
        sample = sample_label or _voucher_format_label(prefix, start_number, number_width, 0)
        preset = _apply_auto_voucher_layout(preset, sample, font_size, min_gap_x, min_gap_y)
    else:
        preset["gap_x"] = max(preset["gap_x"], min_gap_x)
        preset["gap_y"] = max(preset["gap_y"], min_gap_y)
        # Sheet margins are not necessarily symmetric, so honour an explicit
        # margin_right/margin_bottom when the preset declares one.
        margin_right = preset.get("margin_right", preset["margin_left"])
        margin_bottom = preset.get("margin_bottom", preset["margin_top"])
        usable_width = max(0.5, preset["page_width"] - preset["margin_left"] - margin_right)
        usable_height = max(0.5, preset["page_height"] - preset["margin_top"] - margin_bottom)
        available_columns = min(
            preset["columns"],
            _voucher_fit_count(usable_width, preset["label_width"], preset["gap_x"]),
        )
        preset["rows"] = min(
            preset["rows"],
            _voucher_fit_count(usable_height, preset["label_height"], preset["gap_y"]),
        )
        preset["columns"] = _voucher_int(form.get("print_columns"), available_columns, 1, available_columns)
    return {
        "preset": preset,
        "font": font_choices.get(font_key, font_choices[default_font_key]),
        "font_size": font_size,
        "include_guides": form.get("include_guides") == "1",
    }


def _voucher_labels_and_layout(values, output_format="pdf"):
    layout = _voucher_layout_from_form(values, output_format=output_format)
    labels = _voucher_label_values(values, layout)
    if not layout["preset"].get("auto"):
        return labels, layout
    for _ in range(4):
        sample_label = max(labels or [""], key=len)
        next_layout = _voucher_layout_from_form(values, sample_label=sample_label, output_format=output_format)
        next_labels = _voucher_label_values(values, next_layout)
        current_preset = layout["preset"]
        next_preset = next_layout["preset"]
        if (
            current_preset["columns"] == next_preset["columns"]
            and current_preset["rows"] == next_preset["rows"]
            and len(labels) == len(next_labels)
        ):
            return next_labels, next_layout
        layout = next_layout
        labels = next_labels
    return labels, layout


def _pdf_escape(value):
    return str(value).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf_object(obj_id, body):
    return f"{obj_id} 0 obj\n{body}\nendobj\n".encode("latin-1")


def _build_voucher_pdf(labels, layout):
    preset = layout["preset"]
    font_name = layout["font"]["pdf"]
    font_size = layout["font_size"]
    page_w = preset["page_width"] * 72
    page_h = preset["page_height"] * 72
    label_w = preset["label_width"] * 72
    label_h = preset["label_height"] * 72
    margin_left = preset["margin_left"] * 72
    margin_top = preset["margin_top"] * 72
    gap_x = preset["gap_x"] * 72
    gap_y = preset["gap_y"] * 72
    per_page = max(1, preset["columns"] * preset["rows"])
    pages = [labels[i:i + per_page] for i in range(0, len(labels), per_page)]

    objects = []
    pages_refs = []
    next_obj = 3
    for page_labels in pages:
        content_parts = []
        for idx, label in enumerate(page_labels):
            row = idx // preset["columns"]
            col = idx % preset["columns"]
            x = margin_left + col * (label_w + gap_x)
            y_top = page_h - margin_top - row * (label_h + gap_y)
            y = y_top - (label_h / 2) - (font_size / 3)
            text_width = len(label) * font_size * 0.6
            text_x = x + max(4, (label_w - text_width) / 2)
            if layout["include_guides"]:
                content_parts.append(f"{x:.2f} {y_top - label_h:.2f} {label_w:.2f} {label_h:.2f} re S")
            content_parts.append(f"BT /F1 {font_size} Tf {text_x:.2f} {y:.2f} Td ({_pdf_escape(label)}) Tj ET")
        content = "\n".join(content_parts).encode("latin-1", errors="replace")
        content_id = next_obj
        page_id = next_obj + 1
        next_obj += 2
        objects.append(_pdf_object(content_id, f"<< /Length {len(content)} >>\nstream\n{content.decode('latin-1')}\nendstream"))
        objects.append(_pdf_object(page_id, f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_w:.2f} {page_h:.2f}] /Resources << /Font << /F1 1 0 R >> >> /Contents {content_id} 0 R >>"))
        pages_refs.append(f"{page_id} 0 R")

    pdf = BytesIO()
    pdf.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    font_object = _pdf_object(1, f"<< /Type /Font /Subtype /Type1 /BaseFont /{font_name} >>")
    pages_object = _pdf_object(2, f"<< /Type /Pages /Kids [{' '.join(pages_refs)}] /Count {len(pages_refs)} >>")
    all_objects = [font_object, pages_object] + objects
    for obj in all_objects:
        offsets.append(pdf.tell())
        pdf.write(obj)
    catalog_id = next_obj
    offsets.append(pdf.tell())
    pdf.write(_pdf_object(catalog_id, "<< /Type /Catalog /Pages 2 0 R >>"))
    xref_start = pdf.tell()
    pdf.write(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("latin-1"))
    for offset in offsets[1:]:
        pdf.write(f"{offset:010d} 00000 n \n".encode("latin-1"))
    pdf.write(f"trailer\n<< /Size {len(offsets)} /Root {catalog_id} 0 R >>\nstartxref\n{xref_start}\n%%EOF\n".encode("latin-1"))
    return pdf.getvalue()


def _rtf_escape(value):
    """Escape label text for an RTF document body.

    RTF is a 7-bit format: the header declares \\ansi, so a raw UTF-8 byte is
    read as a single Windows-1252 character and an accented voucher prefix
    ("Boleté", "Åland") came out mojibake. Non-ASCII therefore goes out as
    \\uN? escapes, where N is the signed 16-bit UTF-16 code unit and "?" is the
    one-character fallback for readers that do not understand \\u (matching the
    \\uc1 in the header). Characters outside the BMP are emitted as their
    surrogate pair rather than being dropped.
    """
    out = []
    for ch in str(value).replace("\r\n", "\n").replace("\r", "\n"):
        if ch == "\\":
            out.append("\\\\")
        elif ch == "{":
            out.append("\\{")
        elif ch == "}":
            out.append("\\}")
        elif ch == "\n":
            out.append("\\line ")
        elif ch == "\t":
            out.append("\\tab ")
        elif " " <= ch <= "~":
            out.append(ch)
        elif ord(ch) < 0x20:
            # Other control characters have no RTF meaning; drop them.
            continue
        else:
            code = ord(ch)
            if code < 0x10000:
                units = (code,)
            else:
                offset = code - 0x10000
                units = (0xD800 + (offset >> 10), 0xDC00 + (offset & 0x3FF))
            for unit in units:
                # RTF's \uN takes a *signed* 16-bit value.
                out.append(f"\\u{unit - 0x10000 if unit > 0x7FFF else unit}?")
    return "".join(out)


def _build_voucher_rtf(labels, layout):
    preset = layout["preset"]
    font = layout["font"]["rtf"]
    font_half_points = layout["font_size"] * 2
    cell_w = int(preset["label_width"] * 1440)
    cell_h = int(preset["label_height"] * 1440)
    rows = []
    for i in range(0, len(labels), preset["columns"]):
        row_labels = labels[i:i + preset["columns"]]
        row = [f"\\trowd\\trgaph0\\trleft0\\trrh{cell_h}"]
        for col in range(len(row_labels)):
            row.append(f"\\cellx{cell_w * (col + 1)}")
        for label in row_labels:
            row.append(f"\\pard\\intbl\\qc\\f0\\fs{font_half_points} {_rtf_escape(label)}\\cell")
        row.append("\\row")
        rows.append("".join(row))
    # \uc1: every \uN escape written by _rtf_escape is followed by exactly one
    # ASCII fallback character.
    return ("{\\rtf1\\ansi\\ansicpg1252\\uc1\\deff0"
            f"{{\\fonttbl{{\\f0 {font};}}}}"
            "\\margl720\\margr720\\margt720\\margb720\n"
            + "\n".join(rows)
            + "}").encode("utf-8")


@bp.route('/voucher')
@bp.route('/vouchers')
def voucherredirect():
    return redirect(url_for('main.voucher_labels'), code=301)


@bp.route('/voucher-labels', methods=['GET'])
def voucher_labels():
    return render_template(
        'voucher_labels.html',
        presets=VOUCHER_LABEL_PRESETS,
        pdf_fonts=list(VOUCHER_PDF_FONT_CHOICES.items()),
        rtf_fonts=list(VOUCHER_RTF_FONT_CHOICES.items()),
    )


# The label count is already bounded by the form parsers -- pages <= 100 and a
# per-page count that cannot exceed what physically fits on the sheet -- which
# caps a single export at 2,700 labels, ~30 ms of work and ~150 KB. So the
# workload per request is fine; what was missing was a bound on the *number* of
# requests, since this is public, unauthenticated, and answers with a generated
# document. A separate total-label cap would sit above the maximum the form can
# actually produce and would only ever reject valid input.
@bp.route('/voucher-labels/export', methods=['GET', 'POST'])
@limiter.limit("30 per minute; 300 per hour")
def voucher_labels_export():
    values = request.form if request.method == "POST" else request.args
    output_format = (values.get("output_format") or "pdf").lower()
    labels, layout = _voucher_labels_and_layout(values, output_format=output_format)
    if output_format == "rtf":
        data = _build_voucher_rtf(labels, layout)
        return Response(
            data,
            mimetype="application/rtf",
            headers={"Content-Disposition": "attachment; filename=voucher-labels.rtf"},
        )
    data = _build_voucher_pdf(labels, layout)
    return Response(
        data,
        mimetype="application/pdf",
        headers={"Content-Disposition": "attachment; filename=voucher-labels.pdf"},
    )


@bp.route('/test')
def dosage_test():
    try:
        return render_template('test.html')
    except TemplateNotFound:
        abort(404)


def _dosage_service_or_404():
    """app/dosage is deployed separately (gitignored); a checkout without it
    answers 404 here, as /test does without its template, rather than a 500."""
    try:
        from app.dosage import service as dosage_service
    except ImportError:
        abort(404)
    return dosage_service


@bp.route('/test/data')
def dosage_test_data():
    """Every measurement behind the estimator, as one readable table."""
    dosage_service = _dosage_service_or_404()
    try:
        data = dosage_service.all_measurements()
    except dosage_service.DosageDataUnavailable:
        abort(503)
    return render_template('dosage_data.html', **data)


@bp.route('/test/embed/data')
def dosage_test_data_embed():
    """The same table in the Novel Health look, linked from /test/embed.

    It opens in its own tab, so it keeps the default X-Frame-Options: DENY;
    /test/embed stays the only page that may be framed.
    """
    dosage_service = _dosage_service_or_404()
    try:
        data = dosage_service.all_measurements()
    except dosage_service.DosageDataUnavailable:
        abort(503)
    return render_template('dosage_data_embed.html', **data)


_FRAME_ANCESTOR_RE = re.compile(r"^https://[a-z0-9.-]+(?::\d{1,5})?$")


def _dosage_embed_frame_ancestors():
    """Origins allowed to frame /test/embed, from DOSAGE_EMBED_FRAME_ANCESTORS.

    Anything that is not a bare https origin is dropped, so a stray path, a
    wildcard or a quote in the environment can never widen or break the header.
    """
    raw = current_app.config.get("DOSAGE_EMBED_FRAME_ANCESTORS") or ""
    return [token for token in raw.lower().split() if _FRAME_ANCESTOR_RE.match(token)]


@bp.route('/test/embed')
def dosage_test_embed():
    """The estimator without the Dikarya shell, styled for novel-health.com's iframe."""
    try:
        html = render_template(
            'dosage_embed.html',
            show_header=request.args.get('header') != '0',
        )
    except TemplateNotFound:
        abort(404)
    response = current_app.make_response(html)
    # frame-ancestors replaces X-Frame-Options for this one page;
    # _set_security_headers() skips its DENY when this is present.
    sources = " ".join(["'self'", *_dosage_embed_frame_ancestors()])
    response.headers["Content-Security-Policy"] = f"frame-ancestors {sources}"
    return response


# Session key holding an anonymous visitor's last What's New view, as an ISO
# timestamp. Deliberately not a database row: see whats_new() below.
WHATS_NEW_SESSION_KEY = "whats_new_last_viewed"


def read_anonymous_whats_new_view():
    """Last time this browser opened /whats-new, or None. Never raises."""
    try:
        raw = session.get(WHATS_NEW_SESSION_KEY)
        return datetime.fromisoformat(raw) if raw else None
    except (ValueError, TypeError):
        # A cookie carrying junk in this key just means "not seen yet".
        return None


def write_anonymous_whats_new_view(seen_at):
    session[WHATS_NEW_SESSION_KEY] = seen_at.isoformat()


@bp.route('/whats-new')
def whats_new():
    from app.models import WhatsNewEntry, WhatsNewView

    entries = WhatsNewEntry.query.order_by(WhatsNewEntry.published_at.desc()).all()

    now = datetime.utcnow()
    if current_user.is_authenticated:
        # A logged-in reader has an account to hang this off, and wants the
        # badge to agree across their devices, so it stays in the database.
        view_record = WhatsNewView.query.filter_by(user_id=current_user.id).first()
        last_viewed = view_record.last_viewed_at if view_record else None
        if view_record:
            view_record.last_viewed_at = now
        else:
            db.session.add(WhatsNewView(user_id=current_user.id, last_viewed_at=now))
        db.session.commit()
    else:
        # Anonymous readers used to get a row keyed by request.remote_addr: a
        # write to the database on a GET, storing an IP address indefinitely,
        # for no purpose beyond remembering that this browser had seen the page.
        # The session cookie already is per-browser state and is exactly the
        # right size for this.
        last_viewed = read_anonymous_whats_new_view()
        write_anonymous_whats_new_view(now)

    return render_template(
        'whats_new.html',
        entries=entries,
        last_viewed=last_viewed,
        can_edit_whats_new=can_edit_whats_new(),
        edit_mode=False
    )


@bp.route('/whats-new/edit')
def whats_new_edit():
    require_whats_new_editor()

    from app.models import WhatsNewEntry

    entries = WhatsNewEntry.query.order_by(WhatsNewEntry.published_at.desc()).all()
    return render_template(
        'whats_new.html',
        entries=entries,
        last_viewed=None,
        can_edit_whats_new=True,
        edit_mode=True
    )


@bp.route('/whats-new/add', methods=['GET', 'POST'])
def whats_new_add():
    require_whats_new_editor(post_only=True)

    from app.models import WhatsNewEntry

    title = (request.form.get("title") or "").strip()
    body = (request.form.get("body") or "").strip()
    category = (request.form.get("category") or "update").strip().lower()

    if category not in {"feature", "fix", "improvement", "update"}:
        category = "update"

    if not title or not body:
        flash("Title and body are required.", "error")
        return redirect(url_for("main.whats_new_edit"))

    entry = WhatsNewEntry(title=title[:255], body=body, category=category)
    db.session.add(entry)
    db.session.commit()
    flash("What's New item added.", "success")
    return redirect(url_for("main.whats_new_edit"))


@bp.route('/whats-new/<int:entry_id>/edit', methods=['GET', 'POST'])
def whats_new_update(entry_id):
    require_whats_new_editor(post_only=True)

    from app.models import WhatsNewEntry

    entry = WhatsNewEntry.query.get_or_404(entry_id)
    title = (request.form.get("title") or "").strip()
    body = (request.form.get("body") or "").strip()
    category = (request.form.get("category") or "update").strip().lower()

    if category not in {"feature", "fix", "improvement", "update"}:
        category = "update"

    if not title or not body:
        flash("Title and body are required.", "error")
        return redirect(url_for("main.whats_new_edit"))

    entry.title = title[:255]
    entry.body = body
    entry.category = category
    db.session.commit()
    flash("What's New item updated.", "success")
    return redirect(url_for("main.whats_new_edit"))


@bp.route('/whats-new/<int:entry_id>/delete', methods=['GET', 'POST'])
def whats_new_delete(entry_id):
    require_whats_new_editor(post_only=True)

    from app.models import WhatsNewEntry

    entry = WhatsNewEntry.query.get_or_404(entry_id)
    db.session.delete(entry)
    db.session.commit()
    flash("What's New item deleted.", "success")
    # startswith("/") alone let `//evil.tld/phish` through: the browser reads
    # that as protocol-relative and leaves the site. Same validation as the
    # login form's ?next=.
    next_url = safe_next_url(request.form.get("next"))
    if next_url:
        return redirect(next_url)
    return redirect(url_for("main.whats_new_edit"))

@bp.route('/job')
def jobredirect():
    return redirect(url_for('user.user_jobs'))

def _resolve_job_ref(ref):
    """Resolve the <x> of /job/<x> (a job id or a custom URL name) or abort.

    400 for a spelling that is neither, 404 for one that names nothing (the
    decoy id included, so the honeytoken answers like any missing job).
    """
    from app.services.job_name_service import looks_like_name, resolve
    from app.services.security_honeytokens import honeytoken_hit

    if honeytoken_hit(request.path):
        abort(404)
    if not validate_job_id(ref) and not looks_like_name(ref):
        abort(400)
    resolved = resolve(ref)
    if resolved is None:
        abort(404)
    # Custom names survive a purge. Check the target before even a retired
    # link can disclose its current URL, using the same rules as a direct ID.
    db_job, error_msg, status_code = check_job_access(resolved.job_id, mode="view")
    if error_msg:
        abort(404 if status_code in (401, 403) else status_code)
    return resolved, db_job


def _redirect_to_canonical(resolved, suffix=""):
    """301 to the tree's current URL, keeping the query string."""
    target = url_for('main.job_page', job_id=resolved.canonical_ref) + suffix
    query = request.query_string.decode("utf-8", "replace")
    if query:
        target = f"{target}?{query}"
    response = redirect(target, code=301)
    # The target moves when the owner renames the tree, and a name can come
    # back to the same tree later (A -> B -> A); a browser that cached A -> B
    # would then loop. Keep the 301 status for crawlers, but never cache it.
    response.headers["Cache-Control"] = "no-store"
    return response


def _job_shows_tree(job_id, db_job):
    """True when /job/<x> should show the viewer rather than the progress page.

    The progress page while a build or a recompute is queued or running (it
    reloads into the tree when the run finishes), and while no tree exists
    yet; the viewer otherwise -- including after a failed recompute, which
    leaves the previous tree in place.
    """
    from app.services.social_preview_service import _tree_file

    if db_job is not None and db_job.status in ("queued", "running"):
        return False
    try:
        return _tree_file(Config.JOB_DIR / job_id) is not None
    except Exception:
        logger.exception("Could not check for a tree for job %s", job_id)
        return False


@bp.route('/job/<job_id>')
def job_page(job_id):
    """A tree's link: /job/<id> or /job/<custom name>.

    Shows whatever state the job is in -- the tree once it is built, the
    progress page before that or while a recompute runs. A retired custom
    name redirects to the tree's current URL.
    """
    resolved, db_job = _resolve_job_ref(job_id)
    if resolved.retired:
        return _redirect_to_canonical(resolved)
    if _job_shows_tree(resolved.job_id, db_job):
        return _render_job_viewer(resolved.job_id, resolved.current_name, db_job)
    return _render_job_status(resolved.job_id, resolved.current_name, db_job)


@bp.route('/job/<job_id>/status')
def job_status(job_id):
    """The progress page, at its own address once /job/<x> shows the tree.

    Linked from the viewer as "Run details": log downloads, the submission
    warnings and the pipeline summary live only here.
    """
    resolved, db_job = _resolve_job_ref(job_id)
    if resolved.retired:
        return _redirect_to_canonical(resolved, "/status")
    return _render_job_status(resolved.job_id, resolved.current_name, db_job,
                              details_page=True)


def _render_job_status(job_id, job_name, job_record, details_page=False):
    from app.services.job_name_service import job_path
    from app.services.job_title_service import display_title
    from app.workers.queue import get_job_status
    status_info = get_job_status(job_id)

    # Warnings recorded at submission for input that cannot produce an
    # informative tree (two sequences, or a set that is all one sequence). Shown
    # here because the submit page redirects immediately, so a toast there would
    # be gone before it was read.
    input_warnings = []
    if job_record and isinstance(job_record.metrics, dict):
        input_warnings = job_record.metrics.get("input_warnings") or []

    return render_template('job_status.html', job_id=job_id,
                           status=status_info.get('status', 'unknown'),
                           input_warnings=input_warnings,
                           tree_url=job_path(job_id, job_name or ""),
                           page_title=display_title(job_record),
                           details_page=details_page)


# Alan 11/8/26 - /job/<id>/ (trailing slash) answered 404 even for jobs that
# exist; send it to the canonical page. A malformed id keeps its 400, and the
# decoy id keeps answering 404 so the honeytoken still trips on this spelling.
@bp.route('/job/<job_id>/')
def job_status_trailing_slash(job_id):
    _resolve_job_ref(job_id)
    return redirect(url_for('main.job_page', job_id=job_id), code=308)


@bp.post('/job/<job_id>/retry-mycomap-ncbi')
@limiter.limit("6 per minute; 60 per hour")
def retry_mycomap_ncbi(job_id):
    """Retry a missing NCBI export on a completed local-only MycoMap tree."""
    db_job, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        abort(status_code)
    if not db_job or db_job.status != "completed":
        abort(409)

    from app.config import Config
    from app.services.artifact_storage import open_artifact
    from app.services.mycomap_service import parse_mycomap_result_reference
    from app.workers.queue import get_queue, get_redis_connection, safe_job_description
    from app.services.inaturalist_tree_service import reconcile_delayed_ncbi_results

    info_path = Config.JOB_DIR / job_id / "input_info.json"
    try:
        with open_artifact(info_path, "rt") as handle:
            details = json.load(handle)
    except (OSError, ValueError):
        abort(409)
    url = str(details.get("mycomap_blast_url") or
              (db_job.metrics or {}).get("mycomap_blast_url") or "").strip()
    records = details.get("sequence_metadata") or []
    if (not parse_mycomap_result_reference(url)
            or not any(row.get("source") == "mycomap" and row.get("hit_source") == "local"
                       for row in records if isinstance(row, dict))
            or any(row.get("source") == "mycomap" and row.get("hit_source") == "ncbi"
                   for row in records if isinstance(row, dict))):
        abort(409)

    metrics = dict(db_job.metrics or {})
    rerun = dict(metrics.get("mycomap_blast_rerun") or {})
    if rerun.get("ncbi_fallback_local_only") or rerun.get("ncbi_recompute_pending"):
        flash("An NCBI follow-up is already scheduled for this tree.", "info")
        return redirect(_job_path(job_id))

    # A deterministic short lock prevents repeated clicks from queuing parallel
    # appends and recomputes. The existing recheck is still idempotent if a
    # worker restart redelivers one of these jobs.
    try:
        redis = get_redis_connection()
        lock_key = f"mycomap-ncbi-manual-retry:{job_id}"
        acquired = redis.set(lock_key, "1", nx=True, ex=600)
    except Exception:
        logger.exception("Could not reserve MycoMap NCBI retry for job %s", job_id)
        abort(503)
    if not acquired:
        flash("An NCBI retry has already been requested.", "info")
        return redirect(_job_path(job_id))
    previous_metrics = dict(metrics)
    try:
        rerun["ncbi_fallback_local_only"] = True
        rerun["ncbi_download_failed"] = True
        rerun["ncbi_recheck_count"] = 0
        metrics["mycomap_blast_rerun"] = rerun
        metrics["mycomap_blast_url"] = url
        warning = (
            "MycoMap NCBI download is being retried. This tree remains local-only "
            "until any recovered NCBI sequences are added and the tree is rebuilt."
        )
        metrics["mycomap_refresh_warnings"] = list(dict.fromkeys(
            list(metrics.get("mycomap_refresh_warnings") or []) + [warning]
        ))
        db_job.metrics = metrics
        db.session.commit()
        get_queue("phylo_bulk").enqueue(
            reconcile_delayed_ncbi_results, job_id, job_timeout="10m",
            description=safe_job_description("manual ncbi reconcile", job_id=job_id),
        )
    except Exception:
        logger.exception("Could not schedule MycoMap NCBI retry for job %s", job_id)
        try:
            db.session.rollback()
            db_job.metrics = previous_metrics
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("Could not restore metrics for job %s", job_id)
        try:
            redis.delete(lock_key)
        except Exception:
            logger.exception("Could not release NCBI retry lock for job %s", job_id)
        abort(503)
    flash("MycoMap NCBI retry queued. The tree will rebuild if new sequences arrive.", "success")
    return redirect(_job_path(job_id))

from app.config import Config
import json

def _job_path(job_id):
    from app.services.job_name_service import job_path
    return job_path(job_id)


@bp.route('/job/<job_id>/view')
def job_viewer(job_id):
    """The viewer's old address: every /view link redirects to /job/<x>."""
    resolved, _ = _resolve_job_ref(job_id)
    return _redirect_to_canonical(resolved)


def _render_job_viewer(job_id, job_name, db_job):
    # Determine View-Only status logic
    # view_only = True if the job has an owner and the current user is NOT that owner.
    # Legacy/Anonymous jobs (user_id=None) remain mutable by public (view_only=False).
    view_only = False
    if db_job and db_job.user_id is not None:
        if not current_user.is_authenticated or current_user.id != db_job.user_id:
            view_only = True

    # Jobs finished before automatic titles existed get theirs on first view.
    from app.models import Job as _Job
    if isinstance(db_job, _Job):
        from app.services.job_title_service import ensure_viewer_title
        ensure_viewer_title(db_job)

    # Fetch job details for display
    job_dir = Config.JOB_DIR / job_id
    input_info_path = job_dir / "input_info.json"
    
    job_details = {}
    if validate_safe_file_path(input_info_path, job_dir):
        try:
            with open(input_info_path, 'r') as f:
                job_details = json.load(f)
        except (OSError, ValueError) as exc:
            # The viewer still renders with no submitted-parameters panel, but
            # which job lost its metadata used to be unrecoverable from the
            # logs. ValueError covers JSONDecodeError and the UnicodeDecodeError
            # a truncated/binary file raises.
            from app.services.log_context import log_degradation
            log_degradation(
                logger, "job_metadata_unreadable",
                "Tree viewer rendered without the job's submitted parameters",
                job_id=job_id, file="input_info.json",
                exception=type(exc).__name__,
            )

    # input_info.json can carry raw JSON-request values for the boolean
    # settings, and "false" is the one that bites: a non-empty string is truthy
    # in Jinja, so the page reported a setting as on while the worker -- which
    # goes through coerce_bool -- had already run it off.
    from app.services.security_utils import coerce_bool as _coerce_bool
    for _flag in ("mcmc_stop_early", "trim_terminal_overhangs",
                  "enable_bootstrap", "moose_enabled", "early_stopping"):
        if _flag in job_details:
            job_details[_flag] = _coerce_bool(job_details[_flag], default=False)[0]

    mycomap_blast_url = job_details.get("mycomap_blast_url")
    if not mycomap_blast_url and db_job and isinstance(db_job.metrics, dict):
        mycomap_blast_url = db_job.metrics.get("mycomap_blast_url")
    if mycomap_blast_url:
        try:
            # Provider-aware: a .org result link is as valid as a .com one.
            # Still no network request; the .com branch is validate_mycomap_url.
            from app.services.mycomap_service import parse_mycomap_result_reference
            mycomap_blast_url = str(mycomap_blast_url).strip()
            if parse_mycomap_result_reference(mycomap_blast_url):
                job_details["mycomap_blast_url"] = mycomap_blast_url
            else:
                job_details.pop("mycomap_blast_url", None)
        except Exception:
            job_details.pop("mycomap_blast_url", None)

    inat_source_url = job_details.get("inat_source_url")
    if not inat_source_url and db_job and isinstance(db_job.metrics, dict):
        inat_source_url = db_job.metrics.get("inat_source_url")
    if inat_source_url:
        from app.services.inaturalist_service import canonical_inaturalist_source_url
        inat_source_url = canonical_inaturalist_source_url(inat_source_url)
        if inat_source_url:
            job_details["inat_source_url"] = inat_source_url
        else:
            job_details.pop("inat_source_url", None)

    # Alan 12/23/26 - The Mushroom Observer counterpart. Rebuilt from the stored
    # observation number, so only a canonical link can reach the page.
    job_details.pop("mo_source_url", None)
    if db_job and isinstance(db_job.metrics, dict):
        try:
            mo_observation_id = int(db_job.metrics.get("mo_observation_id") or 0)
        except (TypeError, ValueError):
            mo_observation_id = 0
        if mo_observation_id > 0:
            job_details["mo_source_url"] = f"https://mushroomobserver.org/obs/{mo_observation_id}"

    # Hide the Claude review control entirely when no API key is configured,
    # rather than offering a button that can only ever answer 503.
    from app.services.tree_analysis_service import (
        is_configured as claude_review_enabled,
        resolve_tree_generation_context,
        resolve_tree_support_context,
    )

    # The viewer used to resolve the tree builder from input_info.json alone
    # while the review preferred the builder's own metadata, so a recomputed job
    # could show one support scale on the badge and describe another in the
    # review. Both read the same resolution now.
    try:
        tree_support_context = resolve_tree_support_context(job_dir)
    except Exception:
        tree_support_context = {
            "tree_method": job_details.get("tree_method", "") or "",
            "alrt_only": False,
        }
    try:
        generation_details = resolve_tree_generation_context(job_dir, job_details)
    except Exception:
        logger.exception("Could not resolve generation details for job %s", job_id)
        generation_details = {}

    # Which tips are type specimens (MycoMap's list plus GenBank /type_material).
    # Display metadata only; a failure here must never stop the tree rendering.
    try:
        from app.services.type_specimen_service import type_specimens_for_job
        type_specimens = type_specimens_for_job(job_dir, job_details.get("sequence_metadata"))
    except Exception:
        logger.exception("Could not resolve type specimens for job %s", job_id)
        type_specimens = {"records": {}, "names": {}}

    # Alan 12/12/26 - Which iNaturalist / Mushroom Observer / GenBank records
    # each tip names, for the hover cards and the map (tip_record_service.py).
    # Offline (no network); the cards themselves are fetched by the viewer on
    # demand. Display metadata only; a failure must never stop the tree rendering.
    try:
        from app.services.tip_record_service import tip_refs_for_job
        tip_record_refs = tip_refs_for_job(job_dir, job_details.get("sequence_metadata"))
    except Exception:
        logger.exception("Could not resolve tip record references for job %s", job_id)
        tip_record_refs = {"names": {}}
    # Alan 12/23/26 - Cards for MycoMap dataset records (UNITE, BOLD, curated
    # annotation files) that name no external record; built offline.
    try:
        from app.services.tip_record_service import local_cards_for_job
        tip_record_refs["local"] = local_cards_for_job(
            job_dir, job_details.get("sequence_metadata"), tip_record_refs.get("names"),
            job_details.get("mycomap_blast_url"))
    except Exception:
        logger.exception("Could not build MycoMap dataset cards for job %s", job_id)

    # Suspected dirty read ends (dirty_read_service.py), shared by the tree and alignment viewers.
    # Display metadata only, like the type markers; a failure must never stop the tree rendering.
    try:
        from app.services.dirty_read_service import dirty_read_ends_for_job
        dirty_reads = dirty_read_ends_for_job(job_dir)
    except Exception:
        logger.exception("Could not detect dirty read ends for job %s", job_id)
        dirty_reads = {"names": {}}

    mycomap_records = [row for row in job_details.get("sequence_metadata", [])
                       if isinstance(row, dict) and row.get("source") == "mycomap"]
    rerun_state = ((db_job.metrics or {}).get("mycomap_blast_rerun") or {}) \
        if db_job and isinstance(db_job.metrics, dict) else {}
    mycomap_ncbi_retry_available = bool(
        not view_only and db_job and db_job.status == "completed"
        and job_details.get("mycomap_blast_url")
        and any(row.get("hit_source") == "local" for row in mycomap_records)
        and not any(row.get("hit_source") == "ncbi" for row in mycomap_records)
        and not rerun_state.get("ncbi_fallback_local_only")
        and not rerun_state.get("ncbi_recompute_pending")
    )

    # Alan 12/16/26 - When the tree was built and when the BLAST searches behind
    # it ran (job_dates_service.py). Display only; never stops the render.
    try:
        from app.services.job_dates_service import stamped_blast_searches, tree_build_dates
        tree_dates = tree_build_dates(job_dir, db_job)
        blast_searches = stamped_blast_searches(job_details.get("sequence_metadata"))
    except Exception:
        logger.exception("Could not resolve tree/BLAST dates for job %s", job_id)
        tree_dates, blast_searches = {}, []

    social = _job_social_meta(job_id, job_dir, job_name)
    from app.services.job_title_service import SITE_SUFFIX, display_title
    shown_title = display_title(db_job)
    if shown_title:
        social["title"] = shown_title + SITE_SUFFIX
    else:
        shown_title = social["title"].removesuffix(SITE_SUFFIX)
    owner_signed_in = bool(
        db_job is not None and db_job.user_id is not None
        and current_user.is_authenticated and current_user.id == db_job.user_id
    )
    tree_naming = {
        "title": getattr(db_job, "title", None) or "",
        "auto_title": getattr(db_job, "auto_title", None) or shown_title,
        "display_title": shown_title,
        "name": job_name or "",
        "url": social["url"],
        "url_base": url_for("main.job_page", job_id="x", _external=True,
                            _scheme="https")[:-1],
        "id_url": url_for("main.job_page", job_id=job_id, _external=True, _scheme="https"),
        # A title follows the ordinary edit rule; a custom URL is a claim on a
        # shared namespace, so only the signed-in owner of an owned tree.
        "can_edit_title": bool(not view_only and db_job is not None),
        "can_claim_url": owner_signed_in,
        "ownerless": bool(db_job is None or db_job.user_id is None),
        "status_url": url_for("main.job_status", job_id=job_name or job_id),
        # The tree as plain text, by id so the link survives a rename.
        "newick_url": url_for("main.job_tree_newick", job_id=job_id, _external=True,
                              _scheme="https"),
    }

    # The observation the viewer offers a ready-made comment for (comment_image_modal).
    # Display only; never stops the render.
    try:
        from app.services.comment_image_service import comment_target_for_job
        comment_target = comment_target_for_job(
            job_dir, db_job.metrics if db_job else None, tip_record_refs,
            job_details.get("inat_source_url"))
    except Exception:
        logger.exception("Could not resolve the comment target for job %s", job_id)
        comment_target = None

    return render_template(
        'job_viewer.html', job_id=job_id, job_details=job_details, view_only=view_only,
        social=social,
        tree_naming=tree_naming,
        comment_target=comment_target,
        tree_dates=tree_dates,
        blast_searches=blast_searches,
        type_specimens=type_specimens,
        tip_record_refs=tip_record_refs,
        dirty_reads=dirty_reads,
        claude_review_enabled=claude_review_enabled(),
        tree_support_context=tree_support_context,
        generation_details=generation_details,
        mycomap_refresh_warnings=(db_job.metrics or {}).get("mycomap_refresh_warnings", [])
        if db_job and isinstance(db_job.metrics, dict) else [],
        mycomap_ncbi_retry_available=mycomap_ncbi_retry_available,
    )


def _job_social_meta(job_id, job_dir, job_name=None):
    """Open Graph / Twitter card values for the viewer's <head>.

    Server-rendered because link-preview crawlers do not run JavaScript. The
    image URL carries the preview's cache key as ?v= so a crawler that caches
    by URL refetches after the tree changes. Never raises: a job whose card
    cannot be drawn gets the generic title and the site-wide image.
    """
    from app.services.social_preview_service import (
        DEFAULT_IMAGE_STATIC_PATH, FALLBACK_TITLE, OVERVIEW_IMAGE_ALT,
        PREVIEW_DESCRIPTION, PREVIEW_HEIGHT, PREVIEW_WIDTH, social_metadata,
    )
    try:
        meta = social_metadata(job_dir)
    except Exception:
        logger.exception("Could not build social metadata for job %s", job_id)
        meta = {"title": FALLBACK_TITLE, "description": PREVIEW_DESCRIPTION,
                "has_preview": False, "version": None, "image_alt": OVERVIEW_IMAGE_ALT}
    if meta.get("has_preview"):
        image_url = url_for("main.job_social_preview", job_id=job_id, v=meta.get("version"),
                            _external=True, _scheme="https")
    else:
        image_url = url_for("static", filename=DEFAULT_IMAGE_STATIC_PATH,
                            _external=True, _scheme="https")
    return {
        **meta,
        # Canonical: the custom URL when the tree has one, else /job/<id>.
        "url": url_for("main.job_page", job_id=job_name or job_id, _external=True,
                       _scheme="https"),
        "image_url": image_url,
        "image_width": PREVIEW_WIDTH,
        "image_height": PREVIEW_HEIGHT,
    }


@bp.route('/job/<job_id>/social-preview.png')
@limiter.limit("120 per minute")
def job_social_preview(job_id):
    """The 1200x630 link-preview card for a job: public, cookie-free, no JS.

    Drawn on first request and cached in the job directory until the tree or
    its state changes (social_preview_service). A job whose card cannot be
    drawn answers 200 with the site-wide image rather than a broken og:image.
    """
    _, error_msg, status_code = check_job_access(job_id, mode="view")
    if error_msg:
        abort(404 if status_code in (401, 403) else status_code)

    from app.services.social_preview_service import generic_png, preview_png

    try:
        data, signature = preview_png(Config.JOB_DIR / job_id)
    except Exception:
        logger.exception("Could not render social preview for job %s", job_id)
        data, signature = None, None
    if data is None:
        response = send_file(BytesIO(generic_png(current_app.static_folder)),
                             mimetype="image/png", max_age=300)
        response.headers["Cache-Control"] = "public, max-age=300"
        return response
    response = send_file(BytesIO(data), mimetype="image/png", etag=signature,
                         max_age=3600, conditional=True)
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


@bp.route('/job/<job_id>/comment-image/<key>.png')
@limiter.limit("240 per minute")
def job_comment_image(job_id, key):
    """A frozen comment image (comment_image_service), hot-linked from
    iNaturalist / Mushroom Observer comments. Never redrawn, so it is served as
    immutable; a deleted job answers 404 like every other job URL."""
    _, error_msg, status_code = check_job_access(job_id, mode="view")
    if error_msg:
        abort(404 if status_code in (401, 403) else status_code)
    from app.services.comment_image_service import image_path

    path = image_path(Config.JOB_DIR / job_id, key)
    if path is None or not path.is_file():
        abort(404)
    response = send_file(str(path), mimetype="image/png", max_age=31536000, conditional=True)
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


@bp.route('/job/<job_id>/tree.newick')
@limiter.limit("120 per minute")
def job_tree_newick(job_id):
    """The tree as it is shown, as plain Newick text served inline.

    For people and AI tools handed a tree link: the viewer draws the tree with
    JavaScript, so a fetcher that reads only HTML (ChatGPT, scripts) saw the
    run details and no topology, and the /api/ downloads are attachments of
    unknown type. Same public "view" access as the viewer; pruning, rerooting,
    renames and (unless ?type_labels=0) type status as in Current Newick.
    """
    resolved, db_job = _resolve_job_ref(job_id)
    if resolved.retired:
        return _redirect_to_canonical(resolved, "/tree.newick")

    from app.services.tree_io import current_tree_newick_text

    type_labels = request.args.get("type_labels") not in ("0", "false")
    try:
        text = current_tree_newick_text(Config.JOB_DIR / resolved.job_id, type_labels=type_labels)
    except Exception:
        logger.exception("Could not read the current tree for job %s", resolved.job_id)
        abort(500)
    if text is None:
        status = db_job.status if db_job is not None else ""
        if status in ("queued", "running"):
            # Alan 12/31/26 - Scripts wait here for a tree to finish (131 times one
            # day) and the 404 read as a wrong link. Not a 2xx: `curl -f` would
            # save this sentence as the tree.
            note_request_failure("tree_not_built_yet")
            what = "waiting to be built" if status == "queued" else "still being built"
            response = Response(f"This tree is {what}. Try again in 15 seconds.\n",
                                status=409, mimetype="text/plain")
            response.headers["Retry-After"] = "15"
            response.headers["Cache-Control"] = "no-store"
            return response
        message = ("This tree could not be built." if status == "failed"
                   else "No tree has been built for this job.")
        return Response(message + "\n", status=404, mimetype="text/plain")
    if not text.endswith("\n"):
        text += "\n"
    response = Response(text, mimetype="text/plain")
    filename = f"{resolved.current_name or resolved.job_id}.newick"
    response.headers["Content-Disposition"] = f'inline; filename="{filename}"'
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Robots-Tag"] = "noindex"
    return response


# /health moved to the monitoring blueprint (app/monitoring/routes.py) where
# it does an actual DB + filesystem check. Keeping just one /health avoids
# shadowing it with the trivial {"ok": True} stub that used to live here.


@bp.route("/test/phylotree")
def test_phylotree():
    return render_template("test_phylotree.html")


# ---------------------------------------------------------------------------
# iNaturalist OAuth (site-wide authorized account). Restricted to admin
# emails because there is only one site-wide token. Tokens are stored
# server-side and never echoed back; only generic status is returned.
# ---------------------------------------------------------------------------

INAT_OAUTH_ADMIN_EMAILS = set()


def _require_inat_oauth_admin():
    """Return None if the current user is an iNat OAuth admin, else abort(404).

    404 (not 403) so unauthorized callers cannot tell whether the route
    exists.
    """
    if not current_user.is_authenticated:
        abort(404)
    email = (getattr(current_user, "email", "") or "").strip().lower()
    admins = set(current_app.config.get("INAT_OAUTH_ADMIN_EMAILS")
                 or INAT_OAUTH_ADMIN_EMAILS)
    if email not in admins:
        abort(404)


@bp.route("/tree/oauth/connect")
def inat_oauth_connect():
    from app.services.inaturalist_oauth_service import (
        InatAuthError, authorize_url, new_oauth_state,
    )
    _require_inat_oauth_admin()
    try:
        state = new_oauth_state()
        session["inat_oauth_state"] = state
        return redirect(authorize_url(state))
    except InatAuthError as e:
        flash(f"iNaturalist OAuth not configured: {e}", "error")
        return redirect(url_for("main.sequence_entry"))


@bp.route("/tree/oauth/callback")
def inat_oauth_callback():
    from app.services.inaturalist_oauth_service import (
        InatAuthError, exchange_code_for_token,
    )
    # The single registered redirect URI is shared with Voucher Sync. Its state
    # lives under its own session key, so a match there is a Voucher Sync
    # sign-in, which any logged-in user may complete -- dispatch it before the
    # admin check, and leave the admin flow's state untouched.
    vs_state = session.get("inat_vs_oauth_state")
    if vs_state and request.args.get("state") == vs_state:
        return voucher_sync_oauth_callback()
    _require_inat_oauth_admin()
    expected_state = session.pop("inat_oauth_state", None)
    state = request.args.get("state")
    code = request.args.get("code")
    if not expected_state or not state or state != expected_state:
        flash("OAuth state mismatch. Please retry.", "error")
        return redirect(url_for("main.sequence_entry"))
    if not code:
        flash(
            "iNaturalist did not return an authorization code.",
            "error",
        )
        return redirect(url_for("main.sequence_entry"))
    try:
        exchange_code_for_token(code)
    except InatAuthError as e:
        # InatAuthError messages are fixed strings carrying at most an upstream
        # status code; the service never puts a response body into one. That is
        # deliberate -- this text is rendered straight into a flash message, and
        # a token endpoint's error body can echo back the request it was given.
        flash(f"iNaturalist authorization failed: {e} "
              "The server log has the details.", "error")
        return redirect(url_for("main.sequence_entry"))
    flash(
        "iNaturalist authorization succeeded. The site can now post "
        "Phylogenetic Tree links back to observations.",
        "success",
    )
    return redirect(url_for("main.sequence_entry"))


@bp.route("/tree/oauth/status")
def inat_oauth_status():
    from app.services.inaturalist_oauth_service import is_authorized
    _require_inat_oauth_admin()
    return jsonify({"authorized": bool(is_authorized())})


@bp.route('/todo', methods=['GET', 'POST'])
# Deliberately NOT csrf-exempt: the POST writes a public suggestion, and the
# exemption let any third-party page submit one on a visitor's behalf. The form
# in todo.html carries the token like every other form in the app.
@limiter.limit("10 per minute")
def todo():
    from app.models import TodoSuggestion
    
    if request.method == 'POST':
        name = request.form.get('name', '')
        suggestion = request.form.get('suggestion', '')
        name, suggestion = _sanitize_todo_input(name, suggestion)

        # Only append if both are non-empty after sanitization
        if name and suggestion:
            db.session.add(TodoSuggestion(name=name, suggestion=suggestion, status='open'))
            db.session.commit()
                
        return redirect(url_for('main.todo'))

    _import_legacy_todos_if_needed()

    todo_admin = is_todo_admin()
    default_status_filter = 'open' if todo_admin else 'all'
    status_filter = (request.args.get('status') or default_status_filter).strip().lower()
    if status_filter not in {'open', 'done', 'all'}:
        status_filter = default_status_filter

    query = TodoSuggestion.query
    if status_filter != 'all':
        query = query.filter_by(status=status_filter)
    todos = query.order_by(TodoSuggestion.created_at.desc(), TodoSuggestion.id.desc()).limit(200).all()
    return render_template(
        'todo.html',
        todos=todos,
        status_filter=status_filter,
        is_todo_admin=todo_admin,
    )


@bp.route('/todo/<int:suggestion_id>/status', methods=['POST'])
def todo_status(suggestion_id):
    from app.models import TodoSuggestion

    if not is_todo_admin():
        abort(404)

    next_status = (request.form.get('status') or '').strip().lower()
    if next_status not in {'open', 'done'}:
        abort(400)

    suggestion = TodoSuggestion.query.get_or_404(suggestion_id)
    return_status = (request.form.get('return_status') or 'open').strip().lower()
    if return_status not in {'open', 'done', 'all'}:
        return_status = 'open'
    if request.form.get('note_only') == '1' and suggestion.status != 'done':
        # A "Save note" from a page loaded before the item was reopened must
        # not quietly mark it done again.
        flash("That suggestion was reopened since the page loaded; refresh and try again.",
              "error")
        return redirect(url_for('main.todo', status=return_status))
    now = datetime.utcnow()
    suggestion.status = next_status
    suggestion.updated_at = now
    if next_status == 'done':
        # Editing the note of an already-done item keeps its original completion time.
        if suggestion.completed_at is None or request.form.get('note_only') != '1':
            suggestion.completed_at = now
            suggestion.completed_by_id = current_user.id
        if 'completion_note' in request.form:
            suggestion.completion_note = _sanitize_todo_completion_note(
                request.form.get('completion_note'))
    else:
        suggestion.completed_at = None
        suggestion.completed_by_id = None
    db.session.commit()

    return redirect(url_for('main.todo', status=return_status))


@bp.route('/todo/<int:suggestion_id>/delete', methods=['POST'])
def todo_delete(suggestion_id):
    from app.models import TodoSuggestion

    if not is_todo_admin():
        abort(404)

    suggestion = TodoSuggestion.query.get_or_404(suggestion_id)
    db.session.delete(suggestion)
    db.session.commit()
    flash("ToDo suggestion deleted.", "success")

    return_status = (request.form.get('return_status') or 'open').strip().lower()
    if return_status not in {'open', 'done', 'all'}:
        return_status = 'open'
    return redirect(url_for('main.todo', status=return_status))


# ---------------------------------------------------------------------------
# Voucher Sync  (/voucher-sync)
#
# Reads specimen voucher IDs from observation photos and writes them into an
# observation field. Unlike the site-wide /tree/oauth flow above, every user
# connects their *own* iNaturalist account; the grant is stored per user by
# app/services/inat_user_credential_service.py. The JSON endpoints the page
# talks to live in app/api/voucher_sync_routes.py.
# ---------------------------------------------------------------------------

def _voucher_sync_redirect_uri():
    uri = (current_app.config.get("INAT_VOUCHER_OAUTH_REDIRECT_URI") or "").strip()
    if uri:
        return uri
    # iNaturalist allows one redirect URI per OAuth app, and it is the Tree
    # Builder's /tree/oauth/callback, so reuse it: inat_oauth_callback() hands a
    # request carrying the Voucher Sync state on to voucher_sync_oauth_callback().
    # The token exchange must send the same URI the consent step did.
    uri = (current_app.config.get("INAT_OAUTH_REDIRECT_URI") or "").strip()
    return uri or url_for("main.inat_oauth_callback", _external=True)


@bp.route("/voucher-sync")
@login_required
def voucher_sync():
    from app.services.inat_user_credential_service import credential_status
    from app.services.voucher_sync_service import (
        DEFAULT_FIELD_ID, DEFAULT_FIELD_NAME, DEFAULT_VOUCHER_FORMAT,
        VOUCHER_FORMAT_EXAMPLES, VOUCHER_FORMATS,
    )
    return render_template(
        "voucher_sync.html",
        credential=credential_status(current_user.id),
        voucher_formats=[{"name": n, "regex": r or "", "example": VOUCHER_FORMAT_EXAMPLES.get(n, "")}
                         for n, r in VOUCHER_FORMATS],
        default_format=DEFAULT_VOUCHER_FORMAT,
        default_field_name=DEFAULT_FIELD_NAME,
        default_field_id=DEFAULT_FIELD_ID,
        oauth_configured=bool(current_app.config.get("INAT_CLIENT_ID")
                              or current_app.config.get("INAT_CREDENTIALS_FILE")),
    )


@bp.route("/voucher-sync/oauth/connect")
@login_required
def voucher_sync_oauth_connect():
    from flask import session
    from app.services.inaturalist_oauth_service import (
        InatAuthError, authorize_url, new_oauth_state,
    )
    try:
        state = new_oauth_state()
        session["inat_vs_oauth_state"] = state
        return redirect(authorize_url(state, redirect_uri=_voucher_sync_redirect_uri()))
    except InatAuthError as e:
        flash(f"iNaturalist sign-in is not configured on this server: {e}", "error")
        return redirect(url_for("main.voucher_sync"))


@bp.route("/voucher-sync/oauth/callback")
@login_required
def voucher_sync_oauth_callback():
    from flask import session
    from app.services.inaturalist_oauth_service import (
        InatAuthError, exchange_code, mint_api_jwt,
    )
    from app.services.inat_user_credential_service import upsert_credential
    from app.services.voucher_sync_service import INatClient

    expected_state = session.pop("inat_vs_oauth_state", None)
    state = request.args.get("state")
    code = request.args.get("code")
    if not expected_state or not state or state != expected_state:
        flash("iNaturalist sign-in state mismatch. Please try again.", "error")
        return redirect(url_for("main.voucher_sync"))
    if request.args.get("error"):
        flash("iNaturalist sign-in was cancelled.", "error")
        return redirect(url_for("main.voucher_sync"))
    if not code:
        flash("iNaturalist did not return an authorization code.", "error")
        return redirect(url_for("main.voucher_sync"))
    try:
        payload = exchange_code(code, redirect_uri=_voucher_sync_redirect_uri())
        jwt = mint_api_jwt(payload["access_token"])
        me = INatClient(jwt).verify_token()
        if not me or not me.get("login"):
            raise InatAuthError("could not read your iNaturalist profile.")
        upsert_credential(
            current_user.id, payload["access_token"],
            inat_login=me["login"], inat_user_id=me.get("id"),
            scope=str(payload.get("scope") or ""), jwt=jwt,
        )
    except InatAuthError as e:
        flash(f"iNaturalist sign-in failed: {e}", "error")
        return redirect(url_for("main.voucher_sync"))
    except Exception:
        current_app.logger.exception("event=voucher_sync.oauth_callback_failed user=%s", current_user.id)
        flash("iNaturalist sign-in failed. Please try again.", "error")
        return redirect(url_for("main.voucher_sync"))
    flash(f"Connected to iNaturalist as {me['login']}.", "success")
    return redirect(url_for("main.voucher_sync"))


@bp.route("/voucher-sync/oauth/disconnect", methods=["POST"])
@login_required
def voucher_sync_oauth_disconnect():
    from app.services.inat_user_credential_service import clear_credential
    clear_credential(current_user.id)
    flash("Disconnected from iNaturalist.", "success")
    return redirect(url_for("main.voucher_sync"))
