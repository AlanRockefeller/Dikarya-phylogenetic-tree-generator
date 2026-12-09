"""Separate internet-wide scanner junk from probes actually aimed at Dikarya.

Alan 9/12/26 - 21,968 of 34,263 requests in a representative week were 4xx, and
almost all of them were vulnerability sweeps: `/.env`, `/.git/config`,
`/containers/json`, `POST /hello.world`. That volume is what made `access.log`
big enough for logrotate's old `rotate 14` to bite, and it buried the handful of
requests that were genuinely interested in *this* application.

The two are worth different treatment, so they get different destinations:

* **scanner** -- an internet-wide probe for software Dikarya does not run and
  never has. It cannot succeed here. Logged to `var/logs/scanner.log`, which no
  digest section and no `errors.log` reader has to wade through. Kept rather
  than dropped: a sweep is still evidence when an IP later does something
  targeted, and the file compresses to almost nothing.
* **targeted** -- someone learning how *this* app is put together: path
  traversal against the job artifact routes, malformed job ids, probing under
  `/api/` or `/admin/`. Logged at WARNING as `event=security.suspicious`, so it
  lands in `errors.log` beside everything else that is actually broken.

Ordinary user 4xx (a mistyped job URL, an expired CSRF token) is neither, and
keeps going exactly where it already went.

Classification order matters: the targeted checks run first, so a traversal
attempt buried in a path that also ends in `.php` is reported as targeted rather
than filed away as scanner noise.

This module is deliberately free of Flask and of any import side effects, so
``scripts/dikarya_log_digest.py`` can import the same lists rather than keeping
a second copy that drifts.
"""

import re
from urllib.parse import unquote

# --------------------------------------------------------------------------
# Internet-wide scanner surface
# --------------------------------------------------------------------------

STATIC_SUFFIXES = (
    ".css", ".js", ".map", ".ico", ".png", ".jpg", ".jpeg", ".gif", ".svg",
    ".webp", ".woff", ".woff2",
)

SCANNER_MARKERS = (
    "/.env", "/wp-", "/wordpress", "/phpmyadmin", "/xmlrpc", "/cgi-bin", "/.git",
    "/vendor/php", "/actuator", "/.aws", "/.ssh", "/.svn", "/.hg", "/.docker",
    "/.vscode", "/.idea", "/.well-known/security", "/config.json", "/credentials",
    "/id_rsa", "/backup.sql", "/dump.sql", "/database.sql", "/server-status",
    "/solr/", "/jenkins", "/hudson", "/manager/html", "/struts", "/login.action",
    "/telescope", "/debug/default", "/geoserver", "/owa/", "/autodiscover",
    "/boaform", "/hnap1", "/setup.cgi", "/shell", "/eval-stdin", "/wp/",
    # Appliance / webmail credential probes seen daily against this host.
    "/+cscoe+", "/remote/login", "/dana-na", "/global-protect", "/ecp/",
    "/onvif", "/device_service", "/mcp",
    # Alan 12/3/26 - Config/manifest and Kubernetes secret probes from the
    # 2026-12-02 credential sweeps; Dikarya serves none of these names.
    "/appsettings.json", "/package.json", "/api/v1/namespaces/",
)

# Exact paths that only a scanner asks for. Exact matches, not prefixes: Dikarya
# has real routes that merely start with some of these words.
SCANNER_EXACT_PATHS = frozenset({
    "/login", "/logon", "/signin", "/ip", "/sse", "/graphql", "/api/graphql",
    "/config", "/env", "/settings", "/api/config", "/api/env", "/api/settings",
    "/api/v1/config", "/api/v1/env", "/api/v1/settings", "/server-info",
    "/console", "/status", "/info",
    # Auth/console routes this app has never had. One scanner probed each of
    # these 88 times in a day, in the same sweep as the /login and /signin
    # probes above, but they were landing in the product bucket and crowding
    # out the real 4xx entries. Dikarya's own auth lives at /auth/login.
    "/signup", "/register", "/dashboard", "/admin", "/account",
    "/auth/callback", "/api/auth/signin", "/login.html", "/sftp-config.json",
    # Generic fetch/proxy/config endpoints from a burst scanner that rotated
    # dozens of fake crawler user agents. Dikarya has never exposed these exact
    # routes; real downloads and previews live under scoped resource paths.
    "/fetch", "/proxy", "/api/proxy", "/api/v1/fetch", "/api/download",
    "/api/image", "/api/preview", "/api/v2/settings", "/api/v2/config",
    # Historical credential/PHP probes predate the explicit limiter noise tag.
    "/phpinfo", "/_profiler/phpinfo", "/_environment",
    "/webroot/index.php/_environment", "/phpinfo.php.old", "/phpinfo.php~",
    "/phpinfo.php.save", "/application_default_credentials.json", "/key.json",
    "/service-account.json", "/sa.json", "/gcp-key.json", "/gcp-credentials.json",
    "/gcp-sa.json", "/google-credentials.json", "/google-key.json",
    "/.config/gcloud/application_default_credentials.json", "/keyfile.json",
    "/firebase-adminsdk.json", "/firebase-key.json",
    # Alan 9/12/26 - Seen in the current week's sweeps.
    # Alan 10/8/26 - "/todo" and "/metrics" removed: both are real routes (the
    # suggestions page and the monitoring JSON), so a user's 4xx there -- an
    # expired-CSRF 400 on a suggestion, a 429 -- was filed as scanner noise.
    # A probe that sends them a verb they do not serve is still caught by the
    # 405 rule in _scanner_reason().
    "/blog", "/containers/json", "/hello.world", "/test.hello",
    "/v2/_catalog", "/debug",
})

SCRIPT_EXT_RE = re.compile(r"\.(?:php|asp|aspx|jsp|cgi|pl|cfm)[0-9]*$")

# --------------------------------------------------------------------------
# Signals that a probe is aimed at this application
# --------------------------------------------------------------------------

# Traversal, including the encodings a scanner uses to slip past a naive check.
# `security_utils.py` already refuses these; this is about *noticing* the
# attempt, not about stopping it.
_TRAVERSAL_RE = re.compile(
    r"(?:\.\./|\.\.\\|%2e%2e|%252e|\.\.%2f|\.\.%5c|/etc/passwd|/proc/self)",
    re.IGNORECASE,
)
_NULL_BYTE_RE = re.compile(r"(?:%00|\x00)")

# Traversal aimed at *this* app rather than at whatever happens to answer on
# port 443. A sweep asks for /etc/passwd on every host it can reach; only
# somebody who has looked at Dikarya walks upward out of a job artifact route.
# The distinction is worth making because the second one is a person.
#
# Alan 11/8/26 - The route name must be followed by "/": the traversal has to
# start INSIDE one of our routes. With \b, /static../.git/config counted, and
# that is the stock nginx alias "off-by-slash" probe, which every scanner tries
# against the same ten directory names (static, js, css, img, media, ...) on
# every host -- not someone who has looked at Dikarya.
_APP_TRAVERSAL_SURFACE_RE = re.compile(
    r"^/(?:api/)?(?:job|files|thumb|download|static)/", re.IGNORECASE,
)

# Dikarya's own on-disk layout. These names exist in AGENTS.md, in this
# repository and in the job directories -- and in no vulnerability scanner's
# dictionary anywhere, because they are not a product anyone else runs. A
# request naming one is a request from somebody who has read how this app
# stores its work, so it is reported whatever else the path looks like.
_ARTIFACT_PATH_RE = re.compile(
    r"(?:input_info\.json|tree_state\.json|input_raw\.fasta|"
    r"alignment_raw\.fasta|alignment_trimmed\.fasta|alignment_pruned|"
    r"tree_original\.(?:newick|nexus)|tree_pruned\.(?:newick|nexus)|"
    r"tree_metadata\.json|blast_results\.json|sequence_names\.tsv|"
    r"var/jobs|logs/(?:pipeline|alignment|tree_builder)\.log)",
    re.IGNORECASE,
)

# The bioinformatics toolchain this app shells out to. Every one of these runs
# as a subprocess on the worker with a user-influenced input file, so a probe
# naming a binary, or shaped like an attempt to smuggle an argument into one,
# is an attack on the part of Dikarya that actually executes things. Argument
# injection is the realistic vector: no route takes a command line, but several
# take values that become one (an outgroup label, a preset name, a model
# string), and a value that starts with a dash is how that gets tested.
_TOOL_BINARY_RE = re.compile(
    r"(?:\b(?:mafft|raxml(?:-ng|hpc)?|iqtree[23]?|fasttree|trimal|muscle|"
    r"clustalo|clustalw|mrbayes|blastn|blastp|tblastn|makeblastdb|"
    r"blastdbcmd|efetch|esearch)\b)",
    re.IGNORECASE,
)
_TOOL_ARGUMENT_RE = re.compile(
    # A flag no route accepts, aimed at the tools that do: the file-redirect
    # and script-execution options are the ones worth naming, because those
    # are what turn an argument into an arbitrary write or an arbitrary read.
    r"(?:(?:^|[?&=/\s])--?(?:out|outfile|output|infile|redo|prefix|"
    r"tree-file|treefile|post|script|exec|cmd|seed|nt|threads)\b"
    r"|\$\(|`|\|\s*(?:sh|bash)\b)",
    re.IGNORECASE,
)
# Template, script and SQL injection probes. Deliberately narrow: these are
# shapes no legitimate Dikarya URL contains, not a general WAF ruleset.
_INJECTION_RE = re.compile(
    r"(?:\{\{|\$\{|<script|javascript:|onerror=|"
    r"union\s+select|'\s+or\s+'|\bsleep\(|benchmark\(|"
    r"\|\s*sh\b|;\s*curl\b|;\s*wget\b|\$\(.*\))",
    re.IGNORECASE,
)

# A placeholder a crawler lifted out of our own pages and requested as a URL.
# Two shapes, both seen 11/13-11/16/26 and both reported as attacks until then:
#
# - a JavaScript template literal scraped from an inline script, where
#   `<a href="${escapeHtml(url)}">` reads as a relative link to anything that
#   pattern-matches href="..." without running the script. Identifier-only on
#   purpose: `${name}`, `${a.b}` or `${fn(a.b)}`. A template-injection probe
#   needs an operator, a colon or a quote (`${7*7}`, `${jndi:ldap://...}`) and
#   stays an injection_probe.
# - a documentation placeholder in the job-id slot: `$JOB_ID` from the API
#   docs' curl example, `{job_id}` from the OpenAPI path templates.
_SCRAPED_TEMPLATE_SEGMENT_RE = re.compile(
    r"^\$\{[A-Za-z_][\w.]*(?:\([A-Za-z_][\w.]*\))?\}$"
)
_DOC_PLACEHOLDER_SEGMENT_RE = re.compile(
    r"^(?:\$[A-Za-z_]\w*|\{[A-Za-z_]\w*\}|<[A-Za-z_]\w*>|:[A-Za-z_]\w*)$"
)

# Dikarya's own surface. A miss under one of these is someone mapping this app
# rather than sweeping the internet. The caller passes the live set of top-level
# segments from the Flask URL map (see request_diagnostics), so a route added
# later is recognised without editing this list; these are the fallbacks used
# when that set is unavailable.
_APP_SURFACE_PREFIXES = ("/api/", "/job/", "/admin/", "/health", "/auth/")

# Reason codes, stable so they can be grepped and counted.
TARGETED_REASONS = (
    "path_traversal",
    # Traversal against Dikarya's own routes rather than a generic host path.
    "path_traversal_app_surface",
    "null_byte",
    "injection_probe",
    # Someone naming this app's artifact layout or the binaries it executes.
    "artifact_path_probe",
    "tool_exploit_probe",
    "api_surface_probe",
    "admin_probe",
    "job_id_malformed",
    # A path that only appears in this app's own output (robots.txt trap,
    # decoy id in the viewer, retired stub in the OpenAPI document), so
    # fetching one proves the client read a response rather than a dictionary.
    "honeytoken",
    # Reported by the code that refused the attempt, not by URL inspection:
    # a resolved path that escaped var/jobs, an argument smuggled toward a
    # tool subprocess. See request_diagnostics.note_attack_attempt().
    "path_escape_refused",
    "argument_injection_refused",
)

# Alan 9/12/26 - A plain 401/403 on a real route is deliberately NOT a targeted
# signal. It is overwhelmingly an ordinary authorization outcome -- a logged-out
# user, a missing scope -- and treating it as one both drowned the security
# section and, worse, short-circuited the normal http.request_failed record so
# its developer reason code (scope_required, csrf_token_missing) never reached
# the log at all. Authorization failures stay on the ordinary diagnostics path.

BUCKET_TARGETED = "targeted"
BUCKET_SCANNER = "scanner"


# The verbs Dikarya's own surface uses. Anything else reaching this host is a
# probe by definition: the UI calls endpoints it knows, and no browser invents a
# method. PROPFIND/TRACE/TRACK/CONNECT/SEARCH are the classic ones (WebDAV
# discovery, cross-site tracing, open-proxy tests) and are worth *naming* rather
# than folding into a catch-all, because "which verbs is this IP trying" is the
# question a sweep signature answers.
#
# Alan 9/14/26 - request_diagnostics used to map every method outside its known
# set to the literal string "OTHER" before calling in here, which threw away
# exactly that signal: a PROPFIND sweep and a garbage verb were indistinguishable
# once they arrived. The classifier now receives the real method (bounded and
# stripped to A-Z, but not renamed) and does the mapping itself.
SERVED_METHODS = frozenset({
    "GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS",
})

# Reason codes for the scanner bucket, stable so they can be grepped and counted.
SCANNER_REASONS = (
    "known_scanner_path",
    "unsupported_method",
    "unknown_route",
    # A placeholder scraped from our own pages or API docs and requested as a
    # literal URL -- see _SCRAPED_TEMPLATE_SEGMENT_RE.
    "scraped_placeholder",
)


def _path_segments(raw_path):
    """The percent-decoded segments of the whole path.

    Not split at "?": Flask's request.path has already decoded %3F, so a
    split would drop whatever came after an encoded question mark (a
    <script> marker, say) from the residual-probe check. The real query
    string reaches the callers separately.
    """
    path = str(raw_path or "")
    try:
        path = unquote(path)
    except (UnicodeDecodeError, ValueError):
        pass
    return [segment for segment in path.split("/") if segment]


def _has_residual_probe(text):
    """Does text still carry a targeted probe shape once placeholders are removed?

    Every targeted indicator, not just injection: a scraped segment beside
    ``input_info.json``, ``mafft`` or ``--exec`` is still someone probing us.
    """
    try:
        text = text + "\n" + unquote(text)
    except (UnicodeDecodeError, ValueError):
        pass
    return bool(
        _INJECTION_RE.search(text)
        or _TOOL_BINARY_RE.search(text)
        or _ARTIFACT_PATH_RE.search(text)
        or _TOOL_ARGUMENT_RE.search(text)
    )


def _path_without(raw_path, query, pattern):
    """The path with every segment matching ``pattern`` removed, query re-attached."""
    kept = [s for s in _path_segments(raw_path) if not pattern.match(s)]
    return "/" + "/".join(kept) + ("?" + str(query) if query else "")


def _is_scraped_template(raw_path, query):
    """Is the only injection-shaped thing here a template literal from our JS?

    True when a path segment is an identifier-only `${...}` and, with those
    segments taken out, neither the rest of the path nor the query still
    matches the injection patterns. A probe hiding behind one such segment is
    therefore still reported.
    """
    if not any(_SCRAPED_TEMPLATE_SEGMENT_RE.match(s) for s in _path_segments(raw_path)):
        return False
    return not _has_residual_probe(_path_without(raw_path, query, _SCRAPED_TEMPLATE_SEGMENT_RE))


def _is_doc_placeholder_job_id(job_id, raw_path, query):
    """Is the job-id slot itself a documentation placeholder ($JOB_ID, {job_id})?

    Only the extracted id counts: ``/job/AAAA'/$JOB_ID`` has a placeholder in
    another segment and a malformed id in the slot, and stays job_id_malformed.
    The rest of the path must also be free of any probe shape.
    """
    if not job_id or not _DOC_PLACEHOLDER_SEGMENT_RE.match(str(job_id)):
        return False
    return not _has_residual_probe(_path_without(raw_path, query, _DOC_PLACEHOLDER_SEGMENT_RE))


def _scanner_reason(path_lower, user_agent, status, method):
    """Why this is internet-wide junk, or None when it is not.

    Software this host does not run and never has, or a verb it does not serve.
    """
    # The verb first: it is the more specific signal, and a PROPFIND sweep
    # answers with 405 on almost every path it tries, so checking the status
    # first would relabel every one of them as a path probe.
    if method and method not in SERVED_METHODS:
        return "unsupported_method"
    # A 405 means the route exists but not for that verb, which the UI never
    # does -- it only calls endpoints it knows. Under /api/ a 405 is instead a
    # real route/frontend mismatch and must stay visible.
    if status == 405 and not path_lower.startswith("/api/"):
        return "known_scanner_path"
    if (
        path_lower.endswith(STATIC_SUFFIXES)
        or path_lower.endswith((".bak", ".sql", ".yml", ".yaml", ".ini"))
        or SCRIPT_EXT_RE.search(path_lower) is not None
        or path_lower in ("/robots.txt", "/.well-known/traffic-advice")
        or path_lower.rstrip("/") in SCANNER_EXACT_PATHS
        or path_lower.startswith("/thumb/")
        or any(marker in path_lower for marker in SCANNER_MARKERS)
        or ("bot" in user_agent.lower() and not path_lower.startswith("/api/"))
    ):
        return "known_scanner_path"
    return None


def _is_scanner_vocabulary(path_lower):
    """Does the path carry a token from the internet-wide sweep dictionaries?

    Only the path-shape markers, not the status or user-agent rules of
    _scanner_reason(): this answers "is this word a scanner's", nothing more.
    """
    return (
        any(marker in path_lower for marker in SCANNER_MARKERS)
        or SCRIPT_EXT_RE.search(path_lower) is not None
    )


def looks_weaponized(value):
    """Is this rejected value a typo, or an attempt at the tool behind it?

    The pipeline's validators refuse plenty of ordinary mistakes -- a model
    name spelled wrong, a preset that no longer exists -- and reporting those
    as attacks would bury the real ones instantly. A value is only worth
    reporting when it carries something that has no meaning as a *value* and
    every meaning as an *argument*: a leading flag, a shell metacharacter, a
    traversal sequence, a null byte, a path into the filesystem.

    Used by the tree-builder and RAxML validators, which run in the worker as
    well as in a request, so this stays free of Flask like the rest of the
    module.
    """
    text = str(value or "")
    if not text:
        return False
    if _TRAVERSAL_RE.search(text) or _NULL_BYTE_RE.search(text):
        return True
    if _INJECTION_RE.search(text) or _TOOL_ARGUMENT_RE.search(text):
        return True
    # A value that begins with a dash is the classic argument smuggle: it is
    # the one shape that changes meaning when it reaches an argv list.
    if text.lstrip().startswith("-"):
        return True
    # A path separator, but not one inside a RAxML-NG brace block: those are
    # legitimate vector separators (GTR{1.0/2.0/1.5}), and a rejected model
    # carrying one is a malformed rate vector, not an attack.
    outside_braces = re.sub(r"\{[^{}]*\}", "", text)
    return "/" in outside_braces or "\\" in outside_braces


def normalize_method(value):
    """Bound an untrusted REQUEST_METHOD without changing what it means.

    Kept semantically intact -- PROPFIND stays PROPFIND -- but stripped to
    uppercase letters and length-capped, so an attacker-controlled verb cannot
    carry a newline into a log line or blow up a counter key. An empty or
    entirely non-alphabetic method resolves to "OTHER", which is not a real verb
    and is therefore treated as unserved.
    """
    text = "".join(ch for ch in str(value or "").upper() if "A" <= ch <= "Z")
    return text[:24] or "OTHER"


def _is_app_surface(path_lower, app_segments):
    """Does this path belong to a part of the site the app actually serves?"""
    if path_lower.startswith(_APP_SURFACE_PREFIXES):
        return True
    if not app_segments:
        return False
    first = path_lower.strip("/").split("/", 1)[0]
    return bool(first) and first in app_segments


def classify_request_failure(
    *, path, method="GET", status=404, matched_route=None, user_agent="",
    job_id_valid=None, query="", app_segments=None, job_id=None,
):
    """Return ``(bucket, reason)`` for a failed request.

    ``bucket`` is ``"targeted"``, ``"scanner"`` or ``None`` for an ordinary user
    error. ``reason`` is a stable lowercase code, or ``""`` when the bucket is
    ``None``.

    ``matched_route`` is the Werkzeug rule that matched (``None`` when nothing
    did). ``job_id_valid`` is the result of ``validate_job_id()`` when the route
    carries a job id, and ``None`` when the question does not apply -- passed in
    rather than imported so this module stays dependency-free.

    ``job_id`` is the id extracted from the path when ``job_id_valid`` applies;
    only that value is tested for a documentation placeholder.

    ``query`` is inspected for injection markers but is never returned; the
    caller logs it itself when that helps. ``app_segments`` is the set of
    first path segments the Flask URL map actually serves, so a real page that
    404s is not mistaken for a scanner probe.
    """
    raw = path or "/"
    lower = raw.split("?", 1)[0].lower()
    method = normalize_method(method or "GET")
    # Match against both the raw and the percent-decoded form: a probe arrives
    # encoded (%3Cscript%3E, %2e%2e%2f) precisely to slip past a literal check,
    # and the traversal patterns below cover only some encodings directly.
    combined = raw + ("?" + str(query) if query else "")
    try:
        probe_text = combined + "\n" + unquote(combined)
    except (UnicodeDecodeError, ValueError):
        probe_text = combined

    # --- targeted signals first, whatever the path looks like otherwise ---
    if _TRAVERSAL_RE.search(probe_text):
        # Both are reported; they are separated because they are different
        # events. Generic traversal is one line in a sweep of thousands of
        # hosts. Traversal that starts from a job artifact route is aimed here.
        if _APP_TRAVERSAL_SURFACE_RE.match(lower):
            return BUCKET_TARGETED, "path_traversal_app_surface"
        return BUCKET_TARGETED, "path_traversal"
    if _NULL_BYTE_RE.search(probe_text):
        return BUCKET_TARGETED, "null_byte"
    if _INJECTION_RE.search(probe_text):
        # Alan 11/16/26 - /${escapeHtml(url)} is a crawler following an href it
        # scraped out of the inline script on /tree, not template injection.
        # Eight of these in a week were the only "injection probes" there were,
        # and one pushed a plain crawler (35.192.47.0/24) over the escalation
        # threshold.
        #
        # A malformed job id elsewhere in the path is still reported: only an
        # id slot that is itself the scraped template (/job/${url}) is excused.
        id_malformed = job_id_valid is False and not (
            job_id is not None and _SCRAPED_TEMPLATE_SEGMENT_RE.match(str(job_id))
        )
        if not id_malformed and _is_scraped_template(raw, query):
            return BUCKET_SCANNER, "scraped_placeholder"
        return BUCKET_TARGETED, "injection_probe"

    # A job route reached with an id that validate_job_id() refuses is someone
    # testing what the id parser accepts. A *valid-shaped* id that 404s is not:
    # ids are short and guessable by design (see the job-id conventions in
    # CLAUDE.md), and ordinary users hit stale links constantly.
    #
    # Alan 11/8/26 - Nor is an "id" that is a scanner's own vocabulary. /job/.env
    # is a .env sweep appending its dictionary to every directory it found on
    # our pages (four Google Cloud hosts, one tool, 11/4-11/7), not a test of
    # the id parser. It falls through to the scanner bucket below.
    #
    # Alan 11/16/26 - Nor is a documentation placeholder. /api/v1/jobs/$JOB_ID
    # is a crawler replaying the curl example from the API docs.
    if job_id_valid is False and _is_doc_placeholder_job_id(job_id, raw, query):
        return BUCKET_SCANNER, "scraped_placeholder"
    if job_id_valid is False and not _is_scanner_vocabulary(lower):
        return BUCKET_TARGETED, "job_id_malformed"

    if matched_route is None:
        # Only on an UNMATCHED path. Dikarya's own routes legitimately carry
        # these words -- /job/<id>/download/mrbayes is a real download, and
        # /files/<path:filename> serves arbitrary file names -- so testing a
        # matched route here would report the app's own traffic as an attack.
        # Nothing that matched a rule needs guessing about.
        if _ARTIFACT_PATH_RE.search(probe_text):
            return BUCKET_TARGETED, "artifact_path_probe"
        if _TOOL_BINARY_RE.search(probe_text) or _TOOL_ARGUMENT_RE.search(probe_text):
            return BUCKET_TARGETED, "tool_exploit_probe"
        if lower.startswith("/admin/"):
            return BUCKET_TARGETED, "admin_probe"
        if lower.startswith("/api/") and lower.rstrip("/") not in SCANNER_EXACT_PATHS:
            return BUCKET_TARGETED, "api_surface_probe"

    # --- then internet-wide junk ---
    scanner_reason = _scanner_reason(lower, user_agent or "", status, method)
    if scanner_reason:
        return BUCKET_SCANNER, scanner_reason

    # An unmatched path that is neither a known probe nor part of this app's
    # surface is still junk rather than a user error: nothing in the UI links
    # to it. A path whose first segment the app really serves falls through to
    # None instead, so a genuine broken link -- /whats-new/edit, a renamed
    # page -- stays visible as an ordinary 4xx rather than being filed away.
    if matched_route is None and not _is_app_surface(lower, app_segments):
        return BUCKET_SCANNER, "unknown_route"

    return None, ""
