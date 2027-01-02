"""Mushroom Observer observation import and one-click tree integration."""
from __future__ import annotations

import logging
import hashlib
import html
import re
import http.client
import urllib.error
import urllib.parse
import urllib.request
from app.services.api_diagnostics import diagnostic_urlopen, record_api_failure
from app.services.job_id_service import generate_job_id
from typing import Any, Dict, List, Optional, Tuple

from flask import current_app

logger = logging.getLogger(__name__)

MO_API_BASE = "https://mushroomobserver.org/api2"
MO_OBSERVATION_BASE = "https://mushroomobserver.org/obs"
USER_AGENT = "Dikarya Phylogenetic Tree Builder 1.0"
REQUEST_TIMEOUT = 30
MAX_RAW_INPUT_LEN = 500
MO_COMMENT_SUMMARY = "Phylogenetic tree"


class MushroomObserverError(Exception):
    """User-facing Mushroom Observer error with an HTTP status."""

    def __init__(self, message: str, status: int = 400, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status = status
        self.details = details


def _mycomap_org_error(exc, status: Optional[int] = None) -> "MushroomObserverError":
    """Map a MycoMap.org failure the way prepare_inat_tree_job does.

    MycoMap.org not answering (503) and BLAST results not published yet (409)
    carry the marker that makes the worker wait instead of failing the job.
    """
    from app.services.mycomap_org_service import deferral_details
    details = deferral_details(exc)
    if details and details.get("mycomap_unavailable"):
        return MushroomObserverError(str(exc), status=503, details=details)
    if details:
        return MushroomObserverError(str(exc), status=409, details=details)
    return MushroomObserverError(str(exc), status=status or exc.status)


def parse_mushroom_observer_input(raw_input: str) -> int:
    """Return an observation ID from a bare ID or an official MO URL shape."""
    raw = str(raw_input or "").strip()
    if not raw:
        raise MushroomObserverError("Enter a Mushroom Observer observation URL or number.")
    if len(raw) > MAX_RAW_INPUT_LEN:
        raise MushroomObserverError("Mushroom Observer input is too long.")
    if raw.isdigit():
        if len(raw) > 12 or int(raw) <= 0:
            raise MushroomObserverError("Mushroom Observer observation number is invalid.")
        return int(raw)

    candidate = raw if re.match(r"^https?://", raw, re.IGNORECASE) else f"https://{raw}"
    try:
        parsed = urllib.parse.urlsplit(candidate)
        port = parsed.port
    except (TypeError, ValueError):
        raise MushroomObserverError("That Mushroom Observer URL is invalid.")
    if parsed.scheme.lower() not in {"http", "https"}:
        raise MushroomObserverError("Mushroom Observer URLs must use HTTP or HTTPS.")
    if parsed.username or parsed.password or port is not None:
        raise MushroomObserverError("That Mushroom Observer URL is invalid.")
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if hostname not in {"mushroomobserver.org", "www.mushroomobserver.org"}:
        raise MushroomObserverError("That URL is not from mushroomobserver.org.")

    path = urllib.parse.unquote(parsed.path or "")
    patterns = (
        r"^/(\d+)/?$",
        r"^/obs/(\d+)/?$",
        r"^/observations/(\d+)/?$",
        r"^/observer/show_observation/(\d+)/?$",
    )
    for pattern in patterns:
        match = re.fullmatch(pattern, path, re.IGNORECASE)
        if match and int(match.group(1)) > 0:
            return int(match.group(1))
    raise MushroomObserverError(
        "Enter a Mushroom Observer observation URL, such as "
        "mushroomobserver.org/obs/575883, or its observation number."
    )


def _map_upstream_status(upstream_code: int) -> Tuple[int, str]:
    """Translate a Mushroom Observer HTTP status into ours, plus a message.

    Forwarding the upstream code verbatim for everything under 500 was wrong in
    both directions:

    * an upstream 401/403 became a Dikarya 401/403, telling a signed-in user
      that *they* were not authorized when the failure is entirely between this
      server and Mushroom Observer;
    * every other 4xx (400 from a malformed request of ours, 422, and so on)
      became the user's problem too.

    So the only upstream status that keeps its meaning is 404, which really does
    mean "no such observation", and 429, which really does mean "come back
    later" (503, because the throttling is on our shared client, not on this
    user). Everything else is an upstream/integration fault and is reported as
    such: 502.
    """
    if upstream_code == 404:
        return 404, "That observation was not found on Mushroom Observer."
    if upstream_code == 429:
        return 503, ("Mushroom Observer is rate-limiting requests right now. "
                     "Please try again in a minute.")
    if upstream_code >= 500:
        return 502, f"Mushroom Observer API returned HTTP {upstream_code}."
    return 502, (f"Mushroom Observer rejected the request (HTTP "
                 f"{upstream_code}). This is a problem with the Mushroom "
                 f"Observer integration, not with your account.")


def _api_request(table: str, *, params: Optional[Dict[str, Any]] = None,
                 method: str = "GET", body: Optional[Dict[str, Any]] = None,
                 timeout: Optional[float] = None) -> Dict[str, Any]:
    # ``timeout`` lets a caller with its own request budget (tip record cards)
    # cap the socket timeout below the default.
    timeout = REQUEST_TIMEOUT if timeout is None else max(1.0, min(float(timeout), REQUEST_TIMEOUT))
    query = urllib.parse.urlencode(params or {})
    url = f"{MO_API_BASE}/{table}"
    if query:
        url = f"{url}?{query}"
    data = None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if body is not None:
        data = urllib.parse.urlencode(body).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with diagnostic_urlopen(request, timeout=timeout) as response:
            import json

            payload = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
    except urllib.error.HTTPError as exc:
        status, message = _map_upstream_status(exc.code)
        logger.warning(
            "Mushroom Observer API HTTP error table=%s method=%s status=%s",
            table, method, exc.code,
        )
        raise MushroomObserverError(message, status=status)
    except urllib.error.URLError as exc:
        logger.warning(
            "Mushroom Observer API network error table=%s method=%s reason=%s",
            table, method, exc.reason,
        )
        raise MushroomObserverError("Mushroom Observer could not be reached.", status=502)
    except TimeoutError:
        logger.warning(
            "Mushroom Observer API timed out table=%s method=%s", table, method
        )
        raise MushroomObserverError(
            f"Mushroom Observer did not respond within {timeout:g} seconds. "
            "Please try again.",
            status=504,
        )
    except ValueError:
        logger.warning(
            "Mushroom Observer API returned invalid JSON table=%s method=%s",
            table, method,
        )
        raise MushroomObserverError("Mushroom Observer returned an invalid response.", status=502)
    except (http.client.HTTPException, OSError) as exc:
        # A body cut off mid-read (IncompleteRead) or a connection reset while
        # reading is a network failure like URLError, not a server bug.
        logger.warning(
            "Mushroom Observer API read failed table=%s method=%s error=%s",
            table, method, type(exc).__name__,
        )
        raise MushroomObserverError("Mushroom Observer could not be reached.", status=502)

    errors = payload.get("errors") if isinstance(payload, dict) else None
    if errors:
        record_api_failure(url, reason="api_error_payload", status=200, body=payload,
                           method=method, req=request)
        detail = str((errors[0] or {}).get("details") or "Mushroom Observer API error.")
        safe_detail = _clean_text(detail, 300)
        logger.warning(
            "Mushroom Observer API error payload table=%s method=%s detail=%s",
            table, method, safe_detail,
        )
        raise MushroomObserverError(safe_detail, status=502)
    if not isinstance(payload, dict):
        record_api_failure(url, reason="invalid_response_object", status=200, body=payload,
                           method=method, req=request)
        logger.warning(
            "Mushroom Observer API returned non-object JSON table=%s method=%s type=%s",
            table, method, type(payload).__name__,
        )
        raise MushroomObserverError("Mushroom Observer returned an invalid response.", status=502)
    return payload


# Mushroom Observer observation numbers are six digits as of 2026; iNaturalist
# is up to nine. So a nine-digit "MO number" that Mushroom Observer does not
# have is almost always an iNaturalist observation pasted into the wrong box —
# see _inaturalist_misplaced_error().
INAT_LIKE_MIN_OBSERVATION_ID = 100_000_000


def _looks_like_inaturalist_observation_id(observation_id: int) -> bool:
    return int(observation_id) >= INAT_LIKE_MIN_OBSERVATION_ID


def _is_not_found_error(exc: MushroomObserverError) -> bool:
    """True when Mushroom Observer said the observation does not exist.

    A deleted or never-existent observation comes back as a 404 from some code
    paths and as an `errors` payload (mapped to 502) from the API2 parser, so
    both shapes have to count.
    """
    if getattr(exc, "status", 0) == 404:
        return True
    text = str(exc).lower()
    return "does not exist" in text or "not found" in text


# The iNaturalist hint is a nicety attached to an error we are already going to
# return, and it runs inside a live Mushroom Observer request. iNat's default
# schedule retries a 429 four times with backoff, which can add most of a minute
# to a request whose answer is "that number is not a Mushroom Observer
# observation" either way -- so this lookup gets one attempt and a short timeout.
INAT_HINT_MAX_ATTEMPTS = 0  # retries, so: one request and no backoff
INAT_HINT_TIMEOUT_SECONDS = 6


def _inaturalist_observation_summary(observation_id: int) -> Optional[Dict[str, Any]]:
    """Return a short description of an iNaturalist observation, or None."""
    try:
        from app.services.inaturalist_tree_service import fetch_observation as fetch_inat

        observation = fetch_inat(
            int(observation_id),
            max_attempts=INAT_HINT_MAX_ATTEMPTS,
            timeout=INAT_HINT_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # any failure just means "no hint to offer"
        logger.info(
            "iNaturalist fallback lookup failed for id=%s: %s", observation_id, exc
        )
        return None
    if not isinstance(observation, dict):
        return None
    taxon = observation.get("taxon") or {}
    user = observation.get("user") or {}
    return {
        "observation_id": int(observation_id),
        "url": f"https://www.inaturalist.org/observations/{int(observation_id)}",
        "consensus_name": _clean_text(taxon.get("name"), 300),
        "common_name": _clean_text(taxon.get("preferred_common_name"), 300),
        "rank": _clean_text(taxon.get("rank"), 50),
        "quality_grade": _clean_text(observation.get("quality_grade"), 50),
        "observed_on": _clean_text(
            observation.get("observed_on") or observation.get("observed_on_string"), 100
        ),
        "place_guess": _clean_text(observation.get("place_guess"), 300),
        "user_login": _clean_text(user.get("login"), 100),
    }


def _inaturalist_misplaced_error(observation_id: int) -> Optional[MushroomObserverError]:
    """Build the "that is an iNaturalist observation" error, if it is one."""
    if not _looks_like_inaturalist_observation_id(observation_id):
        return None
    summary = _inaturalist_observation_summary(observation_id)
    if not summary:
        return None

    name = summary["consensus_name"] or "no identification yet"
    if summary["common_name"]:
        name = f"{name} ({summary['common_name']})"
    bits = []
    if summary["user_login"]:
        bits.append(f"observed by {summary['user_login']}")
    if summary["observed_on"]:
        bits.append(f"on {summary['observed_on']}")
    if summary["place_guess"]:
        bits.append(f"in {summary['place_guess']}")
    if summary["quality_grade"]:
        bits.append(f"({summary['quality_grade'].replace('_', ' ')} grade)")
    detail = f" \u2014 {' '.join(bits)}" if bits else ""

    error = MushroomObserverError(
        f"Observation {int(observation_id)} does not exist on Mushroom Observer, "
        f"but it is an iNaturalist observation: {name}{detail}. "
        "Enter it in the iNaturalist box instead of the Mushroom Observer box.",
        status=404,
    )
    error.details = {"inaturalist_observation": summary}
    return error


def fetch_observation(observation_id: int) -> Dict[str, Any]:
    try:
        payload = _api_request("observations", params={
            "id": int(observation_id), "detail": "high", "format": "json"
        })
    except MushroomObserverError as exc:
        if _is_not_found_error(exc):
            misplaced = _inaturalist_misplaced_error(observation_id)
            if misplaced is not None:
                raise misplaced from exc
            # The API2 parser reports a deleted/never-existent observation as an
            # `errors` payload, which _api_request maps to 502. That is a
            # not-found, not an integration fault.
            raise MushroomObserverError(
                f"Mushroom Observer observation {int(observation_id)} was not found.",
                status=404,
            ) from exc
        raise
    results = payload.get("results") or []
    if not results:
        misplaced = _inaturalist_misplaced_error(observation_id)
        if misplaced is not None:
            raise misplaced
        raise MushroomObserverError(
            f"Mushroom Observer observation {int(observation_id)} was not found.", status=404
        )
    return results[0]


def _coerce_sequence_id(value: Any) -> Optional[int]:
    """Return a positive sequence id, or None for anything unusable.

    Accepts the integer or numeric string Mushroom Observer normally sends and
    rejects everything else -- nulls, names, nested objects -- without raising.
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _fetch_sequence_details(sequence_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    if not sequence_ids:
        return {}
    payload = _api_request("sequences", params={
        "id": ",".join(str(int(value)) for value in sequence_ids),
        "detail": "high",
        "format": "json",
    })
    details = {}
    for record in (payload.get("results") or []):
        if not isinstance(record, dict):
            continue
        record_id = _coerce_sequence_id(record.get("id"))
        if record_id is not None:
            details[record_id] = record
    return details


def _clean_text(value: Any, max_length: int = 500) -> str:
    text = re.sub(r'[<>"`]', "", str(value or ""))
    return re.sub(r"\s+", " ", text).strip()[:max_length]


def _mycomap_blast_url_from_notes(notes: Any) -> str:
    """Return the first validated MycoMap result URL in sequence notes."""
    text = str(notes or "")
    from app.services.mycomap_service import parse_mycomap_result_reference

    for match in re.finditer(
        r"https?://(?:www\.)?mycomap\.(?:com|org)/[^\s<>\"']+",
        text,
        re.IGNORECASE,
    ):
        candidate = match.group(0).rstrip(".,;:!?)]}")
        if parse_mycomap_result_reference(candidate):
            return candidate
    return ""


def _clean_sequence_notes(notes: Any) -> str:
    """Convert simple Mushroom Observer HTML notes into readable plain text."""
    without_tags = re.sub(r"<[^>]*>", " ", str(notes or ""))
    return _clean_text(html.unescape(without_tags), 1000)


def _consensus_name(observation: Dict[str, Any]) -> str:
    return _clean_text((observation.get("consensus") or {}).get("name"), 300)


def _location_name(observation: Dict[str, Any]) -> str:
    return _clean_text((observation.get("location") or {}).get("name"), 300)


# Country spellings collapsed so a tip label stays short and matches the ones
# the iNaturalist importer writes.
_US_COUNTRY_NAMES = {
    "united states", "united states of america", "usa", "u.s.a.", "u.s.",
}
# "near 8537 Nussbaumen" -> "Nussbaumen": Mushroom Observer localities often
# carry an approximation marker and a postal code that mean nothing on a tree.
_LOCALITY_NOISE_RE = re.compile(r"^(?:near|nr\.?)\s+|^[0-9][0-9A-Za-z-]*\s+",
                                re.IGNORECASE)


def _normalize_country(piece: str) -> str:
    cleaned = _clean_text(piece, 60)
    if cleaned.casefold() in _US_COUNTRY_NAMES:
        return "US"
    return cleaned


def _clean_locality(piece: str) -> str:
    cleaned = _clean_text(piece, 120)
    previous = None
    while cleaned != previous:
        previous = cleaned
        cleaned = _LOCALITY_NOISE_RE.sub("", cleaned).strip()
    return cleaned or _clean_text(piece, 120)


def _compact_location(observation: Dict[str, Any]) -> str:
    """Compact a Mushroom Observer location into a tip label.

    MO writes locations in postal order, most specific first:
    "Mount Leconte, Great Smoky Mountains National Park, Sevier Co., Tennessee,
    USA". Taking the last two components kept the country and threw the county
    away, so every US observation collapsed to "<State> USA" -- MO hands us the
    county and we were discarding it. Split the country off first, then take
    two components from what is left:

        Sevier Co., Tennessee, USA        -> Sevier Co. Tennessee US
        Aullwood ..., Englewood, Ohio, US -> Englewood Ohio US
        near 8537 Nussbaumen, Switzerland -> Nussbaumen Switzerland
    """
    raw = _location_name(observation)
    if not raw:
        return ""
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        return ""

    country = _normalize_country(parts[-1])
    # A lone component is a country only when it reads like one; otherwise it
    # is the locality and there is no country to split off.
    if len(parts) == 1 and country == parts[0]:
        country = ""
    rest = parts[:-1] if country else parts
    if not rest:
        return _clean_text(country, 120)

    tail = rest[-2:]
    # The last remaining component is the state/region; the one before it is
    # the county or town, and only that one carries the observer's noise.
    tail[0] = _clean_locality(tail[0])
    tail = [part for part in tail if part]
    return _clean_text(" ".join(tail + ([country] if country else [])), 120)


def _sequence_candidate(record: Dict[str, Any], observation_id: int) -> Optional[Dict[str, Any]]:
    locus = _clean_text(record.get("locus"), 100)
    if "its" not in locus.casefold():
        return None
    from app.services.fasta_utils import clean_dna_sequence

    raw_bases = str(record.get("bases") or "")
    cleaned = clean_dna_sequence(raw_bases)
    if not cleaned:
        return None
    owner = record.get("user") or {}
    ambiguous = sum(1 for base in cleaned if base not in "ACGT")
    candidate_id = _coerce_sequence_id(record.get("id"))
    if candidate_id is None:
        return None
    return {
        "id": candidate_id,
        "observation_id": int(observation_id),
        "locus": locus,
        "sequence": cleaned,
        "length": len(cleaned),
        "source_length": len(re.sub(r"\s+", "", raw_bases)),
        "ambiguous_bases": ambiguous,
        "archive": _clean_text(record.get("archive"), 100),
        "accession": _clean_text(record.get("accession"), 255),
        "notes": _clean_sequence_notes(record.get("notes")),
        "mycomap_blast_url": _mycomap_blast_url_from_notes(record.get("notes")),
        "created_at": str(record.get("created_at") or ""),
        "updated_at": str(record.get("updated_at") or ""),
        "contributor": {
            "id": owner.get("id"),
            "login_name": _clean_text(owner.get("login_name"), 150),
            "legal_name": _clean_text(owner.get("legal_name"), 150),
        },
    }


def analyze_observation(raw_input: str) -> Dict[str, Any]:
    observation_id = parse_mushroom_observer_input(raw_input)
    observation = fetch_observation(observation_id)
    embedded = observation.get("sequences") or []
    if not isinstance(embedded, list):
        logger.warning(
            "Mushroom Observer observation %s returned a non-list `sequences` "
            "field (%s); treating it as empty.",
            observation_id, type(embedded).__name__,
        )
        embedded = []

    # Everything below comes from an external API, so a single unusable row is
    # skipped rather than allowed to raise. `int(item["id"])` on a null, a
    # string, or a nested object used to abort the whole import and leave the
    # user with a 500 for an observation whose other sequences were perfectly
    # good.
    usable = []
    skipped = 0
    for item in embedded:
        if not isinstance(item, dict):
            skipped += 1
            continue
        sequence_id = _coerce_sequence_id(item.get("id"))
        if sequence_id is None:
            skipped += 1
            continue
        usable.append((sequence_id, item))
    if skipped:
        logger.warning(
            "Mushroom Observer observation %s: skipped %s sequence record(s) "
            "with a missing or non-numeric id.", observation_id, skipped,
        )

    detailed = _fetch_sequence_details([sequence_id for sequence_id, _ in usable])
    candidates = []
    for sequence_id, embedded_record in usable:
        record = dict(embedded_record)
        record.update(detailed.get(sequence_id) or {})
        candidate = _sequence_candidate(record, observation_id)
        if candidate:
            candidates.append(candidate)
    candidates.sort(key=lambda item: item["id"])

    owner = observation.get("owner") or {}
    result = {
        "status": "success",
        "observation": {
            "id": observation_id,
            "url": f"{MO_OBSERVATION_BASE}/{observation_id}",
            "date": str(observation.get("date") or ""),
            "consensus_name": _consensus_name(observation),
            "location": _location_name(observation),
            "owner": {
                "id": owner.get("id"),
                "login_name": _clean_text(owner.get("login_name"), 150),
                "legal_name": _clean_text(owner.get("legal_name"), 150),
            },
        },
        "its_sequences": candidates,
        "dna_count": len(candidates),
        "message": (
            f"Found {len(candidates)} usable ITS sequence"
            f"{'s' if len(candidates) != 1 else ''} on Mushroom Observer observation {observation_id}."
        ),
    }
    return result


def _selected_candidate(raw_input: str, sequence_id: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    try:
        wanted_id = int(sequence_id)
    except (TypeError, ValueError):
        raise MushroomObserverError("Select an ITS sequence first.", status=422)
    if wanted_id <= 0:
        raise MushroomObserverError("Select an ITS sequence first.", status=422)
    analysis = analyze_observation(raw_input)
    for candidate in analysis["its_sequences"]:
        if candidate["id"] == wanted_id:
            return analysis, candidate
    raise MushroomObserverError(
        "The selected ITS sequence is not attached to this observation.", status=422
    )


def build_queue_sequence(raw_input: str, sequence_id: Any) -> Dict[str, Any]:
    analysis, candidate = _selected_candidate(raw_input, sequence_id)
    observation = analysis["observation"]
    location = _compact_location({"location": {"name": observation.get("location")}})
    # The observation number alone. The species and then the location are
    # appended when the FASTA header is built, so a tip reads
    # "MO490001 Gymnopilus Alachua Co. Florida US" rather than burying the
    # species behind the place.
    name = f"MO{observation['id']}"
    return {
        "name": name,
        "organism": observation.get("consensus_name") or "",
        "sequence": candidate["sequence"],
        "source": "mushroom_observer",
        "hit_source": "mo_observation",
        "location": location,
        "observation_id": str(observation["id"]),
        "mushroom_observer_sequence_id": candidate["id"],
        "locus": candidate["locus"],
        "accession": candidate.get("accession") or "",
    }


def _job_title(observation_id: int, consensus_name: str = "") -> str:
    label = _clean_text(consensus_name, 200) or "Identification pending"
    return f"MO # {int(observation_id)} - {label} → Phylogenetic Tree"


def _mycomap_title(observation_id: int, sequence_id: int, sequence: str) -> str:
    digest = hashlib.sha256(str(sequence or "").encode("ascii", errors="ignore")).hexdigest()[:10]
    return f"MO{int(observation_id)} ITS sequence {int(sequence_id)} {digest}"


def create_tree_job(raw_input: str, sequence_id: Any, *, user=None,
                    include_types: bool = True,
                    rebuild_ncbi_blast: bool = False,
                    mycomap_local_limit=None, mycomap_ncbi_limit=None,
                    public_base_url: Optional[str] = None,
                    thorough_tree: bool = False) -> Dict[str, Any]:
    from app.config import Config
    from app.extensions import db
    from app.models import Job
    from app.services.inaturalist_tree_service import (
        DEFAULT_TREE_PARAMS,
        one_click_tree_engine_params,
    )
    from app.services.mycomap_service import validate_mycomap_rerun_limit
    from app.workers.queue import enqueue_job

    analysis, candidate = _selected_candidate(raw_input, sequence_id)
    observation = analysis["observation"]
    local_limit, local_error = validate_mycomap_rerun_limit(mycomap_local_limit, "local")
    ncbi_limit, ncbi_error = validate_mycomap_rerun_limit(mycomap_ncbi_limit, "ncbi")
    if local_error or ncbi_error:
        raise MushroomObserverError(local_error or ncbi_error, status=422)

    observation_id = int(observation["id"])
    job_id = generate_job_id()
    title = _job_title(observation_id, observation.get("consensus_name"))
    preparation = {
        "observation_id": observation_id,
        "sequence_id": candidate["id"],
        "sequence": candidate["sequence"],
        # Lets the build recognise the sequence's own GenBank record.
        "accession": candidate.get("accession") or "",
        "locus": candidate["locus"],
        "consensus_name": observation.get("consensus_name") or "",
        "location": observation.get("location") or "",
        "include_ncbi": True,
        "include_local": True,
        "include_types": bool(include_types),
        "rebuild_ncbi_blast": bool(rebuild_ncbi_blast),
        "mycomap_blast_url": candidate.get("mycomap_blast_url") or "",
        "mycomap_local_limit": local_limit,
        "mycomap_ncbi_limit": ncbi_limit,
        # Read back by prepare_tree_job when it builds the real payload.
        "thorough_tree": bool(thorough_tree),
    }
    job_params = {
        "input_type": "mo_tree_preparation",
        "notes": title,
        "trim_terminal_overhangs": DEFAULT_TREE_PARAMS["trim_terminal_overhangs"],
        # Top level so resolve_job_timeout() budgets the tree stage (see the
        # iNaturalist preparation payload).
        "tree_method": one_click_tree_engine_params(thorough_tree)["tree_method"],
        "_mo_tree_preparation": preparation,
    }
    metrics = {
        "via": "mo_phylogenetic_tree",
        "notes": title,
        "tree_method": one_click_tree_engine_params(thorough_tree)["tree_method"],
        "alignment_method": DEFAULT_TREE_PARAMS["alignment_method"],
        "trimming_method": DEFAULT_TREE_PARAMS["trimming_method"],
        "trim_terminal_overhangs": DEFAULT_TREE_PARAMS["trim_terminal_overhangs"],
        "mo_observation_id": observation_id,
        "mo_sequence_id": candidate["id"],
        "mo_locus": candidate["locus"],
        "mo_source_url": observation["url"],
        "mo_comment_status": "pending",
        "mo_consensus_name": observation.get("consensus_name") or "",
        "mo_location": observation.get("location") or "",
        "mycomap_preparation_status": "queued",
        "mycomap_ncbi_blast_rebuild_requested": bool(rebuild_ncbi_blast),
        "mycomap_blast_reused_from_sequence_notes": bool(
            candidate.get("mycomap_blast_url")
        ),
        "queue_class": "high",
        "source": "mushroom_observer_single_tree",
    }
    base = _clean_text(public_base_url, 500).rstrip("/")
    if base:
        metrics["mo_public_base_url"] = base
    if thorough_tree:
        # Read by /user/jobs to label the job "IQTREE THOROUGH".
        metrics["thorough_tree"] = True

    record = Job(
        id=job_id,
        status="queued",
        job_dir=str(Config.JOB_DIR / job_id),
        input_type=job_params["input_type"],
        metrics=metrics,
    )
    if user is not None and getattr(user, "is_authenticated", False):
        record.user_id = user.id
    db.session.add(record)
    db.session.commit()
    try:
        enqueue_job(
            job_params,
            queue_name="phylo_high",
            meta={
                "queue_class": "high",
                "source": "mushroom_observer_single_tree",
                "mo_tree_preparation": "queued",
            },
            job_id=job_id,
        )
    except Exception:
        failed_metrics = dict(record.metrics or {})
        failed_metrics["mycomap_preparation_status"] = "failed"
        failed_metrics["error"] = "Unable to queue Mushroom Observer tree preparation."
        record.metrics = failed_metrics
        record.status = "failed"
        db.session.commit()
        raise
    return {
        "status": "queued",
        "job_id": job_id,
        "observation_id": observation_id,
        "sequence_id": candidate["id"],
        "tree_status_url": f"/job/{job_id}",
        "tree_view_url": f"/job/{job_id}",
        "message": (
            "Tree job queued. Dikarya will create or refresh MycoMap BLAST results, "
            "build the tree, and post the finished tree link as a Mushroom Observer comment."
        ),
    }


def _creation_wait_details(created: Dict[str, Any], *, title: str,
                           local_limit: int, ncbi_limit: int,
                           attempts: int = 1) -> Dict[str, Any]:
    pending = bool(created.get("record_pending"))
    return {
        "creation_unconfirmed": bool(created.get("creation_unconfirmed")),
        "creation_attempts": attempts,
        "local_limit": local_limit,
        "ncbi_limit": ncbi_limit,
        "local": created,
        "local_status": "queued",
        "ncbi": created,
        "ncbi_status": "queued",
        "warnings": [],
        "auto_created": True,
        "creation_pending": pending,
        "creation_discovery_attempt": 0,
        "creation_discovery_elapsed_seconds": 0,
        "created_title": title,
        "created_blast_id": None if pending else str(created.get("blast_id") or ""),
        "created_mycomap_url": "" if pending else str(created.get("url") or ""),
        "ncbi_poll_attempt": 0,
    }


def _source_name(name: str, observation_id: int) -> str:
    original = _clean_text(name, 500)
    token = f"MO{int(observation_id)}"
    if re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}(?!\d)", original, re.IGNORECASE):
        return original
    parts = original.split(None, 1)
    if parts and re.match(r"^[A-Z]{1,3}_?\d{5,9}(?:\.\d+)?$", parts[0]):
        return f"{parts[0]} {token} {parts[1] if len(parts) > 1 else ''}".strip()
    return f"{token} {original}".strip()


def _ensure_source_sequence(sequences: List[Dict[str, Any]], preparation: Dict[str, Any]
                            ) -> Tuple[Optional[str], Optional[str]]:
    from app.services.mycomap_service import (
        MYCOMAP_NEAR_DUPLICATE_MAX_DIFFERENCES,
        extract_mycomap_observation_reference,
        extract_mycomap_observation_references,
        mycomap_sequence_difference_count,
    )
    from app.services.sequence_dedup_service import (
        record_is_linked_to_observation, record_provenance,
    )

    wanted = re.sub(r"[^ACGTNRYSWKMBDHV]", "", str(preparation.get("sequence") or "").upper())
    observation_id = int(preparation["observation_id"])
    exact = []
    for sequence in sequences:
        current = re.sub(r"[^ACGTNRYSWKMBDHV]", "", str(sequence.get("sequence") or "").upper())
        if current == wanted:
            exact.append(sequence)
    selected = None
    if exact:
        source_pattern = re.compile(
            rf"(?:\bMO\s*#?\s*{observation_id}\b|mushroomobserver\.org/(?:obs/)?{observation_id}\b)",
            re.IGNORECASE,
        )
        own_reference = f"mo:{observation_id}"

        def names_other_observation(item: Dict[str, Any]) -> bool:
            # Identical DNA is not shared provenance: a record of another
            # observation must not be relabelled as this one.
            # The compact MO123456 counts only on a record from an observation
            # source (a MycoMap local hit), where it is a Mushroom Observer
            # number; elsewhere it may be a GenBank accession.
            name = str(item.get("name") or "")
            refs = extract_mycomap_observation_references(
                name, allow_compact_mo=record_provenance(name, item) == "observation")
            if any(ref != own_reference for ref in refs):
                return True
            field_id = str(item.get("observation_id") or "").strip()
            return bool(field_id) and field_id != str(observation_id)

        selected = next(
            (item for item in exact if source_pattern.search(str(item.get("name") or ""))),
            None,
        )
        if selected is None:
            selected = next(
                (item for item in exact if not names_other_observation(item)
                 and (str(item.get("observation_id") or "").strip() == str(observation_id)
                      or record_is_linked_to_observation(
                          str(item.get("name") or ""), item,
                          [preparation.get("accession") or ""]))),
                None,
            )
    if selected is not None:
        selected["name"] = _source_name(selected.get("name") or "", observation_id)
        selected["observation_id"] = str(observation_id)
        selected["mushroom_observer_sequence_id"] = int(preparation["sequence_id"])
        selected["locus"] = preparation.get("locus") or "ITS"
        return None, selected["name"]

    near_matches = []
    for index, sequence in enumerate(sequences):
        name = str(sequence.get("name") or "")
        if extract_mycomap_observation_reference(name) != f"mo:{observation_id}":
            continue
        difference_count = mycomap_sequence_difference_count(
            sequence.get("sequence") or "",
            wanted,
            max_distance=MYCOMAP_NEAR_DUPLICATE_MAX_DIFFERENCES,
        )
        if (
            difference_count is not None
            and difference_count <= MYCOMAP_NEAR_DUPLICATE_MAX_DIFFERENCES
        ):
            near_matches.append((
                difference_count,
                -len(str(sequence.get("sequence") or "")),
                index,
                sequence,
            ))
    if near_matches:
        _difference_count, _negative_length, _index, selected = min(near_matches)
        selected["name"] = _source_name(selected.get("name") or "", observation_id)
        selected["observation_id"] = str(observation_id)
        selected["mushroom_observer_sequence_id"] = int(preparation["sequence_id"])
        selected["locus"] = preparation.get("locus") or "ITS"
        return None, selected["name"]

    name = f"MO{observation_id} (Mushroom Observer ITS sequence {preparation['sequence_id']})"
    sequences.append({
        "name": name,
        "organism": preparation.get("consensus_name") or "",
        "sequence": wanted,
        "source": "mushroom_observer",
        "hit_source": "mo_observation",
        "location": preparation.get("location") or "",
        "observation_id": str(observation_id),
        "mushroom_observer_sequence_id": int(preparation["sequence_id"]),
        "locus": preparation.get("locus") or "ITS",
        "identity": None,
        "query_cover": None,
        "subject_cover": None,
        "blast_metrics_available": False,
    })
    return name, None


# Alan 12/24/26 - Job uxli: the notes of a Panaeolus sequence held the link of a
# Hygrocybe BLAST, and the tree was built from 136 Hygrocybe records. The best
# record must share this fraction of the sequence's 8-mers outside 5.8S. Of 250
# one-click jobs one scored lower against its own hits (0.14); uxli scored 0.13.
# A false alarm only costs a new BLAST of the same sequence.
NOTES_BLAST_MIN_SHARED_KMERS = 0.20


def _notes_blast_mismatch_score(sequence: str,
                                records: List[Dict[str, Any]]) -> Optional[float]:
    """Best similarity score when no record resembles ``sequence``, else None."""
    from app.services.type_hit_selection import shared_spacer_kmer_fraction

    best = None
    for record in records:
        score = shared_spacer_kmer_fraction(sequence, record.get("sequence") or "")
        if score is None:
            continue
        if score >= NOTES_BLAST_MIN_SHARED_KMERS:
            return None
        best = score if best is None else max(best, score)
    return best


def prepare_tree_job(preparation: Dict[str, Any], *, defer_after_ncbi_rerun: bool = False,
                     skip_mycomap_refresh: bool = False,
                     mycomap_rerun_details: Optional[Dict[str, Any]] = None,
                     progress=None
                     ) -> Dict[str, Any]:
    """Prepare the tree, replacing a notes BLAST link that is not this sequence's.

    The rejected link travels in the rerun details, which the worker hands back
    on every resumed pass, so a wait for the new BLAST never returns to it.
    """
    rejected_url = str((mycomap_rerun_details or {}).get("rejected_notes_url") or "")
    if rejected_url:
        preparation = {**preparation, "mycomap_blast_url": ""}
    prepared = _prepare_tree_job(
        preparation,
        defer_after_ncbi_rerun=defer_after_ncbi_rerun,
        skip_mycomap_refresh=skip_mycomap_refresh,
        mycomap_rerun_details=mycomap_rerun_details,
        progress=progress,
    )
    if prepared.get("status") == "notes_blast_rejected":
        rejected_url = prepared["mycomap_blast_url"]
        if progress:
            progress(
                "The MycoMap BLAST linked in this sequence's Mushroom Observer notes "
                "is for a different sequence. Using a BLAST of this sequence instead..."
            )
        # A fresh start: this pass may itself be a resumed one, but the
        # replacement BLAST has not been looked up, created or waited for yet.
        prepared = _prepare_tree_job(
            {**preparation, "mycomap_blast_url": ""},
            defer_after_ncbi_rerun=True,
            progress=progress,
        )
    if rejected_url:
        if prepared.get("status") == "waiting_for_ncbi":
            # Not added to these details' warnings: the worker publishes those
            # again on every poll.
            prepared["mycomap_rerun_details"]["rejected_notes_url"] = rejected_url
        else:
            metrics = prepared["metrics"]
            metrics["mycomap_rejected_notes_url"] = rejected_url
            metrics["mycomap_refresh_warnings"] = [
                f"The MycoMap BLAST linked in this sequence's Mushroom Observer notes "
                f"({rejected_url}) is for a different sequence, so it was not used. "
                "Please correct the link on Mushroom Observer."
            ] + list(metrics.get("mycomap_refresh_warnings") or [])
    return prepared


def _prepare_tree_job(preparation: Dict[str, Any], *, defer_after_ncbi_rerun: bool = False,
                      skip_mycomap_refresh: bool = False,
                      mycomap_rerun_details: Optional[Dict[str, Any]] = None,
                      progress=None
                      ) -> Dict[str, Any]:
    from app.api.routes import gather_mycomap_sequences_for_queue
    from app.services.inaturalist_tree_service import (
        DEFAULT_TREE_PARAMS,
        _build_fasta_text,
        _build_sequence_metadata,
        one_click_tree_engine_params,
        _check_auto_created_mycomap_ncbi_results,
        _mycomap_creation_discovery_message,
        _record_creation_queue_position,
        _refresh_mycomap_blast_results,
    )
    from app.services.mycomap_service import (
        advance_mycomap_creation_discovery,
        MycoMapCreateError,
        MycoMapRerunError,
        create_mycomap_blast,
        find_mycomap_blast_by_known_id,
        find_mycomap_blast_by_title,
        get_mycomap_creation_discovery_max_seconds,
        recalled_blast_id_for_title,
        unconfirmed_mycomap_creation_verdict,
        resolve_mycomap_result_reference,
        validate_mycomap_url,
        validate_mycomap_rerun_limit,
    )

    observation_id = int(preparation.get("observation_id") or 0)
    sequence_id = int(preparation.get("sequence_id") or 0)
    sequence = re.sub(r"[^ACGTNRYSWKMBDHV]", "", str(preparation.get("sequence") or "").upper())
    if not observation_id or not sequence_id or len(sequence) < 100:
        raise MushroomObserverError("The selected Mushroom Observer ITS sequence is invalid.", status=422)
    local_limit, local_error = validate_mycomap_rerun_limit(
        preparation.get("mycomap_local_limit"), "local"
    )
    ncbi_limit, ncbi_error = validate_mycomap_rerun_limit(
        preparation.get("mycomap_ncbi_limit"), "ncbi"
    )
    if local_error or ncbi_error:
        raise MushroomObserverError(local_error or ncbi_error, status=422)

    title = _mycomap_title(observation_id, sequence_id, sequence)
    details = dict(mycomap_rerun_details or {})
    notes_mycomap_url = str(preparation.get("mycomap_blast_url") or "").strip()
    from app.services.mycomap_org_service import OrgResultError
    try:
        notes_reference = (resolve_mycomap_result_reference(notes_mycomap_url)
                           if notes_mycomap_url else None)
    except OrgResultError as exc:
        raise _mycomap_org_error(exc) from exc
    notes_blast_id = notes_reference["result_id"] if notes_reference else None
    if not notes_blast_id:
        notes_mycomap_url = ""
    mycomap_url = str(
        details.get("created_mycomap_url") or notes_mycomap_url or ""
    ).strip()

    if skip_mycomap_refresh and details.get("creation_pending"):
        discovery_warnings = list(details.get("creation_discovery_warnings") or [])
        lookup_warnings = []
        # See _record_creation_queue_position: the history lookup knows the
        # record ID before the result page exists, which is what lets the wait
        # message name a queue position during discovery.
        pending_creation = {}
        known_id = str(
            details.get("creation_pending_blast_id")
            or recalled_blast_id_for_title(title)
            or ""
        ).strip()
        if known_id:
            found = find_mycomap_blast_by_known_id(
                known_id, title, warnings=lookup_warnings
            )
            if not found:
                # The stored id may be a MycoMap job id, which the known-id
                # path cannot resolve (see _create_mycomap_blast_from_observation).
                found = find_mycomap_blast_by_title(
                    title, warnings=lookup_warnings, pending_out=pending_creation
                )
            # Preserve the ID for queue position reporting and for the
            # unconfirmed-create check if the result page is not ready yet.
            pending_creation.setdefault("blast_id", known_id)
        else:
            found = find_mycomap_blast_by_title(
                title, warnings=lookup_warnings, pending_out=pending_creation,
                fresh=bool(details.get("creation_unconfirmed")),
            )
        discovery_warnings.extend(lookup_warnings)
        discovery_warnings = list(dict.fromkeys(discovery_warnings))
        verdict = "wait" if found else unconfirmed_mycomap_creation_verdict(
            details, lookup_warnings=lookup_warnings, pending_creation=pending_creation
        )
        if verdict == "give_up":
            raise MushroomObserverError(
                "MycoMap did not respond when Dikarya tried to create this "
                "BLAST search, and has no record of it after "
                f"{details.get('creation_attempts')} attempts. MycoMap may be "
                "down; try again later.",
                status=502,
            )
        if verdict == "retry":
            # The timed-out create POST never reached MycoMap: send it again,
            # keeping the discovery clock running across the re-send.
            attempts = int(details.get("creation_attempts") or 1) + 1
            carried, _ = advance_mycomap_creation_discovery(details)
            logger.info(
                "event=mycomap.creation_resent observation=mo:%s attempt=%s",
                observation_id, attempts,
            )
            try:
                created = create_mycomap_blast(
                    sequence, title=title,
                    local_limit=local_limit, ncbi_limit=ncbi_limit,
                )
            except MycoMapCreateError as exc:
                raise MushroomObserverError(str(exc), status=502)
            details = _creation_wait_details(
                created, title=title, local_limit=local_limit,
                ncbi_limit=ncbi_limit, attempts=attempts,
            )
            for key in ("creation_discovery_attempt",
                        "creation_discovery_elapsed_seconds"):
                details[key] = carried.get(key, 0)
            return {
                "status": "waiting_for_ncbi",
                "notes": _job_title(observation_id, preparation.get("consensus_name")),
                "mycomap_blast_url": str(details.get("created_mycomap_url") or ""),
                "mycomap_rerun_details": _record_creation_queue_position(
                    details, created.get("pending_creation")
                ),
            }
        if not found:
            details, expired = advance_mycomap_creation_discovery(details)
            if expired:
                raise MushroomObserverError(
                    _mycomap_creation_discovery_message(
                        get_mycomap_creation_discovery_max_seconds(),
                        discovery_warnings,
                    ),
                    status=504,
                )
            if discovery_warnings:
                details["creation_discovery_warnings"] = discovery_warnings
            return {
                "status": "waiting_for_ncbi",
                "notes": _job_title(observation_id, preparation.get("consensus_name")),
                "mycomap_blast_url": "",
                "mycomap_rerun_details": _record_creation_queue_position(
                    details, pending_creation
                ),
            }
        details["creation_pending"] = False
        details["created_blast_id"] = found["blast_id"]
        details["created_mycomap_url"] = found["url"]
        mycomap_url = found["url"]

    if not skip_mycomap_refresh:
        discovery_warnings = []
        pending_creation = {}
        found = (
            {"blast_id": notes_blast_id, "url": notes_mycomap_url}
            if notes_blast_id
            else find_mycomap_blast_by_title(
                title, warnings=discovery_warnings, pending_out=pending_creation
            )
        )
        if found:
            mycomap_url = found["url"]
            try:
                details = _refresh_mycomap_blast_results(
                    found["blast_id"],
                    rebuild_local_blast=True,
                    rebuild_ncbi_blast=bool(preparation.get("rebuild_ncbi_blast")),
                    mycomap_local_limit=local_limit,
                    mycomap_ncbi_limit=ncbi_limit,
                    progress=progress,
                    mycomap_url=mycomap_url,
                )
            except OrgResultError as exc:
                raise _mycomap_org_error(exc, status=502) from exc
            except MycoMapRerunError as exc:
                from app.services.mycomap_service import (
                    MycoMapComUnavailable, describe_mycomap_com_outage,
                )
                if isinstance(exc, MycoMapComUnavailable):
                    # Not answering is an outage, not a refusal: wait it out.
                    situation = describe_mycomap_com_outage(exc.http_status) + "."
                    raise MushroomObserverError(
                        f"{situation} Nothing was changed; rebuild this tree once "
                        "MycoMap is back.",
                        status=503,
                        details={"mycomap_unavailable": True,
                                 "mycomap_unavailable_message": situation},
                    ) from exc
                raise MushroomObserverError(str(exc), status=502)
            details["auto_created"] = False
            details["reused_from_sequence_notes"] = bool(notes_blast_id)
            details["created_blast_id"] = found["blast_id"]
            details["created_mycomap_url"] = found["url"]
            if ((preparation.get("rebuild_ncbi_blast") and defer_after_ncbi_rerun)
                    or details.get("org_wait_sources")):
                return {
                    "status": "waiting_for_ncbi",
                    "notes": _job_title(observation_id, preparation.get("consensus_name")),
                    "mycomap_blast_url": mycomap_url,
                    "mycomap_rerun_details": details,
                }
        else:
            try:
                created = create_mycomap_blast(
                    sequence,
                    title=title,
                    local_limit=local_limit,
                    ncbi_limit=ncbi_limit,
                )
            except MycoMapCreateError as exc:
                raise MushroomObserverError(str(exc), status=502)
            details = _creation_wait_details(
                created, title=title, local_limit=local_limit, ncbi_limit=ncbi_limit
            )
            mycomap_url = details.get("created_mycomap_url") or ""
            return {
                "status": "waiting_for_ncbi",
                "notes": _job_title(observation_id, preparation.get("consensus_name")),
                "mycomap_blast_url": mycomap_url,
                "mycomap_rerun_details": _record_creation_queue_position(
                    details, created.get("pending_creation") or pending_creation
                ),
            }

    if notes_reference and notes_reference["provider"] == "org" and skip_mycomap_refresh and details.get("org_wait_sources"):
        from app.services.mycomap_org_service import rerun_pending
        try:
            still_pending = rerun_pending(details)
        except OrgResultError as exc:
            raise _mycomap_org_error(exc) from exc
        if still_pending:
            return {"status": "waiting_for_ncbi",
                    "notes": _job_title(observation_id, preparation.get("consensus_name")),
                    "mycomap_blast_url": notes_mycomap_url,
                    "mycomap_rerun_details": details}

    if skip_mycomap_refresh:
        from app.services.mycomap_service import mycomap_ncbi_rerun_still_pending
        if mycomap_ncbi_rerun_still_pending(
                details, mycomap_url, blast_id=details.get("created_blast_id")):
            return {"status": "waiting_for_ncbi",
                    "notes": _job_title(observation_id, preparation.get("consensus_name")),
                    "mycomap_blast_url": mycomap_url,
                    "mycomap_rerun_details": details}

    if details.get("auto_created"):
        blast_id = str(details.get("created_blast_id") or "")
        if not blast_id:
            raise MushroomObserverError("MycoMap BLAST result ID is missing.", status=502)
        ready, details = _check_auto_created_mycomap_ncbi_results(
            blast_id, details, mycomap_url=mycomap_url
        )
        if not ready:
            return {
                "status": "waiting_for_ncbi",
                "notes": _job_title(observation_id, preparation.get("consensus_name")),
                "mycomap_blast_url": mycomap_url,
                "mycomap_rerun_details": details,
            }

    if not mycomap_url:
        mycomap_url = str(details.get("created_mycomap_url") or "")
    include_ncbi = bool(preparation.get("include_ncbi", True))
    if details.get("ncbi_fallback_local_only"):
        include_ncbi = False
    payload, error = gather_mycomap_sequences_for_queue(
        mycomap_url,
        include_ncbi=include_ncbi,
        include_local=bool(preparation.get("include_local", True)),
        include_types=bool(preparation.get("include_types", True)),
    )
    if error is not None:
        body, status = error
        if status == 409 and body.get("retryable"):
            # MycoMap has not published this BLAST's results yet: wait for them.
            raise MushroomObserverError(
                body.get("error", "MycoMap BLAST results are not published yet."),
                status=409, details={"mycomap_results_pending": True},
            )
        raise MushroomObserverError(
            body.get("error", "Failed to fetch MycoMap sequences."),
            # 404 = MycoMap has no such BLAST result. Passing it through keeps the
            # status honest; collapsing it to 502 reads as "our gateway is broken".
            status=status if status in {400, 404, 422, 502} else 502,
        )
    sequences = (payload or {}).get("sequences") or []
    if notes_mycomap_url and mycomap_url == notes_mycomap_url:
        mismatch_score = _notes_blast_mismatch_score(sequence, sequences)
        if mismatch_score is not None:
            logger.warning(
                "event=mycomap.notes_blast_rejected observation=mo:%s sequence=%s "
                "url=%s records=%s best_shared_kmers=%.3f",
                observation_id, sequence_id, notes_mycomap_url,
                len(sequences), mismatch_score,
            )
            return {"status": "notes_blast_rejected",
                    "mycomap_blast_url": notes_mycomap_url}
    if len(sequences) < 2:
        raise MushroomObserverError(
            "MycoMap returned fewer than 2 usable sequences; cannot build a tree.", status=422
        )
    # Alan 12/31/26 - As in the iNaturalist flow: a common species that filled the hit
    # lists is searched deeper, unless the user chose how many hits to add.
    from app.services.common_species_service import (
        LEFT_OUT_KEY, deepen_if_saturated, hit_limits_are_default,
    )
    if include_ncbi and preparation.get("include_local", True) and hit_limits_are_default(
            preparation.get("mycomap_local_limit"), preparation.get("mycomap_ncbi_limit")):
        payload = deepen_if_saturated(
            payload, sequence, keep_observation=f"mo:{observation_id}",
            include_types=bool(preparation.get("include_types", True)), progress=progress,
        )
        sequences = payload["sequences"]
    added, matched = _ensure_source_sequence(sequences, preparation)
    title = _job_title(observation_id, preparation.get("consensus_name"))
    sequence_metadata = _build_sequence_metadata(sequences)
    sequences_by_name = {
        str(sequence_item.get("name") or ""): sequence_item
        for sequence_item in sequences
    }
    for metadata_item in sequence_metadata:
        source_item = sequences_by_name.get(str(metadata_item.get("name") or "")) or {}
        if source_item.get("observation_id"):
            metadata_item["observation_id"] = str(source_item["observation_id"])
        if source_item.get("mushroom_observer_sequence_id"):
            metadata_item["mushroom_observer_sequence_id"] = int(
                source_item["mushroom_observer_sequence_id"]
            )
        if source_item.get("locus"):
            metadata_item["locus"] = _clean_text(source_item["locus"], 100)
    job_params = {
        "input_type": "pasted_sequence",
        "notes": title,
        "sequence": _build_fasta_text(sequences),
        "sequence_metadata": sequence_metadata,
        "accessions": [],
        "alignment_method": DEFAULT_TREE_PARAMS["alignment_method"],
        "trimming_method": DEFAULT_TREE_PARAMS["trimming_method"],
        "trim_terminal_overhangs": DEFAULT_TREE_PARAMS["trim_terminal_overhangs"],
        "alignment_options": {},
        **one_click_tree_engine_params(bool(preparation.get("thorough_tree"))),
        "mcmc_generations": DEFAULT_TREE_PARAMS["mcmc_generations"],
        "mcmc_nruns": 2,
        "mcmc_nchains": 4,
        "mcmc_stop_early": DEFAULT_TREE_PARAMS["mcmc_stop_early"],
        "mycomap_blast_url": mycomap_url,
        "import_filter_details": (payload or {}).get("import_filter_details") or {},
    }
    source_display = " ".join(filter(None, [
        f"MO{observation_id}",
        _clean_text(preparation.get("consensus_name"), 200),
        _clean_text(preparation.get("location"), 200),
    ]))
    metrics = {
        "notes": title,
        "mo_source_display_name": source_display,
        "mycomap_blast_url": mycomap_url,
        "mycomap_blast_rerun": details,
        "mycomap_local_blast_rebuilt": details.get("local_status") == "completed",
        "mycomap_ncbi_blast_rebuilt": details.get("ncbi_status") in {"available", "queued"},
        "mycomap_local_blast_limit": details.get("local_limit"),
        "mycomap_ncbi_blast_limit": details.get("ncbi_limit"),
        "mycomap_preparation_status": "completed",
        "mycomap_blast_auto_created": bool(details.get("auto_created")),
        "mycomap_blast_reused_from_sequence_notes": bool(
            details.get("reused_from_sequence_notes")
        ),
    }
    if added:
        metrics["mo_added_its_name"] = added
    if matched:
        metrics["mo_matched_its_tip"] = matched
    warnings = list(dict.fromkeys(
        list(details.get("warnings") or []) + list((payload or {}).get("warnings") or [])))
    if warnings:
        metrics["mycomap_refresh_warnings"] = warnings
    return {"job_params": job_params, "metrics": metrics, "mycomap_blast_url": mycomap_url,
            LEFT_OUT_KEY: (payload or {}).get(LEFT_OUT_KEY) or []}


def highlight_source_observation_tip(job_id: str, observation_id: int,
                                     extra_tip_names: Optional[List[str]] = None,
                                     display_name: Optional[str] = None) -> List[str]:
    """Highlight and label the Mushroom Observer source tip in tree state."""
    try:
        from app.config import Config
        from app.services.inaturalist_tree_service import _iter_tree_tip_names
        from app.services.tree_edit_service import (
            apply_auto_root_default,
            load_tree_state,
            rename_tip,
            save_tree_state,
            tree_state_lock,
        )

        job_dir = Config.JOB_DIR / job_id
        # Everything below is fast local work on the state itself -- no network
        # and no subprocess -- so the whole load/modify/save runs inside the
        # per-job lock. Splitting it would let a viewer edit that lands mid-way
        # be overwritten by this function's stale snapshot.
        source_label = _clean_text(display_name, 500)
        with tree_state_lock(job_dir):
            state = load_tree_state(job_dir)
            if not state or not isinstance(state.get("tree_structure"), dict):
                return []
            tips = list(_iter_tree_tip_names(state["tree_structure"]))
            targets = []
            for raw_name in extra_tip_names or []:
                wanted = str(raw_name or "")
                for tip in tips:
                    if tip == wanted or (wanted.split() and tip.split() and tip.split()[0] == wanted.split()[0]):
                        if tip not in targets:
                            targets.append(tip)
                        break
            pattern = re.compile(rf"(?<![A-Za-z0-9])MO\s*#?\s*{int(observation_id)}(?!\d)", re.IGNORECASE)
            for tip in tips:
                if pattern.search(tip) and tip not in targets:
                    targets.append(tip)
            if not targets:
                return []
            if source_label:
                for tip in list(targets):
                    rename_tip(state, tip, _source_name(source_label, observation_id))
            selection_sets = state.get("selection_sets") or {}
            default_members = list(selection_sets.get("Default") or [])
            for target in targets:
                if target not in default_members:
                    default_members.append(target)
            selection_sets["Default"] = default_members
            state["selection_sets"] = selection_sets
            colors = state.get("selection_set_colors") or {}
            colors.setdefault("Default", "#1f77b4")
            state["selection_set_colors"] = colors
            state.setdefault("active_selection_set", "Default")
            if len(targets) == 1:
                state = apply_auto_root_default(job_dir, state, targets[0], source="mo_highlight")
            save_tree_state(job_dir, state)
            return targets
    except Exception as exc:
        logger.warning("Mushroom Observer source highlighting failed for %s: %s", job_id, type(exc).__name__)
        return []


def _public_tree_url(job_id: str, metrics: Dict[str, Any]) -> Optional[str]:
    try:
        from flask import url_for

        value = url_for("main.job_page", job_id=job_id, _external=True)
    except Exception:
        value = ""
    if value and not value.startswith("/"):
        return value
    base = str(metrics.get("mo_public_base_url") or "").strip().rstrip("/")
    return f"{base}/job/{job_id}" if base else None


def _comment_image_url(job_id: str, tree_url: str) -> Optional[str]:
    """URL of the frozen comment image around the observation's tip, or None.

    Runs after highlight_source_observation_tip(), so the default focal tip is
    the observation's own. Best effort: the comment goes out without a picture
    rather than not at all.
    """
    from app.services.log_context import log_degradation
    try:
        from app.config import Config
        from app.services.comment_image_service import ensure_comment_image

        image = ensure_comment_image(Config.JOB_DIR / job_id)
        base, sep, _ = tree_url.rpartition("/job/")
        if not sep:
            return None
        return f"{base}/job/{job_id}/comment-image/{image.key}.png"
    except Exception as exc:
        log_degradation(logger, "mo_comment_image_failed",
                        "Mushroom Observer comment posted without its tree image",
                        job_id=job_id, exception=type(exc).__name__)
        return None


def post_completed_tree_comment(job_id: str, metrics: Dict[str, Any]) -> Dict[str, Any]:
    """Post the completed tree URL to Mushroom Observer; never raise."""
    output = {"status": "skipped", "mo_tree_url": None, "mo_comment_id": None, "error": None}
    try:
        observation_id = int(metrics.get("mo_observation_id") or 0)
        if not observation_id:
            raise MushroomObserverError("Missing Mushroom Observer observation ID.")
        tree_url = _public_tree_url(job_id, metrics)
        if not tree_url:
            output["error"] = "missing public base URL"
            return output
        output["mo_tree_url"] = tree_url
        existing = _api_request("comments", params={
            "target": f"observation #{observation_id}",
            "content_has": tree_url,
            "detail": "high",
            "format": "json",
        })
        matches = existing.get("results") or []
        if matches:
            output["status"] = "success"
            output["mo_comment_id"] = matches[0].get("id")
            return output
        api_key = str(current_app.config.get("MUSHROOM_OBSERVER_API_KEY") or "").strip()
        if not api_key:
            raise MushroomObserverError("MUSHROOM_OBSERVER_API_KEY is not configured.", status=503)
        content = f"Dikarya phylogenetic tree for this observation: {tree_url}"
        image_url = _comment_image_url(job_id, tree_url)
        if image_url:
            # Textile: the frozen picture of the tree, linked to it. The plain
            # link stays below for readers whose app shows no images.
            content = f"\"!{image_url}!\":{tree_url}\n\n{content}"
        mycomap_blast_url = str(metrics.get("mycomap_blast_url") or "").strip()
        if mycomap_blast_url:
            content += f"\n\nMycoMap BLAST results: {mycomap_blast_url}"
        posted = _api_request("comments", method="POST", body={
            "api_key": api_key,
            "target": f"observation #{observation_id}",
            "summary": MO_COMMENT_SUMMARY,
            "content": content,
        })
        # MO answers a POST at its default detail level, where ``results`` is a
        # list of bare ids ([212293]), not of objects. Calling .get() on that
        # integer raised AttributeError after the comment had been posted, so
        # the job reported a failed comment that was sitting on the observation.
        result = (posted.get("results") or [None])[0]
        comment_id = result.get("id") if isinstance(result, dict) else result
        output["status"] = "success"
        output["mo_comment_id"] = comment_id or posted.get("id")
        return output
    except MushroomObserverError as exc:
        output["status"] = "failed"
        output["error"] = str(exc)[:300]
        logger.warning("Mushroom Observer comment failed for %s: %s", job_id, str(exc))
        return output
    except Exception as exc:
        output["status"] = "failed"
        output["error"] = type(exc).__name__
        logger.warning("Unexpected Mushroom Observer comment failure for %s: %s", job_id, type(exc).__name__)
        return output
