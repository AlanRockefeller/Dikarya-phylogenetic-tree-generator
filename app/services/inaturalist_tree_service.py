"""iNaturalist → Dikarya tree integration.

Takes a single iNaturalist observation, reads its "Mycomap BLAST Results"
field, imports those sequences via the existing MycoMap pipeline, queues a
one-click Dikarya tree job, and (later, in the worker) writes the public
tree URL back to the observation's "Phylogenetic Tree" field.

All iNaturalist writes use the site-wide authorized account configured via
the OAuth flow in app/services/inaturalist_oauth_service.py. They do NOT use
the logged-in Dikarya user's iNaturalist account.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from app.services.api_diagnostics import diagnostic_urlopen, record_api_failure
import urllib.error
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

from flask import current_app
from app.config import Config
from app.services.log_context import background_job_context
from app.services.job_id_service import generate_job_id

logger = logging.getLogger(__name__)

INAT_API_BASE = "https://api.inaturalist.org/v1"
USER_AGENT = "Dikarya Phylogenetic Tree Builder 1.0 - For questions contact Alan Rockefeller"
REQUEST_TIMEOUT = 30
MAX_RAW_INPUT_LEN = 300
MAX_PER_PAGE = 200
RATE_LIMIT_DELAY = 1.0

# Transient statuses worth retrying: 429 is iNat's rate limiter, the 5xx set is
# their infrastructure having a moment. Anything else (404, 422, auth) is a real
# answer and retrying it just wastes the user's time.
RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_HTTP_ATTEMPTS = 4
RETRY_BACKOFF_BASE = 2.0
RETRY_BACKOFF_CAP = 30.0

# --- Request pacing --------------------------------------------------------
#
# iNaturalist asks for at most one request per second. Honouring that with a
# process-local counter is not enough here: Dikarya runs four Gunicorn workers
# (eight threads each) plus a separate RQ worker process, so "one per second"
# per process is up to nine per second at the API. The reservation therefore
# lives in Redis, which every process already shares.
#
# The reservation is a single atomic script that hands each caller the earliest
# instant it may *start* a request and advances the shared cursor by one
# interval. The caller then sleeps on its own -- no lock is held across the
# upstream call, so a slow iNaturalist response cannot stall every other
# process behind it.
_PACING_KEY = "dikarya:inat:next-request-slot-ms"
# Reserving further ahead than this means many callers are queued behind each
# other. Interactive requests are rejected at that point instead of sleeping
# for an unreasonable time. Background workers have no cap and wait for the
# slot they reserved.
MAX_PACING_WAIT_SECONDS = 30.0
# Alan 9/23/26 - A bulk run held the shared cursor at its one-per-second
# ceiling for hours -- ~1,700 preparation passes an hour -- which is well past
# iNaturalist's daily guidance and left nothing for interactive users, who got
# the 429s. A request from a phylo_bulk job now reserves a slot on a second,
# slower cursor first and only then an ordinary one, so bulk work can use at
# most half of the shared budget and never delays a live request by more
# than its own share.
_BULK_PACING_KEY = "dikarya:inat:bulk-next-request-slot-ms"
BULK_RATE_LIMIT_DELAY = 2.0
_PACING_SCRIPT = """
local slot = tonumber(redis.call('GET', KEYS[1]) or '0')
local now = tonumber(ARGV[1])
local interval = tonumber(ARGV[2])
if slot < now then slot = now end
local wait = slot - now
local max_wait = tonumber(ARGV[3])
if max_wait >= 0 and wait > max_wait then
  return {-1, wait}
end
local next_slot = slot + interval
-- Keep the cursor alive beyond every reservation it represents. A fixed TTL
-- can expire while a deep queue still has future slots outstanding.
local ttl = math.max(interval * 2, next_slot - now + interval)
redis.call('SET', KEYS[1], next_slot, 'PX', ttl)
return {slot, ttl}
"""

_pacing_lock = threading.Lock()
_pacing_client = None
# Fallback cursor used only while Redis is unreachable. Monotonic seconds.
_local_next_slot = 0.0


def _pacing_redis():
    """Lazily create (and reuse) the Redis client used for request pacing."""
    global _pacing_client
    if _pacing_client is None:
        import redis
        _pacing_client = redis.from_url(Config.REDIS_URL)
    return _pacing_client


def _reserve_slot_local(interval: float,
                        max_wait: Optional[float] = None) -> float:
    """Process-local fallback reservation. Returns seconds to wait.

    Mirrors the Redis Lua path exactly: the prospective wait is checked against
    ``max_wait`` *before* the cursor is committed, so a rejected caller does not
    consume a slot. Advancing first and rejecting afterwards pushed the cursor
    further into the future on every refusal, which made each subsequent
    interactive request wait longer than the last for requests that were never
    actually sent.

    Raises InatTreeError when the wait exceeds ``max_wait``.
    """
    global _local_next_slot
    with _pacing_lock:
        now = time.monotonic()
        slot = max(_local_next_slot, now)
        wait = max(0.0, slot - now)
        if max_wait is not None and wait > max_wait:
            raise InatTreeError(
                "iNaturalist requests are busy right now. Please try again shortly.",
                status=503,
                details={"retry_after_seconds": max(1, int(wait))},
            )
        _local_next_slot = slot + interval
        return wait


def _reserve_inat_slot(interval: float = RATE_LIMIT_DELAY,
                       max_wait: Optional[float] = None,
                       key: Optional[str] = None) -> float:
    """Reserve the next iNaturalist request slot. Returns seconds to wait.

    Falls back to per-process pacing if Redis is unavailable. That is a
    deliberate choice: a brief Redis problem should slow iNaturalist imports
    down to a still-polite rate, not make them impossible. iNat's own 429
    handling in _http_request remains the backstop.
    """
    key = key or _PACING_KEY
    interval_ms = max(1, int(interval * 1000))
    try:
        now_ms = int(time.time() * 1000)
        max_wait_ms = -1 if max_wait is None else max(0, int(max_wait * 1000))
        result = _pacing_redis().eval(
            _PACING_SCRIPT, 1, key, now_ms, interval_ms, max_wait_ms,
        )
        slot_ms = result[0]
        if int(slot_ms) < 0:
            queued_wait = float(result[1]) / 1000.0
            raise InatTreeError(
                "iNaturalist requests are busy right now. Please try again shortly.",
                status=503,
                details={"retry_after_seconds": max(1, int(queued_wait))},
            )
        wait = max(0.0, (float(slot_ms) - now_ms) / 1000.0)
    except InatTreeError:
        raise
    except Exception as exc:
        from app.services.log_context import log_degradation_rate_limited
        log_degradation_rate_limited(
            logger, "inat_pacing_redis_unavailable",
            "iNaturalist request pacing fell back to per-process timing",
            exception=type(exc).__name__,
        )
        # The local fallback models only the shared cursor. Without Redis a
        # bulk slot cannot be coordinated across processes, so that layer is
        # skipped and the ordinary per-process pacing still applies.
        wait = _reserve_slot_local(interval, max_wait) if key == _PACING_KEY else 0.0
    return wait


def _in_bulk_job() -> bool:
    """True when running inside an RQ job taken from one of the slow queues."""
    from app.workers.queue import SLOW_QUEUES
    try:
        from rq import get_current_job
        job = get_current_job()
    except Exception:
        return False
    return bool(job and getattr(job, "origin", None) in SLOW_QUEUES)


# Alan 9/23/26 - Once iNaturalist starts refusing us, pacing alone does not
# get us out: after a heavy bulk run it kept refusing most requests even at
# two passes a minute, and each refused request was retried four more times,
# so the retries themselves were most of our traffic. A request still refused
# after all its retries now starts a shared cooldown. Bulk jobs make no iNat
# request at all until it ends, and outside one retry only once, leaving the
# waiting to RQ. High-priority and interactive requests ignore the cooldown
# and keep the full retry schedule: a person is waiting, and there are few.
_COOLDOWN_KEY = "dikarya:inat:cooldown-until-ms"
INAT_COOLDOWN_SECONDS = 10 * 60
BULK_MAX_HTTP_ATTEMPTS = 1


def inat_cooldown_remaining() -> float:
    """Seconds left in the shared iNaturalist cooldown; 0 when none (or no Redis)."""
    try:
        raw = _pacing_redis().get(_COOLDOWN_KEY)
    except Exception as exc:
        logger.info("iNat cooldown read failed: %s", exc)
        return 0.0
    if raw is None:
        return 0.0
    return max(0.0, (int(raw) - time.time() * 1000) / 1000.0)


def _start_inat_cooldown() -> None:
    """Start (or extend) the shared cooldown after an exhausted 429."""
    until_ms = int((time.time() + INAT_COOLDOWN_SECONDS) * 1000)
    try:
        _pacing_redis().set(_COOLDOWN_KEY, until_ms, px=INAT_COOLDOWN_SECONDS * 1000)
    except Exception as exc:
        logger.info("iNat cooldown write failed: %s", exc)
        return
    logger.warning(
        "event=inat.cooldown_started iNaturalist kept refusing requests; bulk "
        "jobs will not contact it for %ss", INAT_COOLDOWN_SECONDS,
    )


def _pace_inat_request(max_wait: Optional[float] = None) -> None:
    """Block until this process may start its next iNaturalist request.

    ``max_wait`` lowers the ceiling for one call. A deadline-bounded caller
    passes its remaining time, so waiting for a slot can never by itself spend
    more than the caller has left.
    """
    from flask import has_request_context

    ceiling = MAX_PACING_WAIT_SECONDS if has_request_context() else None
    if max_wait is not None:
        ceiling = max_wait if ceiling is None else min(ceiling, max_wait)
    if _in_bulk_job():
        bulk_wait = _reserve_inat_slot(
            BULK_RATE_LIMIT_DELAY, max_wait=ceiling, key=_BULK_PACING_KEY
        )
        if bulk_wait > 0:
            time.sleep(bulk_wait)
    wait = _reserve_inat_slot(max_wait=ceiling)
    if wait > 0:
        time.sleep(wait)

MYCOMAP_BLAST_FIELD_NAME = "Mycomap BLAST Results"
PHYLOGENETIC_TREE_FIELD_NAME = "Phylogenetic Tree"
PHYLOGENETIC_TREE_FIELD_DESC = (
    "Link to a Dikarya phylogenetic tree built from this observation's "
    "Mycomap BLAST Results."
)

OBS_URL_RE = re.compile(
    r"^https?://(?:www\.)?inaturalist\.org/observations/(\d+)(?:[/?#].*)?$",
    re.IGNORECASE,
)
PLAIN_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_. -]{0,198}[A-Za-z0-9]$")

# Segments that follow /observations/ but name a tool page rather than a user.
# Anything else there is a login, which is how iNaturalist writes a user's
# observation list.
OBSERVATIONS_SUBPAGES = {"identify", "upload", "export", "new", "search"}

# Alan 12/14/26 - An /observations?project_id=...&nelat=... URL (the project
# narrowed to a map area) was queued as the whole statewide project: only the
# project survived parsing. These search filters now travel with the scope. It
# is an explicit allowlist, each value checked for its shape, so nothing else a
# pasted URL carries ever reaches the iNaturalist query.
_INAT_COORD_RE = re.compile(r"^-?\d{1,3}(?:\.\d{1,20})?$", re.ASCII)
_INAT_ID_LIST_RE = re.compile(r"^\d{1,10}(?:,\d{1,10}){0,19}$", re.ASCII)
_INAT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$", re.ASCII)
_INAT_RADIUS_RE = re.compile(r"^\d{1,5}(?:\.\d{1,6})?$", re.ASCII)
_INAT_QUALITY_GRADES = {"research", "needs_id", "casual"}


def _inat_coord(limit: float):
    def check(value: str) -> bool:
        return bool(_INAT_COORD_RE.match(value)) and abs(float(value)) <= limit
    return check


def _inat_int_list(low: int, high: int, max_digits: int):
    def check(value: str) -> bool:
        parts = value.split(",")
        return len(parts) <= 12 and all(
            # isascii: str.isdigit() also accepts characters such as a
            # superscript two, which int() then refuses with ValueError.
            part.isascii() and part.isdigit() and len(part) <= max_digits
            and low <= int(part) <= high
            for part in parts
        )
    return check


def _inat_date(value: str) -> bool:
    if not _INAT_DATE_RE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


# name -> (value check, short label used to describe the filtered scope)
OBSERVATION_SEARCH_FILTERS = {
    "nelat": (_inat_coord(90), "map area"),
    "nelng": (_inat_coord(180), "map area"),
    "swlat": (_inat_coord(90), "map area"),
    "swlng": (_inat_coord(180), "map area"),
    "lat": (_inat_coord(90), "map circle"),
    "lng": (_inat_coord(180), "map circle"),
    "radius": (lambda v: bool(_INAT_RADIUS_RE.match(v)) and float(v) > 0, "map circle"),
    "place_id": (lambda v: bool(_INAT_ID_LIST_RE.match(v)), "place"),
    "taxon_id": (lambda v: bool(_INAT_ID_LIST_RE.match(v)), "taxon"),
    "d1": (_inat_date, "date"),
    "d2": (_inat_date, "date"),
    "month": (_inat_int_list(1, 12, 2), "month"),
    "year": (_inat_int_list(1700, 2200, 4), "year"),
    "quality_grade": (
        lambda v: len(v) <= 40 and set(v.split(",")) <= _INAT_QUALITY_GRADES,
        "quality grade",
    ),
    "verifiable": (lambda v: v in {"true", "false"}, "verifiable"),
    "captive": (lambda v: v in {"true", "false"}, "captive"),
}
# Values iNaturalist's own filter UI writes to mean "no filter".
_NO_FILTER_VALUES = {"", "any"}
# Query parameters that change how iNaturalist's page looks, not which
# observations it shows. Dropped without comment.
_OBSERVATION_VIEW_PARAMS = {
    "subview", "view", "page", "per_page", "order", "order_by", "locale",
    "preferred_place_id", "utf8", "ttl", "layout",
}


def _observation_search_filters(query_params: Dict[str, List[str]],
                                scope_key: str) -> Tuple[Dict[str, str], List[str]]:
    """Return (filters to forward, names of filters that were not forwarded).

    ``scope_key`` (project_id / user_id) is the scope itself, not a filter.
    A recognised filter with a malformed value is refused rather than dropped:
    dropping it would silently search more than the user asked for.
    """
    filters: Dict[str, str] = {}
    ignored: List[str] = []
    for name, values in query_params.items():
        key = str(name).strip()
        if key == scope_key or key in _OBSERVATION_VIEW_PARAMS:
            continue
        distinct = list(dict.fromkeys(
            str(v).strip() for v in (values or [])
            if str(v).strip().lower() not in _NO_FILTER_VALUES
        ))
        spec = OBSERVATION_SEARCH_FILTERS.get(key)
        if len(distinct) > 1 and spec is not None:
            # ?place_id=14&place_id=15: keeping either one would search
            # something other than what the user may have seen.
            raise InatTreeError(
                f"The iNaturalist URL gives the {key} filter more than one value. "
                "Copy the URL again from iNaturalist's address bar.",
                failure_code="inat_tree_url_filter_invalid",
            )
        value = distinct[0] if distinct else ""
        if not value:
            continue
        if spec is None:
            if len(ignored) < 10:
                ignored.append(re.sub(r"[^A-Za-z0-9_:\[\] -]", "", key)[:40])
            continue
        check, _label = spec
        if len(value) > 200 or not check(value):
            raise InatTreeError(
                f"The iNaturalist URL's {key} filter ({value[:40]!r}) is not "
                "a value One-Click Tree understands. Copy the URL again from "
                "iNaturalist's address bar.",
                failure_code="inat_tree_url_filter_invalid",
            )
        filters[key] = value
    bbox = [k for k in ("nelat", "nelng", "swlat", "swlng") if k in filters]
    if bbox and len(bbox) != 4:
        raise InatTreeError(
            "The iNaturalist URL has only part of a map area (it needs nelat, "
            "nelng, swlat and swlng). Copy the URL again from iNaturalist's "
            "address bar.",
            failure_code="inat_tree_url_filter_invalid",
        )
    if ("lat" in filters) != ("lng" in filters) or (
            "radius" in filters and "lat" not in filters):
        raise InatTreeError(
            "The iNaturalist URL has only part of a map circle (it needs lat "
            "and lng). Copy the URL again from iNaturalist's address bar.",
            failure_code="inat_tree_url_filter_invalid",
        )
    return filters, [name for name in ignored if name]


def _describe_observation_filters(filters: Dict[str, str]) -> str:
    labels: List[str] = []
    for key in filters:
        spec = OBSERVATION_SEARCH_FILTERS.get(key)
        if spec and spec[1] not in labels:
            labels.append(spec[1])
    if not labels:
        return ""
    return f"{', '.join(labels)} filter{'s' if len(labels) > 1 else ''}"

# iNaturalist observation fields occasionally contain several MycoMap searches
# for different barcode loci. URL slugs and MycoMap page titles usually name
# LSU/SSU explicitly, while older ITS searches often have only a specimen name.
# Treat an unlabelled result as the ordinary ITS default; this keeps the common
# one-link path untouched and avoids turning every tree build into extra MycoMap
# page requests.
_MYCOMAP_RESULT_URL_RE = re.compile(
    r"https?://.*?(?=(?:https?://)|[\s<>\"']|$)", re.IGNORECASE
)
_MYCOMAP_ITS_LOCUS_RE = re.compile(
    r"(?<![a-z0-9])(?:nr[-_ ]?)?its(?:1|2)?(?:f|r)?(?![a-z0-9])"
    r"|internal[-_ ]+transcribed[-_ ]+spacer",
    re.IGNORECASE,
)
_MYCOMAP_NON_ITS_LOCUS_RE = re.compile(
    r"(?<![a-z0-9])(?:lsu|ssu|nr[-_ ]?lsu|nr[-_ ]?ssu|28s|18s"
    r"|tef[-_ ]?1(?:[-_ ]?alpha)?|rpb[-_ ]?[12]|tub[-_ ]?2|cox[-_ ]?1|coi)"
    r"(?![a-z0-9])|beta[-_ ]+tubulin|translation[-_ ]+elongation[-_ ]+factor",
    re.IGNORECASE,
)


def _extract_mycomap_result_urls(value: Any) -> List[str]:
    """Extract distinct MycoMap links from an observation-field value."""
    urls: List[str] = []
    seen = set()
    for match in _MYCOMAP_RESULT_URL_RE.finditer(str(value or "")):
        candidate = match.group(0).rstrip(".,;:!?)]}")
        try:
            parsed = urllib.parse.urlparse(candidate)
            host = (parsed.hostname or "").lower()
            if parsed.username or parsed.password or parsed.port:
                continue
        except (TypeError, ValueError):
            continue
        if host not in {
            "mycomap.com", "www.mycomap.com", "mycomap.org", "www.mycomap.org",
        }:
            continue
        if candidate not in seen:
            urls.append(candidate)
            seen.add(candidate)
    return urls


def _mycomap_locus_hint(*values: str) -> str:
    """Classify explicit result-link/title locus text; unknown defaults later."""
    text = " ".join(urllib.parse.unquote(str(value or "")) for value in values)
    if _MYCOMAP_ITS_LOCUS_RE.search(text):
        return "its"
    if _MYCOMAP_NON_ITS_LOCUS_RE.search(text):
        return "non_its"
    return "unknown"


def _select_mycomap_its_result_url(
    value: Any, *, title_fetcher=None,
) -> str:
    """Choose the ITS result from a multi-link iNaturalist field.

    One link is returned exactly as before. With several links, the first is
    still the default. Only when that first result explicitly identifies a
    non-ITS locus do we inspect later links for an explicit ITS result, falling
    back to the first unlabelled result because most historical searches are
    ITS and did not put the locus in their title.
    """
    raw = str(value or "").strip()
    urls = _extract_mycomap_result_urls(raw)
    if len(urls) <= 1:
        return raw

    first = urls[0]
    first_hint = _mycomap_locus_hint(first)
    if first_hint == "unknown" and title_fetcher is not None:
        first_hint = _mycomap_locus_hint(first, title_fetcher(first))
    if first_hint != "non_its":
        return first

    first_unknown = None
    for candidate in urls[1:]:
        hint = _mycomap_locus_hint(candidate)
        if hint == "unknown" and title_fetcher is not None:
            hint = _mycomap_locus_hint(candidate, title_fetcher(candidate))
        if hint == "its":
            return candidate
        if hint == "unknown" and first_unknown is None:
            first_unknown = candidate
    return first_unknown or first


class InatTreeError(Exception):
    """User-facing application error with an HTTP status and safe details."""
    def __init__(self, message, status=400, details=None, failure_code=None):
        super().__init__(message)
        self.status = status
        self.details = details
        # Stable, input-free diagnostics for expected rejections.  The request
        # logger deliberately never copies user-entered URLs or response text.
        self.failure_code = failure_code


class InatDeadlineExceeded(InatTreeError):
    """A caller's wall-clock deadline ran out before this request could finish.

    Subclasses :class:`InatTreeError` on purpose: every existing handler already
    treats it as "this call produced nothing", which is exactly right. A caller
    that needs to tell "out of time" from "iNaturalist is down" -- the finder,
    which must not issue a resume cursor over either -- can catch this first.
    """

    def __init__(self, message="The request ran out of time.", details=None):
        super().__init__(message, status=504, details=details)


# iNaturalist's words when an observer's account settings keep everyone else
# from adding observation fields to their observations.
_INAT_FIELDS_REFUSED_TEXT = "does not accept fields from others"
INAT_FIELDS_REFUSED_CODE = "inat_fields_refused"


def _inat_fields_refused_error() -> InatTreeError:
    return InatTreeError(
        "This observation's owner does not accept observation fields from other "
        "people (an iNaturalist account setting), so only they can add the link.",
        status=400, failure_code=INAT_FIELDS_REFUSED_CODE,
    )


def _inat_error_text(http_error) -> str:
    """iNaturalist's own explanation from an error response body, or "".

    Its errors arrive as ``{"error": "..."}``, ``{"error": {"original":
    {"error": "..."}}}`` or ``{"error": {"original": {"errors": ["..."]}}}``.
    Bounded and reduced to one printable line: it is shown to users and logged.
    """
    try:
        body = json.loads(http_error.read().decode("utf-8", "replace") or "{}")
    except Exception:
        return ""
    found: List[str] = []

    def collect(node, depth=0):
        if depth > 5 or len(found) >= 3:
            return
        if isinstance(node, str):
            if node.strip() and node.strip() not in found:
                found.append(node.strip())
        elif isinstance(node, list):
            for item in node:
                collect(item, depth + 1)
        elif isinstance(node, dict):
            for key in ("errors", "error", "original", "message"):
                if key in node:
                    collect(node[key], depth + 1)

    collect(body)
    text = " ".join("; ".join(found).split())
    return "".join(ch for ch in text if ch.isprintable())[:200]


def remaining_seconds(deadline: Optional[float]) -> Optional[float]:
    """Seconds left before a monotonic ``deadline``; ``None`` when unbounded.

    Monotonic on purpose: a wall-clock step (NTP, an administrator setting the
    clock) must never be able to lengthen or cancel a request deadline.
    """
    if deadline is None:
        return None
    return deadline - time.monotonic()


# ---------------------------------------------------------------------------
# Input parsing
# ---------------------------------------------------------------------------

def parse_single_observation_input(raw: str) -> int:
    """Parse a bare numeric observation ID or a single-observation URL.

    Rejects search URLs, multiple IDs, non-iNaturalist hosts, and any other
    malformed input. Returns the numeric observation ID on success.
    """
    parsed = parse_inaturalist_tree_input(raw)
    if parsed.get("type") != "single_observation":
        raise InatTreeError(
            "Provide a single iNaturalist observation as either a numeric "
            "ID (e.g. 360934883) or a single-observation URL "
            "(https://www.inaturalist.org/observations/<id>). Search URLs "
            "are not accepted."
        )
    return int(parsed["observation_id"])


def _with_search_filters(candidate: Dict[str, Any],
                        query_params: Dict[str, List[str]],
                        scope_key: str) -> Dict[str, Any]:
    """Attach an /observations URL's search filters to a scope candidate."""
    filters, ignored = _observation_search_filters(query_params, scope_key)
    if filters:
        candidate["filters"] = filters
    if ignored:
        candidate["ignored_filters"] = ignored
    return candidate


def parse_inaturalist_tree_input(raw_input: str) -> Dict[str, Any]:
    """Classify Tree Builder iNaturalist one-click input without API calls."""
    if raw_input is None:
        raise InatTreeError(
            "No iNaturalist input provided.",
            failure_code="inat_tree_input_missing",
        )
    raw = str(raw_input).strip()
    if not raw:
        raise InatTreeError(
            "No iNaturalist input provided.",
            failure_code="inat_tree_input_missing",
        )
    if len(raw) > MAX_RAW_INPUT_LEN:
        raise InatTreeError(
            "Input is too long.",
            failure_code="inat_tree_input_too_long",
        )
    if raw.isdigit():
        if len(raw) > 12:
            raise InatTreeError(
                "iNaturalist observation ID is implausibly long.",
                failure_code="inat_tree_observation_id_too_long",
            )
        return {
            "type": "single_observation",
            "observation_id": int(raw),
            "raw": raw,
            "normalized": raw,
        }

    urlish = raw
    if re.match(r"^(?:www\.)?inaturalist\.org(?:/|$)", raw, re.IGNORECASE):
        urlish = f"https://{raw}"
    if re.match(r"^https?://", urlish, re.IGNORECASE):
        parsed = urllib.parse.urlparse(urlish)
        host = (parsed.hostname or "").lower()
        if host not in {"inaturalist.org", "www.inaturalist.org"}:
            raise InatTreeError(
                "Only inaturalist.org URLs are accepted.",
                failure_code="inat_tree_foreign_url",
            )
        path_parts = [
            urllib.parse.unquote(part)
            for part in (parsed.path or "").split("/")
            if part
        ]
        query_params = urllib.parse.parse_qs(parsed.query or "", keep_blank_values=True)
        if len(path_parts) >= 2 and path_parts[0].lower() == "observations":
            token = path_parts[1].strip()
            # A URL copied out of prose commonly carries the sentence's final
            # period. Observation path components are numeric, so accepting one
            # terminal period is unambiguous and does not loosen usernames or
            # any other URL shape.
            has_terminal_period = (
                token.endswith(".")
                and len(path_parts) == 2
                and (parsed.path or "").endswith(".")
            )
            observation_token = token[:-1] if has_terminal_period else token
            if observation_token.isdigit():
                return {
                    "type": "single_observation",
                    "observation_id": int(observation_token),
                    "raw": raw,
                    "normalized": f"https://www.inaturalist.org/observations/{int(observation_token)}",
                }
            # /observations/<login> names a user, but /observations/identify and
            # its siblings are tool pages -- the user there is in the query
            # string. Reading the sub-page name as a login sent the whole URL
            # off to look up a user called "identify".
            if token.lower() not in OBSERVATIONS_SUBPAGES:
                return _with_search_filters({
                    "type": "user_candidate",
                    "value": token,
                    "raw": raw,
                    "normalized": token,
                    "source": "observations_path",
                }, query_params, "user_id")
        if path_parts and path_parts[0].lower() == "observations":
            project_values = query_params.get("project_id") or []
            project_value = _clean_candidate(project_values[0]) if project_values else ""
            if project_value:
                return _with_search_filters({
                    "type": "project_candidate",
                    "value": project_value,
                    "raw": raw,
                    "normalized": project_value,
                    "source": "observations_project_id",
                }, query_params, "project_id")
            # The shape iNaturalist's own filter UI produces, and the one the
            # Analyze flow beside this has always accepted (see
            # inaturalist_service.validate_inaturalist_url). Rejecting it here
            # meant the same pasted URL worked in one half of the page and
            # errored in the other.
            user_values = query_params.get("user_id") or []
            user_value = _clean_candidate(user_values[0]) if user_values else ""
            if user_value:
                return _with_search_filters({
                    "type": "user_candidate",
                    "value": user_value,
                    "raw": raw,
                    "normalized": user_value,
                    "source": "observations_user_id",
                    "value_kind": "id" if user_value.isdigit() else "login",
                }, query_params, "user_id")
        if len(path_parts) >= 2 and path_parts[0].lower() == "people":
            return {
                "type": "user_candidate",
                "value": path_parts[1].strip(),
                "raw": raw,
                "normalized": path_parts[1].strip(),
                "source": "people_path",
                "value_kind": "id" if path_parts[1].strip().isdigit() else "login",
            }
        if len(path_parts) >= 2 and path_parts[0].lower() == "projects":
            return {
                "type": "project_candidate",
                "value": path_parts[1].strip(),
                "raw": raw,
                "normalized": path_parts[1].strip(),
                "source": "projects_path",
            }
        raise InatTreeError(
            "One-Click Tree needs a single observation, a person "
            "(inaturalist.org/people/<username>) or a project "
            "(inaturalist.org/projects/<name>). To import sequences from a "
            "search or taxon page, click Submit instead.",
            failure_code="inat_tree_url_unsupported",
        )

    if not PLAIN_TOKEN_RE.match(raw):
        raise InatTreeError(
            "Enter an observation ID, iNaturalist username, project name, or iNaturalist URL.",
            failure_code="inat_tree_input_invalid",
        )
    return {
        "type": "plain_candidate",
        "value": re.sub(r"\s+", " ", raw).strip(),
        "raw": raw,
        "normalized": re.sub(r"\s+", " ", raw).strip(),
    }


# ---------------------------------------------------------------------------
# iNaturalist HTTP helpers
# ---------------------------------------------------------------------------

def _retry_delay(error, attempt: int) -> float:
    """Seconds to wait before retry `attempt`, preferring iNat's own guidance.

    A Retry-After header is what the server actually wants; exponential backoff
    is the fallback. Capped so one unlucky request cannot stall a job for
    minutes.
    """
    if error is not None:
        header = None
        try:
            header = error.headers.get('Retry-After')
        except Exception:
            header = None
        if header:
            try:
                return max(0.0, min(float(header), RETRY_BACKOFF_CAP))
            except (TypeError, ValueError):
                pass  # iNat can send an HTTP-date instead; fall through.
    return min(RETRY_BACKOFF_BASE ** attempt, RETRY_BACKOFF_CAP)


class _APIResponse(dict):
    """Carry response evidence in memory until semantic validation finishes."""


def _observation_failure(observation, observation_id, reason):
    payload = getattr(observation, "response_payload", observation)
    record_api_failure(
        f"{INAT_API_BASE}/observations/{int(observation_id)}", reason=reason,
        status=200, body=getattr(payload, "response_raw", payload),
        headers=getattr(payload, "response_headers", None),
    )


def _http_request(url: str, *, method: str = "GET", body: Optional[Dict[str, Any]] = None,
                   bearer: Optional[str] = None,
                   max_attempts: Optional[int] = None,
                   timeout: Optional[float] = None,
                   deadline: Optional[float] = None) -> Dict[str, Any]:
    data = None
    headers = {
        'Accept': 'application/json',
        'User-Agent': USER_AGENT,
    }
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    if bearer:
        headers['Authorization'] = f'Bearer {bearer}'
    req = urllib.request.Request(url, data=data, method=method, headers=headers)

    # iNaturalist rate-limits aggressively, and a bare 429 used to fail the job
    # outright: 564 of the failures on record were "iNaturalist API returned
    # HTTP 429", nearly all of them in two days of bulk importing. Retry the
    # transient statuses, honouring Retry-After when iNat sends it.
    # A caller answering a live request can lower both: the default schedule is
    # sized for a background import, where waiting out a 429 is better than
    # failing the job. Inside a request it can outlast the request itself.
    # The value counts RETRIES, matching MAX_HTTP_ATTEMPTS, so 0 means "one
    # request, no backoff" and the default schedule is unchanged.
    in_bulk = _in_bulk_job()
    if in_bulk:
        cooldown = inat_cooldown_remaining()
        if cooldown > 0:
            raise InatTreeError(
                "iNaturalist is rate-limiting Dikarya; batch jobs are pausing "
                "their requests until it recovers.",
                status=429,
                details={"inat_cooldown_seconds": int(cooldown) + 1},
            )
    if max_attempts is None:
        max_attempts = BULK_MAX_HTTP_ATTEMPTS if in_bulk else MAX_HTTP_ATTEMPTS
    max_attempts = max(0, int(max_attempts))
    timeout = REQUEST_TIMEOUT if timeout is None else timeout

    # An optional absolute monotonic deadline, enforced HERE rather than by the
    # caller, because this is the only layer that knows about pacing waits,
    # retry sleeps and per-attempt socket timeouts. A caller that computes a
    # timeout once and hands it down cannot bound a call that paces, times out,
    # sleeps and then tries again -- every one of those is re-checked below.
    # `deadline=None` keeps the historical behaviour exactly.
    def _left() -> Optional[float]:
        return remaining_seconds(deadline)

    def _out_of_time(where: str) -> InatDeadlineExceeded:
        logger.warning("iNat %s %s abandoned at %s: deadline reached", method, url, where)
        return InatDeadlineExceeded(
            f"The iNaturalist request ran out of time ({where})."
        )

    attempt = 0
    waited = 0.0
    while True:
        attempt += 1
        left = _left()
        if left is not None and left <= 0:
            raise _out_of_time("before pacing")
        # Every attempt goes through the shared pacer, retries included: a
        # retry is another request to iNaturalist and must not jump the queue.
        _pace_inat_request(max_wait=left)
        # Pacing can have slept for most of what was left, so the budget is
        # recomputed rather than reused: starting a socket read here on the
        # pre-pacing figure is exactly how a "bounded" call overruns.
        left = _left()
        attempt_timeout = timeout
        if left is not None:
            if left <= 0:
                raise _out_of_time("after pacing")
            attempt_timeout = min(timeout, left)
        try:
            with diagnostic_urlopen(req, timeout=attempt_timeout) as resp:
                wire = resp.read()
                raw = wire.decode('utf-8') or '{}'
                parsed = json.loads(raw) if raw.strip() else {}
                if not isinstance(parsed, dict):
                    raise InatTreeError("iNaturalist returned an invalid response object.", status=502)
                payload = _APIResponse(parsed)
                payload.response_headers = dict(getattr(resp, "headers", None) or {})
                payload.response_raw = wire
                return payload
        except urllib.error.HTTPError as e:
            if e.code in RETRYABLE_HTTP_STATUSES and attempt <= max_attempts:
                delay = _retry_delay(e, attempt)
                left = _left()
                if left is not None and delay >= left:
                    # Sleeping it out would consume the whole remaining budget
                    # and leave nothing to make the retry with, so report the
                    # failure now instead of burning the caller's time first.
                    logger.warning(
                        "iNat %s %s: HTTP %s, not retrying: %.1fs backoff "
                        "exceeds the %.1fs left", method, url, e.code, delay, left,
                    )
                else:
                    logger.warning(
                        "iNat %s %s: HTTP %s, retrying in %.1fs (attempt %d/%d)",
                        method, url, e.code, delay, attempt, max_attempts,
                    )
                    time.sleep(delay)
                    waited += delay
                    continue
            # A 4xx carries iNaturalist's reason ("Observation user does not
            # accept fields from others"); without it the user and the log only
            # ever saw a bare status number.
            detail = _inat_error_text(e) if 400 <= e.code < 500 and e.code != 429 else ""
            logger.warning("iNat %s %s failed: HTTP %s%s", method, url, e.code,
                           f" ({detail})" if detail else "")
            if e.code == 429:
                _start_inat_cooldown()
                raise InatTreeError(
                    f"iNaturalist is rate-limiting requests right now (HTTP 429). "
                    f"Dikarya retried {max_attempts} times over about "
                    f"{waited:.0f} seconds and was still refused. Please wait a "
                    f"few minutes and try again; importing fewer observations at "
                    f"once makes this less likely.",
                    status=429,
                )
            if e.code >= 500:
                raise InatTreeError(
                    f"iNaturalist's servers returned an error (HTTP {e.code}) after "
                    f"{attempt} attempt(s). This is a problem on their end, not with "
                    f"your data -- please try again shortly.",
                    status=502,
                )
            if _INAT_FIELDS_REFUSED_TEXT in detail.lower():
                raise _inat_fields_refused_error()
            raise InatTreeError(
                f"iNaturalist API returned HTTP {e.code}"
                + (f": {detail.rstrip('.')}." if detail else "."),
                status=400,
            )
        except urllib.error.URLError as e:
            if attempt <= max_attempts:
                delay = _retry_delay(None, attempt)
                left = _left()
                if left is not None and delay >= left:
                    logger.warning(
                        "iNat %s %s network error (%s), not retrying: %.1fs "
                        "backoff exceeds the %.1fs left",
                        method, url, e.reason, delay, left,
                    )
                else:
                    logger.warning(
                        "iNat %s %s network error (%s), retrying in %.1fs (attempt %d/%d)",
                        method, url, e.reason, delay, attempt, max_attempts,
                    )
                    time.sleep(delay)
                    waited += delay
                    continue
            raise InatTreeError(
                f"Could not reach iNaturalist after {attempt} attempt(s) "
                f"({e.reason}). Please try again shortly.",
                status=502,
            )


def fetch_observation(observation_id: int, *, max_attempts: Optional[int] = None,
                     timeout: Optional[float] = None,
                     deadline: Optional[float] = None) -> Dict[str, Any]:
    url = f"{INAT_API_BASE}/observations/{int(observation_id)}"
    payload = _http_request(url, max_attempts=max_attempts, timeout=timeout,
                            **({} if deadline is None else {"deadline": deadline}))
    results = (payload or {}).get('results') or []
    if not results:
        record_api_failure(url, reason="observation_not_found", status=200,
                           body=getattr(payload, "response_raw", payload),
                           headers=getattr(payload, "response_headers", None))
        raise InatTreeError(f"iNaturalist observation {observation_id} was not found.", status=404)
    if not isinstance(results, list) or not isinstance(results[0], dict):
        record_api_failure(url, reason="invalid_observation_results", status=200, body=payload)
        raise InatTreeError("iNaturalist returned invalid observation results.", status=502)
    observation = _APIResponse(results[0])
    observation.response_payload = payload
    return observation


# Alan 9/23/26 - A bulk job waiting on MycoMap re-runs prepare_inat_tree_job on
# every poll, and each pass fetched the observation again although nothing
# about it changes while the job waits. In one hour that was ~1,600 polls and
# 160 HTTP 429s from iNaturalist, each adding 2-30s of backoff on the only bulk
# worker. A job now reuses its own copy for this long. The copy belongs to one
# job (a new job on the same observation always reads it fresh, so a user who
# fixes a field and resubmits sees the fix), and any write this app makes to
# the observation drops it.
WAITING_OBSERVATION_REUSE_SECONDS = 30 * 60
_OBSERVATION_REUSE_KEY = "dikarya:inat:observation_reuse:{}"


def _observation_reuse_redis():
    try:
        from app.workers.queue import get_redis_connection
        return get_redis_connection()
    except Exception as exc:
        logger.info("iNat observation reuse unavailable; Redis unavailable: %s", exc)
        return None


def fetch_observation_for_job(observation_id: int, owner: Optional[str]) -> Dict[str, Any]:
    """fetch_observation(), reusing ``owner``'s copy from a recent poll.

    Without an owner, or without Redis, this is exactly fetch_observation().
    """
    if not owner:
        return fetch_observation(observation_id)
    import zlib

    key = _OBSERVATION_REUSE_KEY.format(int(observation_id))
    conn = _observation_reuse_redis()
    if conn is not None:
        try:
            raw = conn.get(key)
            if raw:
                entry = json.loads(zlib.decompress(raw))
                if entry.get("owner") == owner and isinstance(entry.get("observation"), dict):
                    return _APIResponse(entry["observation"])
        except Exception as exc:
            logger.info("iNat observation reuse read failed; fetching: %s", exc)
    observation = fetch_observation(observation_id)
    if conn is not None:
        try:
            conn.set(
                key,
                zlib.compress(json.dumps(
                    {"owner": owner, "observation": dict(observation)}
                ).encode("utf-8")),
                ex=WAITING_OBSERVATION_REUSE_SECONDS,
            )
        except Exception as exc:
            logger.info("iNat observation reuse write failed: %s", exc)
    return observation


def _forget_reused_observation(observation_id: int) -> None:
    conn = _observation_reuse_redis()
    if conn is None:
        return
    try:
        conn.delete(_OBSERVATION_REUSE_KEY.format(int(observation_id)))
    except Exception as exc:
        logger.info("iNat observation reuse invalidation failed: %s", exc)


def _clean_candidate(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _has_nonempty_field(observation: Dict[str, Any], field_name: str) -> bool:
    value = extract_observation_field_value(observation, field_name)
    return bool(str(value or "").strip())


def _lookup_inaturalist_user_exact(value: str) -> Optional[Dict[str, Any]]:
    candidate = _clean_candidate(value)
    if not candidate:
        return None
    q = urllib.parse.urlencode({"q": candidate})
    payload = _http_request(f"{INAT_API_BASE}/users/autocomplete?{q}")
    for item in payload.get("results") or []:
        login = _clean_candidate(item.get("login"))
        if login.casefold() == candidate.casefold():
            return {
                "id": item.get("id"),
                "login": login,
                "display_name": login,
                "raw": item,
            }
    return None


def _lookup_inaturalist_user_by_id(value: str) -> Optional[Dict[str, Any]]:
    candidate = _clean_candidate(value)
    if not candidate.isdigit():
        return None
    payload = _http_request(f"{INAT_API_BASE}/users/{int(candidate)}")
    results = payload.get("results") or []
    if not results:
        return None
    item = results[0]
    login = _clean_candidate(item.get("login"))
    if not login:
        return None
    return {
        "id": item.get("id"),
        "login": login,
        "display_name": login,
        "raw": item,
    }


def _lookup_inaturalist_project_exact(value: str) -> Optional[Dict[str, Any]]:
    candidate = _clean_candidate(value)
    if not candidate:
        return None
    q = urllib.parse.urlencode({"q": candidate})
    payload = _http_request(f"{INAT_API_BASE}/projects?{q}")
    for item in payload.get("results") or []:
        slug = _clean_candidate(item.get("slug"))
        title = _clean_candidate(item.get("title") or item.get("name"))
        if candidate.casefold() in {slug.casefold(), title.casefold()}:
            return {
                "id": item.get("id"),
                "slug": slug or candidate,
                "title": title or slug or candidate,
                "display_name": title or slug or candidate,
                "raw": item,
            }
    return None


# Something a person types when they mean a species: one to three words of
# letters, optionally hyphenated ("Psilocybe cubensis", "fly agaric"). Usernames
# with digits, dots or underscores never get here, so a mistyped login is not
# answered with a mushroom.
TAXON_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z-]+(?: [A-Za-z][A-Za-z-]*){0,2}$")
# How far a misspelled last word is cut back looking for a match: "cubenesis"
# needs four letters off to reach "cuben", which iNaturalist completes to
# cubensis. Each step is one more request, so this stays small.
TAXON_TYPO_MAX_TRIM = 6
TAXON_HINT_BUDGET_SECONDS = 10.0
SEQUENCED_TAXON_FIELD = "DNA Barcode ITS"
# Above this many sequenced observations the search is not offered as a
# one-click start: a genus such as Amanita has ~7,900, and Submit would page
# through all of them into one queue.
TAXON_HINT_MAX_OFFERED = 500


def _autocomplete_taxon(query: str, deadline: float) -> Optional[Dict[str, Any]]:
    params = urllib.parse.urlencode({"q": query, "per_page": 5, "is_active": "true"})
    payload = _http_request(f"{INAT_API_BASE}/taxa/autocomplete?{params}",
                            max_attempts=1, deadline=deadline)
    results = [r for r in payload.get("results") or [] if isinstance(r, dict) and r.get("id")]
    if not results:
        return None
    wanted = query.casefold()
    for item in results:
        if str(item.get("name") or "").casefold() == wanted:
            return item
    return results[0]


def lookup_taxon_hint(value: str) -> Optional[Dict[str, Any]]:
    """Read a name typed into the observation box as the taxon it most likely is.

    Returns the taxon and how many of its iNaturalist observations carry an ITS
    sequence, so the Tree Builder can offer that search instead of a bare "not
    found". Best effort: any failure is no hint, never an error.
    """
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not TAXON_NAME_RE.match(text):
        return None
    deadline = time.monotonic() + TAXON_HINT_BUDGET_SECONDS
    try:
        taxon = _autocomplete_taxon(text, deadline)
        corrected = False
        words = text.split(" ")
        if taxon is None and len(words) >= 2 and len(words[-1]) > 3:
            head, last = " ".join(words[:-1]), words[-1]
            for cut in range(1, TAXON_TYPO_MAX_TRIM + 1):
                if len(last) - cut < 3:
                    break
                candidate = _autocomplete_taxon(f"{head} {last[:-cut]}", deadline)
                # Only a match in the genus the person typed counts as a
                # correction; anything else is a guess about a different name.
                if candidate and str(candidate.get("name") or "").casefold().startswith(
                        head.casefold() + " "):
                    taxon, corrected = candidate, True
                    break
        if taxon is None:
            return None
        taxon_id = int(taxon["id"])
        counts = _http_request(
            f"{INAT_API_BASE}/observations?"
            + urllib.parse.urlencode({"taxon_id": taxon_id, "per_page": 0,
                                      f"field:{SEQUENCED_TAXON_FIELD}": ""}),
            max_attempts=1, deadline=deadline,
        )
        sequenced = counts.get("total_results")
    except Exception as exc:  # a hint must never turn "not found" into a failure
        logger.info("event=inat_tree.taxon_hint_failed error=%s", type(exc).__name__)
        return None
    return {
        "id": taxon_id,
        "name": str(taxon.get("name") or ""),
        "rank": str(taxon.get("rank") or ""),
        "common_name": str(taxon.get("preferred_common_name") or ""),
        # A common name ("fly agaric") is a match, not a misspelling.
        "corrected": corrected or str(
            taxon.get("matched_term") or taxon.get("name") or ""
        ).casefold() != text.casefold(),
        "sequenced_observations": sequenced if isinstance(sequenced, int) else None,
        "offer_search": isinstance(sequenced, int) and 0 < sequenced <= TAXON_HINT_MAX_OFFERED,
    }


def _taxon_hint_message(raw: str, hint: Dict[str, Any]) -> str:
    rank = hint["rank"] or "taxon"
    name = hint["name"]
    lead = (f"Did you mean the {rank} {name}? " if hint["corrected"]
            else f"'{raw}' looks like the {rank} {name}. ")
    lead += ("This box takes an iNaturalist observation, person or project rather "
             "than a species name. ")
    count = hint["sequenced_observations"]
    if count and not hint["offer_search"]:
        return (lead + f"{count:,} iNaturalist observations have an ITS sequence for "
                f"{name}, which is too many for one tree. Pick a species, or narrow "
                "the search on iNaturalist (by place, for example) and paste that "
                "search's URL here.")
    if count:
        noun, them = ("observation has", "it") if count == 1 else ("observations have", "them")
        return (lead + f"{count:,} iNaturalist {noun} an ITS sequence for {name}. "
                f"Click \"Use this search\" and then Submit to import {them} as the "
                "starting set for your tree.")
    return (lead + f"No iNaturalist observation of {name} has an ITS sequence yet. "
            "To start a tree for it, paste an ITS sequence under Paste (Dikarya "
            "adds related sequences with BLAST), or enter one sequenced "
            "observation here.")


def _apply_scope_filters(scope: Dict[str, Any],
                        parsed: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Narrow a scope by the search filters its pasted URL carried."""
    parsed = parsed or {}
    filters = {
        key: value for key, value in (parsed.get("filters") or {}).items()
        if key in OBSERVATION_SEARCH_FILTERS
    }
    if filters:
        scope["query_params"].update(filters)
        scope["filters"] = filters
        scope["display_name"] = (
            f"{scope['display_name']} ({_describe_observation_filters(filters)})"
        )
    if parsed.get("ignored_filters"):
        scope["ignored_filters"] = list(parsed["ignored_filters"])
    return scope


def _scope_from_user(user_info: Dict[str, Any],
                     parsed: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    login = _clean_candidate(user_info.get("login"))
    return _apply_scope_filters({
        "type": "user",
        "value": login,
        "display_name": login,
        "query_params": {"user_login": login},
        "user": user_info,
    }, parsed)


def _scope_from_project(project_info: Dict[str, Any],
                        parsed: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    project_id = project_info.get("id")
    if not project_id:
        raise InatTreeError("The matching iNaturalist project did not include an ID.", status=502)
    return _apply_scope_filters({
        "type": "project",
        "value": _clean_candidate(project_info.get("slug")) or str(project_id),
        "display_name": _clean_candidate(project_info.get("display_name")) or str(project_id),
        "query_params": {"project_id": int(project_id)},
        "project": project_info,
    }, parsed)


def resolve_inaturalist_user_or_project(parsed: Dict[str, Any],
                                        preferred_type: Optional[str] = None
                                        ) -> Dict[str, Any]:
    """Resolve a parsed username/project candidate through iNaturalist."""
    preferred_type = (preferred_type or "").strip().lower() or None
    if preferred_type not in {None, "user", "project"}:
        raise InatTreeError("resolved_type must be 'user' or 'project'.")

    kind = parsed.get("type")
    value = _clean_candidate(parsed.get("value"))
    if kind == "single_observation":
        return {"type": "single_observation", "observation_id": parsed["observation_id"]}
    if not value:
        return {
            "type": "not_found",
            "message": f"No iNaturalist user or project was found for '{parsed.get('raw') or ''}'.",
        }

    user_match = None
    project_match = None
    if kind in {"user_candidate", "plain_candidate"} and preferred_type in {None, "user"}:
        if parsed.get("source") in {"people_path", "observations_user_id"} and parsed.get("value_kind") == "id":
            user_match = _lookup_inaturalist_user_by_id(value)
        else:
            user_match = _lookup_inaturalist_user_exact(value)
    if kind in {"project_candidate", "plain_candidate"} and preferred_type in {None, "project"}:
        project_match = _lookup_inaturalist_project_exact(value)

    if preferred_type == "user":
        if user_match:
            return {"type": "user", "scope": _scope_from_user(user_match, parsed)}
        return {
            "type": "not_found",
            "message": f"No iNaturalist user or project was found for '{parsed.get('raw') or value}'.",
        }
    if preferred_type == "project":
        if project_match:
            return {"type": "project", "scope": _scope_from_project(project_match, parsed)}
        return {
            "type": "not_found",
            "message": f"No iNaturalist user or project was found for '{parsed.get('raw') or value}'.",
        }
    if user_match and project_match:
        return {
            "type": "ambiguous",
            "message": "This matches both a user and a project. Choose which one to use.",
            "choices": {
                "user": {
                    "login": user_match.get("login"),
                    "display_name": user_match.get("display_name"),
                },
                "project": {
                    "slug": project_match.get("slug"),
                    "display_name": project_match.get("display_name"),
                },
            },
        }
    if user_match:
        return {"type": "user", "scope": _scope_from_user(user_match, parsed)}
    if project_match:
        return {"type": "project", "scope": _scope_from_project(project_match, parsed)}
    if kind == "plain_candidate":
        hint = lookup_taxon_hint(value)
        if hint:
            return {
                "type": "not_found",
                "message": _taxon_hint_message(parsed.get("raw") or value, hint),
                "taxon_hint": hint,
            }
        if TAXON_NAME_RE.match(value):
            return {
                "type": "not_found",
                "message": (
                    f"No iNaturalist user, project or species was found for "
                    f"'{parsed.get('raw') or value}'. This box takes an observation ID "
                    "or URL, a username, a project, or a Dikarya tree's link or ID. To "
                    "start from a species, open its page on iNaturalist and paste that "
                    "page's URL here."
                ),
            }
    return {
        "type": "not_found",
        "message": f"No iNaturalist user or project was found for '{parsed.get('raw') or value}'.",
    }


def _fetch_scope_observation_page(scope: Dict[str, Any],
                                  *, id_above: Optional[int] = None,
                                  required_field: Optional[str] = None,
                                  per_page: int = MAX_PER_PAGE) -> Dict[str, Any]:
    params = dict(scope.get("query_params") or {})
    params.update({
        "per_page": int(per_page),
        "order_by": "id",
        "order": "asc",
    })
    if id_above is not None:
        params["id_above"] = int(id_above)
    if required_field:
        params[f"field:{required_field}"] = ""
    query = urllib.parse.urlencode(params, doseq=True)
    return _http_request(f"{INAT_API_BASE}/observations?{query}")


def _scope_total_observations(scope: Dict[str, Any],
                              required_field: Optional[str] = None) -> int:
    payload = _fetch_scope_observation_page(
        scope, per_page=1, required_field=required_field
    )
    return int(payload.get("total_results") or 0)


def _collect_scope_observations_with_field(scope: Dict[str, Any],
                                           field_name: str) -> Dict[int, Dict[str, Any]]:
    """Return scope observations with one non-empty tree-input field.

    Alan 12/14/26 - Pages by id (``id_above`` the last id seen), not by page
    number: iNaturalist refuses page x per_page past 10,000 with a 403, which
    failed a CA FunDiS preview after four minutes of paging.
    """
    observations: Dict[int, Dict[str, Any]] = {}
    id_above: Optional[int] = None
    while True:
        payload = _fetch_scope_observation_page(
            scope, id_above=id_above, required_field=field_name
        )
        results = payload.get("results") or []
        if not results:
            break
        last_id = id_above
        for observation in results:
            try:
                observation_id = int(observation.get("id"))
            except (TypeError, ValueError):
                continue
            if last_id is None or observation_id > last_id:
                last_id = observation_id
            if not _has_nonempty_field(observation, field_name):
                continue
            observations[observation_id] = observation
        # A short page is the last one. A page whose ids did not advance would
        # ask for the same page again forever, so it ends the walk too.
        if len(results) < MAX_PER_PAGE or last_id is None or last_id == id_above:
            break
        id_above = last_id
        # No sleep here any more: _http_request paces every call through the
        # shared reservation, so an extra one-second sleep would double the
        # gap between pages without making anything safer.
    return observations


# Alan 12/14/26 - Each page is one paced request (about a second), so checking
# a scope costs a second per 200 observations carrying each field. Past this
# many the preview would page for minutes and the synchronous batch request
# would outrun nginx. It is the same 10,000 iNaturalist's page-number window
# allowed before keyset paging, so no scope that used to work is refused; it
# is refused up front now, with a way forward, instead of after four minutes.
MAX_SCOPE_FIELD_OBSERVATIONS = 10000


def _scope_too_large_error(scope: Dict[str, Any], field_name: str,
                           total: int) -> InatTreeError:
    return InatTreeError(
        f"The {_scope_found_label(scope)} has {total:,} observations "
        f"with a {field_name} field, more than One-Click Tree can check at "
        f"once ({MAX_SCOPE_FIELD_OBSERVATIONS:,}). Narrow it on iNaturalist "
        "(zoom the map in, or filter by place, taxon or date), then paste "
        "the observation search page's URL here.",
        status=422,
        failure_code="inat_tree_scope_too_large",
        details={
            "scope_field": field_name,
            "scope_field_count": total,
            "scope_field_limit": MAX_SCOPE_FIELD_OBSERVATIONS,
        },
    )


def _collect_tree_eligible_observations(scope: Dict[str, Any]) -> Dict[str, Any]:
    total_matching = _scope_total_observations(scope)
    # Two cheap per_page=1 counts first, so a scope too large to page through
    # fails in seconds rather than after its first field has been walked.
    known_empty = set()
    for field_name in (MYCOMAP_BLAST_FIELD_NAME, DNA_BARCODE_ITS_FIELD_NAME):
        payload = _fetch_scope_observation_page(scope, per_page=1, required_field=field_name)
        field_total = int(payload.get("total_results") or 0)
        if field_total > MAX_SCOPE_FIELD_OBSERVATIONS:
            raise _scope_too_large_error(scope, field_name, field_total)
        # A field iNaturalist counts at exactly zero is not walked: each page
        # is a paced (~1 s) request that can only come back empty. An answer
        # without a count proves nothing, so that field is still walked.
        if payload.get("total_results") == 0:
            known_empty.add(field_name)
    with_mycomap = ({} if MYCOMAP_BLAST_FIELD_NAME in known_empty
                    else _collect_scope_observations_with_field(scope, MYCOMAP_BLAST_FIELD_NAME))
    with_its = ({} if DNA_BARCODE_ITS_FIELD_NAME in known_empty
                else _collect_scope_observations_with_field(scope, DNA_BARCODE_ITS_FIELD_NAME))
    observations_by_id = dict(with_mycomap)
    for observation_id, observation in with_its.items():
        observations_by_id.setdefault(observation_id, observation)

    observations = []
    skipped_existing_tree = 0
    auto_create_mycomap = 0
    for observation_id in sorted(observations_by_id):
        observation = observations_by_id[observation_id]
        if _has_nonempty_field(observation, PHYLOGENETIC_TREE_FIELD_NAME):
            skipped_existing_tree += 1
            continue
        observations.append(observation)
        if observation_id not in with_mycomap:
            auto_create_mycomap += 1

    skipped_missing_mycomap = max(0, total_matching - len(observations_by_id))
    return {
        "scope": scope,
        "total_matching_observations": total_matching,
        "mycomap_matching_observations": len(with_mycomap),
        "dna_barcode_its_matching_observations": len(with_its),
        "auto_create_mycomap_blast_count": auto_create_mycomap,
        "eligible_tree_count": len(observations),
        "skipped_existing_tree_count": skipped_existing_tree,
        "skipped_missing_mycomap_count": skipped_missing_mycomap,
        "observations": observations,
    }


# Alan 9/22/26 - One anonymous request queued ~600 bulk jobs (every sequenced
# observation of one iNaturalist user), which put an 11-hour backlog in front of
# everyone else's bulk work. Anonymous batches are capped here; signed-in users
# are not, so the answer to "more than this" is to log in, not to be refused.
ANONYMOUS_BATCH_TREE_LIMIT = 100


# Alan 11/16/26 - Queueing is synchronous and costs about 0.3 s an observation:
# a signed-in 414-observation batch held a Gunicorn slot for 126 s. Nothing caps
# a signed-in batch, so one a little over twice that size would have run into
# nginx's proxy_read_timeout (300 s) and shown the user a 504 with an unknown
# number of jobs already queued behind it. Past this budget the loop stops and
# the answer says how many were left, which is still a deliberate non-cap: the
# rest queue on the next run.
BATCH_QUEUE_TIME_BUDGET_SECONDS = 240


def anonymous_batch_limit_exceeded(user, eligible_count: int) -> bool:
    """True when an anonymous caller asks for more batch jobs than allowed."""
    signed_in = bool(user is not None and getattr(user, "is_authenticated", False))
    return not signed_in and int(eligible_count or 0) > ANONYMOUS_BATCH_TREE_LIMIT


def anonymous_batch_limit_message(eligible_count: int) -> str:
    return (
        f"This would queue {eligible_count} tree jobs, and batches of more than "
        f"{ANONYMOUS_BATCH_TREE_LIMIT} need an account. Log in or register "
        "(free, email and password only) and you will be brought back here "
        "with this search filled in, ready to queue all "
        f"{eligible_count}."
    )


def count_tree_eligible_observations(scope: Dict[str, Any]) -> Dict[str, Any]:
    counts = _collect_tree_eligible_observations(scope)
    counts.pop("observations", None)
    return counts


def iter_tree_eligible_observations(scope: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    for obs in _collect_tree_eligible_observations(scope).get("observations") or []:
        yield obs


def _scope_found_label(scope: Dict[str, Any]) -> str:
    return f"{scope.get('type')} {scope.get('display_name') or scope.get('value')}"


def _message_for_scope_counts(scope: Dict[str, Any], counts: Dict[str, Any]) -> str:
    label = _scope_found_label(scope)
    ready = int(counts.get("eligible_tree_count") or 0)
    skipped_tree = int(counts.get("skipped_existing_tree_count") or 0)
    skipped_myco = int(counts.get("skipped_missing_mycomap_count") or 0)
    auto_create_mycomap = int(counts.get("auto_create_mycomap_blast_count") or 0)
    if ready:
        noun = "observation is" if ready == 1 else "observations are"
        priority = " high-priority" if ready == 1 else " bulk"
        message = (
            f"Found {label}. {ready} {noun} ready for tree building. "
            f"Clicking One-Click Tree will create {ready}{priority} tree job"
            f"{'' if ready == 1 else 's'}."
        )
        if auto_create_mycomap:
            blast_noun = "observation" if auto_create_mycomap == 1 else "observations"
            message += (
                f" {auto_create_mycomap} {blast_noun} will first get a new "
                "Mycomap BLAST from DNA Barcode ITS."
            )
        if skipped_tree or skipped_myco:
            message += (
                f" Skipped {skipped_tree} observations that already had trees "
                f"and {skipped_myco} without Mycomap BLAST Results or DNA Barcode ITS."
            )
        return message
    if skipped_tree and not skipped_myco:
        return f"Found {label}, but all matching observations already have Phylogenetic Tree fields."
    if skipped_myco and not skipped_tree:
        return (
            f"Found {label}, but none of the matching observations have a "
            "Mycomap BLAST Results or DNA Barcode ITS field."
        )
    return f"Found {label}, but no matching observations are ready for tree building."


MYCOMAP_ORG_OBSERVATION_LOOKUP_SECONDS = 10.0


def _mycomap_org_sequences_for_observation(observation_id) -> Optional[List[Dict[str, str]]]:
    """The MycoMap.org sequences with BLAST results for an iNat observation.

    Alan 12/7/26 - Observations 310670397 and 135863438 had no DNA field on
    iNaturalist, and the user was told to add one to an observation that was
    not theirs. 135863438's sequence was on MycoMap.org all along, and the user
    found mycomap.org/blast-results/135863438/817035 by hand. Returns one entry
    per sequence that has a BLAST (``url`` is the per-sequence results link),
    ``[]`` when MycoMap.org has none, and None when it could not be asked.
    """
    from app.services.mycomap_org_service import (
        ORG_SITE, OrgResultError, _clean_text, _row_blast_id, observation_rows,
    )

    reference = f"inat:{int(observation_id)}"
    try:
        rows = observation_rows(
            [reference],
            deadline=time.monotonic() + MYCOMAP_ORG_OBSERVATION_LOOKUP_SECONDS,
        ).get(reference) or []
    except (OrgResultError, InatDeadlineExceeded) as exc:
        logger.warning(
            "event=inat_tree.mycomap_org_lookup_failed observation_id=%s reason=%s",
            observation_id, exc,
        )
        return None
    sequences = []
    for row in rows:
        sequence_id = str(row.get("id") or "").strip()
        if not re.fullmatch(r"\d{1,12}", sequence_id) or not _row_blast_id(row):
            continue
        sequences.append({
            "sequence_id": sequence_id,
            "url": f"{ORG_SITE}/blast-results/{int(observation_id)}/{sequence_id}",
            "name": _clean_text(row.get("scientificName") or row.get("name") or "", 60),
            # The first word of MycoMap's title tells sibling sequences apart
            # (e.g. "...-1.v1.merged-RiC31" vs "...-2.v1-RiC16").
            "title": _clean_text((str(row.get("title") or "").split() or [""])[0], 100),
            "length": len(re.sub(r"[^A-Za-z]", "", str(row.get("sequence") or ""))),
        })
    logger.info(
        "event=inat_tree.mycomap_org_lookup observation_id=%s sequences=%s with_blast=%s",
        observation_id, len(rows), len(sequences),
    )
    return sequences


def _choose_mycomap_org_sequence(observation_id, org_sequences,
                                 sequence_id=None) -> Optional[Dict[str, str]]:
    """The MycoMap.org sequence a tree should use, or None when none is decided.

    A ``sequence_id`` the user picked in the preview must still be one of the
    observation's sequences with BLAST results; without one, only a lone
    sequence is used. Several and no choice means the user has to pick.
    """
    if sequence_id not in (None, ""):
        wanted = str(sequence_id).strip()
        if org_sequences is None:
            raise InatTreeError(
                "MycoMap.org could not be reached to check the chosen sequence. "
                "Try again in a minute.",
                status=503, failure_code="inat_tree_mycomap_org_unavailable",
            )
        for item in org_sequences or []:
            if item["sequence_id"] == wanted:
                return item
        raise InatTreeError(
            f"MycoMap.org no longer lists sequence {wanted} with BLAST results for "
            f"observation {observation_id}. Preview the observation again and choose "
            "another.",
            status=422, failure_code="inat_tree_mycomap_org_choice_invalid",
        )
    if org_sequences and len(org_sequences) == 1:
        return org_sequences[0]
    return None


def _mycomap_org_choice_payload(org_sequences) -> List[Dict[str, Any]]:
    """The preview's list of sequences to choose from (nothing user-private)."""
    return [
        {key: item.get(key) for key in ("sequence_id", "url", "name", "title", "length")}
        for item in (org_sequences or [])[:MYCOMAP_ORG_MAX_CHOICES]
    ]


MYCOMAP_ORG_MAX_CHOICES = 20


def _no_sequence_message(observation_id, org_sequences) -> str:
    """Why an observation cannot start a tree, without assuming it is the user's."""
    if org_sequences:
        def describe(item):
            parts = [part for part in (
                item.get("title") or item.get("name"),
                f"{item['length']} bp" if item.get("length") else "",
            ) if part]
            return item["url"] + (f" ({', '.join(parts)})" if parts else "")

        listed = "; ".join(describe(item) for item in org_sequences[:8])
        more = f", and {len(org_sequences) - 8} more" if len(org_sequences) > 8 else ""
        return (
            f"iNaturalist observation {observation_id} has no DNA Barcode ITS or "
            f"Mycomap BLAST Results field, but MycoMap.org has {len(org_sequences)} "
            "sequences for it, so Dikarya cannot tell which one to use. Choose one "
            f"in the preview, or paste one of these into the MycoMap BLAST box: {listed}{more}."
        )
    return (
        f"iNaturalist observation {observation_id} has no DNA Barcode ITS or Mycomap "
        "BLAST Results field, and MycoMap.org has no sequence for it either"
        + (" (or could not be reached)" if org_sequences is None else "")
        + ". If you have the sequence, paste it into the Tree Builder as FASTA. "
        "If the observation is yours, adding a DNA Barcode ITS field to it lets "
        "this one-click tree work. A GenBank accession alone cannot start this workflow."
    )


def preview_inaturalist_tree_input(raw_input: str,
                                   resolved_type: Optional[str] = None,
                                   user=None,
                                   ) -> Dict[str, Any]:
    from app.services.tree_import_service import (
        describe_tree, find_tree, linked_tree_reference, tree_preview,
    )
    linked_tree = linked_tree_reference(raw_input)
    if linked_tree:
        return tree_preview(find_tree(linked_tree))
    parsed = parse_inaturalist_tree_input(raw_input)
    if parsed.get("type") == "single_observation":
        observation_id = int(parsed["observation_id"])
        observation = fetch_observation(observation_id)
        has_mycomap = _has_nonempty_field(observation, MYCOMAP_BLAST_FIELD_NAME)
        from app.services.fasta_utils import clean_dna_sequence
        # The same test submission applies: an ITS field holding no usable
        # DNA must not hide the MycoMap.org sequence choice.
        has_its = bool(clean_dna_sequence(observation_barcode_value(observation) or ""))
        tree_url = (
            extract_observation_field_value(
                observation, PHYLOGENETIC_TREE_FIELD_NAME
            ) or ""
        ).strip()
        has_tree = bool(tree_url)
        org_sequences = None
        org_url = None
        org_choices: List[Dict[str, Any]] = []
        if not (has_mycomap or has_its):
            org_sequences = _mycomap_org_sequences_for_observation(observation_id)
            chosen = _choose_mycomap_org_sequence(observation_id, org_sequences)
            if chosen:
                org_url = chosen["url"]
            elif org_sequences and len(org_sequences) > 1:
                org_choices = _mycomap_org_choice_payload(org_sequences)
        has_org = bool(org_url)
        needs_org_choice = bool(org_choices)
        can_recreate_tree = bool(has_tree and (has_mycomap or has_its or has_org
                                               or needs_org_choice))
        if can_recreate_tree:
            message = (
                f"Found observation {observation_id}. It already has a "
                "Phylogenetic Tree field. Select Replace existing tree URL "
                "to build a new tree and replace the field's current URL, or "
                "Keep existing URL to leave the field alone."
            )
            if needs_org_choice:
                message += (
                    f" MycoMap.org has {len(org_sequences)} sequences for it; "
                    "choose the one to build the tree from."
                )
        elif has_tree:
            message = (
                f"Found observation {observation_id}. It already has a "
                "Phylogenetic Tree field, but it cannot be re-created because "
                "the observation has neither Mycomap BLAST Results nor a DNA "
                "Barcode ITS field."
            )
        elif needs_org_choice:
            message = (
                f"Found observation iNat # {observation_id}. It has no DNA field "
                f"on iNaturalist, but MycoMap.org has {len(org_sequences)} sequences "
                "for it. Choose the one to build the tree from."
            )
        elif has_org:
            message = (
                f"Found observation iNat # {observation_id}. It has no DNA field "
                "on iNaturalist, but MycoMap.org has its sequence; Dikarya will "
                f"build the tree from those BLAST results ({org_url})."
            )
        elif has_mycomap:
            message = (
                f"Found observation iNat # {observation_id}. Mycomap BLAST "
                "Results loaded."
            )
        elif has_its and not has_tree:
            message = (
                f"Found observation iNat # {observation_id}. Dikarya will start "
                "a Mycomap BLAST from its DNA Barcode ITS, add the results URL "
                "to iNaturalist, and build the tree when NCBI results are ready."
            )
        else:
            message = _no_sequence_message(observation_id, org_sequences)
        eligible = bool(not has_tree and (has_mycomap or has_its or has_org
                                          or needs_org_choice))
        return {
            "status": "success",
            "type": "single_observation",
            "observation_id": observation_id,
            "has_mycomap_blast_results": has_mycomap,
            "has_dna_barcode_its": has_its,
            "will_create_mycomap_blast": bool(
                has_its and not has_mycomap
            ),
            "mycomap_org_results_url": org_url,
            # Several MycoMap.org sequences: the create request must send the
            # chosen one's sequence_id as mycomap_org_sequence_id.
            "mycomap_org_sequences": org_choices,
            "needs_mycomap_org_choice": needs_org_choice,
            "has_phylogenetic_tree": has_tree,
            "phylogenetic_tree_url": tree_url or None,
            "can_recreate_phylogenetic_tree": can_recreate_tree,
            "eligible_tree_count": 1 if eligible else 0,
            "total_matching_observations": 1,
            "skipped_existing_tree_count": 1 if has_tree else 0,
            "skipped_missing_mycomap_count": (
                0 if has_mycomap or has_its or has_org or needs_org_choice else 1
            ),
            "message": message,
        }

    # A bare word can be a Dikarya tree's id or custom URL as well as an
    # iNaturalist username, a project or a genus; then the page offers the tree
    # beside the other answer.
    tree = None
    plain_word = parsed.get("type") == "plain_candidate" and not resolved_type
    if plain_word:
        tree = find_tree(parsed.get("raw"))
    try:
        resolved = resolve_inaturalist_user_or_project(parsed, preferred_type=resolved_type)
    except InatTreeError:
        if tree is None:
            raise
        resolved = {"type": "not_found"}
    if tree is not None and resolved.get("type") == "not_found" and not resolved.get("taxon_hint"):
        return tree_preview(tree)
    also_tree, tree_note = {}, ""
    if tree is not None and tree["sequence_count"] and not tree["building"]:
        also_tree = {"dikarya_tree": tree}
        tree_note = f" There is also a Dikarya tree with that name. {describe_tree(tree)}."
    if resolved.get("type") == "not_found":
        # This is an HTTP-200 preview outcome, so the ordinary failed-request
        # logger cannot see it. Record the bounded original input so an operator
        # can distinguish an actual missing account from a parser/usability bug.
        # %r escapes newlines and other controls instead of letting input forge
        # additional log lines.
        logged_input = str(raw_input)[:MAX_RAW_INPUT_LEN]
        logger.warning(
            "event=inat_tree.preview_not_found input_type=%s input_source=%s "
            "preferred_type=%s taxon_hint=%s input=%r",
            parsed.get("type") or "unknown",
            parsed.get("source") or "none",
            (resolved_type or "none").strip().lower(),
            (resolved.get("taxon_hint") or {}).get("id") or "none",
            logged_input,
        )
        if plain_word and tree is None and not TAXON_NAME_RE.match(str(raw_input).strip()):
            resolved["message"] += " No Dikarya tree has that ID or name either."
    if resolved.get("type") in ("not_found", "ambiguous"):
        return {"status": "success", **resolved, **also_tree,
                "message": f"{resolved.get('message') or ''}{tree_note}"}
    scope = resolved["scope"]
    counts = count_tree_eligible_observations(scope)
    message = _message_for_scope_counts(scope, counts)
    eligible = int(counts.get("eligible_tree_count") or 0)
    login_required = anonymous_batch_limit_exceeded(user, eligible)
    ignored_filters = scope.get("ignored_filters") or []
    if ignored_filters:
        message = (
            f"{message} The URL's {', '.join(ignored_filters)} "
            f"filter{'s were' if len(ignored_filters) > 1 else ' was'} not "
            "applied; One-Click Tree narrows a search by map area, place, "
            "taxon, date, month, year, quality grade, verifiable and captive "
            "only."
        )
    if login_required:
        message = f"{message} {anonymous_batch_limit_message(eligible)}"
    message += tree_note
    return {
        "status": "success",
        **also_tree,
        "type": scope["type"],
        "scope_value": scope.get("value"),
        "display_name": scope.get("display_name"),
        "filters": scope.get("filters") or {},
        "ignored_filters": ignored_filters,
        **counts,
        "login_required": login_required,
        "anonymous_batch_limit": ANONYMOUS_BATCH_TREE_LIMIT,
        "message": message,
    }


def find_observation_field_value_record(observation: Dict[str, Any], field_name: str) -> Optional[Dict[str, Any]]:
    """Return the OFV record for the named field, or None."""
    target = (field_name or '').strip().lower()
    for ofv in observation.get('ofvs') or []:
        name = (ofv.get('name') or '').strip().lower()
        if not name:
            of = ofv.get('observation_field') or {}
            name = (of.get('name') or '').strip().lower()
        if name == target:
            return ofv
    return None


def extract_observation_field_value(observation: Dict[str, Any], field_name: str) -> Optional[str]:
    rec = find_observation_field_value_record(observation, field_name)
    if not rec:
        return None
    val = rec.get('value')
    return None if val is None else str(val)


# Alan 9/23/26 - Answers that do not change between calls, cached in Redis so
# they survive the fork of every RQ job. A field's id is permanent; a taxon's
# ancestry changes only when iNaturalist's taxonomy does, so a day is plenty.
# A waiting job used to repeat the taxon lookup on every one-minute poll.
_LOOKUP_CACHE_KEY = "dikarya:inat:lookup:{}"
FIELD_ID_CACHE_SECONDS = 30 * 24 * 60 * 60
TAXON_GENUS_CACHE_SECONDS = 24 * 60 * 60
# An observation whose owner refused a field write, with the account setting
# ("observer" or "curators") it was refused under. The setting is re-read from
# iNaturalist before every write, so this only has to outlast one job.
_FIELDS_REFUSED_KEY = "fields_refused:{}"
FIELDS_REFUSED_CACHE_SECONDS = 7 * 24 * 60 * 60


def _cached_lookup(name: str) -> Optional[str]:
    """Return a cached lookup answer, or None when absent or Redis is down."""
    try:
        raw = _pacing_redis().get(_LOOKUP_CACHE_KEY.format(name))
    except Exception as exc:
        logger.info("iNat lookup cache read failed for %s: %s", name, exc)
        return None
    return raw.decode("utf-8") if raw is not None else None


def _store_lookup(name: str, value: str, ttl_seconds: int) -> None:
    try:
        _pacing_redis().set(_LOOKUP_CACHE_KEY.format(name), value, ex=ttl_seconds)
    except Exception as exc:
        logger.info("iNat lookup cache write failed for %s: %s", name, exc)


def get_observation_field_id_by_name(field_name: str, deadline: Optional[float] = None) -> int:
    """Look up an iNaturalist observation field's numeric ID by name.

    Uses the v1 autocomplete endpoint (the bare /v1/observation_fields
    path returns 404). Prefers an exact case-insensitive match; if none,
    falls back to the first autocomplete result for that exact query.
    """
    cache_name = f"field_id:{field_name.strip().lower()}"
    cached = _cached_lookup(cache_name)
    if cached and cached.isdigit():
        return int(cached)
    q = urllib.parse.urlencode({'q': field_name})
    payload = _http_request(f"{INAT_API_BASE}/observation_fields/autocomplete?{q}",
                            **({} if deadline is None else {"deadline": deadline}))
    results = payload.get('results') or []
    target = field_name.strip().lower()
    for r in results:
        if (r.get('name') or '').strip().lower() == target:
            _store_lookup(cache_name, str(int(r['id'])), FIELD_ID_CACHE_SECONDS)
            return int(r['id'])
    if results:
        # A fuzzy fallback is not cached: it may be the wrong field, and
        # caching it would keep it wrong after the right one is created.
        return int(results[0]['id'])
    raise InatTreeError(
        f"iNaturalist observation field '{field_name}' was not found. "
        "An admin may need to create it first.",
        status=502,
    )


# ---------------------------------------------------------------------------
# Writing back to iNaturalist (uses the site-wide OAuth/JWT token)
# ---------------------------------------------------------------------------

def set_observation_field_value(observation_id: int, field_name: str, value: str, *,
                                observation: Optional[Dict[str, Any]] = None,
                                deadline: Optional[float] = None) -> Dict[str, Any]:
    """Create or update an observation_field_value for the given observation.

    Uses the site-wide JWT (NOT the requesting user's account). If a value
    for ``field_name`` already exists on the observation, that OFV is
    updated in place rather than creating a duplicate. ``observation`` is a
    copy the caller fetched a moment ago; ``deadline`` (monotonic) bounds the
    requests to iNaturalist for a caller answering a live request.
    """
    from app.services.inaturalist_oauth_service import get_api_jwt
    within = {} if deadline is None else {"deadline": deadline}
    jwt = get_api_jwt(**within)
    obs = observation if observation is not None else fetch_observation(observation_id, **within)
    # A job writes twice (the MycoMap URL, then the tree link). When the first
    # was refused because of the observer's account setting, the second would
    # be too; skip it for as long as the observation still reports the setting
    # it was refused under.
    fields_by = str(
        ((obs.get("user") or {}).get("preferences") or {})
        .get("prefers_observation_fields_by") or ""
    )
    refused_key = _FIELDS_REFUSED_KEY.format(int(observation_id))
    if fields_by and _cached_lookup(refused_key) == fields_by:
        raise _inat_fields_refused_error()
    existing = find_observation_field_value_record(obs, field_name)
    field_id = (
        int(existing.get('observation_field', {}).get('id'))
        if existing and existing.get('observation_field', {}).get('id')
        else get_observation_field_id_by_name(field_name, **within)
    )
    body = {
        "observation_field_value": {
            "observation_id": int(observation_id),
            "observation_field_id": int(field_id),
            "value": str(value),
        }
    }
    # Dropped before the write, not after: a write that fails partway may
    # still have landed, and a stale copy must never outlive a changed field.
    _forget_reused_observation(observation_id)
    if existing and existing.get('uuid'):
        url = f"{INAT_API_BASE}/observation_field_values/{existing['uuid']}"
        method = 'PUT'
    elif existing and existing.get('id'):
        url = f"{INAT_API_BASE}/observation_field_values/{existing['id']}"
        method = 'PUT'
    else:
        url = f"{INAT_API_BASE}/observation_field_values"
        method = 'POST'
    try:
        return _http_request(url, method=method, body=body, bearer=jwt, **within) or {}
    except InatTreeError as exc:
        # Remembered only under a setting other than "anyone", so a refusal
        # iNaturalist's own data does not explain is always tried again.
        if exc.failure_code == INAT_FIELDS_REFUSED_CODE and fields_by not in ("", "anyone"):
            _store_lookup(refused_key, fields_by, FIELDS_REFUSED_CACHE_SECONDS)
        raise


def add_mycomap_blast_field_if_missing(observation_id: int, sequence: str, mycomap_url: str,
                                       *, time_budget: float = 25.0) -> Dict[str, Any]:
    """Link a finished MycoMap BLAST from the observation it was run for.

    Alan 12/30/26 - One-Click Tree already did this; the Tree Builder's MycoMap
    BLAST button now does too. Writes only when the observation has no Mycomap
    BLAST Results value and its own barcode is the sequence that was searched,
    so a request naming some other observation cannot put a link on it. Returns
    ``{"status": "added" | "exists" | "skipped" | "failed", "message": str}``
    and never raises: the search is worth having without the link.
    """
    from app.services.fasta_utils import clean_dna_sequence
    from app.services.log_context import log_degradation

    deadline = time.monotonic() + time_budget
    try:
        observation = fetch_observation(observation_id, max_attempts=1, deadline=deadline)
        if _has_nonempty_field(observation, MYCOMAP_BLAST_FIELD_NAME):
            return {"status": "exists", "message": ""}
        barcode = clean_dna_sequence(observation_barcode_value(observation) or "") or ""
        if not barcode or barcode.upper() != (clean_dna_sequence(sequence or "") or "").upper():
            logger.info("event=inat_mycomap_field.skipped observation=%s reason=sequence_differs",
                        int(observation_id))
            return {"status": "skipped", "message": ""}
        set_observation_field_value(observation_id, MYCOMAP_BLAST_FIELD_NAME, mycomap_url,
                                    observation=observation, deadline=deadline)
    except Exception as exc:
        # Only an InatTreeError's text is written for the user.
        message = str(exc) if isinstance(exc, InatTreeError) else "iNaturalist could not be updated."
        log_degradation(logger, "inat_mycomap_field_not_added", str(exc) or type(exc).__name__,
                        observation=int(observation_id), url=mycomap_url)
        return {"status": "failed", "message": message}
    logger.info("event=inat_mycomap_field.added observation=%s url=%s",
                int(observation_id), mycomap_url)
    return {"status": "added", "message": ""}


# ---------------------------------------------------------------------------
# Job creation
# ---------------------------------------------------------------------------

# Default one-click tree parameters for the iNat → tree flow. Match the
# MycoMap "One-Click Tree" card defaults so behavior is predictable.
DEFAULT_TREE_PARAMS = {
    "input_type": "fasta",
    "alignment_method": "mafft",
    "trimming_method": "trimal_gappy",
    "trim_terminal_overhangs": True,
    "tree_method": "iqtree_fast",
    "tree_model": "GTR+G",
    "bootstrap": 1000,
    "mcmc_generations": Config.DEFAULT_MCMC_GENERATIONS,
    "mcmc_stop_early": Config.DEFAULT_MCMC_STOP_EARLY,
}


def default_bootstrap_params() -> Dict[str, Any]:
    """The ``bootstrap`` entry for one-click job params, or none at all.

    Quick Tree (``iqtree_fast``) and FastTree run no bootstrap, so recording
    the generic count would put replicates that never ran into input_info.json
    and onto the job page. The key is omitted rather than set to None because
    readers call ``int(job_params.get("bootstrap", <default>))`` -- the same
    rule ``create_job`` applies to web submissions.
    """
    if DEFAULT_TREE_PARAMS["tree_method"] in ("fasttree", "iqtree_fast"):
        return {}
    return {"bootstrap": DEFAULT_TREE_PARAMS["bootstrap"]}


# Alan 12/14/26 - The engine behind every "Thorough Tree" button: what the
# advanced form sends with IQ-TREE selected and nothing else touched. MAFFT and
# trimAl are DEFAULT_TREE_PARAMS' either way; only the tree step differs. The
# worker adds --bnni to the UFBoot run. Keep in step with the browser's Thorough
# Tree payloads in sequence_entry.html.
THOROUGH_TREE_PARAMS = {
    "tree_method": "iqtree",
    "tree_model": "MFP",
    "bootstrap": 1000,
    "alrt_replicates": 1000,
}


def one_click_tree_engine_params(thorough_tree: bool = False) -> Dict[str, Any]:
    """The tree method, model and support keys for a one-click job.

    Quick Tree unless ``thorough_tree``. The iNaturalist and Mushroom Observer
    flows both build their worker payload from this, so the two cannot drift.
    """
    if thorough_tree:
        return dict(THOROUGH_TREE_PARAMS)
    return {
        "tree_method": DEFAULT_TREE_PARAMS["tree_method"],
        "tree_model": DEFAULT_TREE_PARAMS["tree_model"],
        **default_bootstrap_params(),
    }


def _report_progress(progress, message: str, icon: str = "running") -> None:
    """Send a human-readable step note to the caller's Activity Feed, if any.

    ``icon`` is one of the feed's four states (running/done/skipped/failed).
    Progress reporting is decoration: a broken callback must never fail the
    MycoMap refresh it is describing.
    """
    if not progress:
        return
    try:
        progress(message, icon=icon)
    except Exception:  # pragma: no cover - never break a job over a feed message
        logger.debug("progress callback failed for message: %s", message, exc_info=True)


def _describe_com_fetch_failure(error_text) -> str:
    """Say what went wrong when mycomap.com could not deliver a BLAST's results."""
    from app.services.mycomap_service import (
        MYCOMAP_COM_OUTAGE_STATUSES, describe_mycomap_com_outage,
    )
    text = " ".join(str(error_text or "").split())
    code = re.search(r"\bHTTP(?: Error)? (\d{3})\b", text)
    if code and int(code.group(1)) in MYCOMAP_COM_OUTAGE_STATUSES:
        return describe_mycomap_com_outage(int(code.group(1)))
    if not code and ("timed out" in text.lower() or "network error" in text.lower()):
        return describe_mycomap_com_outage()
    return ("MycoMap.com could not deliver this search's BLAST results"
            + (f" ({text[:200]})" if text else ""))


def _mycomap_sites_down_error(com_problem: str, org_problem: str) -> "InatTreeError":
    """The error for "neither MycoMap site can supply this tree right now".

    It carries the marker that makes the worker wait and retry rather than
    fail, plus the sentence its status line shows while it waits. The message
    itself is what the user reads if the wait runs out.
    """
    org_problem = " ".join(str(org_problem or "").split()).rstrip(".")
    situation = f"{com_problem}, and {org_problem}."
    return InatTreeError(
        f"{situation} Nothing was changed; rebuild this tree once MycoMap is back.",
        status=503,
        details={"mycomap_unavailable": True,
                 "mycomap_unavailable_message": situation},
    )


def _switch_to_mycomap_org(observation_id, com_blast_id, com_problem: str, progress=None):
    """Find MycoMap.org's copy of mycomap.com search r<com_blast_id>.

    Alan 11/30/26 - mycomap.com returned Cloudflare 522s for hours and every
    iNat tree failed (ma7v, 1c9p, xoqe), although MycoMap.org mirrors the same
    sequences and BLAST results. Returns ``(org_url, org_reference)``; when
    MycoMap.org cannot stand in, raises an InatTreeError the worker waits out.
    """
    from app.services.mycomap_org_service import OrgResultError, mirror_of_com_blast
    from app.services.mycomap_service import resolve_mycomap_result_reference

    try:
        sequence_id = mirror_of_com_blast(f"inat:{observation_id}", com_blast_id)
        if not sequence_id:
            raise _mycomap_sites_down_error(
                com_problem,
                f"MycoMap.org has no copy of this BLAST search (r{com_blast_id}) "
                "to use instead",
            )
        org_url = f"https://mycomap.org/blast-results/{observation_id}/{sequence_id}"
        org_reference = resolve_mycomap_result_reference(org_url)
    except OrgResultError as exc:
        raise _mycomap_sites_down_error(com_problem, str(exc)) from exc
    logger.warning(
        "event=mycomap.com_unavailable_using_org observation_id=%s com_blast_id=%s "
        "org_sequence_id=%s org_result_id=%s reason=%s",
        observation_id, com_blast_id, sequence_id, org_reference["result_id"], com_problem,
    )
    _report_progress(
        progress,
        f"{com_problem}. Using MycoMap.org's copy of the same BLAST search "
        f"(r{com_blast_id}) instead.",
    )
    return org_url, org_reference


def _record_mycomap_org_fallback(details: Dict[str, Any], com_url, org_url,
                                 com_blast_id, com_problem: str) -> None:
    """Remember the switch, so a resumed pass stays on MycoMap.org, and say so."""
    details["mycomap_org_fallback"] = {
        "com_url": com_url, "org_url": org_url,
        "com_blast_id": str(com_blast_id), "reason": com_problem,
    }
    warning = (f"{com_problem}, so this tree was built from MycoMap.org's copy "
               f"of the same BLAST search (r{com_blast_id}).")
    details["warnings"] = list(dict.fromkeys(
        list(details.get("warnings") or []) + [warning]
    ))


def _refresh_mycomap_blast_results(blast_id: str, *, rebuild_ncbi_blast: bool = False,
                                   rebuild_local_blast: bool = True,
                                   mycomap_local_limit=None,
                                   mycomap_ncbi_limit=None,
                                   progress=None,
                                   mycomap_url: Optional[str] = None) -> Dict[str, Any]:
    """Refresh MycoMap BLAST results before importing FASTA for a tree job.

    The automatic local refresh is best-effort so a missing API key or a
    transient MycoMap failure cannot break trees that can still use the saved
    result set. An explicitly requested NCBI refresh remains strict.
    """
    from app.services.mycomap_service import (
        MycoMapComUnavailable,
        MycoMapRerunError,
        rerun_mycomap_result,
        resolve_mycomap_result_reference,
        validate_mycomap_rerun_limit,
    )
    from app.services.mycomap_org_service import OrgResultError, status as org_status

    reference = (resolve_mycomap_result_reference(mycomap_url)
                 if mycomap_url else None)
    if reference is None:
        reference = {"provider": "com", "result_id": blast_id}
    org_before_dates = {}
    if reference["provider"] == "org":
        before = org_status(reference["result_id"])
        org_before_dates = {
            source: (before.get(source) or {}).get("xml_date")
            for source in ("local", "ncbi")
        }

    local_limit, local_error = validate_mycomap_rerun_limit(mycomap_local_limit, "local")
    if local_error:
        raise MycoMapRerunError(local_error)
    ncbi_limit, ncbi_error = validate_mycomap_rerun_limit(mycomap_ncbi_limit, "ncbi")
    if ncbi_error:
        raise MycoMapRerunError(ncbi_error)

    result: Dict[str, Any] = {
        "local_limit": local_limit,
        "ncbi_limit": ncbi_limit,
        "local": None,
        "local_status": "skipped" if not rebuild_local_blast else "pending",
        "warnings": [],
    }
    if rebuild_local_blast:
        # Alan 8/31/26 - The local rerun is a synchronous MycoMap round trip that can
        # take a while; without these the Activity Feed sits silent on the input step.
        _report_progress(
            progress,
            f"Refreshing MycoMap local BLAST results (top {local_limit})...",
        )
        try:
            result["local"] = rerun_mycomap_result(reference, "local", local_limit)
            result["local_status"] = "queued" if reference["provider"] == "org" else "completed"
            # MycoMap.org only accepts the rerun here and runs it later; its
            # line is reported once the wait below knows the outcome.
            if reference["provider"] != "org":
                _report_progress(
                    progress, "MycoMap local BLAST results refreshed.", icon="done"
                )
        except MycoMapComUnavailable:
            # mycomap.com is down, not just refusing the rerun. The saved
            # results live on the same server, so there is nothing to fall
            # back to there; prepare_inat_tree_job switches to MycoMap.org.
            raise
        except (MycoMapRerunError, OrgResultError) as exc:
            warning = (
                "MycoMap local BLAST could not be refreshed; Dikarya will use "
                f"the saved MycoMap results instead. {exc}"
            )
            logger.warning("%s blast_id=%s", warning, blast_id)
            result["local_status"] = "failed"
            result["local_error"] = str(exc)
            result["warnings"].append(warning)
    if rebuild_ncbi_blast:
        _report_progress(
            progress,
            f"Requesting a MycoMap NCBI BLAST rebuild (top {ncbi_limit})...",
        )
        result["ncbi"] = rerun_mycomap_result(reference, "ncbi", ncbi_limit)
        result["ncbi_status"] = "queued"
        if reference["provider"] != "org":
            # Starts the clock for mycomap_ncbi_rerun_still_pending()'s
            # backing-off checks (MycoMap.org reruns have their own wait).
            result["ncbi_rerun_requested_at"] = time.time()
    result["provider"] = reference["provider"]
    result["result_id"] = reference["result_id"]
    if reference["provider"] == "org":
        result["org_before_dates"] = org_before_dates
        result["org_wait_sources"] = [
            source for source, requested in (("local", rebuild_local_blast),
                                             ("ncbi", rebuild_ncbi_blast))
            if requested and (source != "local" or result["local_status"] == "queued")
        ]
        # Alan 10/24/26 - A MycoMap.org local rerun publishes in ~3.4 s, but
        # this path deferred straight to the worker's next check, so every
        # iNat/MO tree that refreshed MycoMap.org waited a full minute (awgr).
        # Check in place first, as the browser's refresh task already does.
        if "local" in result["org_wait_sources"]:
            from app.services.mycomap_org_service import wait_for_local_rerun
            outcome, elapsed, checks = wait_for_local_rerun(result)
            logger.info(
                "event=mycomap_org.local_rerun_wait outcome=%s elapsed_seconds=%.1f "
                "checks=%s result_id=%s",
                outcome, elapsed, checks, reference["result_id"],
            )
            if outcome == "ready":
                _report_progress(
                    progress, "MycoMap local BLAST results refreshed.", icon="done"
                )
            elif outcome == "deferred":
                _report_progress(
                    progress,
                    "MycoMap.org accepted the local BLAST refresh; it is still running.",
                )
            elif outcome == "failed":
                _report_progress(
                    progress,
                    "MycoMap local BLAST could not be refreshed; Dikarya will use "
                    "the saved MycoMap results instead.",
                    icon="failed",
                )
            else:  # "error": the check itself failed; the deferred wait retries it.
                _report_progress(
                    progress,
                    "MycoMap.org could not be checked yet; Dikarya will check the "
                    "local BLAST refresh again shortly.",
                )
    return result


DNA_BARCODE_ITS_FIELD_NAME = "DNA Barcode ITS"
# Alan 11/29/26 - iNaturalist's generic "DNA Barcode" field (id 3949) holds a
# barcode on some observations that have no "DNA Barcode ITS" (2026-11-23:
# 336100524, a 617 bp ITS, was refused as having no sequence).
DNA_BARCODE_FIELD_NAME = "DNA Barcode"


def observation_barcode_field(observation: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """``(value, field_name)``: observation_barcode_value plus the field it came from."""
    from app.services.fasta_utils import clean_dna_sequence
    its = extract_observation_field_value(observation, DNA_BARCODE_ITS_FIELD_NAME)
    if its and clean_dna_sequence(its):
        return its, DNA_BARCODE_ITS_FIELD_NAME
    generic = extract_observation_field_value(observation, DNA_BARCODE_FIELD_NAME)
    if generic and clean_dna_sequence(generic):
        logger.info("event=inat.barcode_from_generic_field field=%s",
                    DNA_BARCODE_FIELD_NAME)
        return generic, DNA_BARCODE_FIELD_NAME
    return its, DNA_BARCODE_ITS_FIELD_NAME


def observation_barcode_value(observation: Dict[str, Any]) -> Optional[str]:
    """The observation's raw barcode text: its DNA Barcode ITS when that holds
    usable DNA, else its generic DNA Barcode when that does, else whatever the
    ITS field holds (so an unusable ITS value is still reported as such)."""
    return observation_barcode_field(observation)[0]


def sequence_has_its_landmark(sequence: str) -> bool:
    """True when ``sequence`` carries an ITS landmark on either strand.

    The ORIENT motifs (ITS1-F site, 5.8S core, ITS4 site) within CORE_MAX_MM
    mismatches. A generic "DNA Barcode" field can hold any marker (LSU, TEF1,
    RPB2...), so it is treated as ITS only with this evidence.
    """
    from app.services.orientation_service import (
        CORE_MAX_MM, FWD_MOTIFS, REV_MOTIFS, best_hit,
    )
    seq = str(sequence or "")
    return any(best_hit(seq, motif, CORE_MAX_MM) is not None
               for motif in list(FWD_MOTIFS) + list(REV_MOTIFS))


def observation_barcode_is_its(observation: Dict[str, Any]) -> bool:
    """Whether the observation's barcode may be treated as ITS: it came from
    the DNA Barcode ITS field, or from the generic field with an ITS landmark."""
    from app.services.fasta_utils import clean_dna_sequence
    value, field = observation_barcode_field(observation)
    if field == DNA_BARCODE_ITS_FIELD_NAME:
        return True
    return sequence_has_its_landmark(clean_dna_sequence(value or "") or "")


GENBANK_ACCESSION_RE = re.compile(r"^[A-Z]{1,3}_?[0-9]{5,9}(?:\.[0-9]+)?$")


def _normalize_dna_for_match(text: str) -> str:
    """Uppercase + strip everything that isn't a DNA / IUPAC nucleotide letter.

    Used only for source-sequence comparison; the cleaned sequence we
    actually splice into the tree input goes through clean_dna_sequence so
    it follows the same rules as the rest of the pipeline.
    """
    if not text:
        return ""
    return re.sub(r"[^ACGTNRYSWKMBDHV]", "", str(text).upper())


def _dna_matches_with_terminal_overhangs(first: str, second: str) -> bool:
    """Return true when normalized sequences differ only by terminal overhangs."""
    first_norm = _normalize_dna_for_match(first)
    second_norm = _normalize_dna_for_match(second)
    if not first_norm or not second_norm:
        return False
    return first_norm in second_norm or second_norm in first_norm


def _other_observation_references(name: str, observation_id: int,
                                  record: Optional[Dict[str, Any]] = None) -> List[str]:
    """Observation references in ``name`` that are not this iNat observation.

    The compact ``MO123456`` form is shape-identical to a GenBank accession,
    and an accession is not a competing observation, so it is ignored -- unless
    ``record`` (the hit's own fields) shows an observation source, such as a
    MycoMap local hit, whose ``MO123456`` is a Mushroom Observer number.
    """
    from app.services.mycomap_service import extract_mycomap_observation_references
    from app.services.sequence_dedup_service import record_provenance
    own = f"inat:{int(observation_id)}"
    allow_compact_mo = (record is not None
                        and record_provenance(str(name or ""), record) == "observation")
    return [
        ref for ref in extract_mycomap_observation_references(
            str(name or ""), allow_compact_mo=allow_compact_mo)
        if ref != own
    ]


def _name_has_observation_id(name: str, observation_id: int) -> bool:
    """Whether a tip label names this iNaturalist observation.

    An explicit iNaturalist reference ("iNat123456", "inat:123456", an
    observations URL) always counts. A bare number counts only when it is not
    glued to letters (so the digits inside the accession "AB123456" do not),
    has at least six digits, and the label names no other observation --
    MycoMap sample labels embed the number as "...-DIK-A55-238849364-...".
    """
    if not name or not observation_id:
        return False
    from app.services.mycomap_service import extract_mycomap_observation_references
    text = str(name)
    refs = extract_mycomap_observation_references(text, allow_compact_mo=False)
    if f"inat:{int(observation_id)}" in refs:
        return True
    obs_id = str(int(observation_id))
    if len(obs_id) < 6 or _other_observation_references(text, observation_id):
        return False
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(obs_id)}(?!\d)", text))


def _name_has_inat_token(name: str, observation_id: int) -> bool:
    if not name or not observation_id:
        return False
    token = f"iNat{int(observation_id)}"
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![0-9])",
                          str(name), re.IGNORECASE))


def _extract_genbank_accession(name: str) -> str:
    first = str(name or "").split()[0] if str(name or "").split() else ""
    if GENBANK_ACCESSION_RE.match(first):
        return first
    return ""


def _source_tip_label_with_inat(name: str, observation_id: int) -> str:
    original = str(name or "").strip()
    inat_token = f"iNat{int(observation_id)}"
    if not original:
        return inat_token
    parts = original.split(None, 1)
    if _name_has_inat_token(original, observation_id):
        return original
    if _extract_genbank_accession(original):
        rest = parts[1] if len(parts) > 1 else ""
        return f"{parts[0]} {inat_token} {rest}".strip()
    return f"{inat_token} {original}".strip()


def _source_display_label_for_tip(tip_name: str, source_label: str,
                                  observation_id: int) -> str:
    """Keep an accession in the visible iNat source label when one exists."""
    source_label = _clean_display_text(source_label)
    if not source_label:
        return source_label
    accession = _extract_genbank_accession(tip_name)
    if accession and source_label.split()[0:1] != [accession]:
        return f"{accession} {source_label}"
    if observation_id and not _name_has_inat_token(source_label, observation_id):
        return _source_tip_label_with_inat(source_label, observation_id)
    return source_label


def _find_observation_source_tip_name(sequences: List[Dict[str, Any]],
                                      observation_id: int) -> Optional[str]:
    """Return the best existing tip name that appears to belong to the observation.

    Prefer a raw MycoMap tip that embeds the numeric observation ID but is not
    already an `iNat<id>` label. This avoids creating a second synthetic tip
    when the source observation is already represented in the imported BLAST
    results.
    """
    if not observation_id:
        return None
    obs_id = str(int(observation_id))
    inat_prefix = f"iNat{obs_id}"
    for s in sequences:
        name = str(s.get("name") or "").strip()
        if not name or name.startswith(inat_prefix):
            continue
        if _CONTAMINANT_LABEL_RE.search(name):
            continue
        if _name_has_observation_id(name, observation_id):
            return name
    return None


# Fields naming the observation's own GenBank record or voucher. Exact names only:
# "genbank name", for one, holds the closest match, which is another collection.
INAT_GENBANK_FIELD_NAMES = (
    "Genbank Accession Number", "Genbank Accession Number:",
    "GenBank number (URL)", "GenBank URL (ITS)", "GenBank #", "GenBank",
)
INAT_VOUCHER_FIELD_NAMES = (
    "Voucher Number(s)", "Voucher Number", "Voucher #",
    "Herbarium Catalog Number", "Accession Number",
)


def _observation_field_values(observation: Dict[str, Any],
                              field_names: Tuple[str, ...]) -> List[str]:
    values = (extract_observation_field_value(observation, name) for name in field_names)
    return [value.strip() for value in values if value and value.strip()]


def _observation_genbank_accessions(observation: Dict[str, Any]) -> List[str]:
    """Accessions in the observation's GenBank fields (plain, listed or in a URL)."""
    from app.services.fasta_utils import is_genbank_accession
    return [
        token.upper()
        for value in _observation_field_values(observation, INAT_GENBANK_FIELD_NAMES)
        for token in re.split(r"[^A-Za-z0-9_.]+", value)
        if is_genbank_accession(token)
    ]


def _observation_vouchers(observation: Dict[str, Any]) -> List[str]:
    """Voucher and herbarium numbers from the observation's fields."""
    return [
        part.strip()
        for value in _observation_field_values(observation, INAT_VOUCHER_FIELD_NAMES)
        for part in re.split(r"[,;\n]+", value) if part.strip()
    ]


def _maybe_add_inat_its_sequence(observation: Dict[str, Any], observation_id: int,
                                  sequences: List[Dict[str, Any]],
                                  barcode_is_query: bool = False,
                                  ) -> Tuple[Optional[str], Optional[str]]:
    """Ensure the observation's `DNA Barcode ITS` is represented in the tree.

    Returns ``(added_name, matched_name)``:
      - ``added_name``: header of a new record appended to ``sequences``,
        or None if nothing was added.
      - ``matched_name``: name of an existing MycoMap result whose
        sequence matches the ITS field and which is linked to the observation
        by number (terminal overhangs allowed), accession or voucher, or None.
        Matching DNA alone never relabels a record.
    When ``matched_name`` is set the existing record is left in place
    (no duplicate); the highlighter colors it blue using this metadata.

    A barcode from the generic "DNA Barcode" field is labelled by that field,
    and is appended only when it shows an ITS landmark or is itself the query
    of the search being imported (``barcode_is_query``) -- never added to
    someone else's ITS search on the assumption that it is ITS.
    """
    raw_its, barcode_field = observation_barcode_field(observation)
    if not raw_its:
        return None, None
    from app.services.fasta_utils import clean_dna_sequence
    cleaned = clean_dna_sequence(raw_its) or ""
    if not cleaned:
        return None, None
    its_norm = _normalize_dna_for_match(cleaned)
    if not its_norm:
        return None, None

    source_sequence_matches = []
    for idx, s in enumerate(sequences):
        name = str(s.get("name") or "").strip()
        if not name or _CONTAMINANT_LABEL_RE.search(name):
            continue
        if not _name_has_observation_id(name, observation_id):
            continue
        if _dna_matches_with_terminal_overhangs(s.get("sequence") or "", its_norm):
            source_sequence_matches.append((idx, s))

    if source_sequence_matches:
        def source_match_score(item: Tuple[int, Dict[str, Any]]) -> Tuple[int, int, int]:
            idx, seq = item
            name = str(seq.get("name") or "")
            accession_penalty = 0 if _extract_genbank_accession(name) else 1
            synthetic_penalty = 1 if name.startswith(f"iNat{int(observation_id)}") else 0
            return accession_penalty, synthetic_penalty, idx

        keep_idx, keep_seq = sorted(source_sequence_matches, key=source_match_score)[0]
        keep_name = _source_tip_label_with_inat(keep_seq.get("name") or "", observation_id)
        keep_seq["name"] = keep_name
        remove_indexes = {idx for idx, _seq in source_sequence_matches if idx != keep_idx}
        if remove_indexes:
            sequences[:] = [
                seq for idx, seq in enumerate(sequences)
                if idx not in remove_indexes
            ]
        return None, keep_name

    source_tip_name = _find_observation_source_tip_name(sequences, observation_id)
    if source_tip_name:
        return None, source_tip_name

    from app.services.sequence_dedup_service import record_is_linked_to_observation
    own_accessions = _observation_genbank_accessions(observation)
    own_vouchers = _observation_vouchers(observation)
    for s in sequences:
        if _CONTAMINANT_LABEL_RE.search(str(s.get("name") or "")):
            continue
        if _normalize_dna_for_match(s.get("sequence") or "") == its_norm:
            # Identical DNA is not shared provenance: a record that names a
            # different observation is another collection, so it keeps its
            # label and the source is added as its own record below.
            if _other_observation_references(s.get("name") or "", observation_id, s):
                continue
            # Nor is it when the record names no observation at all.
            if not record_is_linked_to_observation(
                    str(s.get("name") or ""), s, own_accessions, own_vouchers):
                continue
            # Rename the matching tip so the iNaturalist observation # is
            # visible directly in the tree label. The first token (usually
            # a GenBank accession) is preserved; iNat<id> is inserted
            # right after it. Example:
            #   "OQ256154 Beauveria sp. DAVFP-29733 British Columbia CA"
            # becomes
            #   "OQ256154 iNat360934883 Beauveria sp. DAVFP-29733 ..."
            original = str(s.get("name") or "")
            new_name = _source_tip_label_with_inat(original, observation_id)
            s["name"] = new_name
            return None, new_name
    if (barcode_field != DNA_BARCODE_ITS_FIELD_NAME and not barcode_is_query
            and not sequence_has_its_landmark(cleaned)):
        logger.info(
            "event=inat_tree.generic_barcode_not_added observation_id=%s field=%s "
            "reason=no_its_landmark", observation_id, barcode_field,
        )
        return None, None
    # Name with the iNat<id> token so the highlighter colors it blue.
    name = f"iNat{int(observation_id)} (observation {barcode_field})"
    sequences.append({
        "name": name,
        "sequence": cleaned,
        "source": "inaturalist",
        "hit_source": "inat_observation",
        "identity": None,
        "query_cover": None,
        "subject_cover": None,
        "blast_metrics_available": False,
    })
    return name, None


def _apply_inat_genus_check(observation: Dict[str, Any], observation_id: int,
                            sequences: List[Dict[str, Any]], genus: str,
                            ) -> Dict[str, str]:
    """Use iNaturalist's name where MycoMap files the source under another genus.

    MycoMap can hold a wrong Species Name for the observation a tree is for
    (job 7l55: a Panaeolus filed as Hypomyces). That name reaches the source
    tip, the automatic title, and -- through prefer_local_mycomap_taxa() --
    GenBank records with the same DNA. Edits ``sequences`` in place and returns
    ``{old name: new name}``.

    A community ID alone does not override MycoMap, whose name usually comes
    from the DNA: the observation's own species-name field, or the GenBank name
    MycoMap's replaced, has to give iNaturalist's genus too.
    """
    if not genus:
        return {}

    def same_genus(taxon: Any) -> bool:
        return _extract_genus_from_scientific_label(taxon).casefold() == genus.casefold()

    sources = [
        s for s in sequences
        if _extract_genus_from_scientific_label(s.get("taxon"))
        and not same_genus(s.get("taxon"))
        and _name_has_observation_id(str(s.get("name") or ""), observation_id)
        and not _CONTAMINANT_LABEL_RE.search(str(s.get("name") or ""))
    ]
    if not sources:
        return {}
    wrong_taxa = {str(s["taxon"]).casefold() for s in sources}

    def has_source_dna(record: Dict[str, Any]) -> bool:
        # Another collection can carry the same MycoMap name; the GenBank record
        # with that collection's DNA says nothing about this observation.
        from app.services.mycomap_service import _IUPAC_COMPLEMENT
        dna = _normalize_dna_for_match(record.get("sequence") or "")
        return any(
            _dna_matches_with_terminal_overhangs(strand, s.get("sequence") or "")
            for s in sources for strand in (dna, dna.translate(_IUPAC_COMPLEMENT)[::-1])
        )

    copied = [
        s for s in sequences
        if same_genus(s.get("taxon_before_local_match"))
        and str(s.get("taxon") or "").casefold() in wrong_taxa
        and has_source_dna(s)
    ]
    if not copied and not same_genus(_extract_inat_species_field_label(observation)):
        logger.info(
            "event=inat_tree.genus_conflict_kept observation_id=%s inat_genus=%s "
            "mycomap_taxa=%s reason=community_id_only",
            observation_id, genus, sorted({str(s["taxon"]) for s in sources}),
        )
        return {}

    inat_taxon = _extract_inat_species_label(observation)
    if not same_genus(inat_taxon):
        inat_taxon = f"{genus} sp."
    # A GenBank record gets its own earlier name back, never iNaturalist's.
    changes = [(s, s["taxon_before_local_match"]) for s in copied]
    changes += [(s, inat_taxon) for s in sources
                if not any(s is other for other in copied)]
    renamed = {}
    for record, new_taxon in changes:
        old_name, old_taxon = str(record.get("name") or ""), str(record["taxon"])
        if old_taxon not in old_name:
            continue
        new_name = old_name.replace(old_taxon, new_taxon, 1)
        record["name"], record["taxon"] = new_name, new_taxon
        if record.get("display_label") == old_name:
            record["display_label"] = new_name
        renamed[old_name] = new_name
        logger.warning(
            "event=inat_tree.genus_conflict_corrected observation_id=%s "
            "inat_genus=%s mycomap_taxon=%r new_taxon=%r old_name=%r",
            observation_id, genus, old_taxon, new_taxon, old_name,
        )
    return renamed


def _ensure_chosen_mycomap_org_sequence(observation_id: int, sequence_id: str,
                                        sequences: List[Dict[str, Any]]
                                        ) -> Tuple[Optional[str], Optional[str]]:
    """Make sure the MycoMap.org sequence the tree was built for is a tip.

    For an observation with no DNA field the tree runs on one MycoMap.org
    sequence's BLAST, but nothing guarantees that BLAST lists the sequence
    itself, so the tree could hold references alone -- or the highlighter could
    pick a sibling sequence of the same observation. Returns ``(added_name,
    matched_name)`` with the same meaning as _maybe_add_inat_its_sequence.
    """
    wanted = str(sequence_id or "").strip()
    if not re.fullmatch(r"\d{1,12}", wanted):
        return None, None
    token = re.compile(rf"(?<![\w#])MycoMap#{wanted}(?!\d)")
    for s in sequences:
        if (str(s.get("mycomap_sequence_id") or "") == wanted
                or token.search(str(s.get("name") or ""))):
            return None, str(s.get("name") or "")

    from app.services.mycomap_org_service import OrgResultError, fetch_sequence
    try:
        record = fetch_sequence(wanted)
    except OrgResultError as exc:
        # A refused key (401/403) is a 502 too, but not retryable: report it
        # rather than have the worker wait out an outage that is not one.
        if exc.status in (429, 502, 503) and getattr(exc, "retryable", True):
            raise InatTreeError(str(exc), status=503,
                                details={"mycomap_unavailable": True}) from exc
        raise InatTreeError(
            f"MycoMap.org sequence {wanted}, chosen for observation "
            f"{observation_id}, could not be read: {exc}",
            status=422, failure_code="inat_tree_mycomap_org_choice_invalid",
        ) from exc

    chosen_norm = _normalize_dna_for_match(record.get("sequence") or "")
    for s in sequences:
        name = str(s.get("name") or "")
        if (chosen_norm and _name_has_observation_id(name, observation_id)
                and not _CONTAMINANT_LABEL_RE.search(name)
                and _dna_matches_with_terminal_overhangs(s.get("sequence") or "", chosen_norm)):
            return None, name

    record = dict(record)
    name = str(record.get("name") or f"MycoMap#{wanted}")
    if not _name_has_observation_id(name, observation_id):
        name = f"{name} iNat{int(observation_id)}"
    record["name"] = name
    record.setdefault("identity", None)
    record.setdefault("query_cover", None)
    record.setdefault("subject_cover", None)
    record.setdefault("blast_metrics_available", False)
    sequences.append(record)
    logger.info(
        "event=inat_tree.mycomap_org_sequence_added observation_id=%s sequence_id=%s",
        observation_id, wanted,
    )
    return name, None


def _clean_display_text(value: Any) -> str:
    """Normalize a free-form string for use in a tree tip label."""
    if value is None:
        return ""
    # Strip HTML/attribute-hazard characters (< > ") but KEEP single quotes:
    # provisional fungal names use them, e.g. Pluteus sp. 'flammasilvae'.
    text = re.sub(r'[<>"]', "", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text.strip(" ,;:-_")


INAT_SPECIES_NAME_FIELD_NAMES = (
    "Species Name Override",
    "Provisional Species Name",
    "Tagged NZ Fungal Species",
    "Barcode Inferred Species or Name",
)


def _extract_inat_species_field_label(observation: Dict[str, Any]) -> str:
    """Return the most specific saved species-of-interest field value."""
    for field_name in INAT_SPECIES_NAME_FIELD_NAMES:
        value = extract_observation_field_value(observation, field_name)
        if value:
            cleaned = _clean_display_text(value)
            if cleaned:
                return cleaned
    return ""


def _extract_inat_species_label(observation: Dict[str, Any]) -> str:
    """Return the best scientific-name-like label for an iNat observation."""
    field_label = _extract_inat_species_field_label(observation)
    if field_label:
        return field_label

    taxon = observation.get("taxon") or {}
    if isinstance(taxon, dict):
        for key in ("name", "preferred_common_name"):
            cleaned = _clean_display_text(taxon.get(key))
            if cleaned:
                return cleaned
    return ""


def _extract_genus_from_scientific_label(value: Any) -> str:
    """Extract a leading fungal genus from a scientific-name-like label."""
    cleaned = _clean_display_text(value)
    if not cleaned:
        return ""
    parts = cleaned.split()
    if parts and parts[0] == "×":
        parts = parts[1:]
    if not parts:
        return ""
    candidate = parts[0].strip("()[]{}.,;:")
    if re.fullmatch(r"[A-Z][A-Za-z-]+", candidate):
        return candidate
    return ""


def _extract_inat_genus(observation: Dict[str, Any]) -> str:
    """Return the observation's genus without mistaking a higher rank for one."""
    field_label = _extract_inat_species_field_label(observation)
    if field_label:
        genus = _extract_genus_from_scientific_label(field_label)
        if genus:
            return genus

    taxon = observation.get("taxon") or {}
    if not isinstance(taxon, dict):
        return ""

    taxon_name = _clean_display_text(taxon.get("name"))
    taxon_rank = _clean_display_text(taxon.get("rank")).casefold()
    if taxon_rank in {"genus", "subgenus"}:
        genus = _extract_genus_from_scientific_label(taxon_name)
        if genus:
            return genus
    if " " in taxon_name:
        genus = _extract_genus_from_scientific_label(taxon_name)
        if genus:
            return genus

    for ancestor in reversed(taxon.get("ancestors") or []):
        if not isinstance(ancestor, dict):
            continue
        if _clean_display_text(ancestor.get("rank")).casefold() != "genus":
            continue
        genus = _extract_genus_from_scientific_label(ancestor.get("name"))
        if genus:
            return genus
    return ""


def _extract_genus_from_inat_tip(value: Any, observation_id: int) -> str:
    """Extract the first scientific token following an exact iNat ID token."""
    cleaned = _clean_display_text(value)
    if not cleaned:
        return ""
    match = re.search(
        rf"(?<![A-Za-z0-9])iNat{int(observation_id)}(?![0-9])\s+([^\s]+)",
        cleaned,
        re.IGNORECASE,
    )
    return _extract_genus_from_scientific_label(match.group(1)) if match else ""


def _resolve_inat_genus(observation: Dict[str, Any], observation_id: int,
                        source_tip_name: Optional[str] = None) -> str:
    """Resolve a genus from fields, current taxonomy, ancestry, or source tip."""
    genus = _extract_inat_genus(observation)
    taxon = observation.get("taxon") or {}
    taxon_id = taxon.get("id") if isinstance(taxon, dict) else None
    if not genus and taxon_id:
        cache_name = f"taxon_genus:{int(taxon_id)}"
        cached = _cached_lookup(cache_name)
        try:
            if cached is not None:
                genus = cached
            else:
                payload = _http_request(f"{INAT_API_BASE}/taxa/{int(taxon_id)}")
                results = (payload or {}).get("results") or []
                if results:
                    genus = _extract_inat_genus({"taxon": results[0]})
                    # An empty answer is cached too: a taxon above genus
                    # rank has no genus however often it is asked.
                    _store_lookup(cache_name, genus or "", TAXON_GENUS_CACHE_SECONDS)
        except InatTreeError as exc:
            # A bulk job defers on a 429 and resolves the genus next pass;
            # swallowing it would title the tree "Genus pending" for good.
            if exc.status == 429 and _in_bulk_job():
                raise
            logger.warning(
                "Could not resolve genus ancestry for iNaturalist observation %s: %s",
                observation_id,
                exc,
            )
        except Exception as exc:
            logger.warning(
                "Could not resolve genus ancestry for iNaturalist observation %s: %s",
                observation_id,
                exc,
            )
    if not genus and source_tip_name:
        genus = _extract_genus_from_inat_tip(source_tip_name, observation_id)
    return genus


def _build_inat_job_title(observation_id: int, genus: Optional[str] = None) -> str:
    """Build the user-facing job title for one iNaturalist tree."""
    genus_label = _extract_genus_from_scientific_label(genus) or "Genus pending"
    return f"iNat # {int(observation_id)} - {genus_label} → Phylogenetic Tree"


def _extract_inat_location_label(observation: Dict[str, Any]) -> str:
    """Return a compact place label like `Pike Co. MS US`.

    Uses iNaturalist's standardized places (derived from the coordinates) and
    falls back to parsing the observer's free-text place_guess.
    """
    from app.services.inaturalist_places import location_label_for_observation
    return location_label_for_observation(observation)


def _build_inat_source_display_name(observation: Dict[str, Any], observation_id: int) -> str:
    """Build the concise source-tip label used in the tree viewer."""
    parts = [f"iNat{int(observation_id)}"]
    species = _extract_inat_species_label(observation)
    if species:
        parts.append(species)
    location = _extract_inat_location_label(observation)
    if location:
        parts.append(location)
    return " ".join(parts)


def _build_fasta_text(sequences: List[Dict[str, Any]]) -> str:
    parts = []
    for s in sequences:
        name = (s.get('name') or '').strip()
        seq = (s.get('sequence') or '').strip()
        if not name or not seq:
            continue
        parts.append(f">{name}\n{seq}\n")
    return ''.join(parts)


def _deep_search_query(observation: Dict[str, Any], observation_id: int,
                       sequences: List[Dict[str, Any]], barcode_is_query: bool) -> str:
    """The observation's own sequence of the gene that was searched, or "".

    A saved search need not be of the barcode: it can be of another gene, and a
    deeper search of the barcode would then fill the tree with the wrong one. Its
    hits hold the observation's own record of that gene when MycoMap has it.
    """
    from app.services.fasta_utils import clean_dna_sequence
    barcode = clean_dna_sequence(observation_barcode_value(observation) or "") or ""
    if barcode and barcode_is_query:
        return barcode
    own = next((str(sequence.get("sequence") or "") for sequence in sequences
                if _name_has_observation_id(str(sequence.get("name") or ""), observation_id)), "")
    if own:
        return own
    # Without one, only a search whose hits are ITS as well can be the barcode's.
    hits_are_its = any(sequence_has_its_landmark(str(sequence.get("sequence") or ""))
                       for sequence in sequences[:10])
    return barcode if hits_are_its and observation_barcode_is_its(observation) else ""


def _build_sequence_metadata(sequences: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Preserve MycoMap header provenance separately from rendered tip labels."""
    metadata = []
    for sequence in sequences:
        name = _clean_display_text(sequence.get('name'))
        if not name:
            continue
        metadata.append({
            'name': name,
            'fasta_header': name,
            'organism': _clean_display_text(sequence.get('organism')),
            'source': _clean_display_text(sequence.get('source')),
            'hit_source': _clean_display_text(sequence.get('hit_source')),
            'location': _clean_display_text(sequence.get('location')),
            'raw_fasta_header': str(sequence.get('raw_fasta_header') or ''),
            'raw_ncbi_description': str(sequence.get('raw_ncbi_description') or ''),
            'mycomap_header_format': _clean_display_text(
                sequence.get('mycomap_header_format')
            ),
            'internal_id': _clean_display_text(sequence.get('internal_id')),
            'display_label': _clean_display_text(sequence.get('display_label')),
            'accession': _clean_display_text(sequence.get('accession')),
            'taxon': _clean_display_text(sequence.get('taxon')),
            'raw_mycomap_taxon': str(sequence.get('raw_mycomap_taxon') or ''),
            'voucher': _clean_display_text(sequence.get('voucher')),
            'mycomap_sequence_id': sequence.get('mycomap_sequence_id'),
            # Alan 11/9/26 - Where a curator-labelled MycoMap record came from,
            # shown in the viewer's tip menu.
            'mycomap_record_id': _clean_display_text(sequence.get('mycomap_record_id'))[:100],
            'mycomap_dataset': _clean_display_text(sequence.get('mycomap_dataset'))[:300],
            'mycomap_type_status': _clean_display_text(sequence.get('mycomap_type_status'))[:40],
            'mycomap_type_material': _clean_display_text(sequence.get('mycomap_type_material'))[:200],
            'occurrence': sequence.get('occurrence'),
            'identity': sequence.get('identity'),
            'query_cover': sequence.get('query_cover'),
            'subject_cover': sequence.get('subject_cover'),
            'blast_metrics_available': bool(sequence.get('blast_metrics_available')),
        })
    return metadata


def _build_inat_tree_job_params(observation_id: int, mycomap_url: str,
                                payload: Dict[str, Any],
                                sequences: List[Dict[str, Any]],
                                genus: Optional[str] = None,
                                thorough_tree: bool = False) -> Dict[str, Any]:
    """Build the normal phylogeny-worker payload from imported MycoMap data."""
    return {
        "input_type": "pasted_sequence",
        "notes": _build_inat_job_title(observation_id, genus),
        "sequence": _build_fasta_text(sequences),
        "sequence_metadata": _build_sequence_metadata(sequences),
        "accessions": [],
        "alignment_method": DEFAULT_TREE_PARAMS["alignment_method"],
        "trimming_method": DEFAULT_TREE_PARAMS["trimming_method"],
        "trim_terminal_overhangs": DEFAULT_TREE_PARAMS["trim_terminal_overhangs"],
        "alignment_options": {},
        **one_click_tree_engine_params(thorough_tree),
        "mcmc_generations": DEFAULT_TREE_PARAMS["mcmc_generations"],
        "mcmc_nruns": 2,
        "mcmc_nchains": 4,
        "mcmc_stop_early": DEFAULT_TREE_PARAMS["mcmc_stop_early"],
        "mycomap_blast_url": mycomap_url,
        "import_filter_details": (payload or {}).get("import_filter_details") or {},
    }


def _build_inat_tree_metrics(observation_id: int, *, queue_class: str,
                             source: str, public_base_url: Optional[str],
                             rebuild_ncbi_blast: bool,
                             recreate_existing_tree: bool = False,
                             keep_existing_tree_url: bool = False,
                             genus: Optional[str] = None,
                             extra_metrics: Optional[Dict[str, Any]] = None,
                             thorough_tree: bool = False,
                             ) -> Dict[str, Any]:
    """Build the metrics stored before the iNaturalist input is imported."""
    metrics = {
        "via": "inat_phylogenetic_tree",
        "tree_method": one_click_tree_engine_params(thorough_tree)["tree_method"],
        "alignment_method": DEFAULT_TREE_PARAMS["alignment_method"],
        "trimming_method": DEFAULT_TREE_PARAMS["trimming_method"],
        "trim_terminal_overhangs": DEFAULT_TREE_PARAMS["trim_terminal_overhangs"],
        "notes": _build_inat_job_title(observation_id, genus),
        "inat_observation_id": observation_id,
        "inat_source_url": f"https://www.inaturalist.org/observations/{observation_id}",
        "inat_update_status": "pending",
        "inat_observation_field": PHYLOGENETIC_TREE_FIELD_NAME,
        "inat_replace_existing_tree": bool(recreate_existing_tree),
        # Alan 8/4/26 - Allow building an extra tree while leaving the
        # observation's existing Phylogenetic Tree field URL untouched.
        "inat_skip_field_update": bool(keep_existing_tree_url),
        "queue_class": queue_class,
        "source": source,
    }
    if thorough_tree:
        # Read by /user/jobs to label the job "IQTREE THOROUGH".
        metrics["thorough_tree"] = True
    if keep_existing_tree_url:
        metrics["inat_update_status"] = "skipped"
    if rebuild_ncbi_blast:
        metrics["mycomap_ncbi_blast_rebuild_requested"] = True
        metrics["mycomap_preparation_status"] = "queued"
    if extra_metrics:
        metrics.update(extra_metrics)
    public_base_url = _clean_display_text(public_base_url).rstrip("/")
    if public_base_url:
        metrics["inat_public_base_url"] = public_base_url
    return metrics


def _mycomap_queue_backlog_message(waited_seconds: int,
                                   local_count: Optional[int] = None) -> str:
    """
    Explain that MycoMap's BLAST produced too few results to build a tree.

    Only use this once the search's result counts have actually been read --
    for a search we could never even locate, see
    ``_mycomap_creation_discovery_message``.
    """
    minutes = max(1, round(waited_seconds / 60))
    local_summary = (
        "no local (MycoBLAST) hits" if not local_count
        else f"only {local_count} local (MycoBLAST) hit"
             f"{'s' if local_count != 1 else ''}"
    )
    return (
        "MycoMap accepted this BLAST request and added it to its queue, but "
        f"produced no NCBI hits and {local_summary} within {minutes} minute"
        f"{'s' if minutes != 1 else ''} - its BLAST queue is backed up. That "
        "is not enough to build a tree from. Rebuild this tree once the "
        "search finishes at https://mycomap.com/genetics/blast-search/."
    )


def _mycomap_creation_discovery_message(waited_seconds: int,
                                        warnings: Optional[List[str]] = None
                                        ) -> str:
    """
    Explain that a newly created MycoMap BLAST never became readable.

    Local and NCBI hits both hang off one MycoMap BLAST ID, and at this point
    we never obtained one, so we cannot say anything about how many hits the
    search found - only that we could not find the search itself.
    """
    if waited_seconds >= 24 * 60 * 60:
        value = max(1, round(waited_seconds / (24 * 60 * 60)))
        duration = f"{value} day{'s' if value != 1 else ''}"
    elif waited_seconds >= 60 * 60:
        value = max(1, round(waited_seconds / (60 * 60)))
        duration = f"{value} hour{'s' if value != 1 else ''}"
    else:
        value = max(1, round(waited_seconds / 60))
        duration = f"{value} minute{'s' if value != 1 else ''}"
    message = (
        "MycoMap accepted this BLAST request, but its results page had still "
        f"not appeared {duration} later, "
        "so there was no search to read local (MycoBLAST) or NCBI hits from. "
        "This usually means MycoMap's BLAST queue is backed up. Rebuild this "
        "tree once the search appears at "
        "https://mycomap.com/genetics/blast-search/."
    )
    detail = "; ".join(dict.fromkeys(w for w in (warnings or []) if w))
    if detail:
        message = f"{message} Last lookup problem: {detail}"
    return message


def _create_mycomap_blast_from_observation(observation: Dict[str, Any],
                                           observation_id: int, *,
                                           mycomap_local_limit=None,
                                           mycomap_ncbi_limit=None,
                                           pending_creation_details=None,
                                           write_inat_field: bool = True,
                                           throttle: bool = False,
                                           ) -> Dict[str, Any]:
    """Create a MycoMap search from an observation's ITS and write its URL back.

    ``write_inat_field=False`` leaves the observation's saved field untouched.
    """
    from app.services.fasta_utils import clean_dna_sequence
    from app.services.mycomap_service import (
        advance_mycomap_creation_discovery,
        bulk_mycomap_creation_wait_seconds,
        MycoMapCreateError,
        create_mycomap_blast,
        find_mycomap_blast_by_known_id,
        find_mycomap_blast_by_title,
        recalled_blast_id_for_title,
        get_mycomap_creation_discovery_max_seconds,
        release_bulk_mycomap_creation,
        reserve_bulk_mycomap_creation,
        unconfirmed_mycomap_creation_verdict,
        validate_mycomap_rerun_limit,
    )

    raw_its = observation_barcode_value(observation)
    cleaned_its = clean_dna_sequence(raw_its or "") or ""
    if not cleaned_its:
        _observation_failure(observation, observation_id, "missing_or_unusable_its")
        raise InatTreeError(
            "This observation has no usable DNA Barcode ITS sequence and no "
            "Mycomap BLAST Results URL.",
            status=422,
        )
    # A generic "DNA Barcode" with no ITS landmark is not called ITS.
    job_title = (f"iNat{int(observation_id)} DNA Barcode ITS"
                 if observation_barcode_is_its(observation)
                 else f"iNat{int(observation_id)} {DNA_BARCODE_FIELD_NAME}")
    # Alan 8/5/26 - Collect why a lookup failed so a discovery timeout can say
    # what actually went wrong instead of always blaming MycoMap's queue.
    discovery_warnings: List[str] = []
    # MycoMap knows the record ID before it publishes the result page, and that
    # ID is all the queue-position lookup needs -- which matters because the
    # unpublished stretch is exactly when the search is sitting in the queue.
    pending_creation: Dict[str, Any] = {}
    # A job held back by the bulk throttle never created anything, and its
    # first pass already checked history for this title, so skip the lookup
    # while it waits for a slot (history is MycoMap's heaviest BLAST query).
    was_throttled = bool((pending_creation_details or {}).get("creation_throttled"))
    # Once history has told us an ID, check its result page directly: a large
    # batch pushes older searches out of both the history page and the listing.
    # A job ID may differ from the BLAST ID, but the known-ID lookup accepts a
    # page only after verifying its title. Keep the ID kind until that succeeds.
    known_blast_id = str(
        (pending_creation_details or {}).get("creation_pending_blast_id")
        or (recalled_blast_id_for_title(job_title)
            if (pending_creation_details or {}).get("creation_pending") else "")
        or ""
    ).strip()
    known_job_id = str(
        (pending_creation_details or {}).get("creation_pending_job_id") or ""
    ).strip()
    known_id = known_blast_id or known_job_id
    created = None
    if known_id and not was_throttled:
        created = find_mycomap_blast_by_known_id(
            known_id, job_title, warnings=discovery_warnings,
            verify_title=not bool(known_blast_id),
        )
        if not created:
            # A stored id may be a MycoMap job id rather than the result's
            # r<id> (jobs saved before the two were told apart), and then the
            # known-id path can never resolve it. The title lookup reads the
            # shared history page, so asking it too is cheap.
            created = find_mycomap_blast_by_title(
                job_title, warnings=discovery_warnings, pending_out=pending_creation
            )
        # Carrying an ID keeps the queue-position report and the
        # creation-confirmed check working.
        pending_creation.setdefault("blast_id", known_id)
        pending_creation.setdefault("id_kind", "blast" if known_blast_id else "job")
    elif not was_throttled:
        # A timed-out create is judged by what this lookup does NOT find, so it
        # must read MycoMap's history directly rather than a shared cached page.
        created = find_mycomap_blast_by_title(
            job_title, warnings=discovery_warnings, pending_out=pending_creation,
            fresh=bool((pending_creation_details or {}).get("creation_unconfirmed")),
        )
    # A create POST that timed out is pending like any other, but is re-sent
    # once MycoMap's history shows it never arrived.
    recreate = False
    carried_discovery: Dict[str, Any] = {}
    if (not created and not was_throttled
            and (pending_creation_details or {}).get("creation_pending")):
        verdict = unconfirmed_mycomap_creation_verdict(
            pending_creation_details,
            lookup_warnings=discovery_warnings,
            pending_creation=pending_creation,
        )
        if verdict == "give_up":
            release_bulk_mycomap_creation(job_title)
            raise InatTreeError(
                "MycoMap did not respond when Dikarya tried to create this "
                "BLAST search, and has no record of it after "
                f"{pending_creation_details.get('creation_attempts')} attempts. "
                "MycoMap may be down; try again later.",
                status=502,
            )
        recreate = verdict == "retry"
        if recreate:
            # Keep the discovery clock running across the re-send, so the
            # job's RQ retry budget and the discovery budget stay in step.
            carried_discovery, _ = advance_mycomap_creation_discovery(
                pending_creation_details
            )
    creation_attempts = int(
        (pending_creation_details or {}).get("creation_attempts") or 0
    )
    if created:
        local_limit, local_error = validate_mycomap_rerun_limit(
            mycomap_local_limit, "local"
        )
        ncbi_limit, ncbi_error = validate_mycomap_rerun_limit(
            mycomap_ncbi_limit, "ncbi"
        )
        if local_error or ncbi_error:
            raise InatTreeError(local_error or ncbi_error, status=422)
        created.update({
            "local_limit": local_limit,
            "ncbi_limit": ncbi_limit,
            "reused_existing": True,
        })
    elif ((pending_creation_details or {}).get("creation_pending")
          and not was_throttled and not recreate):
        details, expired = advance_mycomap_creation_discovery(
            pending_creation_details
        )
        if expired:
            release_bulk_mycomap_creation(job_title)
            raise InatTreeError(
                _mycomap_creation_discovery_message(
                    get_mycomap_creation_discovery_max_seconds(),
                    discovery_warnings,
                ),
                status=504,
            )
        if discovery_warnings:
            details["creation_discovery_warnings"] = discovery_warnings
        return _record_creation_queue_position(details, pending_creation)
    else:
        if throttle:
            allowed, reason = reserve_bulk_mycomap_creation(job_title)
            if not allowed:
                throttle_wait_seconds = bulk_mycomap_creation_wait_seconds(job_title)
                logger.info(
                    "event=mycomap.bulk_creation_throttled observation=%s reason=%s "
                    "wait_seconds=%s",
                    observation_id, reason, throttle_wait_seconds,
                )
                return {
                    "local_limit": mycomap_local_limit,
                    "ncbi_limit": mycomap_ncbi_limit,
                    "local_status": "queued",
                    "ncbi_status": "queued",
                    "warnings": [],
                    "auto_created": True,
                    "creation_pending": True,
                    "creation_throttled": True,
                    "creation_throttle_reason": reason,
                    "creation_throttle_wait_seconds": throttle_wait_seconds,
                    "creation_attempts": creation_attempts,
                    "creation_discovery_attempt": 0,
                    "creation_discovery_elapsed_seconds": 0,
                    "created_title": job_title,
                    "created_blast_id": None,
                    "created_mycomap_url": "",
                    "inat_mycomap_field_status": "pending",
                    "inat_mycomap_field_value_id": None,
                    "ncbi_poll_attempt": 0,
                }
        if recreate:
            logger.info(
                "event=mycomap.creation_resent observation=%s attempt=%s",
                observation_id, creation_attempts + 1,
            )
        creation_attempts += 1
        try:
            created = create_mycomap_blast(
                cleaned_its,
                title=job_title,
                local_limit=mycomap_local_limit,
                ncbi_limit=mycomap_ncbi_limit,
            )
        except MycoMapCreateError as exc:
            release_bulk_mycomap_creation(job_title)
            raise InatTreeError(str(exc), status=502)

    if created.get("record_pending"):
        return _record_creation_queue_position({
            "local_limit": created.get("local_limit"),
            "ncbi_limit": created.get("ncbi_limit"),
            "local": created,
            "local_status": "queued",
            "ncbi": created,
            "ncbi_status": "queued",
            "warnings": [],
            "auto_created": True,
            "creation_pending": True,
            "creation_unconfirmed": bool(created.get("creation_unconfirmed")),
            "creation_attempts": creation_attempts,
            "creation_discovery_attempt": carried_discovery.get(
                "creation_discovery_attempt", 0
            ),
            "creation_discovery_elapsed_seconds": carried_discovery.get(
                "creation_discovery_elapsed_seconds", 0
            ),
            "created_title": job_title,
            "created_blast_id": None,
            "created_mycomap_url": "",
            "inat_mycomap_field_status": "pending",
            "inat_mycomap_field_value_id": None,
            "ncbi_poll_attempt": 0,
        }, created.get("pending_creation") or pending_creation)

    mycomap_url = str(created.get("url") or "").strip()
    blast_id = str(created.get("blast_id") or "").strip()
    if not mycomap_url or not blast_id:
        raise InatTreeError(
            "MycoMap did not return a usable BLAST Results URL.", status=502
        )
    field_value_id = None
    field_status = "success" if write_inat_field else "preserved"
    if write_inat_field:
        # Alan 9/23/26 - Best-effort, as in _reuse_existing_mycomap_blast. The
        # search already exists on MycoMap; if this write raised (a 429 during
        # a bulk run), the worker deferred the job without these details, and
        # a resume whose title lookup came back empty created a second BLAST.
        # Returning them is what lets the next pass carry on with this one.
        try:
            set_result = set_observation_field_value(
                observation_id, MYCOMAP_BLAST_FIELD_NAME, mycomap_url
            )
            if isinstance(set_result, dict):
                field_value_id = set_result.get("id") or set_result.get("uuid")
        except Exception as exc:
            field_status = "failed"
            logger.warning(
                "Could not write the new MycoMap URL to observation %s; the tree "
                "is still built from BLAST %s: %s",
                observation_id, blast_id, exc,
            )
    return {
        "local_limit": created.get("local_limit"),
        "ncbi_limit": created.get("ncbi_limit"),
        "local": created,
        "local_status": "queued",
        "ncbi": created,
        "ncbi_status": "queued",
        "warnings": [],
        "auto_created": True,
        "created_title": job_title,
        "created_blast_id": blast_id,
        "created_mycomap_url": mycomap_url,
        "inat_mycomap_field_status": field_status,
        "inat_mycomap_field_value_id": field_value_id,
        "ncbi_poll_attempt": 0,
    }


def _reuse_existing_mycomap_blast(observation: Dict[str, Any], observation_id: int,
                                  pending_details: Optional[Dict[str, Any]], *,
                                  write_inat_field: bool, progress=None,
                                  ) -> Optional[Dict[str, str]]:
    """Return an existing MycoMap BLAST of this observation's ITS, if any.

    Alan 9/22/26 - Checked before every automatic creation, because half of
    the observations MycoMap sampled already had a BLAST of the identical
    sequence. Only on a job's first pass: once a search has been created (or is
    being discovered) this must not switch it to a different one, and a job
    waiting on the bulk throttle already looked.
    """
    details = pending_details or {}
    if details.get("creation_pending") or details.get("created_blast_id"):
        return None
    from app.services.fasta_utils import clean_dna_sequence
    from app.services.mycomap_service import find_existing_mycomap_blast_for_sequence

    cleaned_its = clean_dna_sequence(observation_barcode_value(observation) or "") or ""
    if not cleaned_its:
        return None
    try:
        existing = find_existing_mycomap_blast_for_sequence(
            f"inat:{int(observation_id)}", cleaned_its
        )
    except Exception:
        logger.exception("MycoMap existing-BLAST lookup failed for %s", observation_id)
        return None
    if not existing:
        return None
    _report_progress(
        progress,
        f"MycoMap already has a BLAST search of this ITS sequence (r{existing['blast_id']}); "
        "using it instead of starting a new one.",
    )
    if write_inat_field:
        try:
            set_observation_field_value(
                observation_id, MYCOMAP_BLAST_FIELD_NAME, existing["url"]
            )
        except Exception as exc:
            # The tree is still built from the existing search; only the link
            # back on iNaturalist is missing.
            logger.warning(
                "Could not write the reused MycoMap URL to observation %s: %s",
                observation_id, exc,
            )
    return existing


def _record_creation_queue_position(details: dict, pending: dict) -> dict:
    """
    Attach the NCBI queue position to a still-being-discovered BLAST.

    A search whose result page has not been published yet has no ``blast_id``
    on its details, so the ordinary poll cannot ask where it sits. The history
    lookup does know the ID, so carry it here and ask once per discovery pass.
    """
    from app.services.mycomap_service import (
        get_mycomap_ncbi_queue_position,
        record_mycomap_queue_position,
    )

    details = dict(details or {})
    pending_id = str((pending or {}).get("blast_id") or "").strip()
    if not pending_id:
        return details
    # Only a result id may drive find_mycomap_blast_by_known_id, which resolves
    # it as r<id>. A bare MycoMap job id is kept for the queue position and the
    # unconfirmed-create check, and the title lookup keeps running.
    if (pending or {}).get("id_kind") == "job":
        details["creation_pending_job_id"] = pending_id
        if details.get("creation_pending_blast_id") == pending_id:
            del details["creation_pending_blast_id"]
    else:
        details["creation_pending_blast_id"] = pending_id
    return record_mycomap_queue_position(
        details, get_mycomap_ncbi_queue_position(blast_id=pending_id)
    )


def _check_auto_created_mycomap_ncbi_results(
        blast_id: str, details: Dict[str, Any],
        mycomap_url: Optional[str] = None) -> Tuple[bool, Dict[str, Any]]:
    """Check one polling interval for NCBI hits on an auto-created BLAST.

    Once the search is done with -- results in, local fallback, or given up --
    it stops counting against the bulk creation throttle.
    """
    from app.services.mycomap_service import release_bulk_mycomap_creation

    title = str((details or {}).get("created_title") or "")
    try:
        ready, details = _poll_auto_created_mycomap_ncbi_results(
            blast_id, details, mycomap_url=mycomap_url
        )
    except Exception:
        release_bulk_mycomap_creation(title)
        raise
    if ready:
        release_bulk_mycomap_creation(title)
    return ready, details


def _poll_auto_created_mycomap_ncbi_results(
        blast_id: str, details: Dict[str, Any],
        mycomap_url: Optional[str] = None) -> Tuple[bool, Dict[str, Any]]:
    from app.services.mycomap_service import (
        _looks_unfinished,
        get_mycomap_ncbi_queue_status,
        get_mycomap_local_result_count,
        get_mycomap_ncbi_backlog_fallback_position,
        get_mycomap_ncbi_local_fallback_seconds,
        get_mycomap_ncbi_poll_interval_seconds,
        get_mycomap_ncbi_poll_max_attempts,
        get_mycomap_ncbi_queue_position,
        get_mycomap_ncbi_result_count,
        record_mycomap_queue_position,
    )

    details = dict(details or {})
    attempt = int(details.get("ncbi_poll_attempt") or 0) + 1
    # MycoMap's status endpoint is the authoritative cheap signal that it has not
    # reached this search yet. Do not hammer its NCBI FASTA export while it says
    # the search is queued; that endpoint returns 500 during a backlog.
    queue_status = get_mycomap_ncbi_queue_status(mycomap_url, blast_id=blast_id)
    queue_position = queue_status["queue_position"]
    # Alan 9/22/26 - Also hold off while the API says the search is still
    # running with no queue position (MycoMap drops the position before the
    # results exist). Fetching the export then only earns a 500.
    still_running = queue_position is not None or (
        queue_status["source"] == "api" and _looks_unfinished(queue_status["status"])
    )
    if not still_running:
        count, warnings = get_mycomap_ncbi_result_count(blast_id)
    else:
        count, warnings = 0, []
    details["ncbi_poll_attempt"] = attempt
    details["ncbi_result_count"] = count
    details["ncbi_status"] = (
        "available" if count > 0 else "queued" if still_running else "waiting"
    )
    if warnings:
        details["ncbi_poll_warnings"] = warnings
    if count > 0:
        details.pop("ncbi_queue_position", None)
        return True, details
    details = record_mycomap_queue_position(details, queue_position)

    # Alan 11/17/26 - The worker now polls on a backoff (15 s at first), so
    # count elapsed time on the wall clock it started; jobs that began their
    # NCBI wait before that keep the old one-minute-per-attempt estimate.
    started = details.get("ncbi_poll_started_at")
    try:
        elapsed_seconds = (time.time() - float(started)) if started else None
    except (TypeError, ValueError):
        elapsed_seconds = None
    if elapsed_seconds is None:
        elapsed_seconds = attempt * get_mycomap_ncbi_poll_interval_seconds()
    fallback_seconds = get_mycomap_ncbi_local_fallback_seconds()
    deep_backlog = (
        queue_position is not None
        and queue_position >= get_mycomap_ncbi_backlog_fallback_position()
    )
    if elapsed_seconds >= fallback_seconds or deep_backlog:
        # Local and NCBI hits both come from this one MycoMap BLAST. Only fall
        # back to a local-only tree once local results actually exist -- if the
        # whole search is still queued there is nothing to build from.
        local_count, local_warnings = get_mycomap_local_result_count(blast_id)
        details["local_result_count"] = local_count
        if local_warnings:
            details["local_poll_warnings"] = local_warnings
        if local_count >= 2:
            details["ncbi_status"] = "timed_out_local_fallback"
            details["ncbi_fallback_local_only"] = True
            fallback_minutes = max(1, round(fallback_seconds / 60))
            wait_reason = (
                f"MycoMap's NCBI BLAST queue is backed up at position {queue_position}"
                if deep_backlog else
                "MycoMap NCBI BLAST results were not ready within "
                f"{fallback_minutes} minute{'s' if fallback_minutes != 1 else ''}"
            )
            details["warnings"] = list(details.get("warnings") or []) + [
                f"{wait_reason}; building the tree "
                "from local (MycoBLAST) results only. Rebuild this tree once "
                "the NCBI results arrive to include them."
            ]
            return True, details
        if deep_backlog and elapsed_seconds < fallback_seconds:
            # The queue is deep but local MycoBLAST has not produced enough to
            # build anything yet. Keep the bounded short poll rather than
            # failing immediately solely because the queue position is honest.
            return False, details
        # Alan 8/5/26 - Report the local hit count we just measured rather than
        # asserting there are none.
        raise InatTreeError(
            _mycomap_queue_backlog_message(fallback_seconds, local_count),
            status=504,
        )

    max_attempts = get_mycomap_ncbi_poll_max_attempts()
    if attempt >= max_attempts:
        raise InatTreeError(
            "MycoMap NCBI BLAST results were not available after "
            f"{max_attempts} checks.",
            status=504,
        )
    return False, details


def _append_fasta_to_job_input(job_dir, fasta_text: str, *,
                               sequence_records=None, added_records=None) -> int:
    """
    Append newly-available sequences to a job's original input FASTA,
    de-duplicating against what's already there. Reuses the same
    parsing/formatting helpers as the "add sequences to an existing job"
    API endpoint. Returns the number of sequences actually appended.
    """
    from app.api.routes import (
        _format_fasta_record_for_job,
        _parse_fasta_sequences,
        _sequence_exact_key,
        _split_fasta_header,
    )
    from app.services.mycomap_service import compact_mycomap_ncbi_header

    sequences_to_add = [
        dict(s) for s in (sequence_records if sequence_records is not None
                          else _parse_fasta_sequences(fasta_text))
        if s.get("sequence", "").strip()
    ]
    if not sequences_to_add:
        return 0

    # These headers arrive straight from MycoMap's NCBI export, which is the
    # same source /api/mycomap compacts before it ever reaches the queue. Do
    # the same here, or a tree that gained its NCBI hits on the recheck shows
    # whole GenBank definition lines as tip labels while a tree that got them
    # up front does not.
    if sequence_records is None:
        for seq in sequences_to_add:
            seq["name"] = compact_mycomap_ncbi_header(seq.get("name", ""))

    from app.services.artifact_storage import default_file_mode

    input_path = job_dir / "input" / "input_raw.fasta"
    input_path.parent.mkdir(parents=True, exist_ok=True)

    existing_ids = set()
    existing_records = {}
    existing_text = ""
    if input_path.exists():
        existing_text = input_path.read_text()
        for s in _parse_fasta_sequences(existing_text):
            seq_id, _ = _split_fasta_header(s["name"])
            if seq_id:
                existing_ids.add(seq_id)
            existing_records[_sequence_exact_key(s)] = s["name"]

    formatted_records = []
    for seq in sequences_to_add:
        exact_key = _sequence_exact_key(seq)
        existing_name = existing_records.get(exact_key)
        if existing_name is None:
            # A previous attempt may have appended this record under a
            # unique _added ID, then failed before writing its metadata.
            incoming_id, incoming_rest = _split_fasta_header(seq.get("name"))
            for stored_name, stored_sequence in existing_records:
                stored_id, stored_rest = _split_fasta_header(stored_name)
                if (stored_sequence == exact_key[1] and stored_rest == incoming_rest
                        and stored_id.startswith(incoming_id + "_added")):
                    existing_name = stored_name
                    break
        if existing_name is not None:
            if added_records is not None:
                added_records.append({**seq, "name": existing_name})
            continue
        formatted = _format_fasta_record_for_job(seq, existing_ids,
                                                 len(formatted_records) + 1)
        formatted_records.append(formatted)
        formatted_name = formatted.splitlines()[0][1:]
        if added_records is not None:
            added_records.append({**seq, "name": formatted_name})
        existing_records[_sequence_exact_key({"name": formatted_name,
                                              "sequence": seq["sequence"]})] = formatted_name

    if formatted_records:
        # This path appends to a completed job after MycoMap's delayed NCBI
        # results arrive, bypassing create-job validation. Validate the exact
        # post-dedup file before the atomic replace so a late whole genome (or
        # repeated additions that cross the cumulative ceiling) cannot enter a
        # recompute.
        from app.services.fasta_utils import (
            check_fasta_size_limits,
            parse_fasta_records,
        )

        combined_text = (
            (existing_text.rstrip("\n") + "\n") if existing_text else ""
        ) + "".join(formatted_records)
        check_fasta_size_limits(parse_fasta_records(combined_text))

        mode = (input_path.stat().st_mode & 0o777) if input_path.exists() else default_file_mode()
        fd, temp_path = tempfile.mkstemp(dir=input_path.parent, prefix="input_raw.")
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(combined_text)
            os.chmod(temp_path, mode)
            os.replace(temp_path, input_path)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
    return len(formatted_records)


def _remember_reconciled_sequence_metadata(job_dir, records) -> int:
    """Add missing provenance after an append, including on a retry."""
    from app.services.artifact_storage import open_artifact, write_json_atomic
    from app.services.tree_edit_service import tree_state_lock

    if not records:
        return 0
    info_path = job_dir / "input_info.json"
    # The viewer's MycoMap refresh rewrites sequence_metadata under this same
    # lock; without it one read-modify-write would erase the other's change.
    with tree_state_lock(job_dir):
        with open_artifact(info_path, "rt") as handle:
            stored = json.load(handle)
        metadata = list(stored.get("sequence_metadata") or [])
        known = {item.get("fasta_header") for item in metadata if isinstance(item, dict)}
        additions = [item for item in _build_sequence_metadata(records)
                     if item["fasta_header"] not in known]
        if not additions:
            return 0
        stored["sequence_metadata"] = metadata + additions
        write_json_atomic(info_path, stored)
    return len(additions)


def _schedule_ncbi_recheck(job_id: str, *, hours: int = 1) -> None:
    """Schedule one delayed re-check of MycoMap NCBI results for a job."""
    from datetime import timedelta
    from app.workers.queue import get_queue, safe_job_description

    q = get_queue("phylo_bulk")
    q.enqueue_in(
        timedelta(hours=hours),
        reconcile_delayed_ncbi_results,
        job_id,
        job_timeout="10m",
        # Without this RQ renders the raw call string into worker.log.
        description=safe_job_description("delayed ncbi reconcile", job_id=job_id),
    )


def schedule_initial_ncbi_recheck(job_id: str) -> None:
    """
    Called once, right after a job completes having built its tree from
    local-only results (NCBI results weren't ready in time). Kicks off the
    hourly background re-check that appends NCBI hits and rebuilds the tree
    once MycoMap's NCBI BLAST search finally finishes.
    """
    _schedule_ncbi_recheck(job_id, hours=1)


def _without_transient_ncbi_warnings(warnings):
    """Drop retry and queue notices once delayed NCBI recovery has ended."""
    return [
        warning for warning in warnings or []
        if not any(phrase in warning for phrase in (
            "NCBI export failed",
            "NCBI download is being retried",
            "NCBI results are still queued",
        ))
    ]


@background_job_context(0, pipeline_log=True)
def reconcile_delayed_ncbi_results(job_id: str) -> Dict[str, Any]:
    """
    Background (RQ-scheduled) re-check for a job that fell back to local-only
    MycoMap results. If NCBI results have since become available, appends
    them to the job's input and triggers a full recompute (which preserves
    prunes/renames/rooting). Otherwise reschedules itself hourly, up to
    ``get_mycomap_ncbi_recheck_max_hours()`` attempts.

    This is intentionally generic over how the job was created (iNat or
    Mushroom Observer both write the same ``mycomap_blast_rerun`` /
    ``mycomap_blast_url`` metrics shape), so it can be reused for any future
    "rebuild this job once more data exists" need.
    """
    from app import create_app
    from app.extensions import db
    from app.models import Job
    from app.config import Config
    from app.services.mycomap_service import (
        fetch_mycomap_fasta,
        get_mycomap_ncbi_recheck_max_hours,
        _looks_unfinished,
        get_mycomap_ncbi_queue_status,
        get_mycomap_ncbi_result_count,
        NCBI_NOT_RUN_MESSAGE,
        ncbi_search_not_run,
        resolve_mycomap_result_reference,
        record_mycomap_queue_position,
        validate_mycomap_url,
    )

    _app = create_app()
    with _app.app_context():
        db_job = Job.query.get(job_id)
        if not db_job:
            return {"status": "job_not_found"}
        from app.services.log_context import (
            bind_background_context, background_user_identity,
        )
        bind_background_context(user=background_user_identity(db_job))

        metrics = dict(db_job.metrics or {})
        rerun_details = dict(metrics.get("mycomap_blast_rerun") or {})
        rebuild_pending = bool(rerun_details.get("ncbi_recompute_pending"))
        if not rerun_details.get("ncbi_fallback_local_only") and not rebuild_pending:
            # Already reconciled (or never fell back) -- nothing to do.
            return {"status": "noop"}

        if rebuild_pending:
            input_info_path = (Config.JOB_DIR / job_id) / "input_info.json"
            params_dict = {}
            if input_info_path.exists():
                with open(input_info_path, "r") as f:
                    params_dict = json.load(f)
            params_dict["use_current_input"] = True
            from app.workers.queue import enqueue_recompute_job
            _rq_id, created = enqueue_recompute_job(
                job_id, params_dict, return_created=True,
            )
            if not created:
                _schedule_ncbi_recheck(job_id, hours=1)
                return {"status": "rebuild_waiting"}
            rerun_details["ncbi_recompute_pending"] = False
            metrics["mycomap_blast_rerun"] = rerun_details
            db_job.metrics = metrics
            db.session.commit()
            return {"status": "rebuilt", "added_count": rerun_details.get("ncbi_appended_count", 0)}

        mycomap_url = str(metrics.get("mycomap_blast_url") or "").strip()
        from app.services.mycomap_org_service import OrgResultError, status as org_status
        try:
            reference = resolve_mycomap_result_reference(mycomap_url)
        except OrgResultError:
            logger.warning("MycoMap.org reconciliation could not resolve its URL", exc_info=True)
            _schedule_ncbi_recheck(job_id, hours=1)
            return {"status": "lookup_failed"}
        if not reference:
            return {"status": "invalid_url"}
        blast_id = reference["result_id"]

        recheck_count = int(rerun_details.get("ncbi_recheck_count") or 0) + 1
        rerun_details["ncbi_recheck_count"] = recheck_count
        rerun_details["ncbi_last_rechecked_at"] = datetime.now(timezone.utc).isoformat()

        retry_failed_download = bool(rerun_details.get("ncbi_download_failed"))
        if reference["provider"] == "org":
            try:
                ncbi_record = org_status(blast_id).get("ncbi") or {}
                count = 1 if ncbi_record.get("has_results") and ncbi_record.get("status") == "complete" else 0
            except OrgResultError:
                count = 0
            _warnings = []
        else:
            queue_status = get_mycomap_ncbi_queue_status(
                mycomap_url, blast_id=blast_id
            )
            queue_position = queue_status["queue_position"]
            if ncbi_search_not_run(queue_status):
                # A final answer, not a failed download: stop checking.
                rerun_details["ncbi_status"] = "not_run"
                rerun_details["ncbi_fallback_local_only"] = False
                rerun_details.pop("ncbi_download_failed", None)
                rerun_details.pop("ncbi_queue_position", None)
                metrics["mycomap_blast_rerun"] = rerun_details
                metrics["mycomap_refresh_warnings"] = list(dict.fromkeys(
                    _without_transient_ncbi_warnings(metrics.get("mycomap_refresh_warnings"))
                    + [NCBI_NOT_RUN_MESSAGE]))
                db_job.metrics = metrics
                db.session.commit()
                logger.info("event=mycomap.ncbi_not_run blast_id=%s", blast_id)
                return {"status": "not_run"}
            search_pending = queue_position is not None or (
                queue_status["source"] == "api"
                and _looks_unfinished(queue_status["status"])
            )
            if search_pending:
                # An unfinished search can lack a queue position. Do not spend
                # the failed-export retry budget trying to download it yet.
                count, _warnings = 0, []
                rerun_details["ncbi_status"] = "queued"
                rerun_details = record_mycomap_queue_position(
                    rerun_details, queue_position
                )
            elif retry_failed_download:
                count, _warnings = 1, []
                rerun_details.pop("ncbi_queue_position", None)
            else:
                count, _warnings = get_mycomap_ncbi_result_count(blast_id)
                rerun_details.pop("ncbi_queue_position", None)
        if count <= 0:
            max_hours = get_mycomap_ncbi_recheck_max_hours()
            if recheck_count >= max_hours:
                rerun_details["ncbi_status"] = "gave_up"
                rerun_details["ncbi_fallback_local_only"] = False
                metrics["mycomap_blast_rerun"] = rerun_details
                metrics["mycomap_refresh_warnings"] = _without_transient_ncbi_warnings(
                    metrics.get("mycomap_refresh_warnings")
                ) + [
                    "Gave up waiting for MycoMap NCBI BLAST results after "
                    f"{max_hours} hourly re-checks; tree remains local-only."
                ]
                db_job.metrics = metrics
                db.session.commit()
                return {"status": "gave_up"}

            metrics["mycomap_blast_rerun"] = rerun_details
            db_job.metrics = metrics
            db.session.commit()
            _schedule_ncbi_recheck(job_id, hours=1)
            return {"status": "still_waiting", "recheck_count": recheck_count}

        # NCBI results are in -- fetch and append them, then rebuild.
        if reference["provider"] == "org":
            from app.api.routes import gather_mycomap_sequences_for_queue
            payload, org_error = gather_mycomap_sequences_for_queue(
                mycomap_url, include_ncbi=True, include_local=False, include_types=False
            )
            if org_error:
                fetch_result = {"failed_sources": ["ncbi"],
                                "errors": [org_error[0].get("error", "MycoMap.org fetch failed")]}
                fasta_text = ""
            else:
                fetch_result = {"failed_sources": payload.get("failed_sources") or [],
                                "errors": [payload.get("message") or "incomplete NCBI results"]
                                if payload.get("failed_sources") else []}
                fasta_text = _build_fasta_text(payload.get("sequences") or [])
        else:
            fetch_result = fetch_mycomap_fasta(blast_id, include_ncbi=True, include_local=False)
            fasta_text = fetch_result.get("fasta_content") or ""

        # Alan 8/14/26 - A failed fetch is not an answer. This used to record
        # ncbi_status="available" unconditionally, so one transient MycoMap 500 marked
        # the job as having NCBI results it never received and cancelled all further
        # rechecks -- the sequences were then never picked up. Leave the status alone
        # and reschedule so the next pass can try again.
        partial_download = False
        if fetch_result.get("failed_sources") or not fasta_text.strip():
            errors = "; ".join(fetch_result.get("errors") or []) or "NCBI export was empty"
            # Bounded by the same budget as the "still waiting" path, so a persistently
            # broken endpoint gives up instead of rescheduling forever.
            max_hours = get_mycomap_ncbi_recheck_max_hours()
            if recheck_count >= max_hours:
                partial_download = reference["provider"] == "org" and bool(fasta_text.strip())
                if not partial_download:
                    rerun_details["ncbi_status"] = "gave_up"
                    rerun_details["ncbi_fallback_local_only"] = False
                    metrics["mycomap_blast_rerun"] = rerun_details
                    metrics["mycomap_refresh_warnings"] = _without_transient_ncbi_warnings(
                        metrics.get("mycomap_refresh_warnings")
                    ) + [
                        "MycoMap NCBI results were ready but could not be downloaded after "
                        f"{max_hours} attempts ({errors}); tree remains local-only."
                    ]
                    db_job.metrics = metrics
                    db.session.commit()
                    logger.warning(
                        "Giving up on MycoMap NCBI fetch for job %s (blast %s) after %s "
                        "attempts: %s", job_id, blast_id, recheck_count, errors,
                    )
                    return {"status": "gave_up", "error": errors}
            else:
                from app.services.log_context import log_degradation
                log_degradation(
                    logger,
                    "mycomap_ncbi_recheck_failed",
                    f"NCBI results are ready but could not be downloaded ({errors}); "
                    "leaving the job local-only and rescheduling the recheck",
                    job=job_id, blast_id=blast_id, attempt=recheck_count,
                )
                metrics["mycomap_blast_rerun"] = rerun_details
                db_job.metrics = metrics
                db.session.commit()
                _schedule_ncbi_recheck(job_id, hours=1)
                return {"status": "fetch_failed", "error": errors}

        added_count = 0
        matched_count = 0
        if fasta_text.strip():
            added_records = []
            # This check is a recovery backstop if the worker stops between
            # replacing the FASTA and replacing input_info.json. A successful
            # reconciliation makes the extra check a cheap no-op.
            recovery_scheduled = False
            try:
                if reference["provider"] == "org":
                    _schedule_ncbi_recheck(job_id, hours=1)
                    recovery_scheduled = True
                added_count = _append_fasta_to_job_input(
                    Config.JOB_DIR / job_id, fasta_text,
                    sequence_records=(payload.get("sequences") or [])
                    if reference["provider"] == "org" else None,
                    added_records=added_records if reference["provider"] == "org" else None,
                )
                matched_count = len(added_records)
                if added_records:
                    _remember_reconciled_sequence_metadata(Config.JOB_DIR / job_id,
                                                           added_records)
            except ValueError as exc:
                # Size validation is a permanent refusal, not a transient write
                # failure. A MycoMap.org recovery job may already have been
                # scheduled above; clearing the fallback flag makes that job a
                # harmless no-op instead of retrying the same genome hourly.
                rerun_details["ncbi_status"] = "rejected"
                rerun_details["ncbi_fallback_local_only"] = False
                rerun_details["ncbi_recompute_pending"] = False
                metrics["mycomap_blast_rerun"] = rerun_details
                metrics["mycomap_refresh_warnings"] = _without_transient_ncbi_warnings(
                    metrics.get("mycomap_refresh_warnings")
                ) + [
                    "MycoMap's NCBI results were not added: " + str(exc)
                ]
                db_job.metrics = metrics
                db.session.commit()
                logger.warning(
                    "event=mycomap.ncbi_input_rejected job=%s blast_id=%s reason=%s",
                    job_id, blast_id, exc,
                )
                return {"status": "input_rejected", "error": str(exc)}
            except Exception:
                # The FASTA may have been written already. On the next check,
                # matched records repair missing metadata and still recompute.
                logger.exception("NCBI input reconciliation failed for job %s", job_id)
                if not recovery_scheduled:
                    _schedule_ncbi_recheck(job_id, hours=1)
                return {"status": "input_update_failed"}

        rerun_details["ncbi_status"] = "partial" if partial_download else "available"
        rerun_details["ncbi_fallback_local_only"] = False
        rerun_details.pop("ncbi_download_failed", None)
        rerun_details["ncbi_appended_at"] = datetime.now(timezone.utc).isoformat()
        rerun_details["ncbi_appended_count"] = added_count
        rerun_details["ncbi_recompute_pending"] = added_count > 0 or matched_count > 0
        if partial_download:
            metrics["mycomap_refresh_warnings"] = _without_transient_ncbi_warnings(
                metrics.get("mycomap_refresh_warnings")
            ) + [
                "MycoMap NCBI results remained incomplete after "
                f"{max_hours} attempts ({errors}); the available NCBI sequences "
                "were added, but some BLAST hits are missing."
            ]
        metrics["mycomap_blast_rerun"] = rerun_details
        if not partial_download:
            metrics["mycomap_refresh_warnings"] = _without_transient_ncbi_warnings(
                metrics.get("mycomap_refresh_warnings")
            )
        db_job.metrics = metrics
        db.session.commit()

        if not rerun_details["ncbi_recompute_pending"]:
            return {"status": "no_new_sequences"}

        input_info_path = (Config.JOB_DIR / job_id) / "input_info.json"
        params_dict = {}
        if input_info_path.exists():
            with open(input_info_path, "r") as f:
                params_dict = json.load(f)
        params_dict["use_current_input"] = True

        from app.workers.queue import enqueue_recompute_job

        _rq_id, created = enqueue_recompute_job(
            job_id, params_dict, return_created=True,
        )
        if not created:
            _schedule_ncbi_recheck(job_id, hours=1)
            return {"status": "rebuild_waiting", "added_count": added_count}
        rerun_details["ncbi_recompute_pending"] = False
        metrics["mycomap_blast_rerun"] = rerun_details
        db_job.metrics = metrics
        db.session.commit()
        return {"status": "rebuilt", "added_count": added_count}


def prepare_inat_tree_job(observation_id: int, *, include_ncbi: bool = True,
                          include_local: bool = True,
                          include_types: bool = True,
                          rebuild_ncbi_blast: bool = False,
                          recreate_existing_tree: bool = False,
                          keep_existing_tree_url: bool = False,
                          mycomap_local_limit=None,
                          mycomap_ncbi_limit=None,
                          defer_after_ncbi_rerun: bool = False,
                          skip_mycomap_refresh: bool = False,
                          mycomap_rerun_details: Optional[Dict[str, Any]] = None,
                          progress=None,
                          throttle_mycomap_creation: bool = False,
                          observation_reuse_owner: Optional[str] = None,
                          mycomap_org_sequence_id: Optional[str] = None,
                          thorough_tree: bool = False,
                          ) -> Dict[str, Any]:
    """Fetch, refresh, and import an iNaturalist observation's MycoMap input.

    This runs in an RQ worker. NCBI refresh callers may request a staged return
    immediately after MycoMap accepts the rerun, then call again after RQ's
    delayed retry with ``skip_mycomap_refresh`` enabled.
    """
    from app.api.routes import gather_mycomap_sequences_for_queue
    from app.services.mycomap_service import (
        MycoMapComUnavailable,
        MycoMapRerunError,
        describe_mycomap_com_outage,
        fetch_mycomap_result_title,
        parse_mycomap_result_reference,
        resolve_mycomap_result_reference,
        validate_mycomap_url,
    )
    from app.services.mycomap_org_service import OrgResultError

    observation = fetch_observation_for_job(observation_id, observation_reuse_owner)
    genus = _resolve_inat_genus(observation, observation_id)
    existing_tree_record = find_observation_field_value_record(
        observation, PHYLOGENETIC_TREE_FIELD_NAME
    )
    if (
        existing_tree_record
        and str(existing_tree_record.get("value") or "").strip()
        and not recreate_existing_tree
        # Alan 8/4/26 - Building without replacing is also explicit consent.
        and not keep_existing_tree_url
    ):
        # A prior submission may finish while this job waits. Continue building;
        # the completion hook rechecks the field and preserves it unless the
        # submission explicitly requested replacement.
        _report_progress(
            progress, "The observation already links to a tree on iNaturalist; that link will be kept.")
    raw_mycomap_url = extract_observation_field_value(
        observation, MYCOMAP_BLAST_FIELD_NAME
    )
    mycomap_url = _select_mycomap_its_result_url(
        raw_mycomap_url, title_fetcher=fetch_mycomap_result_title,
    )
    # The search the observation already pointed at, before any fallback.
    field_mycomap_url = mycomap_url
    saved_mycomap_urls = _extract_mycomap_result_urls(raw_mycomap_url)
    if len(saved_mycomap_urls) > 1:
        selected_index = (
            saved_mycomap_urls.index(mycomap_url) + 1
            if mycomap_url in saved_mycomap_urls else 1
        )
        logger.info(
            "event=inat_tree.mycomap_result_selected observation_id=%s "
            "link_count=%s selected_index=%s",
            observation_id, len(saved_mycomap_urls), selected_index,
        )
        if selected_index > 1:
            _report_progress(
                progress,
                "The observation has several MycoMap BLAST links; using the ITS one.",
            )
    # Jobs queued before org support may already have created a replacement com
    # search while leaving the observation's org field alone. Finish those jobs
    # against the search they actually started; new jobs use the saved org URL.
    if skip_mycomap_refresh and mycomap_url and mycomap_rerun_details:
        from app.services.mycomap_service import is_mycomap_org_url
        legacy_created_url = str(mycomap_rerun_details.get("created_mycomap_url") or "")
        if (is_mycomap_org_url(mycomap_url)
                and mycomap_rerun_details.get("provider") != "org"
                and validate_mycomap_url(legacy_created_url, quiet=True)):
            mycomap_url = legacy_created_url
    org_fallback = (mycomap_rerun_details or {}).get("mycomap_org_fallback") or {}
    if skip_mycomap_refresh and org_fallback.get("org_url"):
        # An earlier pass switched to MycoMap.org while mycomap.com was down;
        # finish against the search that pass actually started.
        mycomap_url = org_fallback["org_url"]
    from app.services.fasta_utils import clean_dna_sequence as _clean_dna
    chosen_org_sequence_id = None
    if (not mycomap_url
            and not _clean_dna(observation_barcode_value(observation) or "")):
        # No DNA field on iNaturalist: use MycoMap.org's sequence -- the one
        # the user chose in the preview, or the only one it holds.
        org_sequences = _mycomap_org_sequences_for_observation(observation_id)
        if org_sequences is None and mycomap_org_sequence_id:
            # The choice was validated when the job was created; MycoMap.org
            # being briefly unreachable now must not lose it.
            chosen_org = {"url": (f"https://mycomap.org/blast-results/"
                                  f"{int(observation_id)}/{int(mycomap_org_sequence_id)}"),
                          "sequence_id": str(int(mycomap_org_sequence_id))}
        else:
            chosen_org = _choose_mycomap_org_sequence(
                observation_id, org_sequences, mycomap_org_sequence_id,
            )
        if chosen_org:
            mycomap_url = chosen_org["url"]
            chosen_org_sequence_id = chosen_org.get("sequence_id")
            _report_progress(
                progress,
                "The observation has no DNA field on iNaturalist; using "
                f"MycoMap.org's sequence and BLAST results ({mycomap_url}).",
            )
    if not mycomap_url:
        saved_created_url = str(
            (mycomap_rerun_details or {}).get("created_mycomap_url") or ""
        ).strip()
        if skip_mycomap_refresh and saved_created_url:
            mycomap_url = saved_created_url
        else:
            reused = _reuse_existing_mycomap_blast(
                observation, observation_id, mycomap_rerun_details,
                write_inat_field=True, progress=progress,
            )
            if reused:
                mycomap_url = reused["url"]
        if not mycomap_url:
            mycomap_rerun_details = _create_mycomap_blast_from_observation(
                observation,
                observation_id,
                mycomap_local_limit=mycomap_local_limit,
                mycomap_ncbi_limit=mycomap_ncbi_limit,
                pending_creation_details=mycomap_rerun_details,
                throttle=throttle_mycomap_creation,
            )
            return {
                "status": "waiting_for_ncbi",
                "notes": _build_inat_job_title(observation_id, genus),
                "inat_genus": genus,
                "mycomap_blast_url": mycomap_rerun_details["created_mycomap_url"],
                "mycomap_rerun_details": mycomap_rerun_details,
            }

    mycomap_url = mycomap_url.strip()
    parsed_reference = parse_mycomap_result_reference(mycomap_url)
    org_reference = parsed_reference if parsed_reference and parsed_reference["provider"] == "org" else None
    if org_reference:
        try:
            org_reference = resolve_mycomap_result_reference(mycomap_url)
        except OrgResultError as exc:
            # Unavailable (502) or not published yet (409) waits in the worker.
            from app.services.mycomap_org_service import deferral_details
            details = deferral_details(exc)
            unavailable = bool(details and details.get("mycomap_unavailable"))
            raise InatTreeError(
                str(exc), status=503 if unavailable else exc.status, details=details,
            ) from exc
        blast_id = org_reference["result_id"]
    else:
        from app.services.mycomap_service import is_mycomap_org_url
        if is_mycomap_org_url(mycomap_url):
            raise InatTreeError("The observation has an unsupported MycoMap.org results URL. Nothing was created or changed.", status=422)
        # A legacy do=results link is resolved just below, so its expected
        # "no r<digits>" miss is not worth a WARNING in errors.log.
        from app.services.mycomap_service import parse_legacy_mycomap_results_url
        blast_id = validate_mycomap_url(
            mycomap_url, quiet=bool(parse_legacy_mycomap_results_url(mycomap_url)))
    if not blast_id and not org_reference:
        # Alan 9/22/26 - A legacy do=results link names a Sequences/GenBank
        # record, not a BLAST (see resolve_legacy_mycomap_results_url). Follow
        # it to the BLASTs MycoMap already ran on that sequence. The saved
        # value is left as it is: it still works on MycoMap.
        from app.services.mycomap_service import resolve_legacy_mycomap_results_url
        resolution_warnings = []
        legacy = resolve_legacy_mycomap_results_url(
            mycomap_url, warnings=resolution_warnings,
        )
        if legacy:
            _report_progress(
                progress,
                "The observation's MycoMap link is in MycoMap's older format; "
                f"using the existing BLAST search it points to (r{legacy['blast_id']}).",
            )
            mycomap_url = legacy["url"]
            blast_id = legacy["blast_id"]
        elif resolution_warnings:
            # Alan 9/23/26 - MycoMap could not be asked, which is not the same as
            # "no search exists". Falling through would create a new search and
            # overwrite the observation's saved link on iNaturalist because of a
            # transient outage, so stop before anything is created or written.
            # The worker defers on mycomap_unavailable rather than failing, so
            # a blip during a long NCBI wait does not lose the whole job.
            raise InatTreeError(
                "MycoMap could not be reached to resolve the observation's "
                "older-style link; nothing was created. Rebuild the tree later.",
                status=503,
                details={"mycomap_unavailable": True},
            )
    if not blast_id and not org_reference:
        # Some older observations contain MycoMap's legacy query-string URL,
        # which cannot identify a result through the current API. If the
        # observation still has its ITS barcode, recover automatically by
        # creating a current search and replacing the field when it appears.
        from app.services.fasta_utils import clean_dna_sequence
        raw_its = observation_barcode_value(observation)
        # A prior pass may already have created a replacement search. Reuse it
        # when resuming instead of starting the same work twice.
        saved_created_url = str(
            (mycomap_rerun_details or {}).get("created_mycomap_url") or ""
        ).strip()
        reused_blast_id = (
            validate_mycomap_url(saved_created_url, quiet=True)
            if saved_created_url
            else None
        )
        existing = None if reused_blast_id else _reuse_existing_mycomap_blast(
            observation, observation_id, mycomap_rerun_details,
            write_inat_field=True, progress=progress,
        )
        if reused_blast_id:
            mycomap_url = saved_created_url
            blast_id = reused_blast_id
        elif existing:
            mycomap_url = existing["url"]
            blast_id = existing["blast_id"]
        elif clean_dna_sequence(raw_its or ""):
            from app.services.log_context import log_degradation
            log_degradation(
                logger,
                "invalid_mycomap_url_replaced",
                "Saved MycoMap URL was unusable; creating a replacement search from ITS",
                observation_id=observation_id,
            )
            mycomap_rerun_details = _create_mycomap_blast_from_observation(
                observation,
                observation_id,
                mycomap_local_limit=mycomap_local_limit,
                mycomap_ncbi_limit=mycomap_ncbi_limit,
                pending_creation_details=mycomap_rerun_details,
                write_inat_field=True,
                throttle=throttle_mycomap_creation,
            )
            return {
                "status": "waiting_for_ncbi",
                "notes": _build_inat_job_title(observation_id, genus),
                "inat_genus": genus,
                "mycomap_blast_url": mycomap_rerun_details["created_mycomap_url"],
                "mycomap_rerun_details": mycomap_rerun_details,
            }
        else:
            raise InatTreeError(
                "The observation's Mycomap BLAST Results field does not "
                "contain a valid MycoMap BLAST URL. Edit that iNaturalist field "
                "to contain the complete MycoMap result-page URL ending in an "
                "r-number, then retry the tree job.",
                status=422,
            )

    if skip_mycomap_refresh:
        mycomap_rerun_details = dict(mycomap_rerun_details or {})
    else:
        refresh_options = dict(
            rebuild_local_blast=bool(include_local),
            rebuild_ncbi_blast=bool(rebuild_ncbi_blast),
            mycomap_local_limit=mycomap_local_limit,
            mycomap_ncbi_limit=mycomap_ncbi_limit,
            progress=progress,
        )
        try:
            mycomap_rerun_details = _refresh_mycomap_blast_results(
                blast_id, mycomap_url=mycomap_url, **refresh_options,
            )
        except MycoMapComUnavailable as e:
            com_problem = describe_mycomap_com_outage(e.http_status)
            com_url, com_blast_id = mycomap_url, blast_id
            mycomap_url, org_reference = _switch_to_mycomap_org(
                observation_id, com_blast_id, com_problem, progress,
            )
            blast_id = org_reference["result_id"]
            try:
                mycomap_rerun_details = _refresh_mycomap_blast_results(
                    blast_id, mycomap_url=mycomap_url, **refresh_options,
                )
            except (MycoMapRerunError, OrgResultError) as org_exc:
                raise _mycomap_sites_down_error(com_problem, str(org_exc)) from org_exc
            _record_mycomap_org_fallback(
                mycomap_rerun_details, com_url, mycomap_url, com_blast_id, com_problem,
            )
        except (MycoMapRerunError, OrgResultError) as e:
            if isinstance(e, OrgResultError) and e.status == 502 and e.retryable:
                raise InatTreeError(str(e), status=503,
                                    details={"mycomap_unavailable": True}) from e
            raise InatTreeError(str(e), status=502) from e

    if ((rebuild_ncbi_blast and defer_after_ncbi_rerun)
            or (org_reference and mycomap_rerun_details.get("org_wait_sources"))) and not skip_mycomap_refresh:
        return {
            "status": "waiting_for_ncbi",
            "notes": _build_inat_job_title(observation_id, genus),
            "inat_genus": genus,
            "mycomap_blast_url": mycomap_url,
            "mycomap_rerun_details": mycomap_rerun_details,
        }

    if org_reference and skip_mycomap_refresh and mycomap_rerun_details.get("org_wait_sources"):
        from app.services.mycomap_org_service import rerun_pending
        try:
            still_pending = rerun_pending(mycomap_rerun_details)
        except OrgResultError as exc:
            raise InatTreeError(
                str(exc), status=503 if exc.retryable and exc.status == 502 else exc.status,
                details={"mycomap_unavailable": True} if exc.retryable and exc.status == 502 else None,
            ) from exc
        if still_pending:
            return {
                "status": "waiting_for_ncbi", "notes": _build_inat_job_title(observation_id, genus),
                "inat_genus": genus, "mycomap_blast_url": mycomap_url,
                "mycomap_rerun_details": mycomap_rerun_details,
            }

    if skip_mycomap_refresh and not org_reference:
        from app.services.mycomap_service import mycomap_ncbi_rerun_still_pending
        if mycomap_ncbi_rerun_still_pending(mycomap_rerun_details, mycomap_url,
                                            blast_id=blast_id):
            return {
                "status": "waiting_for_ncbi", "notes": _build_inat_job_title(observation_id, genus),
                "inat_genus": genus, "mycomap_blast_url": mycomap_url,
                "mycomap_rerun_details": mycomap_rerun_details,
            }

    if mycomap_rerun_details.get("auto_created"):
        ncbi_ready, mycomap_rerun_details = _check_auto_created_mycomap_ncbi_results(
            blast_id, mycomap_rerun_details, mycomap_url=mycomap_url
        )
        if not ncbi_ready:
            return {
                "status": "waiting_for_ncbi",
                "notes": _build_inat_job_title(observation_id, genus),
                "inat_genus": genus,
                "mycomap_blast_url": mycomap_url,
                "mycomap_rerun_details": mycomap_rerun_details,
            }
        if mycomap_rerun_details.get("ncbi_fallback_local_only"):
            include_ncbi = False

    payload, err = gather_mycomap_sequences_for_queue(
        mycomap_url, include_ncbi=include_ncbi, include_local=include_local,
        include_types=include_types,
    )
    if (err is not None and err[1] == 502 and not org_reference
            and not mycomap_rerun_details.get("mycomap_org_fallback")):
        # mycomap.com could not deliver the results (down, or its export
        # failing); MycoMap.org holds the same search under the same number.
        com_problem = _describe_com_fetch_failure(err[0].get("error"))
        com_url, com_blast_id = mycomap_url, blast_id
        mycomap_url, org_reference = _switch_to_mycomap_org(
            observation_id, com_blast_id, com_problem, progress,
        )
        blast_id = org_reference["result_id"]
        _record_mycomap_org_fallback(
            mycomap_rerun_details, com_url, mycomap_url, com_blast_id, com_problem,
        )
        payload, err = gather_mycomap_sequences_for_queue(
            mycomap_url, include_ncbi=include_ncbi, include_local=include_local,
            include_types=include_types,
        )
        if err is not None and err[1] == 502:
            raise _mycomap_sites_down_error(
                com_problem, err[0].get("error") or "MycoMap.org is unavailable",
            )
    if err is not None:
        body, status = err
        if org_reference and status == 502:
            raise InatTreeError(body.get('error', 'MycoMap.org is unavailable.'),
                                status=503, details={"mycomap_unavailable": True})
        if status == 409 and body.get('retryable'):
            # MycoMap has not published this BLAST's results yet: wait for them.
            raise InatTreeError(
                body.get('error', 'MycoMap BLAST results are not published yet.'),
                status=409, details={"mycomap_results_pending": True},
            )
        raise InatTreeError(
            body.get('error', 'Failed to fetch MycoMap sequences.'),
            # 404 = MycoMap has no such BLAST result. Passing it through keeps the
            # status honest; collapsing it to 502 reads as "our gateway is broken".
            status=status if status in (400, 404, 409, 422, 502) else 502,
        )
    pending_sources = set((payload or {}).get("pending_sources") or [])
    failed_sources = set((payload or {}).get("failed_sources") or [])
    if "ncbi" in pending_sources:
        queue_position = (payload or {}).get("ncbi_queue_position")
        mycomap_rerun_details["ncbi_status"] = "queued"
        from app.services.mycomap_service import record_mycomap_queue_position
        mycomap_rerun_details = record_mycomap_queue_position(
            mycomap_rerun_details, queue_position
        )
        mycomap_rerun_details["ncbi_fallback_local_only"] = True
        queue_suffix = (
            f" at position {queue_position}" if queue_position is not None else ""
        )
        backlog_warning = (
            f"MycoMap NCBI results are still queued{queue_suffix}; building "
            "from local MycoBLAST results now. Dikarya will check hourly and "
            "rebuild the tree when the NCBI results arrive."
        )
        mycomap_rerun_details["warnings"] = list(dict.fromkeys(
            list(mycomap_rerun_details.get("warnings") or []) + [backlog_warning]
        ))
    elif include_ncbi and "ncbi" in failed_sources and (payload or {}).get("sequences"):
        # The NCBI export can fail after MycoMap has already marked the search
        # complete. Use the same delayed append/rebuild path as a queued search,
        # but have the recheck try the download directly rather than waiting for
        # a result-count endpoint that may also be unavailable.
        mycomap_rerun_details["ncbi_fallback_local_only"] = True
        mycomap_rerun_details["ncbi_download_failed"] = True
        mycomap_rerun_details["warnings"] = list(dict.fromkeys(
            list(mycomap_rerun_details.get("warnings") or []) + [
                "MycoMap's NCBI export failed; this tree uses local results only. "
                "Dikarya will retry hourly and rebuild when NCBI sequences can be downloaded."
            ]
        ))
    sequences = (payload or {}).get('sequences') or []
    if len(sequences) < 2:
        if "ncbi" in pending_sources:
            queue_position = (payload or {}).get("ncbi_queue_position")
            queue_suffix = (
                f" (currently position {queue_position})"
                if queue_position is not None else ""
            )
            raise InatTreeError(
                "MycoMap's NCBI results are still queued"
                f"{queue_suffix}, and fewer than 2 usable local MycoBLAST "
                "sequences are available. Nothing is lost; rebuild this tree "
                "after the MycoMap queue advances.",
                status=409,
            )
        raise InatTreeError(
            "MycoMap returned fewer than 2 usable sequences; cannot build a tree.",
            status=422,
        )

    # The barcode is this search's own query when the observation had no
    # search saved, or the search in use is the one created from the barcode.
    created_url = str((mycomap_rerun_details or {}).get("created_mycomap_url") or "").strip()
    barcode_is_query = (not field_mycomap_url
                        or bool(created_url and created_url == mycomap_url))

    # Alan 12/31/26 - A common species can fill both hit lists (job nvs8); then
    # search deeper and take a few tips of each group of near-identical hits.
    # A user who chose how many hits to add gets exactly those.
    from app.services.common_species_service import (
        LEFT_OUT_KEY, deepen_if_saturated, hit_limits_are_default,
    )
    if include_ncbi and include_local and hit_limits_are_default(
            mycomap_local_limit, mycomap_ncbi_limit):
        payload = deepen_if_saturated(
            payload,
            _deep_search_query(observation, observation_id, sequences, barcode_is_query),
            keep_observation=f"inat:{int(observation_id)}",
            include_types=include_types, progress=progress,
        )
        sequences = payload["sequences"]

    # Ensure an observation's own ITS barcode is represented in the tree.
    added_inat_its, matched_inat_its_tip = _maybe_add_inat_its_sequence(
        observation, observation_id, sequences, barcode_is_query=barcode_is_query,
    )
    if chosen_org_sequence_id and not (added_inat_its or matched_inat_its_tip):
        # No DNA field: the tree is for the chosen MycoMap.org sequence.
        added_inat_its, matched_inat_its_tip = _ensure_chosen_mycomap_org_sequence(
            observation_id, chosen_org_sequence_id, sequences,
        )
    if not genus:
        genus = _resolve_inat_genus(
            observation,
            observation_id,
            source_tip_name=matched_inat_its_tip,
        )
    corrected_names = _apply_inat_genus_check(
        observation, observation_id, sequences, genus,
    )
    if corrected_names:
        matched_inat_its_tip = corrected_names.get(
            matched_inat_its_tip, matched_inat_its_tip)
        _report_progress(
            progress,
            f"MycoMap files this observation under another genus; using {genus}, "
            f"as on iNaturalist, for {len(corrected_names)} tip"
            f"{'s' if len(corrected_names) != 1 else ''}.",
            icon="done",
        )
    job_params = _build_inat_tree_job_params(
        observation_id, mycomap_url, payload or {}, sequences, genus=genus,
        thorough_tree=thorough_tree,
    )
    metrics = {
        "notes": _build_inat_job_title(observation_id, genus),
        "inat_genus": genus,
        "inat_source_display_name": _build_inat_source_display_name(observation, observation_id),
        "mycomap_blast_url": mycomap_url,
        "inat_added_its_sequence": bool(added_inat_its),
        "mycomap_blast_rerun": mycomap_rerun_details,
        "mycomap_local_blast_rebuilt": (
            mycomap_rerun_details.get("local_status") == "completed"
        ),
        "mycomap_ncbi_blast_rebuilt": bool(
            (
                rebuild_ncbi_blast
                and mycomap_rerun_details.get("ncbi")
                and "ncbi" not in pending_sources
            )
            or (
                mycomap_rerun_details.get("auto_created")
                and mycomap_rerun_details.get("ncbi_status") == "available"
            )
        ),
        "mycomap_local_blast_limit": mycomap_rerun_details.get("local_limit"),
        "mycomap_ncbi_blast_limit": mycomap_rerun_details.get("ncbi_limit"),
        "mycomap_preparation_status": "completed",
        "mycomap_blast_auto_created": bool(
            mycomap_rerun_details.get("auto_created")
        ),
    }
    refresh_warnings = list(dict.fromkeys(
        list(mycomap_rerun_details.get("warnings") or [])
        + list((payload or {}).get("warnings") or [])))
    if refresh_warnings:
        metrics["mycomap_refresh_warnings"] = refresh_warnings
    if added_inat_its:
        metrics["inat_added_its_name"] = added_inat_its
    if matched_inat_its_tip:
        metrics["inat_matched_its_tip"] = matched_inat_its_tip
    return {
        "job_params": job_params,
        "metrics": metrics,
        "mycomap_blast_url": mycomap_url,
        "inat_added_its_sequence": bool(added_inat_its),
        LEFT_OUT_KEY: (payload or {}).get(LEFT_OUT_KEY) or [],
    }


def create_job_from_inat_observation(raw_input: str, user=None,
                                      include_ncbi: bool = True,
                                      include_local: bool = True,
                                      include_types: bool = True,
                                      rebuild_ncbi_blast: bool = False,
                                      recreate_existing_tree: bool = False,
                                      keep_existing_tree_url: bool = False,
                                      mycomap_local_limit=None,
                                      mycomap_ncbi_limit=None,
                                      public_base_url: Optional[str] = None,
                                      queue_name: str = "phylo_high",
                                      queue_class: str = "high",
                                      source: str = "inaturalist_single_tree",
                                      extra_metrics: Optional[Dict[str, Any]] = None,
                                      observation_data: Optional[Dict[str, Any]] = None,
                                      mycomap_org_sequence_id: Optional[str] = None,
                                      thorough_tree: bool = False,
                                      ) -> Dict[str, Any]:
    """Validate the iNat input and queue preparation for a one-click tree job.

    Returns a dict with: status, job_id, observation_id, mycomap_blast_url,
    tree_view_url, tree_status_url, message.
    """
    from app.config import Config
    from app.extensions import db
    from app.models import Job
    from app.workers.queue import enqueue_job

    observation_id = parse_single_observation_input(raw_input)
    # Alan 8/4/26 - Keeping the existing URL wins over replacing it.
    keep_existing_tree_url = bool(keep_existing_tree_url)
    if keep_existing_tree_url:
        recreate_existing_tree = False
    # Validate fresh server-side data before creating a database row or RQ job.
    # Browser previews can be stale, and API callers need the same validation.
    observation = observation_data if observation_data is not None else fetch_observation(observation_id)
    if (_has_nonempty_field(observation, PHYLOGENETIC_TREE_FIELD_NAME)
            and not recreate_existing_tree and not keep_existing_tree_url):
        _observation_failure(observation, observation_id, "existing_tree_without_choice")
        raise InatTreeError(
            "This observation already has a tree. Choose Replace existing tree URL "
            "or Keep existing URL before building a new tree.", status=409,
        )
    from app.services.fasta_utils import clean_dna_sequence
    if not (_has_nonempty_field(observation, MYCOMAP_BLAST_FIELD_NAME)
            or clean_dna_sequence(observation_barcode_value(observation) or "")):
        # The worker asks MycoMap.org again when it prepares the job; here it
        # only matters that one sequence is decided (alone, or chosen).
        org_sequences = _mycomap_org_sequences_for_observation(observation_id)
        chosen_org = _choose_mycomap_org_sequence(
            observation_id, org_sequences, mycomap_org_sequence_id,
        )
        if chosen_org:
            mycomap_org_sequence_id = chosen_org["sequence_id"]
        else:
            _observation_failure(observation, observation_id, "missing_sequence_inputs")
            raise InatTreeError(
                _no_sequence_message(observation_id, org_sequences),
                status=422,
                failure_code=("inat_tree_mycomap_org_ambiguous" if org_sequences
                              else "inat_tree_missing_sequence_inputs"),
            )
    initial_genus = _clean_display_text((extra_metrics or {}).get("inat_genus"))
    rq_meta = {
        "queue_class": queue_class,
        "source": source,
    }
    if extra_metrics:
        rq_meta.update(extra_metrics)

    job_id = generate_job_id()
    job_params = {
        "input_type": "inat_tree_preparation",
        "notes": _build_inat_job_title(observation_id, initial_genus),
        "trim_terminal_overhangs": DEFAULT_TREE_PARAMS["trim_terminal_overhangs"],
        # Top level so resolve_job_timeout() budgets the tree stage: the
        # worker replaces this payload after preparation, but the RQ timeout
        # is fixed when the job is queued.
        "tree_method": one_click_tree_engine_params(thorough_tree)["tree_method"],
        "_inat_tree_preparation": {
            "observation_id": observation_id,
            "include_ncbi": bool(include_ncbi),
            "include_local": bool(include_local),
            "include_types": bool(include_types),
            "rebuild_ncbi_blast": bool(rebuild_ncbi_blast),
            "recreate_existing_tree": bool(recreate_existing_tree),
            "keep_existing_tree_url": keep_existing_tree_url,
            "mycomap_local_limit": mycomap_local_limit,
            "mycomap_ncbi_limit": mycomap_ncbi_limit,
            "mycomap_org_sequence_id": (
                str(mycomap_org_sequence_id) if mycomap_org_sequence_id else None
            ),
            # Read back by the worker when it builds the real payload.
            "thorough_tree": bool(thorough_tree),
        },
    }
    metrics = _build_inat_tree_metrics(
        observation_id,
        queue_class=queue_class,
        source=source,
        public_base_url=public_base_url,
        rebuild_ncbi_blast=bool(rebuild_ncbi_blast),
        recreate_existing_tree=bool(recreate_existing_tree),
        keep_existing_tree_url=keep_existing_tree_url,
        genus=initial_genus,
        extra_metrics=extra_metrics,
        thorough_tree=bool(thorough_tree),
    )
    metrics["mycomap_preparation_status"] = "queued"
    job_record = Job(
        id=job_id,
        status="queued",
        job_dir=str(Config.JOB_DIR / job_id),
        input_type=job_params["input_type"],
        metrics=metrics,
    )
    if user is not None and getattr(user, 'is_authenticated', False):
        job_record.user_id = user.id
    db.session.add(job_record)
    db.session.commit()
    try:
        rq_meta["inat_tree_preparation"] = "queued"
        enqueue_job(
            job_params,
            queue_name=queue_name,
            meta=rq_meta,
            job_id=job_id,
        )
    except Exception:
        metrics = dict(job_record.metrics or {})
        metrics["mycomap_preparation_status"] = "failed"
        metrics["error"] = "Unable to queue iNaturalist tree preparation."
        job_record.metrics = metrics
        job_record.status = "failed"
        db.session.commit()
        raise

    if keep_existing_tree_url:
        message = (
            "Tree job queued. Dikarya will build a new tree and leave the "
            "iNaturalist observation's existing “Phylogenetic Tree” field "
            "URL unchanged."
        )
    elif recreate_existing_tree:
        message = (
            "Tree re-creation queued. When the new tree finishes, Dikarya "
            "will replace the existing “Phylogenetic Tree” field URL on the "
            "iNaturalist observation."
        )
    elif rebuild_ncbi_blast:
        message = (
            "Tree job queued. Dikarya will refresh MycoMap local and NCBI "
            "BLAST results in the background, wait for the NCBI results "
            "without blocking other tree jobs, then build the tree. When it "
            "finishes, Dikarya will add a “Phylogenetic Tree” field to the "
            "iNaturalist observation."
        )
    else:
        message = (
            "Tree job queued. If the observation has saved Mycomap BLAST "
            "Results, Dikarya will refresh and use them. If it only has a DNA "
            "Barcode ITS, Dikarya will create the Mycomap BLAST, add its URL "
            "to iNaturalist, check once a minute for NCBI results, and then "
            "build the tree. When it finishes, Dikarya will add a “Phylogenetic "
            "Tree” field to the observation."
        )
    return {
        "status": "queued",
        "job_id": job_id,
        "observation_id": observation_id,
        "mycomap_blast_url": None,
        "tree_status_url": f"/job/{job_id}",
        "tree_view_url": f"/job/{job_id}",
        "inat_added_its_sequence": None,
        "mycomap_local_blast_rebuilt": False,
        "mycomap_ncbi_blast_rebuilt": False,
        "mycomap_ncbi_blast_rebuild_requested": bool(rebuild_ncbi_blast),
        "recreate_existing_tree": bool(recreate_existing_tree),
        "keep_existing_tree_url": keep_existing_tree_url,
        "queue_class": queue_class,
        "message": message,
    }


def create_jobs_from_inat_scope(raw_input: str, resolved_type: str, user=None,
                                public_base_url: Optional[str] = None,
                                include_types: bool = True,
                                mycomap_local_limit=None,
                                mycomap_ncbi_limit=None) -> Dict[str, Any]:
    """Queue one one-click tree job for each eligible observation in a scope."""
    deadline = time.monotonic() + BATCH_QUEUE_TIME_BUDGET_SECONDS
    parsed = parse_inaturalist_tree_input(raw_input)
    resolved = resolve_inaturalist_user_or_project(parsed, preferred_type=resolved_type)
    if resolved.get("type") == "ambiguous":
        raise InatTreeError("Choose whether to use the matching user or project before queueing.")
    if resolved.get("type") == "not_found":
        raise InatTreeError(resolved.get("message") or "No iNaturalist user or project was found.", status=404)
    if resolved.get("type") not in {"user", "project"}:
        raise InatTreeError("Batch tree queueing requires an iNaturalist username or project.")

    scope = resolved["scope"]
    collected = _collect_tree_eligible_observations(scope)
    observations = collected.get("observations") or []
    eligible_count = len(observations)
    if anonymous_batch_limit_exceeded(user, eligible_count):
        raise InatTreeError(
            anonymous_batch_limit_message(eligible_count),
            status=401,
            failure_code="inat_tree_batch_login_required",
            details={
                "login_required": True,
                "eligible_count": eligible_count,
                "anonymous_batch_limit": ANONYMOUS_BATCH_TREE_LIMIT,
            },
        )
    queue_class = "high" if eligible_count == 1 else "bulk"
    queue_name = "phylo_high" if queue_class == "high" else "phylo_bulk"
    batch_id = uuid.uuid4().hex
    job_ids: List[str] = []
    failed_observations: List[Dict[str, Any]] = []
    not_queued_count = 0
    # Observations whose job may exist although no job id came back: the
    # database dropped out during their commit. Retrying those would queue a
    # second job, so a batch with any of them never says "try again".
    uncertain_count = 0

    for index, observation in enumerate(observations):
        if time.monotonic() >= deadline:
            not_queued_count = eligible_count - index
            logger.warning(
                "event=inat_tree.batch_truncated Time budget spent after "
                "%d of %d observations; %d left unqueued batch=%s",
                index, eligible_count, not_queued_count, batch_id,
            )
            break
        obs_id = int(observation.get("id"))
        try:
            result = create_job_from_inat_observation(
                str(obs_id),
                user=user,
                include_types=include_types,
                public_base_url=public_base_url,
                queue_name=queue_name,
                queue_class=queue_class,
                source="inaturalist_batch_tree",
                mycomap_local_limit=mycomap_local_limit,
                mycomap_ncbi_limit=mycomap_ncbi_limit,
                extra_metrics={
                    "batch_id": batch_id,
                    "batch_scope_type": scope["type"],
                    "batch_scope_value": scope.get("value"),
                    "batch_scope_filters": scope.get("filters") or {},
                    "inat_genus": _extract_inat_genus(observation),
                },
                observation_data=observation,
            )
            job_ids.append(result["job_id"])
        except InatTreeError as exc:
            logger.warning(
                "Could not queue iNaturalist batch observation %s: %s", obs_id, exc
            )
            failed_observations.append({
                "observation_id": obs_id,
                "error": str(exc),
            })
        except Exception as exc:
            from app.extensions import db
            from app.services.error_responses import is_database_unavailable

            db.session.rollback()
            if is_database_unavailable(exc):
                uncertain_count += 1
            logger.exception(
                "Unexpected failure queueing iNaturalist batch observation %s", obs_id
            )
            failed_observations.append({
                "observation_id": obs_id,
                "error": "Unable to queue this observation's tree job.",
            })

    queued_count = len(job_ids)
    failed_count = len(failed_observations)

    skipped_tree = int(collected.get("skipped_existing_tree_count") or 0)
    skipped_myco = int(collected.get("skipped_missing_mycomap_count") or 0)
    auto_create_mycomap = int(
        collected.get("auto_create_mycomap_blast_count") or 0
    )
    # Nothing queued is a failure whether every attempt failed or the time
    # budget ran out (collecting the scope can spend it before the first try);
    # a 202 here would show a success notice for a batch with no jobs.
    if eligible_count and queued_count == 0 and (failed_count or not_queued_count):
        if uncertain_count:
            message = (
                "The database stopped answering while these tree jobs were being "
                "queued, so some may have been created. Check My Jobs before "
                "trying again."
            )
        elif not not_queued_count:
            message = "No tree jobs could be queued. Please try again."
        else:
            message = (
                "No tree jobs could be queued before this request ran out of time. "
                "Please try again."
            )
        raise InatTreeError(
            message,
            status=503,
            failure_code="submission_uncertain" if uncertain_count else None,
            details={
                "partial": False,
                "submission_uncertain": bool(uncertain_count),
                "eligible_count": eligible_count,
                "queued_count": 0,
                "failed_count": failed_count,
                "not_queued_count": not_queued_count,
                "failed_observations": failed_observations,
                "skipped_existing_tree_count": skipped_tree,
                "skipped_missing_mycomap_count": skipped_myco,
                "batch_id": batch_id,
                "job_ids": [],
                "queue_class": queue_class,
                "scope_type": scope["type"],
                "scope_value": scope.get("value"),
            },
        )
    if queued_count > 1:
        message = (
            f"Queued {queued_count} bulk tree jobs. These will run in the "
            "background without blocking one-at-a-time tree jobs."
        )
    elif queued_count == 1:
        priority_label = "high-priority" if queue_class == "high" else "bulk"
        message = f"Queued 1 {priority_label} tree job."
    elif failed_count:
        message = "No eligible iNaturalist tree jobs could be queued."
    else:
        message = _message_for_scope_counts(scope, collected)
    if queued_count and (skipped_tree or skipped_myco):
        message += (
            f" Skipped {skipped_tree} observations that already had trees "
            f"and {skipped_myco} without Mycomap BLAST Results or DNA Barcode ITS."
        )
    if queued_count and auto_create_mycomap:
        blast_noun = "job" if auto_create_mycomap == 1 else "jobs"
        message += (
            f" {auto_create_mycomap} {blast_noun} will create Mycomap BLAST "
            "Results from DNA Barcode ITS and add the URL to iNaturalist "
            "before building the tree."
        )
    if failed_count:
        message += (
            f" {failed_count} eligible observation"
            f"{'s' if failed_count != 1 else ''} could not be queued."
        )
        if queued_count:
            message += " The other queued jobs are unaffected."
    if not_queued_count:
        message += (
            f" {not_queued_count} more eligible observation"
            f"{'s were' if not_queued_count != 1 else ' was'} not queued, "
            "because this batch is too large to queue in one request. Run it "
            "again once these trees have finished; observations that already "
            "have a tree are skipped."
        )
    # Alan 12/16/26 - A partial success can hide an uncertain commit too: say so,
    # or the "run it again" advice above could queue a second tree for it.
    if uncertain_count:
        message += (
            f" The database stopped answering while {uncertain_count} of them "
            f"{'was' if uncertain_count == 1 else 'were'} being queued, so "
            f"{'it' if uncertain_count == 1 else 'they'} may have been created "
            "anyway. Check My Jobs before trying again."
        )

    return {
        "status": "success",
        "partial": bool(failed_count or not_queued_count),
        "submission_uncertain": bool(uncertain_count),
        "uncertain_count": uncertain_count,
        "eligible_count": eligible_count,
        "queued_count": queued_count,
        "failed_count": failed_count,
        "not_queued_count": not_queued_count,
        "failed_observations": failed_observations,
        "skipped_existing_tree_count": skipped_tree,
        "skipped_missing_mycomap_count": skipped_myco,
        "auto_create_mycomap_blast_count": auto_create_mycomap,
        "batch_id": batch_id,
        "job_ids": job_ids,
        "queue_class": queue_class,
        "scope_type": scope["type"],
        "scope_value": scope.get("value"),
        "message": message,
    }


# ---------------------------------------------------------------------------
# Tree-viewer integration: highlight the source observation in blue
# ---------------------------------------------------------------------------

_INAT_TIP_TOKEN_RE_TMPL = r"(?<![A-Za-z0-9]){tok}(?![0-9])"
_CONTAMINANT_LABEL_RE = re.compile(r"contamin(?:a|e)nt", re.IGNORECASE)


def _iter_tree_tip_names(node):
    """Yield tip (leaf) names from a tree_state.json `tree_structure` subtree."""
    if not isinstance(node, dict):
        return
    children = node.get("children") or []
    if not children:
        name = node.get("name")
        if isinstance(name, str) and name:
            yield name
        return
    for c in children:
        yield from _iter_tree_tip_names(c)


def _find_source_observation_tip(tree_structure: Dict[str, Any], observation_id: int) -> Optional[str]:
    """Return the tip label corresponding to the source iNaturalist observation.

    MycoMap-derived FASTA labels usually encode the observation as the
    token ``iNat<id>``. We match that exact token (case-insensitive),
    with a digit-boundary check so ``iNat254525876`` doesn't match
    ``iNat2545258761``.
    """
    if not observation_id:
        return None
    tok = f"iNat{int(observation_id)}"
    pat = re.compile(_INAT_TIP_TOKEN_RE_TMPL.format(tok=re.escape(tok)), re.IGNORECASE)
    matches = [name for name in _iter_tree_tip_names(tree_structure) if pat.search(name)]
    if not matches:
        return None
    exact_token = tok.casefold()

    def score(name: str) -> Tuple[int, int]:
        first = name.split()[0].casefold() if name.split() else ""
        contaminant_penalty = 1 if _CONTAMINANT_LABEL_RE.search(name) else 0
        exact_first_token_penalty = 0 if first == exact_token else 1
        return contaminant_penalty, exact_first_token_penalty

    return sorted(matches, key=score)[0]


def highlight_source_observation_tip(job_id: str, observation_id: int,
                                       extra_tip_names: Optional[List[str]] = None,
                                       display_name: Optional[str] = None
                                       ) -> List[str]:
    """Materialize tree_state.json for ``job_id`` and add the source-observation
    tip(s) to the Default selection set (blue, ``#1f77b4``).

    Tips are picked up in two ways:
      1. By name pattern: any tip whose label contains the token
         ``iNat<observation_id>``.
      2. By exact name match against ``extra_tip_names`` (e.g. a MycoMap
         result whose sequence was an exact match for the observation's
         DNA Barcode ITS, typically labelled by its GenBank accession).

    Returns the list of tip names that were colored. Never raises.
    """
    try:
        from app.config import Config
        from app.services.tree_edit_service import tree_state_lock
        job_dir = Config.JOB_DIR / job_id

        # The display name may require an iNaturalist API call, so it is
        # resolved BEFORE the lock is taken: the tree-state lock must never be
        # held across network I/O. Everything after it is fast local work, and
        # the state is read fresh inside the lock so a viewer edit made while
        # the lookup was in flight is not overwritten by a stale snapshot.
        source_label = _clean_display_text(display_name)
        if not source_label and observation_id:
            try:
                observation = fetch_observation(observation_id)
                source_label = _build_inat_source_display_name(observation, observation_id)
            except Exception:
                source_label = ""

        with tree_state_lock(job_dir):
            return _apply_inat_source_highlight(
                job_dir, observation_id, extra_tip_names, source_label
            )
    except Exception as e:
        logger.warning("highlight_source_observation_tip failed for job %s: %s",
                       job_id, type(e).__name__)
        return []


def _apply_inat_source_highlight(job_dir, observation_id: int,
                                 extra_tip_names: Optional[List[str]],
                                 source_label: str) -> List[str]:
    """Fast local half of the source highlight; the caller holds tree_state_lock."""
    from app.services.tree_edit_service import load_tree_state, rename_tip, save_tree_state

    state = load_tree_state(job_dir)
    if not state or not isinstance(state.get("tree_structure"), dict):
        return []
    all_tip_names = list(_iter_tree_tip_names(state["tree_structure"]))
    targets: List[str] = []

    for raw in (extra_tip_names or []):
        if not raw:
            continue
        wanted = str(raw)
        if wanted in all_tip_names and wanted not in targets:
            targets.append(wanted)
            continue
        # Fall back to matching by first whitespace token (FASTA IDs
        # sometimes get normalized to the leading accession only).
        first = wanted.split()[0] if wanted.split() else ""
        if first:
            for tn in all_tip_names:
                if tn == first or tn.split()[0] == first:
                    if tn not in targets:
                        targets.append(tn)
                    break

    pattern_tip = _find_source_observation_tip(state["tree_structure"], observation_id)
    if pattern_tip and pattern_tip not in targets:
        targets.append(pattern_tip)

    if not targets:
        return []

    if source_label:
        for tip in targets:
            display_label = _source_display_label_for_tip(tip, source_label, observation_id)
            rename_tip(state, tip, display_label)

    sel_sets = state.get("selection_sets") or {}
    if not isinstance(sel_sets, dict):
        sel_sets = {}
    default_members = list(sel_sets.get("Default") or [])
    for tip in targets:
        if tip not in default_members:
            default_members.append(tip)
    sel_sets["Default"] = default_members
    state["selection_sets"] = sel_sets
    colors = state.get("selection_set_colors") or {}
    if not isinstance(colors, dict):
        colors = {}
    colors.setdefault("Default", "#1f77b4")
    state["selection_set_colors"] = colors
    state.setdefault("active_selection_set", "Default")

    # Alan 6/2/26 - When the iNat source observation is the single focal tip, make Auto
    # root the default (anchored on that sequence of interest) rather than the generic
    # midpoint default. The shared helper only overrides the build-time default ("" or
    # "MIDPOINT") and won't persist a partial state if auto-rooting fails.
    if len(targets) == 1:
        from app.services.tree_edit_service import apply_auto_root_default
        state = apply_auto_root_default(job_dir, state, targets[0],
                                        source="inat_highlight")

    save_tree_state(job_dir, state)
    return targets


# ---------------------------------------------------------------------------
# Worker post-completion hook
# ---------------------------------------------------------------------------

def post_completed_tree_to_inaturalist(job_id: str, metrics: Dict[str, Any]) -> Dict[str, Any]:
    """Write the public Dikarya tree URL into the iNaturalist observation.

    Returns a dict describing the outcome:
      {status: "success"|"failed"|"skipped",
       inat_tree_url: str | None,
       inat_observation_field_value_id: int | None,
       error: str | None}

    Never raises. The caller must not fail the tree job if the iNat write
    fails and is responsible for merging the result into Job.metrics.
    """
    out: Dict[str, Any] = {
        "status": "skipped",
        "inat_tree_url": None,
        "inat_observation_field_value_id": None,
        "error": None,
    }
    try:
        observation_id = int(metrics.get("inat_observation_id") or 0)
        if not observation_id:
            out["error"] = "missing observation id"
            out["status"] = "failed"
            return out

        # Alan 8/4/26 - The user asked for an extra tree, so leave the
        # observation's existing Phylogenetic Tree field URL alone.
        if metrics.get("inat_skip_field_update"):
            out["status"] = "skipped"
            out["skipped_reason"] = "kept existing Phylogenetic Tree field URL"
            return out

        if not metrics.get("inat_replace_existing_tree"):
            observation = fetch_observation(observation_id)
            if _has_nonempty_field(observation, PHYLOGENETIC_TREE_FIELD_NAME):
                out["status"] = "skipped"
                out["skipped_reason"] = "preserved tree URL added since submission"
                return out

        # Build the external tree URL. Prefer url_for(_external=True) when
        # SERVER_NAME is configured; otherwise fall back to the configured
        # INAT_PUBLIC_BASE_URL.
        tree_url: Optional[str] = None
        try:
            from flask import url_for
            tree_url = url_for("main.job_page", job_id=job_id, _external=True)
        except Exception:
            tree_url = None
        if not tree_url or tree_url.startswith("/"):
            base = (
                (current_app.config.get("INAT_PUBLIC_BASE_URL") or "")
                or (metrics.get("inat_public_base_url") or "")
            ).strip().rstrip("/")
            if base:
                tree_url = f"{base}/job/{job_id}"
            else:
                out["status"] = "skipped"
                out["error"] = "missing public base URL"
                return out
        out["inat_tree_url"] = tree_url

        result = set_observation_field_value(
            observation_id, PHYLOGENETIC_TREE_FIELD_NAME, tree_url
        )
        if isinstance(result, dict):
            ofv_id = result.get("id") or result.get("uuid")
            out["inat_observation_field_value_id"] = ofv_id
        out["status"] = "success"
        return out
    except InatTreeError as e:
        out["status"] = "failed"
        out["error"] = str(e)[:300]
        # An InatTreeError's text is written for the user; the other errors
        # above and below are internal and stay out of the activity feed.
        out["user_message"] = out["error"]
        logger.warning("iNat write failed for job %s: %s", job_id, out["error"])
        return out
    except Exception as e:  # pragma: no cover - defensive
        out["status"] = "failed"
        out["error"] = f"{type(e).__name__}"[:300]
        logger.warning("iNat write unexpected error for job %s: %s", job_id, type(e).__name__)
        return out
