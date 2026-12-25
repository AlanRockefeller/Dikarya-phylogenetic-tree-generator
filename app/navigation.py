"""Site navigation: one definition of the global bar, local nav and footer.

Both layouts (``journal/base_journal.html`` and ``base_modern.html``) render
the shell from this module through the ``partials/site_*.html`` templates, so a
new tool or page is added here once rather than in each header and footer.

Items name Flask endpoints, not URLs. An item whose endpoint is not registered
falls back to its ``fallback`` endpoint, or is left out, so the config can name
pages that land in a later release (``main.workbench``, ``journal.authors``)
without breaking the pages that render it today.

A page Flask does not serve (the iNaturalist Label Generator at /labels) is an
item with a ``url`` instead of an ``endpoint``; it is never marked active. An
item with ``children`` is a tab that opens a menu of its children rather than
linking anywhere itself.
"""

from datetime import datetime, timedelta, timezone

from flask import current_app, g, request, url_for


SECTIONS = (
    {'key': 'journal', 'label': 'Journal', 'endpoint': 'journal.home'},
    {'key': 'workbench', 'label': 'Workbench', 'endpoint': 'main.workbench',
     'fallback': 'main.sequence_entry'},
)

# ``also`` lists other endpoints that mark the item active: the job pages
# belong to Tree Builder, for example. Journal home has no tab on purpose --
# the logo and the Journal switcher item cover it.
JOURNAL_NAV = (
    {'label': 'Current Issue', 'endpoint': 'journal.current_issue'},
    {'label': 'Archive', 'endpoint': 'journal.archive'},
    {'label': 'Taxonomy', 'endpoint': 'journal.taxonomy'},
    # Alan 12/18/26 - The blog has its own tab, which also helps search engines
    # find /taxa from every Journal page rather than only from the footer.
    {'label': 'Taxonomy Blog', 'endpoint': 'taxa.index'},
    {'label': 'Submit', 'endpoint': 'journal.submit_manuscript'},
    {'label': 'For Authors', 'endpoint': 'journal.authors', 'fallback': 'journal.resources',
     'also': ('journal.resources', 'journal.ai_policy')},
    {'label': 'For Reviewers', 'endpoint': 'journal.reviewers'},
    {'label': 'About', 'endpoint': 'journal.about',
     'also': ('journal.contact', 'journal.support')},
)

# ``description`` and ``icon`` feed the cards on the Workbench overview page
# (workbench_tools()), so adding a tool here adds both its tab and its card.
WORKBENCH_NAV = (
    {'label': 'Overview', 'endpoint': 'main.workbench'},
    {'label': 'Tree Builder', 'endpoint': 'main.sequence_entry',
     'also': ('main.job_page', 'main.job_status', 'main.job_viewer'), 'icon': 'fa-tree',
     'description': 'Build phylogenetic trees from DNA sequences using MAFFT, '
                    'RAxML-NG, IQ-TREE and MrBayes.'},
    {'label': 'iNat Finder', 'endpoint': 'main.inat_finder', 'icon': 'fa-magnifying-glass',
     'description': 'Find an iNaturalist observation when its observation number '
                    'contains a typo.'},
    {'label': 'Seasonal Visualizer', 'url': 'https://visualizer.dikarya.us/',
     'icon': 'fa-calendar-days',
     'description': 'See when and where organisms are observed on iNaturalist: '
                    'seasonal graphs within a radius and worldwide abundance maps.'},
    {'label': 'Label Tools', 'key': 'label-tools', 'children': (
        {'label': 'Herbarium Labels', 'url': '/labels', 'icon': 'fa-leaf',
         'description': 'Print herbarium labels, as PDF or RTF, for your iNaturalist '
                        'observations.'},
        {'label': 'Voucher Labels', 'endpoint': 'main.voucher_labels', 'icon': 'fa-tag',
         'description': 'Generate numbered specimen voucher label sheets for printing.'},
        {'label': 'Voucher Sync', 'endpoint': 'main.voucher_sync', 'icon': 'fa-qrcode',
         'login_required': True,
         'description': 'Read specimen voucher numbers from your iNaturalist photos and '
                        'sync them to an observation field.'},
    )},
    {'label': 'Docs', 'endpoint': 'main.help_page', 'icon': 'fa-circle-question',
     'description': 'Practical guides for building trees, inspecting alignments, '
                    'editing results and using the API.'},
)

LOCAL_NAV = {'journal': JOURNAL_NAV, 'workbench': WORKBENCH_NAV}

FOOTER_COLUMNS = (
    {'heading': 'Journal', 'links': (
        {'label': 'Current Issue', 'endpoint': 'journal.current_issue'},
        {'label': 'Archive', 'endpoint': 'journal.archive'},
        {'label': 'Taxonomy', 'endpoint': 'journal.taxonomy'},
        {'label': 'Taxonomy Blog', 'endpoint': 'taxa.index'},
    )},
    {'heading': 'Authors', 'links': (
        {'label': 'Submit Manuscript', 'endpoint': 'journal.submit_manuscript'},
        {'label': 'Author Guidelines', 'endpoint': 'journal.submit_manuscript', 'anchor': 'guidelines'},
        {'label': 'AI Policy', 'endpoint': 'journal.ai_policy'},
        {'label': 'Writing Resources', 'endpoint': 'journal.resources'},
    )},
    {'heading': 'Reviewers', 'links': (
        {'label': 'Reviewer Guidelines', 'endpoint': 'journal.reviewers'},
        {'label': 'Reviewer Portal', 'endpoint': 'journal.reviewers', 'anchor': 'portal'},
    )},
    {'heading': 'Workbench', 'links': (
        {'label': 'Tree Builder', 'endpoint': 'main.sequence_entry'},
        {'label': 'iNat Finder', 'endpoint': 'main.inat_finder'},
        {'label': 'Seasonal Visualizer', 'url': 'https://visualizer.dikarya.us/'},
        {'label': 'Voucher Sync', 'endpoint': 'main.voucher_sync'},
        {'label': 'Herbarium Labels', 'url': '/labels'},
        {'label': 'Voucher Labels', 'endpoint': 'main.voucher_labels'},
        {'label': 'Docs', 'endpoint': 'main.help_page'},
    )},
    {'heading': 'Dikarya', 'links': (
        {'label': 'Mission & Scope', 'endpoint': 'journal.about'},
        {'label': 'Editorial Board', 'endpoint': 'journal.about', 'anchor': 'editorial-board'},
        {'label': 'Publication Ethics', 'endpoint': 'journal.about', 'anchor': 'ethics'},
        {'label': 'Contact Us', 'endpoint': 'journal.contact'},
        {'label': 'Support the Journal', 'endpoint': 'journal.support'},
        {'label': "What's New", 'endpoint': 'main.whats_new'},
        {'label': 'Feedback & Roadmap', 'endpoint': 'main.todo'},
    )},
)

COPYRIGHT = '© 2026 Dikarya Project.'
LICENSE = {'label': 'CC BY 4.0.', 'url': 'https://creativecommons.org/licenses/by/4.0/'}

ACTIVE_JOB_STATUSES = ('queued', 'running')
# A job abandoned in "running" (a killed worker; see `flask reap-stuck-jobs`)
# would otherwise hold the My Jobs badge up forever.
ACTIVE_JOB_MAX_AGE = timedelta(days=7)


def _resolve(item):
    """Return (endpoint, url) for an item, or (None, None) when neither its
    endpoint nor its fallback is registered. A ``url`` item has no endpoint."""
    if 'url' in item:
        return None, item['url']
    for endpoint in (item['endpoint'], item.get('fallback')):
        if endpoint and endpoint in current_app.view_functions:
            url = url_for(endpoint)
            if item.get('anchor'):
                url = f"{url}#{item['anchor']}"
            return endpoint, url
    return None, None


def _current(item, resolved_endpoint, endpoint):
    """aria-current value: "page" on the item's own page, "true" on a page it
    owns through ``also`` (or a fallback), None otherwise."""
    if endpoint is None or 'url' in item:
        return None
    if endpoint == item['endpoint'] or endpoint == resolved_endpoint:
        return 'page'
    if endpoint in item.get('also', ()):
        return 'true'
    return None


# The /taxa index renders in the journal layout, so it belongs to that section.
JOURNAL_BLUEPRINTS = ('journal', 'taxa')


def active_section():
    return 'journal' if request.blueprint in JOURNAL_BLUEPRINTS else 'workbench'


def _links(items, endpoint=None):
    links = []
    for item in items:
        if 'children' in item:
            # A menu tab: shown when any child resolves. The tab is a button,
            # so it is never the page itself; a child page marks it "true".
            children = _links(item['children'], endpoint)
            if children:
                links.append({'label': item['label'], 'key': item['key'],
                              'children': children,
                              'current': 'true' if any(c['current'] for c in children)
                                         else None})
            continue
        resolved, url = _resolve(item)
        if url is None:
            continue
        links.append({'label': item['label'], 'url': url,
                      'current': _current(item, resolved, endpoint)})
    return links


def workbench_tools():
    """The Workbench tools as overview-page cards: every WORKBENCH_NAV item
    except the overview itself, in nav order, skipping unregistered ones. A
    menu tab contributes one card per child."""
    tools = []
    items = []
    for item in WORKBENCH_NAV:
        items.extend(item.get('children', (item,)))
    for item in items:
        if item.get('endpoint') == 'main.workbench':
            continue
        _, url = _resolve(item)
        if url is None:
            continue
        tools.append({'label': item['label'], 'url': url,
                      'icon': item.get('icon', 'fa-toolbox'),
                      'description': item.get('description', ''),
                      'login_required': item.get('login_required', False)})
    return tools


def active_job_count(user):
    """Queued or running jobs for the signed-in user; 0 on any failure."""
    if not getattr(user, 'is_authenticated', False):
        return 0
    try:
        from app.models import Job
        # Job.created_at is naive UTC.
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - ACTIVE_JOB_MAX_AGE
        return (Job.query.filter(Job.user_id == user.id,
                                 Job.status.in_(ACTIVE_JOB_STATUSES),
                                 Job.deleted_at.is_(None),
                                 Job.created_at >= cutoff)
                .count())
    except Exception as exc:
        # Same reasoning as the What's New badge: a failed query leaves the
        # session needing a rollback, which would break the page around it.
        try:
            from app.extensions import db
            db.session.rollback()
        except Exception:
            pass
        from app.services.log_context import log_degradation_rate_limited
        log_degradation_rate_limited(
            current_app.logger, "active_job_badge_unavailable",
            "My Jobs badge suppressed because its lookup failed",
            exception=type(exc).__name__,
        )
        return 0


def site_nav():
    """Everything the shell partials render, built once per request.

    Exposed to templates as a callable rather than a value so that pages which
    do not render the shell never pay for the job-count query.
    """
    cached = getattr(g, '_site_nav', None)
    if cached is not None:
        return cached

    from flask_login import current_user

    endpoint = request.endpoint
    section = active_section()
    sections = []
    for item in SECTIONS:
        resolved, url = _resolve(item)
        current = None
        if item['key'] == section:
            current = 'page' if endpoint in (item['endpoint'], resolved) else 'true'
        sections.append({'key': item['key'], 'label': item['label'], 'url': url,
                         'current': current})

    def url(name):
        return url_for(name) if name in current_app.view_functions else None

    nav = {
        'section': section,
        'section_label': next(s['label'] for s in SECTIONS if s['key'] == section),
        'home_url': url('journal.home'),
        'sections': sections,
        'local': _links(LOCAL_NAV[section], endpoint),
        'footer': [{'heading': col['heading'], 'links': _links(col['links'])}
                   for col in FOOTER_COLUMNS],
        'copyright': COPYRIGHT,
        'license': LICENSE,
        'changelog_url': url('main.whats_new'),
        'roadmap_url': url('main.todo'),
        'help_url': url('main.help_page'),
        'jobs_url': url('user.user_jobs'),
        'login_url': url('auth.login'),
        'register_url': url('auth.register'),
        'logout_url': url('auth.logout'),
        'active_job_count': active_job_count(current_user),
    }
    g._site_nav = nav
    return nav
