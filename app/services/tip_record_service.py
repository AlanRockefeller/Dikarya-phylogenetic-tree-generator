"""Record cards and map points for tree tips (the viewer's hover card and map).

A tip can name up to three kinds of external record: an iNaturalist
observation (``inat:N``), a Mushroom Observer observation (``mo:N``) and a
GenBank accession (``gb:ACC``). This module

1. works out which records each tip names (``tip_refs_for_job``), offline, at
   page render -- the same header/metadata walk ``type_specimens_for_job`` does,
   so the browser never needs its own copy of the label patterns;
2. fetches, normalises and caches those records on demand
   (``resolve_tip_records``), for ``GET /api/job/<id>/tip-records``.

Only references derived from the job's own headers are ever fetched, so the
endpoint cannot be used to make Dikarya query arbitrary ids.

Every card has the same shape whatever its source (see ``_empty_card``). The
coordinates are what the source publishes: an obscured iNaturalist observation
carries a randomised public point, and that is always flagged (``obscured`` with
``accuracy_m``) rather than drawn as if it were exact; a Mushroom Observer
observation without GPS is placed at the centre of its named location's box and
flagged ``approximate``.

The cache is one JSON file per record under ``Config.TIP_RECORD_CACHE_DIR``,
shared by every job, so a reference sequence that appears in hundreds of trees
is fetched once a week rather than once a view.
"""

import json
import logging
import math
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Limits
# --------------------------------------------------------------------------

# One poll of the endpoint spends at most this long fetching; whatever is left
# comes back as ``pending`` and the viewer asks again. Well inside nginx's
# proxy_read_timeout and short enough not to hog a Gunicorn slot.
REQUEST_BUDGET_SECONDS = 8.0
# Cards per tip and references per job: generous for real trees, and a ceiling
# on what one job can make Dikarya fetch.
MAX_REFS_PER_TIP = 4
MAX_REFS_PER_JOB = 3000

INAT_BATCH_SIZE = 100
INAT_BATCH_DELAY = 1.0
INAT_API = "https://api.inaturalist.org/v2/observations"
INAT_FIELDS = (
    "(id:!t,uri:!t,observed_on:!t,place_guess:!t,location:!t,obscured:!t,"
    "geoprivacy:!t,taxon_geoprivacy:!t,public_positional_accuracy:!t,"
    "quality_grade:!t,user:(login:!t,name:!t),"
    "taxon:(name:!t,rank:!t,preferred_common_name:!t),"
    "photos:(url:!t,attribution:!t,license_code:!t))"
)

MO_BATCH_SIZE = 50
MO_BATCH_DELAY = 1.0
# _api_request() uses Mushroom Observer's fixed 30 s timeout; do not start a
# batch with less than this left.
MO_MIN_BUDGET_SECONDS = 4.0

GENBANK_MIN_BUDGET_SECONDS = 2.0

# Cache lifetimes. Observations change (identifications, photos); a published
# GenBank record effectively does not. A not-found answer is retried daily.
TTL_SECONDS = {
    "inat": 7 * 86400,
    "mo": 7 * 86400,
    "gb": 90 * 86400,
}
NOT_FOUND_TTL_SECONDS = 86400

# Bump when the card shape changes, so cached cards are refetched.
CARD_VERSION = 1

# Only these hosts may appear as a photo URL in a card: the browser loads them
# directly, so a value that is not an image host from the source is dropped.
PHOTO_HOSTS = frozenset({
    "inaturalist-open-data.s3.amazonaws.com",
    "static.inaturalist.org",
    "mushroomobserver.org",
})

# \Z, not $: $ also matches before a trailing newline, which would let
# "gb:AB123456\n" through as a ref, a cache key and a file name.
REF_RE = re.compile(r"^(inat|mo):(\d{1,12})\Z|^gb:([A-Z0-9_]{4,20})\Z")
_GB_ID_RE = re.compile(r"[^A-Z0-9_]")

LOCK_KEY = "tip_records:job:{}"
LOCK_SECONDS = 30
# A reference whose source failed to answer is not asked again for this long,
# by any poll. Without it, a source that keeps timing out first in the plan
# spent every poll's budget and the sources after it never got a turn.
FAILURE_KEY = "tip_records:failed:{}"
FAILURE_BACKOFF_SECONDS = 120
REDIS_COMMAND_TIMEOUT_SECONDS = 1.0


# --------------------------------------------------------------------------
# Which records each tip names
# --------------------------------------------------------------------------

def _refs_for_header(header: str, metadata: Dict[str, Any]) -> List[str]:
    from app.services.mycomap_service import (
        MYCOMAP_OBSERVATION_REF_RE, extract_mycomap_observation_references,
    )
    from app.services.sequence_dedup_service import (
        observation_reference, record_accession, record_provenance,
    )
    from app.services.type_specimen_service import accession_root

    refs: List[str] = []
    provenance = record_provenance(header, metadata)
    # An explicit Mushroom Observer import record names its observation in
    # metadata; that wins over any generic reading of the header.
    mo_observation = str(metadata.get("observation_id") or "").strip()
    if mo_observation.isdigit() and metadata.get("mushroom_observer_sequence_id"):
        refs.append(f"mo:{mo_observation}")
    # The bare MO123456 token is also a valid GenBank accession; read it as a
    # Mushroom Observer number only when the record is known to be one
    # (the same rule observation_reference() and record_accession() use).
    for ref in extract_mycomap_observation_references(
            header, allow_compact_mo=provenance == "observation"):
        if MYCOMAP_OBSERVATION_REF_RE.match(ref) and ref not in refs:
            refs.append(ref)
    if not refs:
        fallback = observation_reference(header, metadata)
        if fallback and MYCOMAP_OBSERVATION_REF_RE.match(fallback):
            refs.append(fallback)

    accession = accession_root(record_accession(header, metadata))
    if accession:
        gb_ref = f"gb:{_GB_ID_RE.sub('', accession)}"
        if REF_RE.match(gb_ref) and gb_ref not in refs:
            refs.append(gb_ref)
    canonical: List[str] = []
    for ref in refs:
        ref = canonical_ref(ref)
        if ref and ref not in canonical:
            canonical.append(ref)
    return canonical[:MAX_REFS_PER_TIP]


def canonical_ref(ref: str) -> str:
    """The one spelling of a reference: numeric ids without leading zeroes.

    The header extractors keep ``inat:000123`` as written, while the fetchers
    key cards by the integer, so an uncanonicalised ref would never resolve.
    """
    match = REF_RE.match(str(ref or ""))
    if not match:
        return ""
    if match.group(1):
        return f"{match.group(1)}:{int(match.group(2))}"
    return str(ref)


def tip_refs_for_job(job_dir: Path, sequence_metadata: Any = None) -> Dict[str, Any]:
    """``{"names": {header: [ref, ...]}}`` for every input header naming a record.

    Keyed by the exact input header, which is what a tip is labelled with; the
    viewer matches tips the way it matches type specimens (original name, with
    MAFFT's ``_R_`` prefix stripped). No network access.
    """
    from app.services.type_specimen_service import job_headers

    metadata_by_name: Dict[str, Dict[str, Any]] = {}
    # Every row's exact fasta_header claims its key before any row's name or
    # display_label does, so another record's label can never take over a
    # header (and hand that tip the other record's accession).
    items = [item for item in sequence_metadata or [] if isinstance(item, dict)]
    for key in ("fasta_header", "name", "display_label"):
        for item in items:
            name = str(item.get(key) or "").strip()
            if name:
                metadata_by_name.setdefault(name, item)

    names: Dict[str, List[str]] = {}
    # One budget of DISTINCT references, the same count job_refs() caps, so
    # the viewer is never told about a reference the endpoint will not resolve.
    seen: Dict[str, None] = {}
    try:
        headers = list(job_headers(job_dir))
    except OSError as exc:
        logger.warning("event=tip_records.headers_unreadable job_dir=%s error=%s", job_dir, exc)
        return {"names": {}}
    for header in headers:
        refs = _refs_for_header(header, metadata_by_name.get(header) or {})
        kept = []
        for ref in refs:
            if ref in seen:
                kept.append(ref)
            elif len(seen) < MAX_REFS_PER_JOB:
                seen[ref] = None
                kept.append(ref)
        if kept:
            names[header] = kept
    return {"names": names}


def job_refs(names: Dict[str, List[str]]) -> List[str]:
    """Distinct references of a ``tip_refs_for_job`` mapping, in first-seen order."""
    seen: Dict[str, None] = {}
    for refs in names.values():
        for ref in refs or []:
            if REF_RE.match(str(ref)):
                seen.setdefault(ref, None)
    return list(seen)[:MAX_REFS_PER_JOB]


# --------------------------------------------------------------------------
# Card helpers
# --------------------------------------------------------------------------

def _clip(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _safe_photo_url(url: Any) -> str:
    text = str(url or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme != "https" or (parts.hostname or "").lower() not in PHOTO_HOSTS:
        return ""
    return text[:500]


def _coord(lat: Any, lon: Any) -> Optional[Tuple[float, float]]:
    try:
        lat_f, lon_f = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
        return None
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
        return None
    return round(lat_f, 6), round(lon_f, 6)


def _empty_card(ref: str, source: str) -> Dict[str, Any]:
    return {
        "ref": ref,
        "source": source,
        "status": "ok",
        "url": "",
        "name": "",
        "rank": "",
        "common_name": "",
        "person": "",
        "person_role": "",
        "date": "",
        "place": "",
        "lat": None,
        "lon": None,
        "accuracy_m": None,
        "obscured": False,
        "approximate": False,
        "photo": None,
        "quality_grade": "",
        "voucher": "",
        "type_material": "",
        "definition": "",
        "references": [],
    }


def _not_found_card(ref: str) -> Dict[str, Any]:
    source = ref.split(":", 1)[0]
    card = _empty_card(ref, {"inat": "inaturalist", "mo": "mushroomobserver",
                             "gb": "genbank"}.get(source, source))
    card["status"] = "not_found"
    return card


def inat_card(observation: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalise one iNaturalist v2 observation (fields per ``INAT_FIELDS``)."""
    try:
        obs_id = int(observation.get("id"))
    except (TypeError, ValueError):
        return None
    card = _empty_card(f"inat:{obs_id}", "inaturalist")
    uri = str(observation.get("uri") or "")
    card["url"] = uri if uri.startswith("https://www.inaturalist.org/") \
        else f"https://www.inaturalist.org/observations/{obs_id}"
    taxon = observation.get("taxon") or {}
    card["name"] = _clip(taxon.get("name"), 160)
    card["rank"] = _clip(taxon.get("rank"), 30)
    card["common_name"] = _clip(taxon.get("preferred_common_name"), 120)
    user = observation.get("user") or {}
    card["person"] = _clip(user.get("name") or user.get("login"), 120)
    if user.get("name") and user.get("login"):
        card["person"] = _clip(f"{user.get('name')} ({user.get('login')})", 160)
    card["person_role"] = "observer"
    card["date"] = _clip(observation.get("observed_on"), 20)
    card["place"] = _clip(observation.get("place_guess"), 200)
    card["quality_grade"] = _clip(observation.get("quality_grade"), 20)

    location = str(observation.get("location") or "")
    if "," in location:
        coords = _coord(*location.split(",", 1))
        if coords:
            card["lat"], card["lon"] = coords
    geoprivacy = str(observation.get("geoprivacy") or "").lower()
    taxon_geoprivacy = str(observation.get("taxon_geoprivacy") or "").lower()
    card["obscured"] = bool(observation.get("obscured")) or "obscured" in (
        geoprivacy, taxon_geoprivacy) or "private" in (geoprivacy, taxon_geoprivacy)
    try:
        accuracy = observation.get("public_positional_accuracy")
        card["accuracy_m"] = int(accuracy) if accuracy is not None else None
    except (TypeError, ValueError):
        card["accuracy_m"] = None
    if card["obscured"] and card["lat"] is not None and not card["accuracy_m"]:
        # iNaturalist randomises an obscured point inside a 0.2 x 0.2 degree
        # cell; when it publishes no accuracy, say roughly that.
        card["accuracy_m"] = 22000

    photos = observation.get("photos") or []
    if photos and isinstance(photos[0], dict):
        photo = photos[0]
        url = _safe_photo_url(str(photo.get("url") or "").replace("/square.", "/medium."))
        if url:
            card["photo"] = {
                "url": url,
                "attribution": _clip(photo.get("attribution"), 200),
                "license": _clip(photo.get("license_code"), 30),
            }
    return card


def _mo_box_center(location: Dict[str, Any]) -> Optional[Tuple[float, float, int]]:
    try:
        north = float(location.get("latitude_north"))
        south = float(location.get("latitude_south"))
        east = float(location.get("longitude_east"))
        west = float(location.get("longitude_west"))
    except (TypeError, ValueError):
        return None
    if west > east:  # a box across the antimeridian
        east += 360.0
    lon = (east + west) / 2.0
    if lon > 180.0:
        lon -= 360.0
    coords = _coord((north + south) / 2.0, lon)
    if not coords:
        return None
    # Half the box diagonal, in metres, as the radius of the uncertainty.
    lat_m = (north - south) * 111_320.0 / 2.0
    lon_m = (east - west) * 111_320.0 * math.cos(math.radians(coords[0])) / 2.0
    return coords[0], coords[1], int(math.hypot(lat_m, lon_m))


def mo_card(observation: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalise one Mushroom Observer API2 observation (``detail=high``)."""
    try:
        obs_id = int(observation.get("id"))
    except (TypeError, ValueError):
        return None
    card = _empty_card(f"mo:{obs_id}", "mushroomobserver")
    card["url"] = f"https://mushroomobserver.org/obs/{obs_id}"
    consensus = observation.get("consensus") or {}
    card["name"] = _clip(consensus.get("name"), 160)
    card["rank"] = _clip(consensus.get("rank"), 30)
    owner = observation.get("owner") or {}
    card["person"] = _clip(owner.get("legal_name") or owner.get("login_name"), 120)
    card["person_role"] = "observer"
    card["date"] = _clip(observation.get("date"), 20)
    location = observation.get("location") or {}
    card["place"] = _clip(location.get("name"), 200)

    coords = None
    if not observation.get("gps_hidden"):
        coords = _coord(observation.get("latitude"), observation.get("longitude"))
    if coords:
        card["lat"], card["lon"] = coords
    else:
        box = _mo_box_center(location) if isinstance(location, dict) else None
        if box:
            card["lat"], card["lon"], card["accuracy_m"] = box
            card["approximate"] = True

    image = observation.get("primary_image") or {}
    try:
        image_id = int(image.get("id"))
    except (TypeError, ValueError):
        image_id = None
    if image_id:
        holder = image.get("copyright_holder") or (image.get("owner") or {}).get("legal_name")
        card["photo"] = {
            "url": f"https://mushroomobserver.org/images/320/{image_id}.jpg",
            "attribution": _clip(f"© {holder}" if holder else "", 200),
            "license": _clip(image.get("license"), 80),
        }
    return card


def _format_authors(authors: List[str]) -> str:
    authors = [a for a in authors if a]
    if not authors:
        return ""
    if len(authors) > 3:
        return _clip(", ".join(authors[:3]) + " et al.", 200)
    return _clip(", ".join(authors), 200)


def genbank_card(accession: str, record: Dict[str, Any],
                 curated_name: str = "") -> Dict[str, Any]:
    """Normalise one parsed GenBank record (``_parse_genbank_xml`` shape)."""
    from app.services.genbank_location_service import parse_lat_lon

    card = _empty_card(f"gb:{accession}", "genbank")
    card["url"] = f"https://www.ncbi.nlm.nih.gov/nuccore/{accession}"
    quals = record.get("source_features") or {}
    organism = str(record.get("organism") or "")
    # MycoMap's curated name overrides GenBank's (see blast_service): a
    # misidentified GenBank record can only be corrected there.
    card["name"] = _clip(curated_name or organism, 160)
    if curated_name and organism and curated_name != organism:
        card["common_name"] = _clip(f"GenBank: {organism}", 160)
    card["definition"] = _clip(record.get("definition"), 240)
    card["person"] = _clip(quals.get("collected_by"), 160)
    card["person_role"] = "collector" if card["person"] else ""
    card["date"] = _clip(quals.get("collection_date"), 30)
    card["place"] = _clip(quals.get("geo_loc_name") or quals.get("country"), 200)
    coords = parse_lat_lon(quals.get("lat_lon"))
    if coords:
        card["lat"], card["lon"] = round(coords[0], 6), round(coords[1], 6)
    for key in ("specimen_voucher", "culture_collection", "bio_material", "isolate", "strain"):
        if quals.get(key):
            card["voucher"] = _clip(quals.get(key), 120)
            break
    card["type_material"] = _clip(record.get("type_material"), 160)

    references = [r for r in record.get("references") or [] if isinstance(r, dict)]
    published = [r for r in references if not r.get("direct_submission")]
    chosen = published[:2] or references[:1]
    card["references"] = [{
        "authors": _format_authors(list(r.get("authors") or [])),
        "title": _clip(r.get("title"), 300),
        "journal": _clip(r.get("journal"), 200),
        "pubmed": str(r.get("pubmed") or "") if str(r.get("pubmed") or "").isdigit() else "",
        "direct_submission": bool(r.get("direct_submission")),
    } for r in chosen]
    return card


# --------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------

_dir_lock = threading.Lock()


def _cache_root() -> Path:
    from app.config import Config
    return Path(Config.TIP_RECORD_CACHE_DIR)


def _cache_path(ref: str) -> Optional[Path]:
    match = REF_RE.match(ref)
    if not match:
        return None
    source, ident = ref.split(":", 1)
    shard = ident[-2:].rjust(2, "0")
    return _cache_root() / source / shard / f"{ident}.json"


def cache_read(ref: str, now: Optional[float] = None) -> Tuple[Optional[Dict[str, Any]], bool]:
    """``(card, fresh)``; ``(None, False)`` when there is no usable entry."""
    path = _cache_path(ref)
    if path is None:
        return None, False
    try:
        with open(path, "r", encoding="utf-8") as handle:
            entry = json.load(handle)
    except (OSError, ValueError):
        return None, False
    if not isinstance(entry, dict) or entry.get("version") != CARD_VERSION:
        return None, False
    card = entry.get("card")
    if not isinstance(card, dict):
        return None, False
    now = time.time() if now is None else now
    try:
        fetched_at = float(entry.get("fetched_at") or 0)
    except (TypeError, ValueError, OverflowError):
        return None, False
    if not math.isfinite(fetched_at):
        return None, False
    age = now - fetched_at
    ttl = NOT_FOUND_TTL_SECONDS if card.get("status") == "not_found" \
        else TTL_SECONDS.get(ref.split(":", 1)[0], NOT_FOUND_TTL_SECONDS)
    return card, 0 <= age < ttl


def cache_write(card: Dict[str, Any], now: Optional[float] = None) -> None:
    from app.services.artifact_storage import default_file_mode

    path = _cache_path(str(card.get("ref") or ""))
    if path is None:
        return
    entry = {"version": CARD_VERSION, "fetched_at": time.time() if now is None else now,
             "card": card}
    try:
        with _dir_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(entry, handle, separators=(",", ":"))
            os.chmod(tmp, default_file_mode())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        # A cache that cannot be written costs a refetch, never the card.
        logger.warning("event=tip_records.cache_write_failed ref=%s error=%s", card.get("ref"), exc)


# --------------------------------------------------------------------------
# Fetchers. Each takes ids, returns (cards, attempted_ids, failed_ids).
# ``attempted`` minus the ids in ``cards`` were answered and not found;
# ``failed`` were asked and got no answer (network error, refusal).
# --------------------------------------------------------------------------

def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def fetch_inat(ids: List[int], deadline: float):
    from app.services.api_diagnostics import diagnostic_urlopen
    from app.services.inaturalist_places import (
        USER_AGENT, _request_timeout, _sleep_within, _take_inat_slot,
    )

    cards: Dict[str, Dict[str, Any]] = {}
    attempted: List[int] = []
    failed: List[int] = []
    for start in range(0, len(ids), INAT_BATCH_SIZE):
        if start and not _sleep_within(INAT_BATCH_DELAY, deadline):
            break
        batch = ids[start:start + INAT_BATCH_SIZE]
        if _request_timeout(deadline) is None or not _take_inat_slot(deadline):
            break
        timeout = _request_timeout(deadline)
        if timeout is None:
            break
        url = (f"{INAT_API}?id={','.join(str(i) for i in batch)}"
               f"&per_page={INAT_BATCH_SIZE}&fields={INAT_FIELDS}")
        request = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT, "Accept": "application/json",
        })
        attempted.extend(batch)
        try:
            with diagnostic_urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # includes IncompleteRead and timeouts
            logger.warning("event=tip_records.inat_failed ids=%d error=%s", len(batch),
                           type(exc).__name__)
            failed.extend(batch)
            # Stop here: after a 429, 5xx or timeout the next batch would most
            # likely fail the same way and spend the budget GenBank and Mushroom
            # Observer need. The rest stay pending for the next poll.
            break
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            # An answer without a results array is not "none of these exist";
            # caching it as such would hide every card in the batch for a day.
            logger.warning("event=tip_records.inat_failed ids=%d error=no_results_array", len(batch))
            failed.extend(batch)
            break
        for observation in results:
            card = inat_card(observation) if isinstance(observation, dict) else None
            if card:
                cards[card["ref"]] = card
    return cards, attempted, failed


def fetch_mo(ids: List[int], deadline: float):
    from app.services.mushroom_observer_service import MushroomObserverError, _api_request

    cards: Dict[str, Dict[str, Any]] = {}
    attempted: List[int] = []
    failed: List[int] = []
    for start in range(0, len(ids), MO_BATCH_SIZE):
        if start:
            if _remaining(deadline) < MO_BATCH_DELAY + MO_MIN_BUDGET_SECONDS:
                break
            time.sleep(MO_BATCH_DELAY)
        if _remaining(deadline) < MO_MIN_BUDGET_SECONDS:
            break
        batch = ids[start:start + MO_BATCH_SIZE]
        attempted.extend(batch)
        try:
            # The socket timeout is the poll's remaining budget, not
            # _api_request's 30 s default, so a slow answer cannot hold the
            # Gunicorn slot past REQUEST_BUDGET_SECONDS.
            payload = _api_request("observations", params={
                "id": ",".join(str(i) for i in batch), "detail": "high", "format": "json",
            }, timeout=max(1.0, _remaining(deadline)))
        except Exception as exc:  # MushroomObserverError, or anything it let through
            logger.warning("event=tip_records.mo_failed ids=%d error=%s", len(batch),
                           _clip(str(exc) if isinstance(exc, MushroomObserverError)
                                 else type(exc).__name__, 200))
            failed.extend(batch)
            # As for iNaturalist: the rest stay pending rather than each being
            # asked of a source that just failed.
            break
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            logger.warning("event=tip_records.mo_failed ids=%d error=no_results_array", len(batch))
            failed.extend(batch)
            break
        for observation in results:
            card = mo_card(observation) if isinstance(observation, dict) else None
            if card:
                cards[card["ref"]] = card
    return cards, attempted, failed


def fetch_genbank(accessions: List[str], deadline: float):
    from app.services.blast_service import _request_deadline

    if _remaining(deadline) < GENBANK_MIN_BUDGET_SECONDS:
        return {}, [], []
    # The BLAST request budget bounds every NCBI call made under it, the shared
    # pacer's cooldown wait included, and _mycomap_curated_names() takes its
    # budget from it too: without it a cooldown could wait 60 s and curation
    # start its own 10 s.
    token = _request_deadline.set(deadline)
    try:
        return _fetch_genbank_within_budget(accessions, deadline)
    finally:
        _request_deadline.reset(token)


def _fetch_genbank_within_budget(accessions: List[str], deadline: float):
    from app.services.blast_service import _mycomap_curated_names
    from app.services.genbank_location_service import fetch_annotation_records

    cards: Dict[str, Dict[str, Any]] = {}
    attempted: List[str] = []
    failed: List[str] = []
    answered: Dict[str, Dict[str, Any]] = {}
    unasked: List[str] = []
    batches = fetch_annotation_records(accessions, deadline=deadline, unasked=unasked)
    while True:
        # A batch is unasked when fetch_annotation_records reports it so (the
        # pacer had no slot within the budget), or when the deadline had
        # passed before the step. Otherwise it was sent -- including one whose
        # request then ran out the clock, which must back off rather than be
        # retried on every poll. An unasked batch stays pending.
        asked = _remaining(deadline) > 0
        try:
            batch, records = next(batches)
        except StopIteration:
            break
        if records is None:
            if asked and not set(batch) & set(unasked):
                # Asked and not answered (NCBI error or timeout), as opposed to
                # never asked.
                attempted.extend(batch)
                failed.extend(batch)
            continue
        attempted.extend(batch)
        for key, record in records.items():
            answered[str(key).upper().split(".", 1)[0]] = record
    if not answered:
        return cards, attempted, failed
    curated: Dict[str, str] = {}
    if _remaining(deadline) > 1.0:
        try:
            curated = _mycomap_curated_names(list(answered)) or {}
        except Exception:  # a curated name is a refinement, never a reason to fail
            curated = {}
    for accession in attempted:
        record = answered.get(accession)
        if record is not None:
            card = genbank_card(accession, record, curated.get(accession, ""))
            cards[card["ref"]] = card
    return cards, attempted, failed


# --------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------

def _lock_redis():
    """A Redis client whose commands time out, unlike get_redis_connection().

    The lock and backoff commands run inside a request with an 8 s budget; a
    Redis that accepts the connection and then stops answering must cost
    REDIS_COMMAND_TIMEOUT_SECONDS, not the Gunicorn slot.
    """
    import redis
    from flask import current_app
    from app.workers.queue import REDIS_CONNECT_TIMEOUT_SECONDS

    # Alan 12/15/26 - One client per app, so each poll reuses a pooled
    # connection instead of opening a new one (as _scanner_404_redis does).
    extension_key = "tip_records_redis"
    client = current_app.extensions.get(extension_key)
    if client is None:
        client = redis.from_url(
            current_app.config.get("REDIS_URL", "redis://localhost:6379/0"),
            socket_connect_timeout=min(REDIS_CONNECT_TIMEOUT_SECONDS, REDIS_COMMAND_TIMEOUT_SECONDS),
            socket_timeout=REDIS_COMMAND_TIMEOUT_SECONDS,
        )
        current_app.extensions[extension_key] = client
    return client


def _acquire_job_lock(job_id: str):
    """A Redis lock so two polls of one job do not fetch the same records.

    Returns ``(client, key, token)`` when held, ``(None, None, None)`` when
    Redis is down (fetch anyway: duplicate work beats no cards), and ``False``
    when another request holds it. The token is unique to this request, so a
    release after the lease lapsed cannot delete another poll's lock.
    """
    try:
        client = _lock_redis()
        key = LOCK_KEY.format(job_id)
        token = secrets.token_hex(16)
        if client.set(key, token, nx=True, ex=LOCK_SECONDS):
            return client, key, token
        return False
    except Exception as exc:
        logger.info("event=tip_records.lock_unavailable error=%s", type(exc).__name__)
        return None, None, None


_RELEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


def _release_job_lock(lock) -> None:
    if not lock or lock[0] is None:
        return
    try:
        lock[0].eval(_RELEASE_SCRIPT, 1, lock[1], lock[2])
    except Exception:
        pass


def _recently_failed(client, refs: List[str]) -> set:
    """The refs whose source failed to answer within FAILURE_BACKOFF_SECONDS."""
    if client is None or not refs:
        return set()
    try:
        flags = client.mget([FAILURE_KEY.format(ref) for ref in refs])
    except Exception:
        return set()
    return {ref for ref, flag in zip(refs, flags) if flag}


def _note_failed(client, refs: List[str]) -> None:
    if client is None or not refs:
        return
    try:
        pipe = client.pipeline(transaction=False)
        for ref in refs:
            pipe.set(FAILURE_KEY.format(ref), "1", ex=FAILURE_BACKOFF_SECONDS)
        pipe.execute()
    except Exception:
        pass


def _drop_stale_negative(records: Dict[str, Dict[str, Any]], ref: str) -> bool:
    """True when ``ref`` has nothing worth serving after a failed refresh.

    A stale positive card is still the best answer; an expired ``not_found``
    is not a confirmed absence, so it is removed and the ref reported
    unavailable, which lets the viewer ask again later.
    """
    card = records.get(ref)
    if card is not None and card.get("status") == "not_found":
        del records[ref]
        return True
    return card is None


def resolve_tip_records(job_id: str, refs: Iterable[str],
                        budget: float = REQUEST_BUDGET_SECONDS) -> Dict[str, Any]:
    """Cards for ``refs``: ``{records, pending, unavailable, stats}``.

    ``records`` maps each resolved ref to its card (``status`` ``ok`` or
    ``not_found``); a stale cached card is served while its refresh is
    pending or fails. ``pending`` was not reached in this call's budget (or
    another request is fetching it) and is worth asking about again;
    ``unavailable`` was asked and the source did not answer.
    """
    started = time.monotonic()
    deadline = started + budget
    wanted = [ref for ref in dict.fromkeys(canonical_ref(r) for r in refs) if ref][:MAX_REFS_PER_JOB]

    records: Dict[str, Dict[str, Any]] = {}
    stale: List[str] = []
    for ref in wanted:
        card, fresh = cache_read(ref)
        # An expired not_found is not a confirmed absence, so it is never
        # served -- not even while its refresh is pending (lock contention, or
        # the budget ran out): the viewer would show "not found" for a ref it
        # is still asking about. A stale positive card is still worth showing.
        if card is not None and (fresh or card.get("status") != "not_found"):
            records[ref] = card
        if not fresh:
            stale.append(ref)
    cached = len(wanted) - len(stale)

    pending: List[str] = []
    unavailable: List[str] = []
    fetched = {"inat": 0, "mo": 0, "gb": 0}
    if stale:
        lock = _acquire_job_lock(job_id)
        if lock is False:
            pending = list(stale)
        else:
            try:
                # A ref that just failed is reported unavailable (or served
                # stale) without asking again, so the sources after a failing
                # one still get this poll's budget.
                backoff = _recently_failed(lock[0], stale)
                for ref in stale:
                    if ref in backoff and _drop_stale_negative(records, ref):
                        unavailable.append(ref)
                by_source: Dict[str, List[str]] = {"inat": [], "mo": [], "gb": []}
                for ref in stale:
                    if ref in backoff:
                        continue
                    source, ident = ref.split(":", 1)
                    by_source[source].append(ident)
                plan = (
                    ("inat", fetch_inat, [int(i) for i in by_source["inat"]]),
                    ("gb", fetch_genbank, by_source["gb"]),
                    ("mo", fetch_mo, [int(i) for i in by_source["mo"]]),
                )
                for source, fetcher, ids in plan:
                    if not ids:
                        continue
                    try:
                        cards, attempted, failed = fetcher(ids, deadline)
                    except Exception:
                        logger.exception("event=tip_records.fetch_error source=%s", source)
                        cards, attempted, failed = {}, list(ids), list(ids)
                    failed_refs = {f"{source}:{i}" for i in failed}
                    attempted_refs = {f"{source}:{i}" for i in attempted}
                    _note_failed(lock[0], sorted(failed_refs))
                    for ident in ids:
                        ref = f"{source}:{ident}"
                        if ref in cards:
                            records[ref] = cards[ref]
                            cache_write(cards[ref])
                            fetched[source] += 1
                        elif ref in failed_refs:
                            if _drop_stale_negative(records, ref):
                                unavailable.append(ref)
                        elif ref in attempted_refs:
                            card = _not_found_card(ref)
                            records[ref] = card
                            cache_write(card)
                        else:
                            # Not reached this poll. A stale card stays on
                            # show, but the reference stays pending so the
                            # browser polls again and the refresh completes.
                            pending.append(ref)
            finally:
                _release_job_lock(lock)

    elapsed_ms = int((time.monotonic() - started) * 1000)
    if stale:
        logger.info(
            "event=tip_records.fetched job=%s refs=%d cached=%d inat=%d mo=%d genbank=%d "
            "pending=%d unavailable=%d elapsed_ms=%d",
            job_id, len(wanted), cached, fetched["inat"], fetched["mo"], fetched["gb"],
            len(pending), len(unavailable), elapsed_ms,
        )
    return {
        "records": records,
        "pending": pending,
        "unavailable": unavailable,
        "stats": {"refs": len(wanted), "cached": cached, "elapsed_ms": elapsed_ms},
    }
