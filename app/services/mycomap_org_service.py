"""Submit MycoMap.org BLAST searches and read results through fixed API paths."""

import hashlib
import http.client
import json
import logging
import math
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from app.services.api_diagnostics import diagnostic_urlopen
from app.services.fasta_utils import is_genbank_accession, parse_fasta_records

logger = logging.getLogger(__name__)
# Alan 11/17/26 - One site root, so the admin page links below share the API's host.
ORG_SITE = "https://mycomap.org"
ORG_API = f"{ORG_SITE}/api/mycoblast"
ORG_API_ROOT = f"{ORG_SITE}/api"
MAX_XML_BYTES = 16 * 1024 * 1024
MAX_JSON_BYTES = 2 * 1024 * 1024
NCBI_BATCH_SIZE = 50
_JOB_LINK = re.compile(r"(?:/|%2F)(\d+)(?:/?$|[?&#])", re.I)
_LOCAL_XML_ID = re.compile(r"/local_(\d+)_xml\.", re.I)
# The rerun endpoint accepts only these hit counts (MycoMap.org PR #9).
RERUN_MAX_HITS = (50, 100, 250, 500)
# MycoMap.org's public MycoBLAST form accepts one 50-20,000 bp query.
SEARCH_MIN_QUERY_LENGTH = 50
SEARCH_MAX_QUERY_LENGTH = 20_000
SEARCH_POLL_INTERVAL_SECONDS = 2
SEARCH_REQUEST_BUDGET_SECONDS = 200
# Alan 12/3/26 - A search now asks MycoMap.org for NCBI hits too. Its NCBI half
# usually lands within seconds of the local one (743894: 15 s after submission)
# but can sit in a queue, so it is waited for only this long after submission;
# the rest of the request budget is kept for the NCBI sequence and curation
# fetches. A search that outlasts it returns its local hits at once and the page
# collects the NCBI ones afterwards through ncbi_search_results().
SEARCH_NCBI_WAIT_SECONDS = 120
SEARCH_FETCH_RESERVE_SECONDS = 60
_SEARCH_RUNNING_STATES = {"queued", "pending", "running", "processing"}
SEARCH_AUTH_KEY_PREFIX = "dikarya:mycomap-org:submit-auth:"

# Alan 12/21/26 - MycoMap.org's Types BLAST endpoint
# (GET /api/mycoblast/<jobId>/types). Shared 60/10min start limit across
# types, unite and trash; reading an already-saved search is free and works
# without a key.
_AUX_BLAST_DATABASES = frozenset({"types", "unite", "trash"})
TYPES_MIN_IDENTITY = 85.0
TYPES_MAX_HITS = 15
TYPES_WAIT_SECONDS = 30
# Part of that wait kept back for fetching the chosen types' own records: a
# search still running at the deadline would otherwise use all of it, and a
# type without its sequence cannot be added.
TYPES_RECORD_RESERVE_SECONDS = 8
# Alan 12/31/26 - A types search is ready 3.5-6 s after it is asked for, while
# every "not yet" answer asks for 5 s, so waiting that long landed at 5 or 10 s.
# Ask every second at first; a server that asks for longer is always obeyed.
TYPES_FAST_POLL_SECONDS = 10
TYPES_USUAL_RETRY_AFTER = 5
TYPES_PAUSE_KEY = "dikarya:mycomap-org:aux-blast-paused"
TYPES_KEY_REFUSED_KEY = "dikarya:mycomap-org:aux-blast-key-refused"
_TYPE_DEF_TAG_RE = re.compile(r"\s*\|(sp|type)=([^|]*)", re.I)


def _search_auth_key():
    key = (os.environ.get("MYCOMAP_ORG_API_KEY") or "").strip()
    return SEARCH_AUTH_KEY_PREFIX + hashlib.sha256(key.encode()).hexdigest()


def search_availability():
    """Report a known refusal without probing upstream or exposing credentials."""
    message = "MycoMap BLAST is temporarily unavailable. Use NCBI BLAST while access is restored."
    if not (os.environ.get("MYCOMAP_ORG_API_KEY") or "").strip():
        return {"available": False, "message": message, "retry_after": 600}
    try:
        from app.services.ncbi_pacing import connection
        remaining = connection().ttl(_search_auth_key())
        if remaining > 0:
            return {"available": False, "message": message, "retry_after": remaining}
    except Exception:
        pass
    return {"available": True, "message": "", "retry_after": 0}


def _remember_search_refusal():
    try:
        from app.services.ncbi_pacing import connection
        connection().set(_search_auth_key(), "refused", ex=600)
    except Exception:
        logger.warning("event=mycomap_org.availability_store_failed")


class OrgResultError(Exception):
    def __init__(self, message, status=502, retryable=True, retry_after=None,
                 key_refused=False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        # Seconds from a 429's Retry-After, when MycoMap.org sent one.
        self.retry_after = retry_after
        # A 401/403 answering a request that carried Dikarya's X-API-Key.
        self.key_refused = key_refused


def _origin(url):
    parts = urllib.parse.urlsplit(str(url))
    scheme = (parts.scheme or "").lower()
    try:
        port = parts.port
    except ValueError:
        return None
    return scheme, (parts.hostname or "").lower(), port or {"http": 80, "https": 443}.get(scheme)


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to the same scheme, host and port.

    urllib copies every request header onto a redirected request, so a
    request carrying an API key or Basic credentials would hand them to
    whatever host a redirect named, and over plain HTTP after a downgrade.
    Returning None makes urllib raise the 3xx as an HTTPError instead.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _origin(newurl) != _origin(req.full_url) or _origin(newurl) is None:
            logger.warning("event=api.credentialed_redirect_refused from=%s to_host=%s code=%s",
                           urllib.parse.urlsplit(req.full_url).hostname,
                           urllib.parse.urlsplit(str(newurl)).hostname, code)
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_credentialed_opener = urllib.request.build_opener(_SameOriginRedirectHandler)


def credentialed_open(req, *args, **kwargs):
    """``urlopen`` for a request carrying credentials: no cross-origin redirects.

    Pass as ``diagnostic_urlopen(..., opener=credentialed_open)``.
    """
    return _credentialed_opener.open(req, *args, **kwargs)


# MycoMap.org limits genbank-curation per client ("Too many GenBank lookups in
# a short time", 429 with Retry-After; ~30 requests per 10 minutes from this
# host on 2026-11-08). Every GenBank fetch asks it for curated names, so once
# refused, all processes stop asking until the wait is over instead of each
# one collecting its own 429.
CURATION_PAUSE_KEY = "dikarya:mycomap-org:genbank-curation-paused"
# Dikarya's key gets a raised limit once a MycoMap.org admin marks it
# (MycoMap.org PR #17 as finally merged: 600 requests per 10 minutes per key,
# one running at a time with up to 20 waiting -- past that a 429 with
# Retry-After 5 -- and X-MycoMap-Rate-Limit: raised; the PR text's "exempt"
# was replaced before merge).
# The key is an optimisation there, never a requirement: a 401 (invalid) or
# 403 (pending/disabled) is remembered here for 10 minutes, during which the
# lookups go out anonymously, under the ordinary limit, as they did before.
CURATION_KEY_REFUSED_KEY = "dikarya:mycomap-org:genbank-curation-key-refused"
# Last allowance seen on a keyed genbank-curation answer ("raised" or
# "limited"). A change is logged once; the key expires daily so a key that
# stays unmarked is re-reported once a day rather than never again.
CURATION_EXEMPT_STATE_KEY = "dikarya:mycomap-org:genbank-curation-exempt-state"
# Header values that mean the key's mark applied ("exempt" was the pre-merge name).
_CURATION_MARKED_VALUES = {"raised", "exempt"}


# (state, monotonic time) of the last keyed answer this process checked in Redis.
_curation_state_seen = None
_CURATION_STATE_RECHECK_SECONDS = 600


def _note_curation_exemption(response):
    """Log when a keyed genbank-curation answer gains or loses the raised limit.

    The mark (MycoMap.org PR #17) is visible only as the response header
    X-MycoMap-Rate-Limit: raised. Losing it (key revoked, replaced or never
    marked) otherwise shows up only later, as 429s.
    """
    try:
        header = (response.headers.get("X-MycoMap-Rate-Limit") or "").strip().lower()
        marked = header in _CURATION_MARKED_VALUES
        state = "raised" if marked else "limited"
        limit = (response.headers.get("RateLimit-Limit") or "-").strip()[:10]
        # Skip the Redis round trip while this process saw the same state
        # recently; the state changes about once a day, every GenBank fetch
        # passes through here.
        global _curation_state_seen
        now = time.monotonic()
        if (_curation_state_seen and _curation_state_seen[0] == state
                and now - _curation_state_seen[1] < _CURATION_STATE_RECHECK_SECONDS):
            return
        from app.services.ncbi_pacing import connection
        redis = connection()
        previous = redis.get(CURATION_EXEMPT_STATE_KEY)
        if isinstance(previous, bytes):
            previous = previous.decode()
        _curation_state_seen = (state, now)
        if previous == state:
            # Leave the expiry alone: refreshing it on every answer would
            # keep an unmarked key from ever being re-reported.
            return
        redis.set(CURATION_EXEMPT_STATE_KEY, state, ex=86400)
        if marked:
            logger.info("event=mycomap_org.genbank_curation_raised previous=%s "
                        "ratelimit_limit=%s", previous or "-", limit)
        else:
            logger.warning("event=mycomap_org.genbank_curation_not_raised previous=%s "
                           "ratelimit_limit=%s", previous or "-", limit)
    except Exception:
        logger.debug("event=mycomap_org.curation_exempt_check_failed", exc_info=True)


def curation_paused_for():
    """Seconds left before genbank-curation may be asked again, or 0."""
    try:
        from app.services.ncbi_pacing import connection
        remaining = connection().ttl(CURATION_PAUSE_KEY)
        return remaining if remaining and remaining > 0 else 0
    except Exception:
        return 0


def _curation_key_refused():
    try:
        from app.services.ncbi_pacing import connection
        return bool(connection().exists(CURATION_KEY_REFUSED_KEY))
    except Exception:
        return False


def _remember_curation_key_refusal():
    try:
        from app.services.ncbi_pacing import connection
        connection().set(CURATION_KEY_REFUSED_KEY, "refused", ex=600)
    except Exception:
        logger.warning("event=mycomap_org.curation_key_store_failed")


# Alan 11/11/26 - The tree viewer's "Refresh MycoMap record(s)" calls these two
# key-authenticated routes. Each has its own limit of 120 observations per 10
# minutes for the key, so a 429 pauses only that route, for its Retry-After,
# in every process -- a user clicking Refresh again must not hammer it.
REFRESH_PATH = "admin/mycomap/refresh"
SYNC_PATH = "sync-batch"
REFRESH_PATHS = (REFRESH_PATH, SYNC_PATH)
REFRESH_PAUSE_KEY_PREFIX = "dikarya:mycomap-org:refresh-paused:"
REFRESH_DEFAULT_PAUSE_SECONDS = 600
SYNC_BATCH_LIMIT = 100
REFRESH_GRANT_URL = "https://mycomap.org/admin/api-keys"


def _refresh_pause_key(path):
    return REFRESH_PAUSE_KEY_PREFIX + ("sync" if path == SYNC_PATH else "refresh")


def refresh_paused_for(path=REFRESH_PATH):
    """Seconds left before ``path`` may be called again after a 429, or 0."""
    try:
        from app.services.ncbi_pacing import connection
        remaining = connection().ttl(_refresh_pause_key(path))
        return remaining if remaining and remaining > 0 else 0
    except Exception:
        return 0


def _pause_refresh(path, seconds):
    try:
        from app.services.ncbi_pacing import connection
        connection().set(_refresh_pause_key(path), "rate_limited",
                         ex=max(1, min(int(seconds), 3600)))
    except Exception:
        logger.warning("event=mycomap_org.refresh_pause_store_failed path=%s", path)


def _wait_phrase(seconds):
    seconds = int(seconds or 0)
    if seconds >= 90:
        return f"about {math.ceil(seconds / 60)} minutes"
    return f"{max(seconds, 1)} seconds"


def _safe_body_excerpt(raw, key, limit=500):
    """A loggable excerpt of an error body: bounded, one line, key removed."""
    text = (raw or b"").decode("utf-8", "replace")
    if key:
        text = text.replace(key, "[redacted]")
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()
    return text[:limit] + ("..." if len(text) > limit else "")


def _raise_refresh_http_error(path, exc, key):
    """Turn a refresh/sync-batch HTTP error into a clear OrgResultError.

    These routes explain themselves in the body ({"code": ...} or
    {"error": ...}), which Dikarya did not use to read, so it is logged here
    -- never the key, which is stripped from it should MycoMap echo it.
    """
    try:
        raw = exc.read(4096) if exc.fp is not None else b""
    except Exception:
        raw = b""
    excerpt = _safe_body_excerpt(raw, key)
    try:
        payload = json.loads(raw) if raw else {}
    except (ValueError, UnicodeDecodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    code = str(payload.get("code") or "")[:64]
    route = "refresh" if path == REFRESH_PATH else "sync"
    retry_header = ((exc.headers.get("Retry-After") if exc.headers else None) or "").strip()
    logger.warning(
        "event=mycomap_org.refresh_http_error path=%s status=%s code=%s "
        "retry_after=%s body=%s",
        path, exc.code, code or "-", retry_header[:10] or "-", excerpt or "-",
    )
    if exc.code == 429:
        retry_after = int(retry_header) if retry_header.isdigit() else REFRESH_DEFAULT_PAUSE_SECONDS
        _pause_refresh(path, retry_after)
        raise OrgResultError(
            f"MycoMap.org's {route} limit was reached (120 observations per 10 "
            f"minutes); try again in {_wait_phrase(retry_after)}.",
            429, retryable=False, retry_after=retry_after,
        ) from exc
    if exc.code == 403 and code == "API_KEY_REFRESH_NOT_GRANTED":
        logger.error("event=mycomap_org.refresh_not_granted path=%s key_len=%s key_sha256=%s",
                     path, len(key), hashlib.sha256(key.encode()).hexdigest()[:12])
        raise OrgResultError(
            "MycoMap.org has not allowed Dikarya's access key to refresh records; "
            f"a MycoMap.org admin must allow it at {REFRESH_GRANT_URL}.",
            403, retryable=False, key_refused=True,
        ) from exc
    if exc.code in (401, 403):
        logger.error(
            "event=mycomap_org.auth_refused status=%s path=%s "
            "key_env=MYCOMAP_ORG_API_KEY key_len=%s key_sha256=%s",
            exc.code, path, len(key), hashlib.sha256(key.encode()).hexdigest()[:12],
        )
        raise OrgResultError(
            f"MycoMap.org did not accept Dikarya's access key (HTTP {exc.code}).",
            exc.code, retryable=False, key_refused=True,
        ) from exc
    if exc.code == 400:
        detail = str(payload.get("error") or "").strip()
        detail = re.sub(r"[\x00-\x1f\x7f]+", " ", detail)[:200]
        raise OrgResultError(
            "MycoMap.org rejected the request"
            + (f" ({detail})" if detail else "")
            + ". An observation must be written inat:<id> or mo:<id>.",
            400, retryable=False,
        ) from exc
    raise OrgResultError(
        f"MycoMap.org could not {route} the record (HTTP {exc.code}).",
        502, retryable=exc.code >= 500,
    ) from exc


def _pause_curation(seconds):
    try:
        from app.services.ncbi_pacing import connection
        connection().set(CURATION_PAUSE_KEY, "rate_limited", ex=max(1, min(int(seconds), 3600)))
    except Exception:
        logger.warning("event=mycomap_org.curation_pause_store_failed")


def deferral_details(exc):
    """The worker's wait marker for a MycoMap.org failure, or None to fail.

    A retryable 502 means MycoMap.org did not answer; a 409 means it answered
    that the BLAST results are not published yet. The worker waits on both
    (see _defer_for_inat_rate_limit in app/workers/tasks.py).
    """
    if not getattr(exc, "retryable", False):
        return None
    if exc.status == 502:
        return {"mycomap_unavailable": True}
    if exc.status == 409:
        return {"mycomap_results_pending": True}
    return None


def _is_maintenance_page(exc):
    """True when an HTTP error body is MycoMap's "Maintenance" page."""
    try:
        head = exc.read(8192)
    except Exception:
        return False
    return b"maintenance" in (head or b"").lower()


def _row_blast_id(row):
    """The BLAST job a sequence row points at, as resolve_result_id() reads it."""
    blast_metadata = row.get("blastMetadata")
    link = str((blast_metadata or {}).get("MM_Blast_Link") or "") if isinstance(
        blast_metadata, dict) else ""
    match = _JOB_LINK.search(link) or _LOCAL_XML_ID.search(str(row.get("localBlastXml") or ""))
    return match.group(1) if match else None


def mirror_of_com_blast(observation_reference, blast_id):
    """MycoMap.org's sequence ID holding mycomap.com BLAST ``blast_id``, or None.

    MycoMap.org mirrors mycomap.com's sequences, and each row records the
    mycomap.com search it was BLASTed with (MM_Blast_Link and local_<id>_xml),
    under the same number. Only that number is matched: another sequence of
    the same observation has a different hit list. Raises OrgResultError when
    MycoMap.org cannot be asked.
    """
    blast_id = str(blast_id or "").strip()
    if not blast_id.isdigit():
        return None
    rows = observation_rows([observation_reference]).get(observation_reference) or []
    for row in rows:
        sequence_id = str(row.get("id") or "").strip()
        if re.fullmatch(r"\d{1,12}", sequence_id) and _row_blast_id(row) == blast_id:
            return sequence_id
    return None


def _read(path, *, limit=MAX_JSON_BYTES, method="GET", body=None,
          authenticated=False, send_key=False, deadline=None, timeout=15):
    """Only fixed API paths are accepted; no URL from a result is fetched.

    ``authenticated`` requires MYCOMAP_ORG_API_KEY; ``send_key`` sends it when
    it is configured (the web and worker units have it, the tree user's cron
    does not) and goes anonymous otherwise.
    """
    # ":" is for observation references (inat:123) in a query string.
    if not re.fullmatch(r"[a-z0-9/?=&,:_-]+", path, re.I) or ".." in path:
        raise OrgResultError("Invalid MycoMap API path.", 400)
    headers = {
        "Accept": "application/json" if limit == MAX_JSON_BYTES else "application/xml",
        "User-Agent": "Dikarya-TreeBuilder/1.0",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    key = ""
    if send_key and not authenticated:
        key = (os.environ.get("MYCOMAP_ORG_API_KEY") or "").strip()
        if key:
            headers["X-API-Key"] = key
    if authenticated:
        key = (os.environ.get("MYCOMAP_ORG_API_KEY") or "").strip()
        if not key:
            raise OrgResultError("MycoMap.org access key is not configured.", 502,
                                 retryable=False)
        # Alan 10/7/26 - MycoMap.org reads an API key only from X-API-Key, raw,
        # with no "Bearer " prefix. Authorization: Bearer there carries mobile-app
        # tokens, so a key sent that way is treated as anonymous -- which is why
        # every rerun since the integration was written answered 401. (The
        # rerun route itself also took session cookies only until MycoMap.org
        # PR #9 moved it to requireAuthOrApiKey.)
        headers["X-API-Key"] = key
        if path == "submit":
            availability = search_availability()
            if not availability["available"]:
                raise OrgResultError(availability["message"], 502, retryable=False)
    base = ORG_API_ROOT if path.startswith(("mycomap/", "admin/")) else ORG_API
    request = urllib.request.Request(
        f"{base}/{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
        method=method,
    )
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
    if timeout <= 0:
        raise OrgResultError("MycoMap.org request timed out.")
    try:
        # A keyed request must not follow a redirect to another origin or
        # down to http: urllib would copy X-API-Key onto it.
        opener = credentialed_open if key else None
        with diagnostic_urlopen(request, timeout=timeout, opener=opener) as response:
            data = response.read(limit + 1)
            if path == "genbank-curation" and key:
                _note_curation_exemption(response)
    except urllib.error.HTTPError as exc:
        if path in REFRESH_PATHS:
            _raise_refresh_http_error(path, exc, key)
        # Alan 10/7/26 - A 401/403 is a refusal, not an outage. It used to fall
        # into the generic retryable 502 below, so the user was told MycoMap
        # "could not complete the BLAST request" and an NCBI rebuild would sit
        # in the mycomap_unavailable wait loop on a credential that will never
        # start working. Name it, and do not retry it.
        if exc.code == 429:
            # 10 reruns per 10 minutes per key owner, and every Dikarya user shares
            # this one key. A wait clears it, so make it the retryable 502 the
            # worker already waits out (deferral_details) rather than a refusal.
            retry_after = (exc.headers.get("Retry-After") if exc.headers else None) or ""
            logger.warning("event=mycomap_org.rate_limited path=%s retry_after=%s",
                           path.split("?", 1)[0], retry_after.strip()[:10] or "-")
            raise OrgResultError(
                ("MycoMap.org's search limit was reached; please try again shortly."
                 if path == "submit" else
                 "MycoMap.org's GenBank lookup limit was reached."
                 if path == "genbank-curation" else
                 "MycoMap.org's rerun limit was reached; Dikarya will try again shortly."),
                502,
                retry_after=int(retry_after.strip()) if retry_after.strip().isdigit() else None,
            ) from exc
        if exc.code in (401, 403):
            if key:
                if path == "submit":
                    _remember_search_refusal()
                logger.error(
                    "event=mycomap_org.auth_refused status=%s path=%s "
                    "key_env=MYCOMAP_ORG_API_KEY key_len=%s key_sha256=%s",
                    exc.code, path.split("?", 1)[0], len(key),
                    hashlib.sha256(key.encode()).hexdigest()[:12],
                )
                message = (
                    "MycoMap.org is not accepting new BLAST searches from Dikarya. "
                    "You can use NCBI BLAST meanwhile."
                    if path == "submit" else
                    f"MycoMap.org did not accept Dikarya's access key (HTTP {exc.code})."
                )
            else:
                message = (f"MycoMap.org refused access to this BLAST result "
                           f"(HTTP {exc.code}).")
            raise OrgResultError(message, 502, retryable=False,
                                 key_refused=bool(key)) from exc
        if exc.code == 503 and _is_maintenance_page(exc):
            # Alan 11/30/26 - MycoMap.org answers its scheduled-update page
            # with a 503; say so instead of "could not complete the request".
            raise OrgResultError("MycoMap.org is down for maintenance right now.") from exc
        raise OrgResultError(
            "MycoMap.org has no matching BLAST result." if exc.code == 404
            else "MycoMap.org could not complete the BLAST request.",
            404 if exc.code == 404 else 502,
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        # URLError and TimeoutError are OSErrors. HTTPException is not: a chunked
        # body cut off midway raises IncompleteRead.
        raise OrgResultError("MycoMap.org is temporarily unavailable.") from exc
    if len(data) > limit:
        raise OrgResultError("MycoMap.org returned an oversized result.")
    return data


def _json(path, *, deadline=None):
    try:
        value = json.loads(_read(path, deadline=deadline))
    except (ValueError, UnicodeDecodeError) as exc:
        raise OrgResultError("MycoMap.org returned invalid status data.") from exc
    if not isinstance(value, dict):
        raise OrgResultError("MycoMap.org returned invalid status data.")
    return value


def _single_observation_sequence(observation_id, *, deadline=None):
    """The one sequence MycoMap.org holds for an observation-only link.

    ``/blast-results/<n>`` lists an observation's sequences; the number is the
    iNaturalist observation, else the Mushroom Observer one, so both are asked.
    One sequence is unambiguous and is used. Several are listed back for the
    user to choose from, with the link for each, rather than guessed at.
    """
    references = [f"inat:{observation_id}", f"mo:{observation_id}"]
    by_reference = observation_rows(references, deadline=deadline)
    rows, seen = [], set()
    for reference in references:
        for row in by_reference.get(reference) or []:
            sequence_id = str(row.get("id") or "").strip()
            if re.fullmatch(r"\d{1,12}", sequence_id) and sequence_id not in seen:
                seen.add(sequence_id)
                rows.append(row)
    logger.info("event=mycomap_org.observation_link observation=%s sequences=%s",
                observation_id, len(rows))
    if not rows:
        raise OrgResultError(
            f"MycoMap.org has no sequences for observation {observation_id}. Check the "
            "number, or open the sequence on MycoMap.org and paste the link of its "
            "BLAST results.", 404, retryable=False)
    if len(rows) > 1:
        listed = []
        for row in rows[:8]:
            name = _clean_text(row.get("scientificName") or row.get("name") or "", 60)
            listed.append(f"{ORG_SITE}/blast-results/{observation_id}/{row['id']}"
                          + (f" ({name})" if name else ""))
        more = f", and {len(rows) - 8} more" if len(rows) > 8 else ""
        raise OrgResultError(
            f"Observation {observation_id} has {len(rows)} sequences on MycoMap.org, so the "
            "link needs to say which one. Paste one of these: "
            + "; ".join(listed) + more + ".", 400, retryable=False)
    return str(rows[0]["id"]).strip()


def resolve_result_id(reference, *, deadline=None):
    """Resolve an org observation/sequence URL to a BLAST job ID."""
    if reference["kind"] == "mycoblast":
        return reference["result_id"]
    if reference["kind"] == "observation":
        reference["sequence_id"] = _single_observation_sequence(
            reference["observation_id"], deadline=deadline)
        reference["kind"] = "sequence"
    sequence_id = reference["sequence_id"]
    metadata = _json(f"sequence-metadata/{sequence_id}", deadline=deadline)
    observation_id = reference["observation_id"]
    linked_ids = {
        str(metadata.get("inatObservationId") or ""),
        str(metadata.get("moObservationId") or ""),
    } - {""}
    # The sequence id alone names the sequence; the observation slot is only
    # checked against a pasted-wrong-link mistake, and only when the sequence
    # has an iNat or MO observation to compare with. A sequence without one
    # (MycoPortal herbarium records and the like) carries whatever number
    # MycoMap.org's page chose: 0, or the catalogue number, as in
    # /admin/blast-results/341365/909151 for "...-MP341365-1" (2026-12-06,
    # refused here as "does not belong to the linked observation").
    known_ids = linked_ids | {str(metadata.get("observationId") or "")} - {""}
    known_ids |= set(re.findall(r"(?<![A-Za-z0-9])MP(\d{1,12})(?!\d)",
                                str(metadata.get("title") or "")))
    if linked_ids and observation_id not in known_ids:
        raise OrgResultError("That MycoMap sequence does not belong to the linked observation.", 404)
    blast_id = _row_blast_id(metadata)
    if not blast_id:
        raise OrgResultError("MycoMap has not published BLAST results for this sequence yet.", 409)
    return blast_id


def status(result_id):
    return _json(result_id)


def _search_query(query):
    """Normalize one raw/FASTA query or an individual GenBank accession.

    Match the public MycoBLAST form's bounds before creating an upstream job.
    Headers and comments are discarded locally rather than sent to MycoMap.
    """
    from app.services.fasta_utils import is_insdc_master_accession

    if not isinstance(query, str) or not query.strip():
        raise ValueError("Enter a DNA sequence or GenBank accession to search.")
    query = query.strip()
    if is_genbank_accession(query):
        if is_insdc_master_accession(query):
            raise ValueError(
                "That accession is a project record with no sequence; enter an "
                "individual sequence accession instead."
            )
        return "genbank", query.upper()
    return "sequence", normalize_search_sequence(query)


def normalize_search_sequence(query, *, label="MycoMap BLAST"):
    """Validate a whole raw/FASTA query as one sequence; never extract a run.

    Shared by MycoMap BLAST and the MycoMap project BLAST so both search
    exactly the sequence the user queued: every non-header character must be a
    nucleotide code (U reads as T), and text before the record is refused
    rather than skipped. Raises ValueError with a user-facing message.
    """
    lines = [line.strip() for line in str(query or "").splitlines() if line.strip()]
    if sum(line.startswith(">") for line in lines) > 1:
        raise ValueError(f"{label} searches one sequence at a time; paste a single FASTA record.")
    header_at = next((i for i, line in enumerate(lines) if line.startswith(">")), None)
    if header_at and any(not line.startswith(";") for line in lines[:header_at]):
        # Even DNA-looking text there would be glued onto the record's start.
        raise ValueError("Remove the text before the FASTA header ('>') and search again.")
    sequence = re.sub(r"[\s\d]", "", "".join(
        line for line in lines if not line.startswith((">", ";"))
    )).upper()
    if not sequence or not re.fullmatch(r"[ACGTURYKMSWBDHVN]+", sequence):
        raise ValueError("Enter a DNA sequence containing only nucleotide codes, or a GenBank accession.")
    sequence = sequence.replace("U", "T")
    if not any(base in sequence for base in "ACGT"):
        raise ValueError("The sequence needs at least one A, C, G or T base.")
    if len(sequence) < SEARCH_MIN_QUERY_LENGTH:
        raise ValueError(f"{label} needs at least {SEARCH_MIN_QUERY_LENGTH} sequence bases.")
    if len(sequence) > SEARCH_MAX_QUERY_LENGTH:
        raise ValueError(f"{label} accepts up to {SEARCH_MAX_QUERY_LENGTH:,} sequence bases.")
    return sequence


def _search_bounds(min_identity, max_sequences):
    """The identity cutoff and per-source hit limit a search asked for, clamped."""
    try:
        identity = float(min_identity)
    except (TypeError, ValueError):
        identity = 90.0
    if not math.isfinite(identity):
        identity = 90.0
    identity = max(50.0, min(100.0, identity))
    try:
        limit = int(max_sequences)
    except (TypeError, ValueError, OverflowError):
        limit = 50
    return identity, max(1, min(500, limit))


def _filter_search_hits(result, identity, limit, ncbi_limit=None):
    """Apply the cutoff, then the hit limit to each source separately.

    The limit is per source, as the MycoMap link import's own NCBI and local
    limits are: NCBI hits come first in ``sequences``, so one shared limit
    would have let them crowd out every local hit. ``ncbi_limit`` gives NCBI a
    limit of its own; without it both sources use ``limit``.
    """
    kept = {"ncbi": [], "local": []}
    limits = {"ncbi": limit if ncbi_limit is None else ncbi_limit, "local": limit}
    for hit in result.get("sequences", []):
        source = "ncbi" if hit.get("hit_source") == "ncbi" else "local"
        if (hit.get("identity") is not None and hit["identity"] >= identity
                and len(kept[source]) < limits[source]):
            kept[source].append(hit)
    result["sequences"] = kept["ncbi"] + kept["local"]
    result["ncbi_count"] = len(kept["ncbi"])
    result["local_count"] = len(kept["local"])
    return result


def search_from_query(query, *, min_identity=90.0, max_sequences=50,
                      time_budget=SEARCH_REQUEST_BUDGET_SECONDS, include_ncbi=True,
                      ncbi_max_sequences=None, on_progress=None, select_hits=None):
    """Search MycoMap.org (its local database and NCBI) and return import-ready hits.

    ``submit`` creates a BLAST search, not a persistent sequence record. The
    contract is the one used by MycoMap.org's public MycoBLAST page: type/input,
    limit and localOnly. The installed server key stays on this server. A
    single deadline covers submission, polling, XML and full-sequence fetches.

    The local half is required. The NCBI half is waited for up to
    SEARCH_NCBI_WAIT_SECONDS; if it is still running then, the result carries
    ``pending_sources == ["ncbi"]`` and the local hits alone.

    ``max_sequences`` limits each source; ``ncbi_max_sequences``, when given,
    is the NCBI limit instead. MycoMap.org takes one limit for the whole
    search, so it is asked for the larger and each source is trimmed here.

    ``on_progress(dict)`` is called whenever what the search is waiting for
    changes: ``local_done``, ``ncbi_running`` and ``queue_position`` (its place
    in MycoMap's queue for NCBI searches, or None when it is not queued).

    ``select_hits`` is passed to fetch_results(), to load only some of the hits.
    """
    query_type, normalized_query = _search_query(query)
    identity, limit = _search_bounds(min_identity, max_sequences)
    ncbi_limit = limit
    if ncbi_max_sequences is not None:
        ncbi_limit = _search_bounds(min_identity, ncbi_max_sequences)[1]
    submit_limit = max(limit, ncbi_limit) if include_ncbi else limit
    try:
        budget = float(time_budget)
    except (TypeError, ValueError):
        budget = 0
    if not math.isfinite(budget) or budget <= 0:
        raise ValueError("MycoMap BLAST needs a positive request time budget.")
    deadline = time.monotonic() + budget

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("MycoMap.org BLAST did not finish in time.")
        return seconds

    try:
        submitted = json.loads(_read(
            "submit", method="POST", authenticated=True, deadline=deadline,
            body={"type": query_type, "input": normalized_query,
                  "limit": rerun_max_hits(submit_limit), "localOnly": not include_ncbi},
        ))
    except (ValueError, UnicodeDecodeError) as exc:
        raise OrgResultError("MycoMap.org returned an invalid search response.") from exc
    result_id = str(submitted.get("job_id") or "") if isinstance(submitted, dict) else ""
    if not re.fullmatch(r"[1-9]\d{0,11}", result_id):
        raise OrgResultError("MycoMap.org did not return a valid BLAST search ID.")
    logger.info("event=mycomap_org.search_submitted result_id=%s query_type=%s "
                "max_hits=%s ncbi_max_hits=%s min_identity=%s ncbi=%s", result_id, query_type,
                limit, ncbi_limit, identity, include_ncbi)
    submitted_at = time.monotonic()
    # Alan 12/3/26 - Stop waiting for NCBI in time to fetch what it published.
    ncbi_wait_until = min(submitted_at + SEARCH_NCBI_WAIT_SECONDS,
                          deadline - SEARCH_FETCH_RESERVE_SECONDS)
    reported = None

    while True:
        remaining()
        record = _json(result_id, deadline=deadline)
        local = record.get("local") or {}
        if not isinstance(local, dict):
            raise OrgResultError("MycoMap.org returned invalid local BLAST status.")
        local_state = str(local.get("status") or "").lower()
        overall_state = str(record.get("status") or "").lower()
        # The overall status reads "failed" when either half failed, so with
        # NCBI alongside it is fatal only while the local half has published
        # nothing; a failed NCBI half must not cost the local hits.
        local_published = local_state not in _SEARCH_RUNNING_STATES and bool(local.get("has_results"))
        if local_state in {"failed", "failure", "error"} or (
            overall_state in {"failed", "failure", "error"}
            and not (include_ncbi and local_published)
        ):
            raise OrgResultError("MycoMap.org could not complete the local BLAST search.",
                                 retryable=False)
        local_done = False
        if local_state not in _SEARCH_RUNNING_STATES:
            if local.get("has_results"):
                local_done = True
            elif local_state in {"done", "complete", "completed"} or overall_state in {
                "done", "complete", "completed"
            }:
                raise OrgResultError("MycoMap.org finished the search without publishing BLAST results.")
        ncbi = record.get("ncbi") if isinstance(record.get("ncbi"), dict) else {}
        ncbi_running = include_ncbi and str(ncbi.get("status") or "").lower() in _SEARCH_RUNNING_STATES
        if on_progress:
            progress = {
                "local_done": local_done, "ncbi_running": ncbi_running,
                "queue_position": _queue_position(ncbi) if ncbi_running else None,
            }
            if progress != reported:
                reported = progress
                on_progress(progress)
        if local_done and (not ncbi_running or time.monotonic() >= ncbi_wait_until):
            break
        pause = min(SEARCH_POLL_INTERVAL_SECONDS, remaining())
        if local_done:
            # Waiting only on NCBI now: never sleep past its cutoff.
            pause = min(pause, max(0.0, ncbi_wait_until - time.monotonic()))
        time.sleep(pause)

    # select_hits is passed only when given, so a plain search calls as it always did.
    result = fetch_results(result_id, include_ncbi=include_ncbi, include_local=True,
                           time_budget=remaining(),
                           **({"select_hits": select_hits} if select_hits else {}))
    # No deadline check here: fetch_results() is itself bounded by that
    # budget, and when the NCBI downloads spent the last of it the local hits
    # it already loaded must come back with NCBI in failed_sources, not be
    # discarded by a TimeoutError.
    local_failed = "local" in (result.get("failed_sources") or []) or "local" in (
        result.get("pending_sources") or [])
    if local_failed or (result.get("errors") and not include_ncbi):
        raise OrgResultError("MycoMap.org could not load the completed local BLAST results.")
    _filter_search_hits(result, identity, limit, ncbi_limit)
    if "ncbi" in (result.get("pending_sources") or []):
        logger.info("event=mycomap_org.search_ncbi_pending result_id=%s waited_seconds=%.0f "
                    "queue_position=%s", result_id, time.monotonic() - submitted_at,
                    result.get("ncbi_queue_position"))
    result["result_id"] = result_id
    result["result_url"] = f"https://mycomap.org/mycoblast/{result_id}"
    return result


def ncbi_search_results(result_id, *, min_identity=90.0, max_sequences=50,
                        time_budget=SEARCH_REQUEST_BUDGET_SECONDS):
    """The NCBI half of a search whose NCBI hits were not ready with its local ones.

    Returns ``pending_sources == ["ncbi"]`` and no hits while MycoMap.org is
    still running it; otherwise the NCBI hits under the same cutoff and limit
    the search used. ``result_id`` is a MycoMap.org BLAST id, as public as a
    pasted mycomap.org/mycoblast/<id> link, so nothing is trusted from it.
    """
    result_id = str(result_id or "").strip()
    if not re.fullmatch(r"[1-9]\d{0,11}", result_id):
        raise OrgResultError("Invalid MycoMap.org BLAST search ID.", 400, retryable=False)
    identity, limit = _search_bounds(min_identity, max_sequences)
    result = fetch_results(result_id, include_ncbi=True, include_local=False,
                           time_budget=time_budget)
    _filter_search_hits(result, identity, limit)
    result["result_id"] = result_id
    result["result_url"] = f"https://mycomap.org/mycoblast/{result_id}"
    return result


def _queue_position(source_status):
    """A source's place in MycoMap's NCBI queue as a non-negative int, or None."""
    from app.services.mycomap_service import _coerce_queue_position
    return _coerce_queue_position((source_status or {}).get("queue_position"))


def rerun_pending(details):
    """Check requested rerun sources against the saved pre-rerun XML dates.

    Every source is checked on each call, and its state is recorded in
    ``details["org_source_states"]`` ("running", "done" or "failed") so a
    caller can report a local rerun that finished while NCBI is still running.
    """
    sources = list(details.get("org_wait_sources") or [])
    if not sources:
        return False
    record = status(str(details["result_id"]))
    before = details.get("org_before_dates") or {}
    states = details.setdefault("org_source_states", {})
    pending = False
    for source in sources:
        current = record.get(source) or {}
        state = current.get("status")
        if source == "ncbi":
            details["org_ncbi_queue_position"] = _queue_position(current)
        if state in {"queued", "pending", "running", "processing"}:
            states[source] = "running"
            pending = True
            continue
        if state in {"failed", "error"} or not current.get("has_results"):
            if source == "ncbi":
                states[source] = "failed"
                raise OrgResultError("MycoMap.org NCBI rerun finished without results.",
                                     retryable=False)
            if details.get("local_status") != "failed":
                details.setdefault("warnings", []).append(
                    "MycoMap.org local rerun did not finish; using any saved local results."
                )
                details["local_status"] = "failed"
            states[source] = "failed"
            continue
        old_date = before.get(source)
        if old_date and current.get("xml_date") == old_date:
            states[source] = "running"
            pending = True
            continue
        details[f"{source}_status"] = "available" if source == "ncbi" else "completed"
        states[source] = "done"
    if pending:
        return True
    details["org_wait_sources"] = []
    return False


# How long a local rerun is polled in place before the caller falls back to a
# deferred wait. Every logged local rerun has published at the first check,
# 3.3-4.2 s after the request (event=mycomap_org.local_rerun_wait).
LOCAL_RERUN_INLINE_WAIT_SECONDS = 30


def local_rerun_poll_delay(elapsed):
    """Seconds until the next check of a MycoMap.org local rerun.

    Most local reruns publish in 3-4 s, so the first check waits 3 s, then
    every second until 10 s, then every 3 s. Tune against the elapsed_seconds
    that event=mycomap_org.local_rerun_wait records.
    """
    if elapsed < 3:
        return 3 - elapsed
    return 1 if elapsed < 10 else 3


def wait_for_local_rerun(details, on_check=None):
    """Poll a requested local rerun for up to LOCAL_RERUN_INLINE_WAIT_SECONDS.

    Updates ``details`` exactly as rerun_pending() does and returns
    ``(outcome, elapsed_seconds, checks)``; outcome is "ready", "failed",
    "error" (a check raised; the deferred path reports it) or "deferred".
    An NCBI rerun alongside is left pending: it takes minutes, not seconds.
    """
    started = time.monotonic()
    checks = 0
    outcome = "deferred"
    while True:
        elapsed = time.monotonic() - started
        delay = local_rerun_poll_delay(elapsed)
        if elapsed + delay > LOCAL_RERUN_INLINE_WAIT_SECONDS:
            break
        time.sleep(delay)
        checks += 1
        try:
            still_pending = rerun_pending(details)
        except OrgResultError:
            outcome = "error"
            break
        if on_check:
            on_check(details)
        if details.get("org_source_states", {}).get("local") != "running":
            outcome = "ready" if details.get("local_status") != "failed" else "failed"
            break
        if not still_pending:
            outcome = "ready"
            break
    return outcome, time.monotonic() - started, checks


def rerun_max_hits(limit):
    """The smallest hit count MycoMap.org accepts that covers ``limit``.

    Dikarya lets a user ask for 1-500 hits; the rerun endpoint takes only
    RERUN_MAX_HITS, so round up rather than return fewer than were asked for.
    """
    try:
        wanted = int(limit)
    except (TypeError, ValueError):
        wanted = RERUN_MAX_HITS[0]
    return next((n for n in RERUN_MAX_HITS if n >= wanted), RERUN_MAX_HITS[-1])


def rerun(result_id, result_type, limit):
    if not str(result_id).isdigit() or result_type not in {"local", "ncbi"}:
        raise OrgResultError("Invalid MycoMap rerun request.", 400)
    try:
        result = json.loads(_read(
            "rerun", method="POST",
            body={"sequenceId": int(result_id), "rerunType": result_type,
                  "maxHits": rerun_max_hits(limit)},
            authenticated=True,
        ))
    except (ValueError, UnicodeDecodeError) as exc:
        raise OrgResultError("MycoMap.org returned an invalid rerun response.") from exc
    if not isinstance(result, dict):
        raise OrgResultError("MycoMap.org returned an invalid rerun response.")
    return result


def saved_hit_counts(result_id, *, time_budget=8):
    """How many hits each saved BLAST of ``result_id`` holds: {"local": n, "ncbi": n}.

    The Tree Builder prefills its refresh hit limits with these, so a refresh
    asks MycoMap.org for as many hits as the result already shows instead of a
    fixed 50/100 that could shrink it. A source with no saved XML (or one that
    cannot be read) is left out; the caller keeps its own default for it.
    """
    deadline = time.monotonic() + time_budget
    record = _json(result_id, deadline=deadline)
    counts = {}
    for source in ("local", "ncbi"):
        if not (record.get(source) or {}).get("has_results"):
            continue
        try:
            data = _read(f"{result_id}/{source}", limit=MAX_XML_BYTES, deadline=deadline)
            if b"<!ENTITY" in data.upper():
                continue
            root = ET.fromstring(data)
        except (OrgResultError, ET.ParseError):
            continue
        counts[source] = len(root.findall(".//Hit"))
    return counts


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _percent(numerator, denominator):
    return round(100 * numerator / denominator, 2) if denominator else None


def _location(metadata):
    value = metadata.get("location") or ""
    if isinstance(value, str) and value.startswith("{"):
        try:
            value = json.loads(value)
        except ValueError:
            return ""
    if isinstance(value, dict):
        from app.services.genbank_location_service import country_keeps_region
        city = str(value.get("city") or "").strip()
        country = str(value.get("country") or "").strip()
        region = str(value.get("region") or "").strip()
        # Alan 12/19/26 - MycoMap.org's GenBank curation rows name the level
        # below the country "state" ({"country": "USA", "state": "Wisconsin"}).
        # A tip label names that level only in large countries (USA, Canada
        # ...); in Poland the country is enough. A curated US or Canadian
        # "state" must be a real state or province, because it is often a
        # municipality or a park ("The Adirondack Park").
        state = str(value.get("state") or "").strip()
        if not region and state and _curated_state_usable(country, state):
            region = state
        if not country_keeps_region(country):
            region = ""
        return " ".join(part for part in (city, region, country) if part)
    return str(value).strip()


_US_COUNTRY_NAMES = frozenset({"us", "usa", "united states", "united states of america"})
_CANADA_COUNTRY_NAMES = frozenset({"ca", "can", "canada"})


def _missing_us_canada_state(row):
    """True for a US/Canadian curated location that names no state or province."""
    value = row.get("location") or ""
    if isinstance(value, str) and value.startswith("{"):
        try:
            value = json.loads(value)
        except ValueError:
            return False
    if not isinstance(value, dict):
        return False
    country = str(value.get("country") or "").casefold().strip(". ")
    if country not in _US_COUNTRY_NAMES | _CANADA_COUNTRY_NAMES:
        return False
    state = str(value.get("state") or value.get("region") or "").strip()
    return not (state and _curated_state_usable(value.get("country") or "", state))


def _curated_state_usable(country, state):
    """Whether a curated "state" may stand in a label as the region.

    US states and Canadian provinces are checked against the list; another
    large country's value is accepted when it is a short name.
    """
    from app.services.genbank_location_service import (
        _ADMIN_REGION_NAMES,
        _MAX_REGION_WORDS,
        _US_STATE_NAMES,
    )
    country = country.casefold().strip(". ")
    # "Québec" is written with and without the accent.
    state = "".join(char for char in unicodedata.normalize("NFKD", state)
                    if not unicodedata.combining(char)).casefold()
    if country in _US_COUNTRY_NAMES:
        return state in _US_STATE_NAMES
    if country in _CANADA_COUNTRY_NAMES:
        return state in _ADMIN_REGION_NAMES - _US_STATE_NAMES
    return len(state.split()) <= _MAX_REGION_WORDS


def _parse_xml(data, source):
    # BLAST XML declares an external DTD. ElementTree never loads it; reject
    # entities as an additional guard before parsing upstream content.
    if b"<!ENTITY" in data.upper():
        raise OrgResultError("MycoMap.org returned unsafe BLAST XML.")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise OrgResultError("MycoMap.org returned invalid BLAST XML.") from exc
    query_length = _number(root.findtext("BlastOutput_query-len"))
    hits = []
    for hit in root.findall(".//Hit"):
        hsps = hit.findall("./Hit_hsps/Hsp")
        if not hsps:
            continue
        hsp = max(hsps, key=lambda item: _number(item.findtext("Hsp_score")))
        subject_length = _number(hit.findtext("Hit_len"))
        aligned = _number(hsp.findtext("Hsp_align-len"))
        hit_from = _number(hsp.findtext("Hsp_hit-from"))
        hit_to = _number(hsp.findtext("Hsp_hit-to"))
        sequence = re.sub(r"[^ACGTNRYSWKMBDHV]", "", (hsp.findtext("Hsp_hseq") or "").upper())
        if not sequence:
            continue
        # Bases both records have beyond the aligned stretch: what could have
        # matched and did not (type_hit_selection.is_informative).
        query_from, query_to = sorted((_number(hsp.findtext("Hsp_query-from")),
                                       _number(hsp.findtext("Hsp_query-to"))))
        query_span = query_to - query_from + 1
        before, after = min(hit_from, hit_to) - 1, subject_length - max(hit_from, hit_to)
        if hit_from > hit_to:
            before, after = after, before
        overhang = (max(0, min(query_from - 1, before))
                    + max(0, min(query_length - query_to, after)))
        hits.append({
            "id": (hit.findtext("Hit_id") or "").strip(),
            "accession": (hit.findtext("Hit_accession") or "").strip(),
            "description": (hit.findtext("Hit_def") or "").strip(),
            "subject_length": subject_length,
            "sequence": sequence,
            "identity": _percent(_number(hsp.findtext("Hsp_identity")), aligned),
            "query_cover": _percent(abs(_number(hsp.findtext("Hsp_query-to")) - _number(hsp.findtext("Hsp_query-from"))) + 1, query_length),
            "subject_cover": _percent(abs(hit_to - hit_from) + 1, subject_length),
            "source": source,
            # The alignment itself, for comparing hits with each other (hit_thinning).
            "query_aligned": (hsp.findtext("Hsp_qseq") or "").upper(),
            "subject_aligned": (hsp.findtext("Hsp_hseq") or "").upper(),
            "query_length": query_length,
            "query_from": int(query_from),
            "query_to": int(query_to),
            "query_sequence": re.sub(
                r"[^ACGTNRYSWKMBDHV]", "", (hsp.findtext("Hsp_qseq") or "").upper()),
            "overlap_cover": _percent(query_span, query_span + overhang),
        })
    return hits


def _local_metadata(ids, *, deadline=None):
    """Fetch full local sequences and names in batches; XML remains fallback."""
    output = {}
    for offset in range(0, len(ids), 50):
        batch = ids[offset:offset + 50]
        query = ",".join(batch)
        try:
            payload = _json(f"mycomap/sequences/batch?ids={query}", deadline=deadline)
        except OrgResultError:
            logger.warning("MycoMap.org local metadata was unavailable", exc_info=True)
            continue
        for item in payload.get("sequences") or []:
            if isinstance(item, dict) and str(item.get("id") or "") in batch:
                output[str(item["id"])] = item
    return output


# Alan 12/12/26 - Formatting a stored sequence may carry and nothing else:
# whitespace, GenBank-style position numbers and alignment gaps. U is read as
# T, as the FASTA validator does. Any other character (an invalid letter, an
# embedded annotation) means the record is malformed, and deleting it would
# silently splice the bases on either side together.
_RECORD_FORMATTING_RE = re.compile(r"[\s\d\-.]+")
_RECORD_BASES_RE = re.compile(r"[ACGTNRYSWKMBDHV]+")


def _normalize_record_bases(value):
    """The bases of a MycoMap.org sequence field, or "" when it is malformed."""
    if not isinstance(value, str):
        return ""
    bases = _RECORD_FORMATTING_RE.sub("", value).upper().replace("U", "T")
    return bases if _RECORD_BASES_RE.fullmatch(bases) else ""


def fetch_sequence(sequence_id):
    """One MycoMap.org sequence, for a /sequences/<id> link: the record itself.

    Labelled exactly as the same sequence is when it arrives as a local BLAST
    hit (fetch_results), so a tree mixing the two shows one name for it.
    Raises OrgResultError when MycoMap.org cannot answer or has no such
    sequence.
    """
    payload = _json(f"mycomap/sequences/batch?ids={sequence_id}")
    item = next((row for row in payload.get("sequences") or []
                 if isinstance(row, dict) and str(row.get("id") or "") == str(sequence_id)),
                None)
    if not item:
        raise OrgResultError(f"MycoMap.org has no sequence {sequence_id}.", 404)
    raw_sequence = item.get("sequence")
    if raw_sequence is None or (isinstance(raw_sequence, str) and not raw_sequence.strip()):
        raise OrgResultError(
            f"MycoMap.org sequence {sequence_id} has no DNA sequence attached.", 404)
    sequence = _normalize_record_bases(raw_sequence)
    if not sequence:
        raise OrgResultError(
            f"MycoMap.org sequence {sequence_id} is not a readable DNA sequence "
            "(it contains characters that are not nucleotide codes).",
            422, retryable=False)
    taxon = str(item.get("scientificName") or "").strip()
    observation_token = (
        f"iNat{item['inatObservationId']}" if item.get("inatObservationId")
        else f"MO #{item['moObservationId']}" if item.get("moObservationId")
        else ""
    )
    title = re.sub(rf"\s+-\s+{re.escape(str(sequence_id))}\s*$", "",
                   str(item.get("title") or ""))
    name = re.sub(r"\s+", " ",
                  f"MycoMap#{sequence_id} {observation_token} {taxon or title}").strip()
    return {
        "name": name, "sequence": sequence, "source": "mycomap",
        "hit_source": "sequence_record", "accession": "", "taxon": taxon,
        "organism": taxon,
        "mycomap_sequence_id": str(sequence_id),
        "mycomap_record_url": f"{ORG_SITE}/sequences/{sequence_id}",
        "location": _location(item),
        "is_contaminant": any("contaminant" in str(flag).lower()
                              for flag in (item.get("flags") or [])),
    }


def _is_transient_ncbi_failure(exc):
    """True when NCBI did not answer, so the same request may work later.

    A 4xx refusal, an oversized batch or undecodable text fails the same way on
    every retry; counting those as transient would keep the delayed recheck
    retrying until it gave up and discarded every sequence that did arrive.
    """
    import requests

    if isinstance(exc, (requests.ConnectionError, requests.Timeout,
                        requests.exceptions.RetryError,
                        requests.exceptions.ChunkedEncodingError)):
        return True
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return isinstance(status, int) and (status == 429 or status >= 500)


def _ncbi_sequences(accessions, *, deadline=None):
    """Fetch complete NCBI records in batches, keyed by the requested accession.

    Returns ``(sequences, unchecked)``. ``unchecked`` holds the accessions never
    answered because their batch failed transiently or the deadline passed.
    Those are worth retrying, unlike an accession NCBI answered without a
    usable record or a batch it refused outright.
    """
    from app.services.blast_service import NCBI_EFETCH_URL, _ncbi_request

    requested = list(dict.fromkeys(
        accession.upper() for accession in accessions if is_genbank_accession(accession)
    ))
    sequences = {}
    unchecked = set()
    for offset in range(0, len(requested), NCBI_BATCH_SIZE):
        batch = requested[offset:offset + NCBI_BATCH_SIZE]
        remaining = deadline - time.monotonic() if deadline is not None else 30
        if remaining <= 0:
            unchecked.update(requested[offset:])
            break
        try:
            response = _ncbi_request(
                "POST", NCBI_EFETCH_URL, max_retries=2, deadline=deadline,
                data={"db": "nuccore", "id": ",".join(batch),
                      "rettype": "fasta", "retmode": "text"},
                timeout=(min(5, remaining), min(20, remaining)), stream=True,
            )
            try:
                response.raise_for_status()
                chunks = []
                size = 0
                for chunk in response.iter_content(chunk_size=65536):
                    size += len(chunk)
                    if size > MAX_XML_BYTES:
                        raise ValueError("NCBI FASTA batch is too large")
                    chunks.append(chunk)
                fasta = b"".join(chunks).decode("utf-8")
            finally:
                response.close()
        except Exception as exc:
            logger.warning("NCBI full sequence fetch failed for %s accessions",
                           len(batch), exc_info=True)
            if _is_transient_ncbi_failure(exc):
                unchecked.update(batch)
            continue

        returned = {}
        for header, raw_sequence in parse_fasta_records(fasta):
            token = header.split(None, 1)[0].upper() if header else ""
            for part in token.split("|"):
                if is_genbank_accession(part):
                    sequence = re.sub(r"[^ACGTNRYSWKMBDHV]", "", raw_sequence.upper())
                    if sequence:
                        returned[part] = sequence
        for accession in batch:
            # A versioned BLAST hit must match that version. Bare accessions may
            # match the version NCBI puts in the FASTA header.
            sequence = returned.get(accession)
            if sequence is None and "." not in accession:
                sequence = next((value for key, value in returned.items()
                                 if key.split(".")[0] == accession), None)
            if sequence:
                sequences[accession] = sequence
    logger.info("event=import.source_summary operation=mycomap_full_sequences source=ncbi expected=%s fetched=%s omitted=%s unchecked=%s",
                len(requested), len(sequences), len(requested) - len(sequences), len(unchecked))
    return sequences, unchecked


CURATION_BATCH_SIZE = 100
# The GenBank qualifiers that end the organism at the start of a defline, as in
# "Geoglossum sp. SA-2022a voucher AMI-SPL642 small subunit ...".
_DEFLINE_QUALIFIER = re.compile(
    r"\s(?:voucher|isolate|strain|culture|clone|specimen|haplotype|"
    r"culture-collection|cultivar|genotype|from)\s", re.I)


def curated_genbank_rows(accessions, *, deadline=None, strict=False):
    """MycoMap.org's curation row for each GenBank accession, keyed by bare accession.

    POST mycoblast/genbank-curation is public and is what MycoMap.org's own
    BLAST page labels NCBI hits with: curators rename GenBank records there
    (OM691497 "Geoglossum sp. SA-2022a" -> "Geoglossum laurisilvae";
    OP739129 "Podaxis pistillaris" -> "Podaxis inyoensis") without GenBank
    changing. Each row is ``{scientificName, location, isType, typeBasis}``;
    every answer is also handed to the type-specimen cache, so a type a curator
    designated on MycoMap.org is marked in the viewer.

    Best effort: on failure the remaining batches are skipped and the caller
    keeps the GenBank names, unless ``strict`` (the refresh backfill), which
    raises the batch's error instead. While MycoMap.org's rate-limit wait is
    running (``curation_paused_for()``) nothing is asked at all.
    """
    rows = {}
    unique = list(dict.fromkeys(str(a).strip() for a in accessions if a and str(a).strip()))
    paused = curation_paused_for() if unique else 0
    if paused:
        if strict:
            raise OrgResultError("MycoMap.org's GenBank lookup limit was reached.",
                                 502, retry_after=paused)
        logger.info("event=mycomap_org.genbank_curation_paused retry_after=%s count=%s",
                    paused, len(unique))
        return rows
    send_key = not _curation_key_refused()
    for offset in range(0, len(unique), CURATION_BATCH_SIZE):
        batch = unique[offset:offset + CURATION_BATCH_SIZE]
        try:
            try:
                payload = json.loads(_read("genbank-curation", method="POST", send_key=send_key,
                                           body={"accessions": batch}, deadline=deadline))
            except OrgResultError as exc:
                if not exc.key_refused:
                    raise
                # _read logged auth_refused with the key's fingerprint. Ask
                # again anonymously; the names matter more than the exemption.
                _remember_curation_key_refusal()
                send_key = False
                payload = json.loads(_read("genbank-curation", method="POST",
                                           body={"accessions": batch}, deadline=deadline))
        except (OrgResultError, ValueError, UnicodeDecodeError) as exc:
            retry_after = getattr(exc, "retry_after", None)
            if retry_after:
                _pause_curation(retry_after)
            if strict:
                raise
            # _read already logged a rate limit; a trace adds nothing to it.
            logger.warning("event=mycomap_org.genbank_curation_unavailable count=%s",
                           len(batch), exc_info=not retry_after)
            break
        results = payload.get("results") if isinstance(payload, dict) else None
        for key, row in (results or {}).items() if isinstance(results, dict) else ():
            if isinstance(row, dict):
                rows[str(key).upper().split(".")[0]] = row
    if rows:
        from app.services.type_specimen_service import remember_mycomap_curation
        remember_mycomap_curation(rows)
    return rows


def curated_row_name(row):
    """The name a curation row overrides GenBank's with, or ''.

    Alan 12/21/26 - Every row has a ``scientificName``, but only a row marked
    ``curated`` (``nameSource`` "curator" or "mycomap") holds a name someone
    chose. The rest (``curated: false``, ``nameSource: "genbank"``) are
    MycoMap.org's own copy of GenBank's organism, and that copy goes stale:
    MW263760 is "Cortinarius alienatus" at GenBank and still "Cortinarius sp.
    PDD 107398" there, OP141487 "Tylopilus sp. 'Keith George'" against
    "Boletaceae sp." -- 12 of 200 sampled records whose names differed. Using
    those replaced GenBank's current name with its older one. A row without
    the flag (an older MycoMap.org) is trusted as before.
    """
    if not isinstance(row, dict) or row.get("curated") is False:
        return ""
    return " ".join(str(row.get("scientificName") or "").split())


def _genbank_row_names(accessions, *, deadline=None):
    """``(curated, uncurated)`` names by bare accession.

    The second is MycoMap.org's copy of GenBank's organism, for the records no
    curator has named. It can be out of date, so it never replaces a name by
    itself; mycomap_name_service uses it to pick the records worth asking GenBank
    about.
    """
    curated, uncurated = {}, {}
    for accession, row in curated_genbank_rows(accessions, deadline=deadline).items():
        name = curated_row_name(row)
        if name:
            curated[accession] = name
        elif row.get("curated") is False and row.get("scientificName"):
            uncurated[accession] = " ".join(str(row["scientificName"]).split())
    return curated, uncurated


# The organism at the start of a GenBank label: a genus (or "uncultured X"),
# optionally sp./cf./aff./nr. and one epithet or quoted provisional name, and an
# optional infraspecific rank. Deliberately stops there, so a voucher written
# straight after the name ("Geoglossum squamulosum SAV F-11677") is not taken
# for part of it and dropped.
_LABEL_ORGANISM = re.compile(r"""
    ^(?:[Uu]ncultured\s+)?[A-Z][A-Za-z]+(?:-[a-z]+)?
    (?:
        \s+(?:sp|cf|aff|nr)\.(?:\s+(?:'[^']*'|"[^"]*"|\S+))?
      | \s+(?:'[^']*'|"[^"]*"|[a-z][a-z-]*)
    )?
    (?:\s+(?:var|subsp|f)\.\s+[a-z][a-z-]*)?
""", re.X)


def apply_curated_genbank_name(display_name, accession, curated_name):
    """Swap the GenBank organism in an NCBI hit label for MycoMap's curated name.

    A curated name is trusted even when it moves the record to another genus:
    someone who went to the trouble of curating it is probably right. Returns
    the new label, or None when the label already carries that name or does not
    visibly begin with an organism (the GenBank label is then kept).
    """
    curated = " ".join(str(curated_name or "").split())
    prefix = f"{accession} "
    if not curated or not display_name.startswith(prefix):
        return None
    body = display_name[len(prefix):]
    qualifier = _DEFLINE_QUALIFIER.search(f" {body} ")
    head = body[:max(qualifier.start() - 1, 0)] if qualifier else body
    match = _LABEL_ORGANISM.match(head)
    if not match:
        return None
    organism = match.group(0)
    if organism.casefold() == curated.casefold():
        return None
    return f"{accession} {curated}{body[len(organism):]}".strip()


REFRESH_REQUEST_TIMEOUT = 45
REFRESH_BUDGET_SECONDS = 150
REFRESH_WORKERS = 3
OBSERVATION_BATCH_SIZE = 50


def observation_rows(references, *, deadline=None):
    """Every public sequence row MycoMap.org holds for each inat:/mo: reference.

    sequences/batch?observations= is public and returns one row per sequence,
    so an observation with several sequences comes back several times. Rows
    are sorted by sequence id; every requested reference gets a (possibly
    empty) list, so a caller can tell "read, none found" from "not read".
    """
    rows = []
    for offset in range(0, len(references), OBSERVATION_BATCH_SIZE):
        query = ",".join(references[offset:offset + OBSERVATION_BATCH_SIZE])
        payload = _json(f"mycomap/sequences/batch?observations={query}", deadline=deadline)
        rows.extend(row for row in payload.get("sequences") or [] if isinstance(row, dict))
    rows.sort(key=lambda row: _number(row.get("id")))
    # A sequence linked to both an iNat and an MO observation can come back in
    # two batches; keep one copy so it is never listed twice.
    unique_rows, seen_ids = [], set()
    for row in rows:
        sequence_id = str(row.get("id") or "").strip()
        if sequence_id:
            if sequence_id in seen_ids:
                continue
            seen_ids.add(sequence_id)
        unique_rows.append(row)
    by_reference = {reference: [] for reference in references}
    for row in unique_rows:
        for prefix, key in (("inat", "inatObservationId"), ("mo", "moObservationId")):
            value = str(row.get(key) or "").strip()
            if value.isdigit() and f"{prefix}:{value}" in by_reference:
                by_reference[f"{prefix}:{value}"].append(row)
    return by_reference


def observation_records(references, *, deadline=None, rows_by_reference=None):
    """The name and location MycoMap.org holds for each inat:/mo: reference.

    The lowest sequence id wins, so a before/after pair always compares one
    row. ``rows_by_reference`` (from :func:`observation_rows`) reuses rows
    already read instead of asking MycoMap.org again.
    """
    if rows_by_reference is None:
        rows_by_reference = observation_rows(references, deadline=deadline)
    summaries = {}
    for reference in references:
        row = (rows_by_reference.get(reference) or [None])[0]
        summaries[reference] = {
            "found": row is not None,
            "scientific_name": str((row or {}).get("scientificName") or "").strip(),
            "location": _location(row) if row else "",
        }
    return summaries


def observation_sequences(reference, *, deadline=None):
    """Return the public MycoMap sequence rows attached to one observation.

    The public batch endpoint is also used by :func:`observation_records`, but
    callers resolving a tree tip need the sequence ID and bases so they can
    distinguish several reads attached to the same observation.  Keep the
    fixed-path validation in ``_read`` and accept only the two observation
    reference forms Dikarya itself emits.
    """
    reference = str(reference or "").strip().lower()
    if not re.fullmatch(r"(?:inat|mo):\d{1,12}", reference):
        raise OrgResultError("Invalid MycoMap observation reference.", 400,
                             retryable=False)
    payload = _json(f"mycomap/sequences/batch?observations={reference}",
                    deadline=deadline)
    return [
        row for row in (payload.get("sequences") or [])
        if isinstance(row, dict)
    ]


# Reasons MycoMap.org gives for leaving a sequence's name alone. "same-name" is
# the ordinary outcome and only logged; "no-access" means the key's account
# may not edit that sequence (it needs a site-wide admin, project leader,
# project assistant or lab contributor role, or membership of the sequence's
# project) -- a permission gap to report, not a failed refresh.
SEQUENCE_NAME_REASON_TEXT = {
    # reason: (one sequence, several sequences)
    "trash": ("it is in MycoMap's trash", "they are in MycoMap's trash"),
    "flagged": ("it is flagged on MycoMap", "they are flagged on MycoMap"),
    "would-regress": ("it already has a more specific name than the refreshed one",
                      "they already have more specific names than the refreshed one"),
    "no-access": ("Dikarya's MycoMap account may not edit it",
                  "Dikarya's MycoMap account may not edit them"),
}
NO_ACCESS_HELP = ("Editing needs a site-wide admin, project leader, project assistant "
                  "or lab contributor role, or membership of the sequence's project.")


def _clean_text(value, limit=200):
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()[:limit]


def _sequence_name_entries(value):
    """sequenceNames as a list of dicts, whether sent as a list or keyed by id."""
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, dict)]
    if isinstance(value, dict):
        entries = []
        for key, entry in value.items():
            if isinstance(entry, dict):
                entries.append({"id": key, **entry})
        return entries
    return []


_SESSION_SEQUENCE_NAME_KEYS = ("renamed", "skipped", "failed")


def _is_session_sequence_names(value):
    """sequenceNames in the {target, renamed, skipped, failed, note} shape.

    That is the shape a signed-in session's refresh answers with. Read as the
    older per-sequence list keyed by id, its ``target`` dict was counted as a
    renamed sequence, so every such refresh reported one rename too many.
    """
    return isinstance(value, dict) and (
        isinstance(value.get("target"), dict)
        or any(isinstance(value.get(key), list) for key in _SESSION_SEQUENCE_NAME_KEYS))


def _summarize_session_sequence_names(value):
    def entries(key):
        return [entry for entry in value.get(key) or [] if isinstance(entry, dict)]

    skipped = {}
    for entry in entries("skipped"):
        reason = _clean_text(entry.get("reason"), 40).lower() or "unspecified"
        skipped[reason] = skipped.get(reason, 0) + 1
    target = value.get("target") if isinstance(value.get("target"), dict) else {}
    return {
        "renamed": len(entries("renamed")),
        "skipped": skipped,
        "failed": [_clean_text(entry.get("id"), 20) for entry in entries("failed")],
        "note": _clean_text(value.get("note"), 300),
        "target_name": _clean_text(target.get("name")),
    }


def summarize_refresh_response(payload):
    """What a refresh with renameSequences did to the observation's sequences.

    Since 2026-11-12 MycoMap.org never renames for an API key: the refresh
    still succeeds, ``renameSequences`` is ignored, and the answer carries
    ``sequenceNamesRefused``. ``names_refused`` records its code, and
    ``needs_hand_rename`` marks an observation whose sequences a curator has
    to rename on MycoMap.org (refused, or a session answer with failures or a
    note).
    """
    payload = payload if isinstance(payload, dict) else {}
    refused = payload.get("sequenceNamesRefused")
    if isinstance(refused, dict):
        names_refused = _clean_text(refused.get("code"), 60) or "refused"
    else:
        names_refused = "refused" if refused else ""
    local_sync = payload.get("localSync") if isinstance(payload.get("localSync"), dict) else {}
    name_repair = payload.get("nameRepair") if isinstance(payload.get("nameRepair"), dict) else {}
    common = {
        "old_name": _clean_text(local_sync.get("oldName")),
        "new_name": _clean_text(local_sync.get("newName")),
        "name_repair_warning": _clean_text(name_repair.get("warning"), 300),
        "names_refused": names_refused,
    }
    sequence_names = payload.get("sequenceNames")
    if _is_session_sequence_names(sequence_names):
        summary = {**_summarize_session_sequence_names(sequence_names), **common}
    else:
        summary = {**_summarize_legacy_sequence_names(sequence_names), **common}
    if names_refused:
        # A refused answer renamed nothing, whatever else it lists.
        summary["renamed"] = 0
    summary["needs_hand_rename"] = bool(
        names_refused or summary["failed"] or summary["note"])
    return summary


def _summarize_legacy_sequence_names(value):
    renamed = 0
    skipped = {}
    for entry in _sequence_name_entries(value):
        reason = _clean_text(entry.get("reason") or entry.get("skipReason"), 40).lower()
        status = _clean_text(entry.get("status"), 40).lower()
        if not reason and (entry.get("renamed") is False
                           or status in {"skipped", "unchanged", "not-renamed"}):
            reason = status if status and status != "skipped" else "unspecified"
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
        else:
            renamed += 1
    return {"renamed": renamed, "skipped": skipped, "failed": [], "note": "",
            "target_name": ""}


def _refresh_observation(reference, deadline):
    """Refresh one observation and rename its sequences; returns the summary.

    renameSequences is what MycoMap.org's own Refresh button sends. Without it
    the refresh only names sequences that have no name yet (mycomap.com's
    behaviour since 2026-10-08), and sync-batch never renames, so a corrected
    identification never reached a sequence that already had one.
    """
    data = _read(REFRESH_PATH, method="POST",
                 body={"observation": reference, "renameSequences": True},
                 authenticated=True, deadline=deadline, timeout=REFRESH_REQUEST_TIMEOUT)
    try:
        payload = json.loads(data) if data else {}
    except (ValueError, UnicodeDecodeError):
        payload = {}
    summary = summarize_refresh_response(payload)
    logger.info(
        "event=mycomap_org.refresh_result reference=%s renamed=%s skipped=%s "
        "failed=%s names_refused=%s note=%r "
        "local_old=%r local_new=%r name_repair_warning=%r",
        reference, summary["renamed"],
        ",".join(f"{k}:{v}" for k, v in sorted(summary["skipped"].items())) or "-",
        len(summary["failed"]), summary["names_refused"] or "-", summary["note"] or "-",
        summary["old_name"] or "-", summary["new_name"] or "-",
        summary["name_repair_warning"] or "-",
    )
    return summary


def _refresh_notes(reference, summary):
    notes = []
    for reason, count in sorted(summary["skipped"].items()):
        text = SEQUENCE_NAME_REASON_TEXT.get(reason)
        if not text:
            continue
        noun = "sequence" if count == 1 else "sequences"
        note = (f"MycoMap.org did not rename {count} {noun} of {reference} "
                f"({reason}): {text[0 if count == 1 else 1]}.")
        if reason == "no-access":
            note += " " + NO_ACCESS_HELP
        notes.append(note)
    if summary["name_repair_warning"]:
        notes.append(f"MycoMap.org ({reference}): {summary['name_repair_warning']}")
    return notes


def refresh_observations(references, not_refreshed=None, rename_pending=None):
    """Refresh observations from their source and rename their sequences.

    Mirrors MycoMap.org's own Refresh button: admin/mycomap/refresh with
    renameSequences pulls each observation from iNaturalist or Mushroom
    Observer and copies the refreshed name onto its sequences -- which is
    where sequences/batch, and so every Dikarya label, reads it from.
    sync-batch follows as before; it renames nothing but is harmless. Returns
    a list of warnings; raises OrgResultError only when nothing could be
    refreshed. When ``not_refreshed`` is a list, every reference that was not
    refreshed (failed, or never attempted after a 429) is appended to it.
    When ``rename_pending`` is a dict, every refreshed reference whose
    sequences MycoMap.org did not rename (see summarize_refresh_response) is
    added to it with its summary; pass it to :func:`sequences_needing_rename`.
    Such a reference was still refreshed and is never in ``not_refreshed``.
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    paused = refresh_paused_for(REFRESH_PATH)
    if paused:
        raise OrgResultError(
            "MycoMap.org's refresh limit was reached (120 observations per 10 "
            f"minutes); try again in {_wait_phrase(paused)}.",
            429, retryable=False, retry_after=paused)

    warnings = []
    deadline = time.monotonic() + REFRESH_BUDGET_SECONDS
    refused = None
    rate_limited = None
    failed = []
    summaries = {}
    # The first call alone, so a refused key is reported once rather than by
    # every worker thread at the same moment.
    try:
        summaries[references[0]] = _refresh_observation(references[0], deadline)
    except OrgResultError as exc:
        if exc.status == 429:
            rate_limited = exc
        elif exc.key_refused:
            # Only a refused key says anything about the remaining
            # references; a 400/404 is about this observation alone.
            refused = exc
        else:
            logger.warning("event=mycomap_org.refresh_failed reference=%s",
                           references[0], exc_info=True)
            failed.append(references[0])
    if refused is None and rate_limited is None and len(references) > 1:
        stop = threading.Event()
        lock = threading.Lock()

        def attempt(reference):
            nonlocal rate_limited
            if stop.is_set():
                return reference
            try:
                summary = _refresh_observation(reference, deadline)
            except OrgResultError as exc:
                if exc.status == 429:
                    # Honour Retry-After: no further calls from this batch.
                    stop.set()
                    with lock:
                        rate_limited = rate_limited or exc
                else:
                    logger.warning("event=mycomap_org.refresh_failed reference=%s",
                                   reference, exc_info=True)
                return reference
            with lock:
                summaries[reference] = summary
            return None
        with ThreadPoolExecutor(max_workers=REFRESH_WORKERS) as pool:
            failed.extend(ref for ref in pool.map(attempt, references[1:]) if ref)
    # Everything without a summary, including references a 429 stopped before
    # they were attempted, so none of them is reported as refreshed.
    missing = [ref for ref in references if ref not in summaries]
    if not_refreshed is not None:
        not_refreshed.extend(missing)
    if refused is not None:
        warnings.append(str(refused))
    elif rate_limited is not None:
        warnings.append(f"{rate_limited} Not refreshed: " + ", ".join(missing[:10])
                        + (f" and {len(missing) - 10} others" if len(missing) > 10 else "")
                        + ".")
    elif failed:
        warnings.append("MycoMap.org could not refresh " + ", ".join(failed[:10])
                        + (" and others" if len(failed) > 10 else "")
                        + " from the source site.")
    for reference in references:
        if reference in summaries:
            warnings.extend(_refresh_notes(reference, summaries[reference]))
            if rename_pending is not None and summaries[reference]["needs_hand_rename"]:
                rename_pending[reference] = summaries[reference]

    # Nothing refreshed because the key was refused or the route is rate
    # limited: say so plainly (the route maps a 429 to 429 + Retry-After)
    # rather than sending sync-batch with the same key, which renames nothing
    # and, refused too, would replace the clear message with a generic 502.
    if not summaries and (refused is not None or rate_limited is not None):
        raise refused if refused is not None else rate_limited

    if refresh_paused_for(SYNC_PATH):
        return warnings
    try:
        for offset in range(0, len(references), SYNC_BATCH_LIMIT):
            _read(SYNC_PATH, method="POST",
                  body={"action": "sync",
                        "observations": list(references[offset:offset + SYNC_BATCH_LIMIT])},
                  authenticated=True, deadline=time.monotonic() + REFRESH_REQUEST_TIMEOUT,
                  timeout=REFRESH_REQUEST_TIMEOUT)
    except OrgResultError:
        if not summaries:
            raise
        logger.warning("event=mycomap_org.sync_failed count=%s", len(references), exc_info=True)
    return warnings


# Alan 11/17/26 - Sequences MycoMap.org did not rename, for a curator to fix by hand.
HAND_RENAME_DISPLAY_LIMIT = 50


def _comparable_name(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _observation_number(value):
    """Digits of an iNat/MO observation id ("MO12345" -> "12345"), or ""."""
    match = re.search(r"\d{1,12}", str(value or ""))
    return match.group(0) if match else ""


def admin_blast_url(row):
    """MycoMap.org's admin BLAST page for one sequence row, or "".

    A signed-in curator's Refresh on that page renames the sequence. The path
    takes the iNat number, else the MO number, else 0.
    """
    sequence_id = str(row.get("id") or "").strip()
    if not re.fullmatch(r"\d{1,12}", sequence_id):
        return ""
    observation = (_observation_number(row.get("inatObservationId"))
                   or _observation_number(row.get("moObservationId")) or "0")
    return f"{ORG_SITE}/admin/blast-results/{observation}/{sequence_id}"


def sequences_needing_rename(rename_pending, rows_by_reference=None, *, deadline=None,
                             reread=True):
    """List the sequences of each ``rename_pending`` observation still misnamed.

    ``rows_by_reference`` is the post-refresh read the caller already made
    (:func:`observation_rows`); only references missing from it are read
    again, unless ``reread`` is False (the caller's own read just failed), in
    which case they are reported as unread. A sequence is listed when its scientificName differs from the
    observation's refreshed name (``sequenceNames.target.name``, else the
    row's ``inatReportCachedName``, else localSync's new name). An
    observation that could not be read, or whose name is unknown, is still
    returned with ``listed`` False; one whose sequences all match is dropped.
    """
    if not rename_pending:
        return []
    rows_by_reference = dict(rows_by_reference or {})
    unread = [ref for ref in rename_pending if ref not in rows_by_reference]
    lookup_failed = set()
    if unread and not reread:
        lookup_failed.update(unread)
    elif unread:
        try:
            rows_by_reference.update(observation_rows(unread, deadline=deadline))
        except OrgResultError:
            logger.warning("event=mycomap_org.hand_rename_lookup_failed count=%s",
                           len(unread), exc_info=True)
            lookup_failed.update(unread)
    observations = []
    for reference, summary in rename_pending.items():
        rows = rows_by_reference.get(reference) or []
        target = summary.get("target_name") or next(
            (_clean_text(row.get("inatReportCachedName")) for row in rows
             if _clean_text(row.get("inatReportCachedName"))), "") or summary.get("new_name") or ""
        item = {
            "reference": reference,
            "target_name": target,
            "code": summary.get("names_refused") or "",
            "listed": reference not in lookup_failed and bool(target),
            "sequences": [],
        }
        if item["listed"]:
            for row in rows:
                current = _clean_text(row.get("scientificName"))
                if _comparable_name(current) == _comparable_name(target):
                    continue
                item["sequences"].append({
                    "reference": reference,
                    "sequence_id": _clean_text(row.get("id"), 20),
                    "current_name": current,
                    "target_name": target,
                    "url": admin_blast_url(row),
                })
            if not item["sequences"]:
                continue
        observations.append(item)
    return observations


def hand_rename_warning(observations):
    """The user-facing block for :func:`sequences_needing_rename`, or None."""
    if not observations:
        return None
    count = len(observations)
    refused = any(item["code"] for item in observations)
    records = f"{count} record{'' if count == 1 else 's'} {'was' if count == 1 else 'were'}"
    their = "its" if count == 1 else "their"
    if refused:
        cause = (f"but MycoMap.org did not rename {their} sequences "
                 "(API keys can't rename)")
    else:
        cause = f"but MycoMap.org did not rename all of {their} sequences"
    message = (f"{records} refreshed, {cause}. Sign in on MycoMap.org and use "
               "Refresh on each record's row to rename them:")
    sequences = [seq for item in observations for seq in item["sequences"]]
    return {
        "message": message,
        "observation_count": count,
        "sequence_count": len(sequences),
        "display_limit": HAND_RENAME_DISPLAY_LIMIT,
        "sequences": sequences,
        # Observations whose sequences could not be read or compared.
        "unlisted_references": [item["reference"] for item in observations
                                if not item["listed"]],
        "refused_references": [item["reference"] for item in observations
                               if item["code"]],
    }


def fetch_results(result_id, *, include_ncbi=True, include_local=True,
                  time_budget=None, select_hits=None):
    """Return normalized hits and source state for the shared import pipeline.

    ``select_hits(hits_by_source, deadline)`` may cut the parsed hits down before
    names and full GenBank records are fetched for them.
    """
    # Imported here: mycomap_service imports this module lazily as well.
    from app.services.mycomap_df_service import full_sequence
    from app.services.mycomap_name_service import name_placeholder
    from app.services.mycomap_service import describe_ncbi_hit

    deadline = time.monotonic() + time_budget if time_budget is not None else None
    record = _json(result_id, deadline=deadline)
    result = {"sequences": [], "ncbi_count": 0, "local_count": 0,
              "errors": [], "failed_sources": [], "pending_sources": [],
              "ncbi_queue_position": None, "metrics_by_key": {},
              # Local hits imported as their aligned region only (the stored
              # record was unusable). Deliberately not in "errors", which
              # search_from_query() treats as a failed local search.
              "local_fragment_count": 0}
    selected = {}
    if select_hits:
        for source, wanted in (("local", include_local), ("ncbi", include_ncbi)):
            if wanted and (record.get(source) or {}).get("has_results"):
                selected[source] = _parse_xml(
                    _read(f"{result_id}/{source}", limit=MAX_XML_BYTES, deadline=deadline),
                    source)
        selected = select_hits(selected, deadline)
    # Local first: its hits are what a search must return, and the NCBI half
    # (XML, full GenBank records, curation) must not spend the budget they
    # need. The output keeps NCBI hits first, as before.
    for source in ("local", "ncbi"):
        if not (include_ncbi if source == "ncbi" else include_local):
            continue
        source_status = record.get(source) or {}
        if source == "ncbi":
            result["ncbi_queue_position"] = source_status.get("queue_position")
        if source_status.get("status") in {"queued", "pending", "running", "processing"}:
            result["pending_sources"].append(source)
            continue
        if not source_status.get("has_results"):
            if source_status.get("status") in {"failed", "error"}:
                result["failed_sources"].append(source)
                result["errors"].append(f"{source} BLAST failed on MycoMap.org")
            continue
        try:
            if source in selected:
                hits = selected[source]
            else:
                data = _read(f"{result_id}/{source}", limit=MAX_XML_BYTES,
                             deadline=deadline)
                hits = _parse_xml(data, source)
        except OrgResultError as exc:
            result["failed_sources"].append(source)
            result["errors"].append(str(exc))
            continue
        if source == "local":
            metadata = _local_metadata([h["id"] for h in hits if h["id"].isdigit()],
                                       deadline=deadline)
            curated_names = {}
            curated_rows = {}
        else:
            metadata = {}
            ncbi_sequences, _unchecked = _ncbi_sequences(
                [h["accession"] for h in hits], deadline=deadline)
            # Hit_len identifies the sequence whose BLAST metrics we received.
            # A changed or incomplete NCBI record must not inherit those metrics.
            for hit in hits:
                sequence = ncbi_sequences.get(hit["accession"].upper())
                if sequence and (not hit["subject_length"] or
                                 len(sequence) == hit["subject_length"]):
                    hit["full_sequence"] = sequence
            missing = sum("full_sequence" not in hit for hit in hits)
            if missing:
                result["errors"].append(
                    f"Could not fetch full NCBI sequences for {missing} BLAST hits"
                )
                # Even one missing full record leaves an incomplete result.
                # The delayed reconciler retains available hits after its
                # bounded retries rather than declaring NCBI complete.
                result["failed_sources"].append(source)
            # Alan 12/19/26 - One curation request gives both the curated name
            # and the curated collection site (a curator can correct GenBank's
            # geo_loc_name on MycoMap.org), so the hit label carries both.
            curated_rows = curated_genbank_rows(
                [hit["accession"] for hit in hits if "full_sequence" in hit],
                deadline=deadline)
            curated_names = {
                accession: curated_row_name(row)
                for accession, row in curated_rows.items()
                if curated_row_name(row)
            }
        for hit in hits:
            item = metadata.get(hit["id"], {})
            accession = hit["accession"] if source == "ncbi" else ""
            if source == "ncbi" and "full_sequence" not in hit:
                continue
            taxon = str(item.get("scientificName") or "").strip()
            observation_token = (
                f"iNat{item['inatObservationId']}" if item.get("inatObservationId")
                else f"MO #{item['moObservationId']}" if item.get("moObservationId")
                else ""
            )
            raw_description = ""
            if accession:
                # The label the mycomap.com path gives the same accession, or
                # the tip label is the whole GenBank definition line. BLAST XML
                # joins the deflines of identical subjects with " >"; only the
                # first names this hit.
                raw_description = hit["description"].split(" >", 1)[0].strip()
                described = describe_ncbi_hit(accession, raw_description)
                taxon = taxon or described["taxon"]
                name = described["display_name"]
                curated = curated_names.get(accession.upper().split(".")[0])
                curated_label = apply_curated_genbank_name(name, accession, curated)
                if curated_label:
                    name, taxon = curated_label, curated
                curated_row = curated_rows.get(accession.upper().split(".")[0]) or {}
                species = "" if curated else curated_row.get("scientificName")
                named = name_placeholder(name, accession, species)
                if named:
                    name, taxon = named, species
                curated_location = _location(curated_row)
                # Alan 12/23/26 - A US or Canadian row whose "state" is no
                # state or province ("The Adirondack Park") is left blank, so
                # the import's GenBank fill can find the state elsewhere in
                # GenBank's own value ("..., Saranac Lake, NY, US").
                if curated_location and _missing_us_canada_state(curated_row):
                    curated_location = ""
                if curated_location and not _location(item):
                    item = {**item, "location": curated_location}
                    if curated_location.casefold() not in name.casefold():
                        name = f"{name} {curated_location}"
            else:
                # MycoMap.org identifies local hits with its own sequence ID.
                # A bare numeric ID such as ``833182`` looks exactly like a
                # GenBank accession with its letter prefix stripped, which led
                # users to conclude both that local hits were absent and that
                # GenBank labels had been damaged. Keep the upstream ID, but
                # make its namespace explicit in every exported tree label.
                # MycoMap.org titles a hit with no scientific name
                # "<sample> ric=14 - <its own id>"; with the prefix above
                # that id appeared twice ("MycoMap#461646 ... - 461646").
                description = re.sub(
                    rf"\s+-\s+{re.escape(str(hit['id']))}\s*$", "",
                    str(hit["description"] or ""),
                )
                name = (
                    f"MycoMap#{hit['id']} {observation_token} "
                    f"{taxon or description}"
                )
            name = name.strip()
            is_fragment = False
            if source == "ncbi":
                sequence = hit["full_sequence"]
            else:
                # A malformed stored sequence falls back to the BLAST
                # subject text, exactly as a missing one does.
                stored = _normalize_record_bases(item.get("sequence"))
                if not stored and hit.get("subject_length") and (
                        len(hit["sequence"] or "") < hit["subject_length"]):
                    # Alan 12/31/26 - A record of one of MycoMap's datasets
                    # (df-<file>-<version>-<row>); its API does not serve them.
                    stored = full_sequence(hit["id"], hit["description"], hit["sequence"],
                                           int(hit["subject_length"]))
                sequence = stored or hit["sequence"]
                is_fragment = bool(
                    not stored and hit.get("subject_length")
                    and len(hit["sequence"] or "") < hit["subject_length"])
                if is_fragment:
                    result["local_fragment_count"] += 1
            result["sequences"].append({
                # Popped by the import route once it has counted the
                # fragments that survived its own filtering.
                "_mycomap_local_fragment": is_fragment,
                "name": name, "sequence": sequence, "source": "mycomap",
                "hit_source": source, "accession": accession, "taxon": taxon,
                "mycomap_sequence_id": hit["id"] if source == "local" else "",
                "raw_ncbi_description": raw_description,
                "location": _location(item), "identity": hit["identity"],
                "query_cover": hit["query_cover"], "subject_cover": hit["subject_cover"],
                "is_contaminant": any("contaminant" in str(flag).lower()
                                      for flag in (item.get("flags") or [])),
                "blast_metrics_available": True,
            })
        result[f"{source}_count"] = sum(
            sequence["hit_source"] == source for sequence in result["sequences"]
        )
        logger.info("event=import.source_summary operation=mycomap_org source=%s expected=%s fetched=%s omitted=%s",
                    source, len(hits), result[f"{source}_count"],
                    max(0, len(hits) - result[f"{source}_count"]))
    if result["local_fragment_count"]:
        from app.services.log_context import log_degradation
        log_degradation(
            logger,
            "mycomap_org_local_hit_fragment",
            f"{result['local_fragment_count']} local hit(s) had no usable stored "
            "sequence and were imported as their matched region only",
            result_id=result_id, fragments=result["local_fragment_count"],
        )
    result["sequences"].sort(key=lambda sequence: sequence["hit_source"] != "ncbi")
    return result


def aux_blast_paused_for():
    """Seconds left before starting a new types/unite/trash search after a 429, or 0."""
    try:
        from app.services.ncbi_pacing import connection
        remaining = connection().ttl(TYPES_PAUSE_KEY)
        return remaining if remaining and remaining > 0 else 0
    except Exception:
        return 0


def _pause_aux_blast(seconds):
    try:
        from app.services.ncbi_pacing import connection
        connection().set(TYPES_PAUSE_KEY, "rate_limited",
                         ex=max(1, min(int(seconds), 3600)))
    except Exception:
        logger.warning("event=mycomap_org.aux_blast_pause_store_failed")


def _aux_blast_key_refused():
    try:
        from app.services.ncbi_pacing import connection
        return bool(connection().exists(TYPES_KEY_REFUSED_KEY))
    except Exception:
        return False


def _remember_aux_blast_key_refusal():
    try:
        from app.services.ncbi_pacing import connection
        connection().set(TYPES_KEY_REFUSED_KEY, "refused", ex=600)
    except Exception:
        logger.warning("event=mycomap_org.aux_blast_key_store_failed")


def _retry_after_seconds(headers, body=b"", *, default=5, minimum=1, maximum=15):
    header_val = ((headers.get("Retry-After") if headers else None) or "").strip()
    if header_val.isdigit():
        return max(minimum, min(maximum, int(header_val)))
    if body:
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            payload = None
        if isinstance(payload, dict):
            raw = payload.get("retryAfterSeconds")
            try:
                seconds = int(raw)
                return max(minimum, min(maximum, seconds))
            except (TypeError, ValueError):
                pass
    return default


def _read_aux_blast(result_id, database="types", *, deadline=None, timeout=15):
    """Fetch raw BLAST XML from ``GET /api/mycoblast/<result_id>/<database>``.

    Already-saved results answer 200 right away (even without a key). Unsaved
    results start a search when ``X-API-Key`` is sent and answer 202 with
    ``Retry-After`` until 200 arrives. Best-effort: returns ``(xml_bytes, meta)``
    on 200, or ``(None, meta)`` with a ``reason`` key on any error/timeout.
    """
    result_id = str(result_id or "").strip()
    if not re.fullmatch(r"[1-9]\d{0,11}", result_id) or database not in _AUX_BLAST_DATABASES:
        return None, {"reason": "invalid_request"}
    started = time.monotonic()
    if deadline is None:
        deadline = started + TYPES_WAIT_SECONDS

    key = (os.environ.get("MYCOMAP_ORG_API_KEY") or "").strip()
    send_key = bool(key) and not aux_blast_paused_for() and not _aux_blast_key_refused()
    url = f"{ORG_API}/{result_id}/{database}"
    retries_503 = 0

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.info("event=mycomap_org.aux_blast_timeout result_id=%s database=%s",
                        result_id, database)
            return None, {"reason": "timeout"}

        headers = {
            "Accept": "application/xml, application/json",
            "User-Agent": "Dikarya-TreeBuilder/1.0",
        }
        if send_key:
            headers["X-API-Key"] = key
        request = urllib.request.Request(url, headers=headers, method="GET")
        opener = credentialed_open if send_key else None
        req_timeout = min(timeout, remaining)

        try:
            with diagnostic_urlopen(request, timeout=req_timeout, opener=opener) as response:
                status_code = getattr(response, "status", None) or response.getcode()
                resp_headers = response.headers or {}
                if status_code == 202:
                    body = response.read(8192)
                    delay = _retry_after_seconds(resp_headers, body, default=5,
                                                 minimum=1, maximum=15)
                    left = deadline - time.monotonic()
                    if left <= 0.5:
                        logger.info(
                            "event=mycomap_org.aux_blast_pending_timeout result_id=%s database=%s",
                            result_id, database,
                        )
                        return None, {"reason": "pending_timeout"}
                    if (delay <= TYPES_USUAL_RETRY_AFTER
                            and time.monotonic() - started < TYPES_FAST_POLL_SECONDS):
                        delay = 1
                    time.sleep(min(delay, left))
                    continue

                data = response.read(MAX_XML_BYTES + 1)
                if len(data) > MAX_XML_BYTES:
                    logger.warning("event=mycomap_org.aux_blast_oversized result_id=%s database=%s",
                                   result_id, database)
                    return None, {"reason": "oversized"}
                meta = {
                    "database": _clean_text(resp_headers.get("X-MycoMap-Database"), 120),
                    "database_built_at": _clean_text(
                        resp_headers.get("X-MycoMap-Database-Built-At"), 64),
                    "searched_at": _clean_text(resp_headers.get("X-MycoMap-Searched-At"), 64),
                    "query_source": _clean_text(resp_headers.get("X-MycoMap-Query-Source"), 32),
                }
                return data, meta
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                retry_after = _retry_after_seconds(
                    exc.headers, default=60, minimum=1, maximum=3600)
                _pause_aux_blast(retry_after)
                logger.warning(
                    "event=mycomap_org.aux_blast_rate_limited result_id=%s database=%s retry_after=%s",
                    result_id, database, retry_after,
                )
                return None, {"reason": "rate_limited", "retry_after": retry_after}
            if exc.code in (401, 403):
                if send_key:
                    _remember_aux_blast_key_refusal()
                    logger.error(
                        "event=mycomap_org.auth_refused status=%s path=%s "
                        "key_env=MYCOMAP_ORG_API_KEY key_len=%s key_sha256=%s",
                        exc.code, f"{result_id}/{database}", len(key),
                        hashlib.sha256(key.encode()).hexdigest()[:12],
                    )
                    # Saved results are public without a key; try once anonymously.
                    send_key = False
                    continue
                return None, {"reason": "auth_refused"}
            if exc.code in (400, 404, 422):
                logger.info(
                    "event=mycomap_org.aux_blast_unavailable result_id=%s database=%s status=%s",
                    result_id, database, exc.code,
                )
                return None, {"reason": f"http_{exc.code}"}
            if exc.code == 503:
                if _is_maintenance_page(exc):
                    return None, {"reason": "maintenance"}
                retries_503 += 1
                delay = _retry_after_seconds(exc.headers, default=5, minimum=1, maximum=15)
                left = deadline - time.monotonic()
                if retries_503 <= 2 and left > delay:
                    time.sleep(delay)
                    continue
                logger.warning(
                    "event=mycomap_org.aux_blast_unavailable result_id=%s database=%s status=503",
                    result_id, database,
                )
                return None, {"reason": "http_503"}
            logger.warning(
                "event=mycomap_org.aux_blast_http_error result_id=%s database=%s status=%s",
                result_id, database, exc.code,
            )
            return None, {"reason": f"http_{exc.code}"}
        except (OSError, http.client.HTTPException) as exc:
            logger.warning(
                "event=mycomap_org.aux_blast_network_error result_id=%s database=%s error=%s",
                result_id, database, type(exc).__name__,
            )
            return None, {"reason": "unavailable"}


def _parse_type_hit_id(hit_id, hit_accession=""):
    """Identify an NCBI (``N_<acc>``) or MycoMap (``M_<seqId>``) Types BLAST hit."""
    for raw in (hit_id, hit_accession):
        token = str(raw or "").strip()
        if not token:
            continue
        if token.lower().startswith("lcl|"):
            token = token[4:]
        match_ncbi = re.fullmatch(r"N_([A-Za-z0-9_.]+)", token)
        if match_ncbi:
            acc = match_ncbi.group(1).upper()
            if is_genbank_accession(acc):
                return "ncbi", acc
        match_local = re.fullmatch(r"M_(\d{1,12})", token)
        if match_local:
            return "local", match_local.group(1)
    return None, ""


def _parse_type_hit_def(description):
    """Parse ``<title> |sp=<name> |type=<status>`` from a Types BLAST ``Hit_def``.

    ``type_status`` is "" when the type tag says something that is not type
    material ("reference material of X", "non-type specimen"). Only a missing or
    empty tag falls back to "type", on the strength of the database it is in.
    """
    from app.services.type_specimen_service import classify_type_material

    first_def = str(description or "").split(" >", 1)[0].strip()
    sp = ""
    type_raw = ""
    title_end = len(first_def)
    for match in _TYPE_DEF_TAG_RE.finditer(first_def):
        if match.start() < title_end:
            title_end = match.start()
        tag = match.group(1).lower()
        value = " ".join(match.group(2).split())
        if tag == "sp" and not sp:
            sp = value
        elif tag == "type" and not type_raw:
            type_raw = value
    title = first_def[:title_end].strip()
    type_status = (classify_type_material(type_raw) or "") if type_raw else "type"
    return {
        "title": title,
        "sp": sp,
        "type_raw": type_raw,
        "type_status": type_status,
    }


def _annotate_existing_type_seq(seq, type_status, type_raw):
    """Attach MycoMap Types BLAST status onto a hit already present in the import."""
    current = str(seq.get("mycomap_type_status") or "").strip().lower()
    if not current or (current == "type" and type_status and type_status != "type"):
        seq["mycomap_type_status"] = type_status
    if type_raw and not str(seq.get("mycomap_type_material") or "").strip():
        seq["mycomap_type_material"] = type_raw


def start_types_search(result_id, *, time_budget=TYPES_WAIT_SECONDS):
    """Start reading a BLAST's type hits now, for a later ``fetch_type_hits(search=...)``."""
    from app.services.parallel_calls import ParallelCall
    budget = max(0.0, float(time_budget))
    reserve = min(TYPES_RECORD_RESERVE_SECONDS, budget / 3)
    return ParallelCall(_read_aux_blast, result_id, "types",
                        deadline=time.monotonic() + budget - reserve)


def fetch_type_hits(result_id, *, existing_sequences=None,
                    min_identity=TYPES_MIN_IDENTITY, max_hits=TYPES_MAX_HITS,
                    time_budget=TYPES_WAIT_SECONDS, deadline=None,
                    search_min_identity=None, search=None):
    """Fetch matching type-specimen hits from ``GET /api/mycoblast/<id>/types``.

    Best-effort: returns an empty ``sequences`` list rather than raising when
    MycoMap.org does not have the job, is rate-limited, or times out.
    ``unfetched_count`` is how many chosen types were left out because GenBank
    did not answer for their sequences; the others are still returned.
    Hits already present in ``existing_sequences`` are skipped (not counted
    toward ``max_hits``) and annotated with their type status; so is a record of
    the same specimen under another accession. Which of the rest are added is
    decided in ``type_hit_selection``: types about as close as the tree's own
    hits, one record per specimen, none that match over 5.8S alone.
    ``search_min_identity`` is the user's own Min Identity, when the search had
    one; it matters only when there are too few ordinary hits to go by.
    ``search`` is a ``start_types_search()`` already under way for this BLAST.
    """
    from app.services import type_hit_selection as selection
    from app.services import type_specimen_service as type_specimens
    from app.services.mycomap_name_service import name_placeholder
    from app.services.mycomap_service import describe_ncbi_hit
    from app.services.sequence_dedup_service import record_accession

    empty = {
        "sequences": [], "types_count": 0, "annotated_existing": 0,
        "database": "", "searched_at": "", "reason": "", "unfetched_count": 0,
    }
    result_id = str(result_id or "").strip()
    if not re.fullmatch(r"[1-9]\d{0,11}", result_id):
        return empty
    try:
        min_id = float(min_identity)
        if not math.isfinite(min_id):
            min_id = TYPES_MIN_IDENTITY
    except (TypeError, ValueError):
        min_id = TYPES_MIN_IDENTITY
    try:
        limit = max(1, min(100, int(max_hits)))
    except (TypeError, ValueError):
        limit = TYPES_MAX_HITS

    now = time.monotonic()
    if time_budget is not None:
        budget_deadline = now + max(0.0, float(time_budget))
        effective_deadline = (min(deadline, budget_deadline)
                              if deadline is not None else budget_deadline)
    else:
        effective_deadline = deadline if deadline is not None else now + TYPES_WAIT_SECONDS

    reserve = min(TYPES_RECORD_RESERVE_SECONDS, max(0.0, effective_deadline - now) / 3)
    if search is None:
        xml_bytes, meta = _read_aux_blast(result_id, "types", deadline=effective_deadline - reserve)
    else:
        try:
            xml_bytes, meta = search.result(max(0.0, effective_deadline - reserve - now))
        except TimeoutError:
            xml_bytes, meta = None, {"reason": "timeout"}
    if not xml_bytes:
        return {**empty, "reason": meta.get("reason") or "unavailable"}
    try:
        hits = _parse_xml(xml_bytes, "types")
    except OrgResultError as exc:
        logger.warning("event=mycomap_org.types_xml_invalid result_id=%s error=%s",
                       result_id, exc)
        return {**empty, "reason": "invalid_xml"}

    existing_ncbi = {}
    existing_local = {}
    for seq in existing_sequences or []:
        if not isinstance(seq, dict):
            continue
        acc = (str(seq.get("accession") or "").strip().upper()
               or record_accession(seq.get("name") or "", seq))
        if acc:
            existing_ncbi.setdefault(acc.split(".", 1)[0], []).append(seq)
        # Never the number in a "MycoMap#<n>" label: on a MycoMap.com hit that is
        # MycoMap.com's own record id, a different series.
        mm_id = str(seq.get("mycomap_sequence_id") or "").strip()
        if mm_id.isdigit():
            existing_local.setdefault(mm_id, []).append(seq)

    indexes = (type_specimens.genbank_index(), type_specimens.mycomap_index(),
               type_specimens.curation_index())

    def known_type(accession):
        return type_specimens.lookup(accession, *indexes) or {}

    # What each ordinary record says about its specimen, for the repeats below.
    existing_info = []
    for acc, records in existing_ncbi.items():
        info = known_type(acc)
        for seq in records:
            existing_info.append((seq, acc, info, seq.get("voucher") or info.get("voucher")))
    for seq in existing_sequences or []:
        if isinstance(seq, dict) and seq.get("voucher") and not any(
                seq is item[0] for item in existing_info):
            existing_info.append((seq, "", {}, seq["voucher"]))
    tree_has_type = any(info for _seq, _acc, info, _voucher in existing_info)

    candidates = []
    seen_keys = set()
    annotated_existing = 0
    uninformative = 0
    span_58s = selection.query_58s_span(hits)

    for hit in hits:
        kind, item_id = _parse_type_hit_id(hit.get("id"), hit.get("accession"))
        if not kind:
            continue
        def_info = _parse_type_hit_def(hit.get("description"))
        canonical = item_id.split(".", 1)[0] if kind == "ncbi" else item_id
        dedup_key = (kind, canonical)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        if not def_info["type_status"]:
            # Neither added nor marked: see _parse_type_hit_def().
            logger.info("event=mycomap_org.types_hit_not_type result_id=%s record=%s text=%r",
                        result_id, item_id, def_info["type_raw"][:200])
            continue

        already_here = (existing_ncbi if kind == "ncbi" else existing_local).get(canonical)
        if already_here:
            for existing in already_here:
                _annotate_existing_type_seq(
                    existing, def_info["type_status"], def_info["type_raw"])
            annotated_existing += 1
            continue

        voucher = known_type(canonical).get("voucher") if kind == "ncbi" else ""
        # The same specimen under another accession: keep the record the tree
        # has and mark it. An identical sequence is not enough -- other
        # collections of a species often match its type exactly -- so the
        # voucher has to agree as well.
        twins = [
            (seq, acc, info) for seq, acc, info, other in existing_info
            if voucher and selection.same_voucher(voucher, other)
            and selection.sequences_agree(hit["sequence"], str(seq.get("sequence") or ""))
        ]
        if twins:
            for seq, acc, info in twins:
                if not info:
                    _annotate_existing_type_seq(
                        seq, def_info["type_status"],
                        f"{def_info['type_raw'] or 'type'} (same specimen as {item_id}, "
                        f"voucher {voucher})")
                    logger.info(
                        "event=mycomap_org.type_marked_by_voucher result_id=%s "
                        "record=%s type=%s voucher=%r", result_id,
                        acc or seq.get("name"), item_id, voucher)
            annotated_existing += 1
            continue

        identity = hit.get("identity")
        if identity is None or identity < min_id:
            continue
        if not selection.is_informative(hit, span_58s):
            uninformative += 1
            continue
        candidates.append({
            "kind": kind,
            "item_id": item_id,
            "hit": hit,
            "def_info": def_info,
            "voucher": voucher or "",
        })

    eligible = len(candidates)
    candidates = selection.drop_repeated_types(candidates)
    repeated = eligible - len(candidates)
    reference = selection.reference_identity(existing_sequences)
    distinct = len(candidates)
    if reference is None and search_min_identity is not None:
        min_id = max(min_id, float(search_min_identity) - selection.WIDENED_MARGIN)
    candidates, limit, rule = selection.choose_by_identity(
        candidates, reference, min_identity=min_id, limit=limit,
        tree_has_type=tree_has_type or annotated_existing > 0)
    logger.info(
        "event=mycomap_org.types_selected result_id=%s rule=%s reference_identity=%s "
        "its_58s=%s uninformative=%s repeated=%s distinct=%s wanted=%s",
        result_id, rule, reference, span_58s, uninformative, repeated, distinct,
        min(limit, len(candidates)))

    if not candidates:
        logger.info(
            "event=mycomap_org.types_blast_fetched result_id=%s raw_hits=%s "
            "added=0 annotated_existing=%s database=%r",
            result_id, len(hits), annotated_existing, meta.get("database") or "-",
        )
        return {
            "sequences": [],
            "types_count": 0,
            "annotated_existing": annotated_existing,
            "database": meta.get("database") or "",
            "searched_at": meta.get("searched_at") or "",
            "reason": "",
            "unfetched_count": 0,
        }

    local_ids = [c["item_id"] for c in candidates if c["kind"] == "local"]
    ncbi_accs = [c["item_id"] for c in candidates if c["kind"] == "ncbi"]
    local_meta = _local_metadata(local_ids, deadline=effective_deadline) if local_ids else {}
    ncbi_seqs = {}
    unchecked = set()
    curated_rows = {}
    curated_names = {}
    if ncbi_accs:
        ncbi_seqs, unchecked = _ncbi_sequences(ncbi_accs, deadline=effective_deadline)
        fetched_accs = [acc for acc in ncbi_accs if acc in ncbi_seqs]
        if fetched_accs:
            curated_rows = curated_genbank_rows(fetched_accs, deadline=effective_deadline)
            curated_names = {
                acc: curated_row_name(row)
                for acc, row in curated_rows.items()
                if curated_row_name(row)
            }

    built = []
    unfetched = 0
    for candidate in candidates:
        if len(built) >= limit:
            break
        kind = candidate["kind"]
        item_id = candidate["item_id"]
        hit = candidate["hit"]
        def_info = candidate["def_info"]

        if kind == "ncbi":
            full_seq = ncbi_seqs.get(item_id)
            if not full_seq:
                unfetched += item_id in unchecked
                continue
            subject_len = hit.get("subject_length") or 0
            # Guard against importing a whole-genome contig when the Types DB
            # entry is an extracted barcode region from a long GenBank record.
            max_expected = max(subject_len * 2, 5000) if subject_len else 20_000
            sequence = hit["sequence"] if len(full_seq) > max_expected else full_seq
            raw_title = def_info["title"]
            described = describe_ncbi_hit(item_id, raw_title)
            taxon = described["taxon"] or def_info["sp"]
            name = described["display_name"]
            if name == item_id and taxon:
                name = f"{item_id} {taxon}"
            bare = item_id.split(".", 1)[0]
            curated = curated_names.get(bare)
            curated_label = apply_curated_genbank_name(name, item_id, curated)
            if curated_label:
                name, taxon = curated_label, curated
            named = None if curated else name_placeholder(name, item_id, def_info["sp"])
            if named:
                name, taxon = named, def_info["sp"]
            curated_location = _location(curated_rows.get(bare) or {})
            if curated_location and curated_location.casefold() not in name.casefold():
                name = f"{name} {curated_location}"
            built.append({
                "name": name.strip(),
                "sequence": sequence,
                "source": "mycomap",
                "hit_source": "types_ncbi",
                "accession": item_id,
                "taxon": taxon,
                "organism": taxon,
                "mycomap_sequence_id": "",
                "raw_ncbi_description": raw_title,
                "location": curated_location,
                "identity": hit["identity"],
                "query_cover": hit["query_cover"],
                "subject_cover": hit["subject_cover"],
                "is_contaminant": False,
                "blast_metrics_available": True,
                "mycomap_type_status": def_info["type_status"],
                "mycomap_type_material": def_info["type_raw"],
            })
        else:
            item = local_meta.get(item_id, {})
            if any("contaminant" in str(flag).lower() for flag in (item.get("flags") or [])):
                continue
            taxon = str(item.get("scientificName") or def_info["sp"] or "").strip()
            observation_token = (
                f"iNat{item['inatObservationId']}" if item.get("inatObservationId")
                else f"MO #{item['moObservationId']}" if item.get("moObservationId")
                else ""
            )
            clean_title = re.sub(
                rf"\s+-\s+{re.escape(item_id)}\s*$", "",
                def_info["title"] or str(item.get("title") or ""),
            )
            name = re.sub(
                r"\s+", " ",
                f"MycoMap#{item_id} {observation_token} {taxon or clean_title}",
            ).strip()
            stored = _normalize_record_bases(item.get("sequence"))
            sequence = stored or hit["sequence"]
            if not sequence:
                continue
            built.append({
                "name": name,
                "sequence": sequence,
                "source": "mycomap",
                "hit_source": "types_local",
                "accession": "",
                "taxon": taxon,
                "organism": taxon,
                "mycomap_sequence_id": item_id,
                "raw_ncbi_description": "",
                "location": _location(item),
                "identity": hit["identity"],
                "query_cover": hit["query_cover"],
                "subject_cover": hit["subject_cover"],
                "is_contaminant": False,
                "blast_metrics_available": True,
                "mycomap_type_status": def_info["type_status"],
                "mycomap_type_material": def_info["type_raw"],
            })

    # The spare candidates cover for some of these; only a place left empty is missing.
    unfetched = min(unfetched, max(0, limit - len(built)))
    logger.info(
        "event=mycomap_org.types_blast_fetched result_id=%s raw_hits=%s "
        "added=%s annotated_existing=%s unfetched=%s database=%r",
        result_id, len(hits), len(built), annotated_existing, unfetched,
        meta.get("database") or "-",
    )
    return {
        "sequences": built,
        "types_count": len(built),
        "annotated_existing": annotated_existing,
        "database": meta.get("database") or "",
        "searched_at": meta.get("searched_at") or "",
        "reason": "",
        "unfetched_count": unfetched,
    }
