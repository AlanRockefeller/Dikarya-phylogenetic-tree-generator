"""Request outcomes, with the error message the client was shown."""

import logging
import re
import time
from http import HTTPStatus

from flask import g, has_request_context, request

from app.services.security_events import (
    BUCKET_SCANNER, BUCKET_TARGETED, TARGETED_REASONS,
)

_JOB_PATH_RE = re.compile(r"^/(?:api/)?job/([^/]+)")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

# Reasons that earn a WARNING of their own, every time, regardless of score.
# Each one is an attack with no innocent reading: traversal, a null byte, an
# injection marker, somebody naming this app's artifact layout or the binaries
# it executes, a refusal reported by the check that stopped it, or a honeytoken
# nobody can reach by accident.
#
# api_surface_probe and admin_probe are deliberately NOT here. They fired 61
# times in one ordinary day, essentially all of it `.env` hunting under an
# /api/ prefix, and a WARNING that arrives 61 times a day for nothing is a
# WARNING people learn to skip. They now feed the actor score instead, where
# volume is the point rather than the problem.
IMMEDIATE_WARN_REASONS = frozenset({
    "honeytoken",
    "path_traversal",
    "path_traversal_app_surface",
    "null_byte",
    "injection_probe",
    "artifact_path_probe",
    "tool_exploit_probe",
    "job_id_malformed",
    "path_escape_refused",
    "argument_injection_refused",
})

# Verbs the app serves somewhere, so Flask answers 405 rather than 404. Aimed
# at a route that does not take them, this is hand-driven: the UI only ever
# calls endpoints it knows. A verb Flask serves nowhere (PROPFIND, TRACE) is
# sweep signature and stays in security_events' scanner bucket.
_PROBING_VERBS = frozenset({"PUT", "DELETE", "PATCH", "OPTIONS"})


# 5xx answers that are capacity working as designed rather than a fault, logged
# at WARNING. "claude_review_busy" is a 503 the tree viewer waits out and retries
# by itself, so one user waiting for a review slot writes several of them.
# database_unavailable: PostgreSQL restarting (see app/services/error_responses.py).
EXPECTED_SERVER_FAILURE_CODES = frozenset({"claude_review_busy", "database_unavailable"})
# "Come back later" answers. A script waiting for its tree gets one a minute, so
# they are logged at INFO and stay out of errors.log.
COME_BACK_LATER_CODES = frozenset({"tree_not_built_yet"})


def note_request_failure(code):
    """Attach a developer-defined reason code (a slug, so failures group).

    The user-facing message is logged separately, from the response body.
    """
    if has_request_context() and isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code):
        g.request_failure_code = code


def note_attack_attempt(reason, token=""):
    """Report an attack that server-side code refused, not one read off a URL.

    The URL classifier can only see the request line. The attacks that matter
    most against this app are not visible there: a path that only turns out to
    escape ``var/jobs`` once it is resolved, a symlink planted in a job
    directory, a value that would have reached a MAFFT or RAxML command line as
    a flag. Those are caught deep in ``security_utils`` and the pipeline, which
    until now simply refused them and returned False -- correct, and silent.

    Whatever refuses one calls this, and the request's after_request hook turns
    it into the same WARNING and the same actor score as a traversal in a URL.
    A refusal means a real attempt reached the check that stopped it, so these
    carry enough weight to escalate on their own.

    ``token`` distinguishes repeated attempts from one repeated attempt; it is
    bounded and stripped before storage and is never written to a log.
    """
    if not has_request_context():
        return
    if reason not in TARGETED_REASONS:
        return
    attempts = getattr(g, "security_attack_attempts", None)
    if attempts is None:
        attempts = g.security_attack_attempts = []
    # Bounded: a loop over a thousand bad paths must not build a list of a
    # thousand entries inside one request.
    if len(attempts) < 8:
        attempts.append((reason, str(token or "")[:80]))



def note_tool_argument_refusal(field, value, logger=None):
    """Report a refused value that was shaped like a tool argument.

    The bioinformatics binaries are the part of Dikarya that actually executes
    something, and several routes accept free text that ends up in one of their
    argv lists (a model string above all). The validators already refuse
    anything unsafe -- this does not add a check, it makes the existing refusal
    audible, and only for values that look like an attempt rather than a typo.

    Works on both sides of the queue. Inside a request it becomes an actor
    signal; in the worker, where there is no actor to score, it is written
    straight out as a WARNING carrying the job and user from the log context.
    """
    from app.services.security_events import looks_weaponized

    if not looks_weaponized(value):
        return False
    if has_request_context():
        note_attack_attempt("argument_injection_refused", f"{field}")
        return True
    (logger or logging.getLogger(__name__)).warning(
        "event=security.suspicious method=WORKER path=- status=0 "
        "reason=argument_injection_refused client=- agent=- field=%s",
        _scrub(field),
    )
    return True


def _quoted(value, max_length):
    """One log-safe, double-quoted field, or ``-`` when there is nothing."""
    from app.services.log_context import sanitize_log_text

    text = sanitize_log_text(value, max_length)
    if not text:
        return "-"
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _redacted_query(query_string):
    """The query string with every credential-named parameter's value
    redacted. Names are percent-decoded first, so ``pass%77ord=`` is caught.

    Only the NAME is decoded, and only to classify it; names and values are
    logged exactly as sent. Decoding a value and re-joining it unescaped turned
    ``q=password%3Dfirst%26second`` into ``q=password=first&second``, whose
    "&second" no longer belongs to any credential rule. Left encoded, the
    sanitizer's own rules consume the value whole.
    """
    from urllib.parse import unquote_plus

    from app.services.log_context import is_credential_name

    if not query_string:
        return ""
    parts = []
    for field in query_string.split("&"):
        if not field:
            continue
        raw_name, sep, raw_value = field.partition("=")
        if _hides_encoded_credential(raw_name):
            # The name itself carries a credential once decoded: withhold both.
            parts.append("<redacted>=<redacted>")
        elif (is_credential_name(unquote_plus(raw_name))
              or _hides_encoded_credential(raw_value)
              or _hides_semicolon_credential(raw_value)):
            parts.append(f"{raw_name}=<redacted>")
        else:
            parts.append(f"{raw_name}{sep}{raw_value}")
    return "&".join(parts)


def _hides_encoded_credential(raw_value):
    """True when a query value's decoded form carries anything the sanitizer
    would redact.

    The sanitizer decodes just a few safe escapes, so a quoted field
    (``%22password%22%3A%22x%22``) or a form-encoded scheme (``Bearer+x``)
    would get past it if the value were logged as sent. Any redaction in the
    decoded form therefore withholds the WHOLE value: partial comparisons
    (which part the raw pass already caught) proved easy to bypass with short
    secrets or a submitted ``<redacted>`` marker, so the check looks for
    credential matches themselves (``contains_credential()``). Redacting the whole value
    also covers ``password%3Da%26b``, whose decoded "&" would otherwise split
    the credential.
    """
    from urllib.parse import unquote_plus

    from app.services.log_context import contains_credential

    if not raw_value:
        return False
    # Decoded up to three times: a URL carried inside another URL's parameter
    # arrives double-encoded (%2522password%2522%253A...), and one pass leaves
    # the quotes encoded between the key and its ":".
    decoded = raw_value
    for _ in range(3):
        decoded = unquote_plus(decoded)
        if contains_credential(decoded):
            return True
        if "%" not in decoded:
            break
    return False


def _hides_semicolon_credential(raw_value):
    """True when a value holds ";name=..." with a credential name.

    Werkzeug splits a query on "&" only, so "a=1;key=SECRET" is one parameter
    whose value is "1;key=SECRET". Splitting on ";" as well would let the part
    after a ";" inside a real credential's value escape ("password=a;b"), so
    the WHOLE value is withheld instead, keeping the field intact.
    """
    from urllib.parse import unquote_plus

    from app.services.log_context import is_credential_name

    if not raw_value:
        return False
    # Alan 12/16/26 - Test every decoding, as _hides_encoded_credential() does:
    # "1%3Bkey=SECRET" and "1;key%3DSECRET" hid the shape from a raw-only check,
    # and a bare "key" is not one contains_credential() catches in free text.
    candidates = [raw_value]
    decoded = raw_value
    for _ in range(3):
        if "%" not in decoded and "+" not in decoded:
            break
        decoded = unquote_plus(decoded)
        candidates.append(decoded)
    return any(
        is_credential_name(unquote_plus(segment.partition("=")[0]))
        for candidate in candidates if ";" in candidate
        for segment in candidate.split(";")[1:]
        if "=" in segment
    )


def _response_error_message(response):
    """The ``error``/``message`` a JSON error response carries, or None.

    Only a buffered JSON body is read, and only up to 64 KiB: a streamed
    response (a download, an SSE stream) would be consumed by reading it.
    """
    try:
        if response.is_streamed or response.direct_passthrough:
            return None
        if response.mimetype != "application/json":
            return None
        if (response.content_length or 0) > 65536:
            return None
        data = response.get_json(silent=True)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    for key in ("error", "message", "detail"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, dict):
            inner = value.get("message")
            if isinstance(inner, str) and inner.strip():
                return inner
    return None


def _safe_path():
    """The requested path only, for classification and scanner.log."""
    return request.path if has_request_context() else "/"


def _safe_method():
    """The request method, bounded but not renamed.

    Alan 9/14/26 - This used to collapse everything outside the standard set to
    the literal "OTHER" before classification, which threw away the scanner
    signatures that matter most: PROPFIND (WebDAV discovery), TRACE (cross-site
    tracing) and CONNECT (open-proxy tests) all arrived indistinguishable from
    each other and from a garbage verb. normalize_method() bounds the untrusted
    value -- uppercase letters only, length-capped, so it cannot inject a log
    line -- while leaving PROPFIND saying PROPFIND.
    """
    from app.services.security_events import normalize_method

    return normalize_method(request.method if has_request_context() else "GET")


def _job_id_from_request():
    """The job id this request is about, matched route or not, else None."""
    view_args = (request.view_args or {}) if has_request_context() else {}
    job_id = view_args.get("job_id")
    if job_id is None:
        # An unmatched /job/<something> never populates view_args, so pull the
        # candidate out of the path instead.
        match = _JOB_PATH_RE.match(request.path or "")
        if not match:
            return None
        job_id = match.group(1)
    return job_id


def _job_id_validity():
    """True/False when the matched route carries a job id, else None.

    A malformed id is the signal worth having: ids are short and guessable by
    design, so a *valid-shaped* id that simply 404s is an ordinary stale link.
    """
    job_id = _job_id_from_request()
    if job_id is None:
        return None
    try:
        from app.services.security_utils import validate_job_id
        if validate_job_id(job_id):
            return True
        # A tree page is also reachable by its custom URL name (/job/Boletus-ITS,
        # job_name_service), so a name-shaped miss there is a stale or mistyped
        # link like a missing id, not a malformed one. /api/job/ takes ids only.
        if (request.path or "").startswith("/job/"):
            from app.services.job_name_service import looks_like_name
            return bool(looks_like_name(job_id))
        return False
    except Exception:
        return None


def _app_path_segments(app):
    """First path segment of every rule the app serves, computed once.

    Derived from the live URL map rather than hardcoded, so a page added later
    is recognised as this app's surface without anyone remembering to update a
    list -- otherwise a genuine broken link to a new route would be filed away
    as scanner noise.
    """
    cached = getattr(app, "_dikarya_path_segments", None)
    if cached is not None:
        return cached
    segments = set()
    for rule in app.url_map.iter_rules():
        first = rule.rule.strip("/").split("/", 1)[0].lower()
        if first and not first.startswith("<"):
            segments.add(first)
    app._dikarya_path_segments = segments
    return segments


def _classify(app, status):
    from app.services.security_events import classify_request_failure

    return classify_request_failure(
        path=_safe_path(),
        method=_safe_method(),
        status=status,
        matched_route=request.url_rule.rule if request.url_rule is not None else None,
        user_agent=request.headers.get("User-Agent", "")[:200],
        job_id_valid=_job_id_validity(),
        job_id=_job_id_from_request(),
        # Inspected for injection markers only. The query string holds user
        # input (sequence text, search terms) and is never written to a log.
        query=request.query_string.decode("latin-1", "replace")[:500],
        app_segments=_app_path_segments(app),
    )


def _actor_key():
    from app.services.security_actors import actor_key

    return actor_key(request.remote_addr if has_request_context() else None)


# This server's own LAN address. /etc/hosts points dikarya.us at it (not at
# 127.0.0.1, which the agent sandbox refuses), so a request made on this host
# reaches nginx from here. Exact address only: other LAN clients are scored.
_OWN_HOST_ADDRESSES = frozenset({"10.250.250.100"})


def _is_local_host_request():
    """True when the client is this host: loopback or its own LAN address."""
    import ipaddress

    try:
        address = ipaddress.ip_address(str(request.remote_addr or "").strip())
    except ValueError:
        return False
    return address.is_loopback or str(address) in _OWN_HOST_ADDRESSES


def _honeytoken(status):
    """The honeytoken this request tripped, or None.

    Only counted on a failing response: if one of these paths ever starts
    answering 2xx it has stopped being a decoy and become a route, and
    reporting its users as attackers would be the worst kind of false positive.
    """
    if status < 400:
        return None
    from app.services.security_honeytokens import honeytoken_hit

    return honeytoken_hit(_safe_path())


def _log_scanner(status, reason):
    """Internet-wide junk: its own file, INFO, never the root logger."""
    from app.services.log_context import scanner_logger

    scanner_logger().info(
        "event=security.scanner method=%s path=%s status=%s reason=%s client=%s",
        _safe_method(), _scrub(_safe_path()), status, reason,
        request.remote_addr or "-",
    )


def _security_state(app):
    """The three shared detectors, built once per app.

    Constructed lazily and stored on ``app.extensions`` rather than at import
    time, so importing this module (which the digest does, indirectly) never
    opens a socket, and so a Redis that is down at boot costs nothing.
    """
    state = app.extensions.get("security_actor_state")
    if state is not None:
        return state

    from app.services.security_actors import ActorScorer, BrowserWitness
    from app.services.security_path_crowd import PathCrowd

    def redis_factory():
        # The same short-timeout client the missing-route gate uses: 100ms, so
        # a wedged Redis delays a response by a tenth of a second at worst.
        from app import _scanner_404_redis

        return _scanner_404_redis()

    def on_error(exc):
        from app.services.log_context import log_degradation_rate_limited

        log_degradation_rate_limited(
            app.logger,
            "security_actor_store_unavailable",
            "Shared actor scoring store unavailable; using per-process fallback",
            exception=type(exc).__name__,
        )

    state = {
        "scorer": ActorScorer(redis_factory, on_error=on_error),
        "crowd": PathCrowd(redis_factory, on_error=on_error),
        "browser": BrowserWitness(redis_factory, on_error=on_error),
    }
    app.extensions["security_actor_state"] = state
    return state


def _collect_signals(app, status, bucket, reason, matched, browser_seen, crowd_verdict):
    """The scoring signals this one request contributes.

    Tokens are what makes a signal *distinct* -- a job id, a route pattern, a
    verb, a normalised path. None of them is a submission value, and none of
    them is ever logged: only counts reach the escalation line.
    """
    from app.services.security_actors import SIGNALS
    from app.services.security_path_crowd import (
        VERDICT_DICTIONARY, VERDICT_SINGLETON,
    )
    from app.services.security_events import (  # noqa: PLC2701
        _is_app_surface, _is_scanner_vocabulary,
    )

    signals = []
    path = _safe_path()
    method = _safe_method()

    # Anything the refusing code reported directly (see note_attack_attempt).
    for attack_reason, token in getattr(g, "security_attack_attempts", ()) or ():
        signals.append((attack_reason, token or path))

    if bucket == BUCKET_TARGETED and reason in SIGNALS:
        # A dictionary path scores nothing. `/api/.env` came from nine distinct
        # clients in one day: it is vocabulary, not a guess about us, and
        # letting it accumulate is how a sweep would escalate on volume alone.
        if not (reason in ("api_surface_probe", "admin_probe")
                and crowd_verdict == VERDICT_DICTIONARY):
            signals.append((reason, path))

    # An unmatched path shaped like this app's surface that no other client has
    # ever requested. The inverse of the rule above, and the reason the crowd
    # count is worth keeping: a scanner cannot produce a singleton, because its
    # dictionary is shared with every other scanner on the internet.
    #
    # Except that "never seen before" on one host is not "never seen anywhere":
    # a long sweep dictionary is full of rare entries (`/api/.git-credentials`,
    # `/admin/.env`) that no other client happened to ask this host for yet.
    # A path that carries sweep vocabulary is a scanner's word wherever it is
    # mounted, so it is not a guess about us (195.178.110.0/24 escalated on
    # seven of these on 2026-12-02, like 35.189.61.0/24 on 2026-11-07).
    if (
        matched is None
        and crowd_verdict == VERDICT_SINGLETON
        and _is_app_surface(path.lower(), _app_path_segments(app))
        and not _is_scanner_vocabulary(path.lower())
    ):
        signals.append(("unique_app_shaped_path", path))

    job_id = _job_id_from_request()
    if job_id and _job_id_validity() is True:
        # A valid-shaped id that 404s is an ordinary stale link -- ids are
        # short and guessable by design -- so this scores nothing until the
        # same actor has collected several DIFFERENT ones.
        if status == 404:
            signals.append(("job_enumeration", job_id))
        elif status in (401, 403):
            signals.append(("job_edit_denied", job_id))

    if matched is not None:
        if status == 400:
            code = getattr(g, "request_failure_code", None) or "bad_request"
            signals.append(("validation_fuzzing", f"{matched}:{code}"))
        if status == 405 and method in _PROBING_VERBS:
            signals.append(("odd_verb_real_route", f"{method}:{matched}"))

    # Both of the following are things a real user's browser does too, so they
    # only count for a client with no browser evidence (see BrowserWitness).
    if not browser_seen:
        if path.rstrip("/").lower() == "/health/jobs":
            signals.append(("health_scrape", "1"))
        if matched is not None and _is_app_surface(
            path.lower(), _app_path_segments(app)
        ):
            signals.append(("route_breadth", matched))

    return signals


def _log_actor_escalation(app, escalation):
    """One line per actor per cooldown, naming the signals and nothing else.

    No path, no query, no user agent string, no sequence-derived text: an
    escalation reports *counts* of named signals, which is enough to know what
    happened and carries none of the submission content the monitoring rules
    keep out of shared views. The evidence for any single request is already in
    access.log, keyed by the same client.
    """
    from app.services.security_actors import (
        ESCALATION_THRESHOLD, WINDOW_SECONDS, format_evidence,
    )

    app.logger.warning(
        "event=security.actor_escalated actor=%s score=%s threshold=%s "
        "signals=%s clients=%s window_hours=%s",
        escalation.actor, escalation.score, ESCALATION_THRESHOLD,
        format_evidence(escalation.counts),
        escalation.counts.get("client_ips", 1),
        WINDOW_SECONDS // 3600,
    )


def _log_targeted(app, status, reason):
    """A probe aimed at this application: WARNING, so it reaches errors.log."""
    app.logger.warning(
        "event=security.suspicious method=%s path=%s status=%s reason=%s "
        "client=%s agent=%s",
        _safe_method(), _scrub(_safe_path()), status, reason,
        request.remote_addr or "-",
        _scrub(request.headers.get("User-Agent", "-")[:120]),
    )


def _scrub(value):
    """Bound the length and strip anything that could break a log line.

    The path of a probe is attacker-controlled text going into a file an
    operator will read, so newlines (log injection) and control characters are
    folded out before it is written.
    """
    text = _CONTROL_RE.sub("", str(value))[:300]
    return text.replace(" ", "%20") or "-"


def install_request_diagnostics(app):
    @app.before_request
    def start_request_clock():
        g.request_started_at = time.monotonic()

    @app.after_request
    def log_failed_request(response):
        status = response.status_code
        failed = status >= 400

        # Alan 9/12/26 - An unmatched 4xx used to return here unlogged, which
        # kept vulnerability sweeps out of errors.log but also meant a probe
        # aimed at Dikarya's own surface -- traversal against a job artifact
        # path, a malformed job id, mapping /api/ -- left no record anywhere
        # except Gunicorn's access.log. Classify instead of discarding: junk
        # goes to its own file, anything aimed at this app is reported.
        #
        # This only ADDS a record. A matched route keeps its ordinary
        # http.request_failed line below, because that line carries the
        # developer reason code (scope_required, csrf_token_missing) and
        # returning early here would silently throw it away.
        # Static assets are the browser evidence the actor scoring leans on:
        # a client that fetches a stylesheet is rendering a page, not reading
        # the URL map. Recorded for every status, then done -- a 404 on a
        # missing asset is nobody's attack.
        #
        # Alan 9/24/26 - This and the actor scoring below used to sit behind an
        # early return for status < 400, so an asset was only "seen" when it
        # FAILED to load and route_breadth / health_scrape -- which are 200s --
        # could never fire. Only the failure classification and logging are
        # limited to error responses now.
        state = _security_state(app)
        actor = _actor_key()
        if request.endpoint == "static":
            state["browser"].mark(actor)
            return response
        # Alan 10/8/26 - In production nginx serves /static/ itself, so the
        # branch above never runs: Flask logged no static request at all, Redis
        # held no browser marks, and route_breadth escalated ordinary users
        # (the site owner four times since 10/3). A browser stamps each request
        # one of our pages makes with Sec-Fetch-Site: same-origin, which page
        # script cannot set; a script walking the URL map sends none unless it
        # forges it, which is no harder than fetching a stylesheet was. Being
        # logged in is deliberately not evidence: accounts are free, and the
        # breadth signal should still see a script that has one.
        if request.headers.get("Sec-Fetch-Site") == "same-origin":
            state["browser"].mark(actor)

        bucket = reason = None
        crowd_verdict = None
        if failed and status < 500:
            bucket, reason = _classify(app, status)

            # A honeytoken overrides whatever the path would otherwise look
            # like (/admin/db-export would read as an admin probe, /job/q0x9
            # as an ordinary missing job). It is checked here rather than in a
            # before_request so the response stays an ordinary 404 that tells
            # the prober nothing.
            token = _honeytoken(status)
            if token is not None:
                bucket, reason = BUCKET_TARGETED, "honeytoken"

            # Who else has asked for this path? Only for paths that matched no
            # route: a path the app really serves is not vocabulary and not a
            # guess, whoever else has requested it.
            if request.url_rule is None:
                crowd_verdict = state["crowd"].observe(
                    _safe_path(), request.remote_addr
                )

            if bucket == BUCKET_TARGETED and reason in IMMEDIATE_WARN_REASONS:
                _log_targeted(app, status, reason)
            elif bucket == BUCKET_TARGETED:
                # api_surface_probe / admin_probe: recorded where the volume
                # lives rather than as a WARNING each. scanner.log keeps the
                # evidence, the actor score decides whether it matters.
                _log_scanner(status, reason)
            elif bucket == BUCKET_SCANNER:
                # Alan 9/14/26 - Filed whether or not a route matched. This used
                # to sit inside the unmatched-only branch below, so a probe that
                # happened to land on a real rule -- a PROPFIND that Werkzeug
                # answers 405 on, a bot fetching a page that 404s -- was never
                # written to scanner.log at all, and the sweep looked smaller
                # than it was. It only ADDS a record: a matched route still gets
                # its ordinary http.request_failed line below, carrying the
                # developer reason code.
                _log_scanner(status, reason)
                # Alan 10/8/26 - The same verdict for the access log's noise=
                # field, which is what the digest reads (see gunicorn.conf.py).
                # Targeted api/admin probes are deliberately not marked, so a
                # real frontend call to a missing /api/ route stays visible.
                request.environ["dikarya.noise"] = "scanner"

        # Score the actor whatever the status was: enumeration shows up as
        # 404s, denied edits as 403s, and route breadth mostly as 200s.
        # This host is never scored (loopback, or its own LAN address): the
        # restart wrapper's /health check, an operator's or agent's curl.
        # Those escalated 127.0.0.0/24 on 2026-11-08. The failure records above still apply.
        try:
            signals = [] if _is_local_host_request() else _collect_signals(
                app, status, bucket, reason,
                request.url_rule.rule if request.url_rule is not None else None,
                state["browser"].seen(actor),
                crowd_verdict,
            )
            if signals:
                from app.services.security_actors import ua_family

                # Recorded only alongside a real signal, so an ordinary
                # request writes nothing: which addresses inside the network
                # took part, and whether the client keeps changing what it
                # claims to be.
                signals.append(("client_ips", request.remote_addr or "-"))
                signals.append((
                    "ua_rotation",
                    ua_family(request.headers.get("User-Agent", "")),
                ))
                escalation = state["scorer"].record(actor, signals)
                if escalation is not None:
                    _log_actor_escalation(app, escalation)
        except Exception:
            # Detection must never be the reason a response fails. A broken
            # signal is a missed attacker; a raised exception here is a broken
            # site, and this runs on every request.
            app.logger.exception("event=security.actor_scoring_failed")

        if not failed:
            return response

        if status < 500 and (
            request.url_rule is None
            or request.endpoint == "static"
        ):
            # Nothing matched, so there is no route to report; both buckets were
            # already recorded above.
            return response

        code = getattr(g, "request_failure_code", None)
        if not code:
            try:
                code = HTTPStatus(status).name.lower()
            except ValueError:
                code = "http_error"
        started = getattr(g, "request_started_at", None)
        duration_ms = (time.monotonic() - started) * 1000 if started is not None else 0
        # Alan 12/7/26 - The message the user was shown is logged with the
        # failure, so a 400 says why instead of just "bad_request". It may quote
        # submitted text (labels, tip names, search terms); that is allowed now.
        # The body is only read for a buffered JSON response: a streamed one is
        # a download or an SSE stream, and reading it here would consume it.
        app.logger.log(
            logging.ERROR if status >= 500 and code not in EXPECTED_SERVER_FAILURE_CODES
            else logging.INFO if code in COME_BACK_LATER_CODES
            else logging.WARNING,
            "event=http.request_failed method=%s route=%s status=%s reason=%s "
            "duration_ms=%.1f request_bytes=%s path=%s query=%s error=%s",
            _safe_method(),
            request.url_rule.rule if request.url_rule is not None else "<unmatched>",
            status, code, duration_ms, request.content_length,
            _quoted(request.path, 300),
            _quoted(_redacted_query(request.query_string.decode("utf-8", "replace")), 500),
            _quoted(_response_error_message(response), 1000),
        )
        return response
