"""Collection-location lookup for GenBank accessions.

Backs the Tree Builder's "add collection locations to FASTA headers" option.
GenBank keeps the collection site as a source-feature qualifier named
``geo_loc_name`` -- what INSDC renamed ``country`` to in 2023, so older records
still carry the old name -- and its value is already display ready
(``USA: Colorado``). When a record has no textual location we fall back to
reverse-geocoding its ``lat_lon`` qualifier. That fallback is rare, so a
per-record geocoder call is affordable.
"""

import logging
import re
import threading
import time
from typing import Dict, List, Optional, Tuple

import requests

from app.config import Config
from app.services.api_diagnostics import record_requests_failure
from app.services.blast_service import (
    NCBI_EFETCH_URL,
    _ncbi_request,
    _parse_genbank_xml,
)

logger = logging.getLogger(__name__)

# Source qualifiers holding a human-readable collection site, best first.
TEXT_LOCATION_QUALIFIERS = ("geo_loc_name", "country")

# NCBI's own guidance is a few hundred ids per efetch; 100 keeps each response
# small enough to parse quickly even when every record is annotation-heavy.
EFETCH_BATCH_SIZE = 100

# Nominatim's usage policy allows one request per second from a single client.
_GEOCODE_MIN_GAP_SECONDS = 1.1
_geocode_lock = threading.Lock()
_geocode_last_request = 0.0

# A published record's collection site never changes, so an in-process cache is
# enough -- it just has to outlive a burst of Add clicks, not a deploy.
_CACHE_MAX_ENTRIES = 20000
_cache_lock = threading.Lock()
_location_cache: Dict[str, str] = {}
_geocode_cache: Dict[Tuple[float, float], str] = {}

_LAT_LON_RE = re.compile(
    r'^\s*(\d+(?:\.\d+)?)\s*([NS])[\s,]+(\d+(?:\.\d+)?)\s*([EW])\s*$',
    re.IGNORECASE
)


def _cache_get(key: str) -> Optional[str]:
    with _cache_lock:
        return _location_cache.get(key)


def _cache_put(keys: List[str], location: str) -> None:
    with _cache_lock:
        if len(_location_cache) > _CACHE_MAX_ENTRIES:
            _location_cache.clear()
        for key in keys:
            if key:
                _location_cache[key] = location


def _clean_location_text(value: str) -> str:
    """Collapse whitespace and drop trailing punctuation from a location."""
    text = " ".join(str(value or "").split())
    return text.strip(" ,;:")


# US states and Canadian provinces, lowercased. GenBank does not order the
# segments below the country consistently -- "USA: Seattle, King County,
# Washington" and "USA: Washington, Seattle" are both written -- so when one of
# these appears anywhere in the value it is the segment worth keeping.
_US_STATE_NAMES = frozenset({
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming",
    "district of columbia",
})
_ADMIN_REGION_NAMES = _US_STATE_NAMES | frozenset({
    "alberta", "british columbia", "manitoba", "new brunswick",
    "newfoundland and labrador", "northwest territories", "nova scotia",
    "nunavut", "ontario", "prince edward island", "quebec", "saskatchewan",
    "yukon",
})

# Alan 12/23/26 - Postal abbreviations, which GenBank values also use
# ("USA: The Adirondack Park, Saranac Lake, NY, US"). Matched only as a whole
# upper-case segment and only for their own country, since several are words
# or another country's code (IN, OR, ME, ON, CA).
_US_STATE_ABBREVIATIONS = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana",
    "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
_CANADIAN_PROVINCE_ABBREVIATIONS = {
    "AB": "Alberta", "BC": "British Columbia", "MB": "Manitoba",
    "NB": "New Brunswick", "NL": "Newfoundland and Labrador",
    "NT": "Northwest Territories", "NS": "Nova Scotia", "NU": "Nunavut",
    "ON": "Ontario", "PE": "Prince Edward Island", "QC": "Quebec",
    "SK": "Saskatchewan", "YT": "Yukon",
}


def _region_abbreviations(country: str) -> Dict[str, str]:
    key = str(country or "").casefold().strip(" .")
    if key in {"usa", "us", "united states", "united states of america"}:
        return _US_STATE_ABBREVIATIONS
    if key in {"canada", "ca"}:
        return _CANADIAN_PROVINCE_ABBREVIATIONS
    return {}


# Alan 12/19/26 - A tip label names the region below the country only in large
# countries, where it says a lot about where something grew; in Poland or
# Switzerland the country is enough. GenBank spellings and ISO codes (MycoMap.org
# writes "US", "CA").
_LARGE_COUNTRY_NAMES = frozenset({
    "usa", "us", "united states", "united states of america",
    "canada", "ca", "mexico", "mx", "brazil", "br", "argentina", "ar",
    "russia", "ru", "russian federation", "china", "cn", "india", "in",
    "australia", "au",
})


def country_keeps_region(country: str) -> bool:
    """True when a label should name the state/province below this country."""
    return str(country or "").casefold().strip(" .") in _LARGE_COUNTRY_NAMES


# A region name is a couple of words ("British Columbia", "Baja California
# Sur"); anything longer is prose about the collection site.
_MAX_REGION_WORDS = 3

# Past this many segments the value is a descent through a locality rather than
# an administrative region, and only the country can be trusted.
_MAX_SEGMENTS_KEEPING_FIRST = 2


def shorten_location(value: str) -> str:
    """Trim a GenBank collection site to what is useful in a tree tip label.

    GenBank writes the site as ``Country: region, finer, finer still``, and the
    tail can run to four segments of village and valley names --
    ``Switzerland: Stein, Mastrils, Landquart, Graubuenden`` -- which is far
    more than a tip label can carry. Keep the country, plus one region below it
    when the value actually identifies one:

    ``USA: Colorado, Jefferson County``           -> ``USA: Colorado``
    ``USA: Seattle, King County, Washington``     -> ``USA: Washington``
    ``Switzerland: Stein, Mastrils, Landquart, Graubuenden`` -> ``Switzerland``
    ``Poland: Tatra Mountains``                   -> ``Poland``

    Only large countries keep a region (``country_keeps_region``).

    Returns the cleaned original when it has no country/region structure to
    trim, so a value that is already short passes through untouched.
    """
    text = _clean_location_text(value)
    if not text:
        return ""

    country, separator, remainder = text.partition(":")
    country = _clean_location_text(country)
    if not separator or not country:
        return text

    segments = [_clean_location_text(part) for part in remainder.split(",")]
    segments = [part for part in segments if part]
    if not segments:
        return country
    if not country_keeps_region(country):
        return country

    for segment in segments:
        if segment.casefold() in _ADMIN_REGION_NAMES:
            return f"{country}: {segment}"
    abbreviations = _region_abbreviations(country)
    for segment in segments:
        if segment in abbreviations:
            return f"{country}: {abbreviations[segment]}"

    first = segments[0]
    if (len(segments) <= _MAX_SEGMENTS_KEEPING_FIRST
            and len(first.split()) <= _MAX_REGION_WORDS):
        return f"{country}: {first}"

    return country


def parse_lat_lon(value: str) -> Optional[Tuple[float, float]]:
    """Parse a GenBank ``lat_lon`` value (``39.53 N 105.28 W``) to decimals."""
    match = _LAT_LON_RE.match(str(value or ""))
    if not match:
        return None

    lat = float(match.group(1))
    lon = float(match.group(3))
    if match.group(2).upper() == "S":
        lat = -lat
    if match.group(4).upper() == "W":
        lon = -lon

    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        return None
    return lat, lon


def _format_geocoded_address(address: Dict) -> str:
    """Render a reverse-geocoder address in GenBank's ``Country: Region`` style."""
    country = _clean_location_text(address.get("country"))
    if str(address.get("country_code") or "").lower() == "us":
        # GenBank writes the United States as "USA"; match it so locations from
        # coordinates and locations from geo_loc_name look the same in a tree.
        country = "USA"
    region = _clean_location_text(
        address.get("state")
        or address.get("province")
        or address.get("region")
        or address.get("county")
    )

    if country and region:
        return f"{country}: {region}"
    return country or region


def reverse_geocode(lat: float, lon: float) -> str:
    """Turn coordinates into a place name, or return '' if unavailable."""
    global _geocode_last_request

    if not Config.REVERSE_GEOCODE_ENABLED:
        return ""

    key = (round(lat, 3), round(lon, 3))
    with _cache_lock:
        if key in _geocode_cache:
            return _geocode_cache[key]

    with _geocode_lock:
        elapsed = time.monotonic() - _geocode_last_request
        if elapsed < _GEOCODE_MIN_GAP_SECONDS:
            time.sleep(_GEOCODE_MIN_GAP_SECONDS - elapsed)

        response = None
        try:
            response = requests.get(
                Config.REVERSE_GEOCODE_URL,
                params={
                    "format": "jsonv2",
                    "lat": f"{lat:.6f}",
                    "lon": f"{lon:.6f}",
                    # Zoom 8 resolves to county/state rather than a street address,
                    # which is the granularity GenBank records use.
                    "zoom": "8",
                    "accept-language": "en",
                },
                headers={"User-Agent": f"Dikarya/1.0 ({Config.BLAST_EMAIL})"},
                timeout=(10, 20),
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as e:
            record_requests_failure(response, reason=type(e).__name__)
            logger.warning(f"Reverse geocode failed for {lat},{lon}: {e}")
            return ""
        finally:
            _geocode_last_request = time.monotonic()

    location = _format_geocoded_address(payload.get("address") or {})
    with _cache_lock:
        if len(_geocode_cache) > _CACHE_MAX_ENTRIES:
            _geocode_cache.clear()
        _geocode_cache[key] = location
    return location


def _location_from_record(record: Dict) -> str:
    """Pick the best available location for one parsed GenBank record."""
    source = record.get("source_features") or {}

    for qualifier in TEXT_LOCATION_QUALIFIERS:
        text = _clean_location_text(source.get(qualifier))
        if text:
            return text

    coordinates = parse_lat_lon(source.get("lat_lon"))
    if coordinates:
        return reverse_geocode(*coordinates)

    return ""


# Alan 12/20/26 - NCBI answers a request for ONE accession it does not have
# with HTTP 400 ("Failed to retrieve sequence: LK11912000"), where the same id
# beside others just comes back absent from an HTTP 200. The 400 was read as an
# outage: the id was never cached as not found, so every view of a tree with an
# accession-shaped voucher label (LK11912000 is a collection number) asked NCBI
# again and logged an ERROR (jobs a790, p27v). NCBI is also known to give that
# same answer for a real record when its sequence backend is failing, so the
# refusal is believed only after the id is asked for again beside a record that
# certainly exists: the control coming back without it is a real "no such
# record"; anything else stays a failed lookup.
_EFETCH_CONTROL_ACCESSION = "MW592827"   # Amanita sp. 'NW04' ITS, a small record
_EMPTY_GBSET_XML = '<?xml version="1.0" encoding="UTF-8" ?>\n<GBSet>\n</GBSet>\n'


def _refusal_names_every_id(body: str, accessions: List[str]) -> bool:
    """True when an efetch error says each requested id could not be retrieved.

    NCBI spaces the message out letter by letter ("F a i l e d  t o  ..."), so
    it is compared with all whitespace removed.
    """
    compact = re.sub(r"\s+", "", str(body or "")).upper()
    wanted = [str(accession or "").strip().upper() for accession in accessions]
    return bool(wanted) and all(
        accession and (f"FAILEDTORETRIEVESEQUENCE:{accession}" in compact
                       or f"FAILEDTOUNDERSTANDID:{accession}" in compact)
        for accession in wanted
    )


def _confirm_no_such_records(accessions: List[str],
                             deadline: Optional[float]) -> Optional[str]:
    """Re-ask beside the control record; XML to parse, or None when unsure."""
    xml_text = _fetch_annotation_xml(
        list(accessions) + [_EFETCH_CONTROL_ACCESSION], deadline=deadline,
        confirming=True)
    if not xml_text:
        return None
    parsed = _parse_genbank_xml(xml_text)
    if parsed.get("parse_error") or _EFETCH_CONTROL_ACCESSION not in (parsed.get("by_acc") or {}):
        logger.error(
            "GenBank location fetch failed for %s...: NCBI refused the request and "
            "did not return the control record either", accessions[:3])
        return None
    asked_for_control = any(
        str(accession or "").strip().upper().split(".", 1)[0] == _EFETCH_CONTROL_ACCESSION
        for accession in accessions)
    returned = set(parsed.get("by_acc") or {}) - {_EFETCH_CONTROL_ACCESSION}
    if returned or asked_for_control:
        # The refusal was NCBI's own failure: the records exist after all.
        return xml_text
    logger.info("event=genbank.accession_not_found accessions=%s",
                ",".join(str(accession) for accession in accessions[:10]))
    return _EMPTY_GBSET_XML


def _fetch_annotation_xml(accessions: List[str],
                          deadline: Optional[float] = None,
                          raise_unsent: bool = False,
                          confirming: bool = False) -> Optional[str]:
    """Fetch GenBank XML for a batch, without the sequence data.

    ``deadline`` is a ``time.monotonic()`` instant this call must not run past.
    It shortens the read timeout and drops the retry schedule to a single
    attempt when little budget is left, because NCBI's exponential backoff can
    otherwise keep working long after the caller's request budget is gone.

    With ``raise_unsent`` a budget that ran out before the request was sent
    raises ``BudgetExhaustedBeforeSend`` instead of returning None, so a caller
    can tell "never asked" from "asked and not answered".
    """
    from app.services.blast_service import BudgetExhaustedBeforeSend

    params = {
        "db": "nuccore",
        "id": ",".join(accessions),
        "rettype": "gb",
        "retmode": "xml",
        # Only the annotation matters here, and slicing to a single base keeps a
        # mistyped genome accession from pulling megabytes of sequence.
        "seq_start": "1",
        "seq_stop": "1",
    }

    connect_timeout, read_timeout = 15, 90
    max_retries = 5
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if raise_unsent:
                raise BudgetExhaustedBeforeSend("GenBank annotation budget exhausted")
            return None
        connect_timeout = min(connect_timeout, max(1.0, remaining))
        read_timeout = min(read_timeout, max(1.0, remaining))
        # One attempt once the budget is thin: a retry sleeps before it helps.
        if remaining < read_timeout * 2:
            max_retries = 1

    try:
        # Alan 12/16/26 - Forward the deadline so the shared pacer's wait and the
        # retry backoff honour it too, not only the socket timeouts above.
        response = _ncbi_request("POST", NCBI_EFETCH_URL, data=params,
                                 max_retries=max_retries, deadline=deadline,
                                 timeout=(connect_timeout, read_timeout))
        if (response.status_code == 400 and not confirming
                and _refusal_names_every_id(response.text, accessions)):
            # "No such record", if NCBI still says so beside a record that exists.
            return _confirm_no_such_records(accessions, deadline)
        response.raise_for_status()
        return response.text
    except BudgetExhaustedBeforeSend:
        if raise_unsent:
            raise
        logger.error(f"GenBank location fetch not sent for {accessions[:3]}...: budget exhausted")
        return None
    except Exception as e:
        logger.error(f"GenBank location fetch failed for {accessions[:3]}...: {e}")
        return None


def fetch_annotation_records(accessions: List[str],
                             deadline: Optional[float] = None,
                             unasked: Optional[List[str]] = None):
    """Yield ``(batch, records)`` for each efetch batch of ``accessions``.

    ``records`` maps each parsed record (by version, else bare accession) for
    that batch, or is ``None`` when the fetch failed -- the caller has to tell "NCBI said nothing about
    these" apart from "NCBI was never asked". Iteration stops once ``deadline``
    (a ``time.monotonic()`` instant) passes, yielding ``(batch, None)`` for the
    remaining ids so they are reported as unasked rather than answered-empty.

    Shared by every annotation lookup over accessions (collection locations,
    observation references) so they all use one fetch, retry and slicing path.

    When ``unasked`` is a list, the ids of every batch that was never sent to
    NCBI (deadline passed, or the shared pacer had no slot within it) are
    appended to it before that batch's ``(batch, None)`` is yielded.
    """
    from app.services.blast_service import BudgetExhaustedBeforeSend

    for start in range(0, len(accessions), EFETCH_BATCH_SIZE):
        batch = accessions[start:start + EFETCH_BATCH_SIZE]
        if deadline is not None and time.monotonic() >= deadline:
            for remaining_start in range(start, len(accessions), EFETCH_BATCH_SIZE):
                rest = accessions[remaining_start:remaining_start + EFETCH_BATCH_SIZE]
                if unasked is not None:
                    unasked.extend(rest)
                yield rest, None
            return
        try:
            # Alan 12/18/26 - Always raise: a caller without an unasked list
            # (lookup_locations, the observation lookup) otherwise kept asking
            # the pacer for every later batch during the same cooldown.
            xml_text = _fetch_annotation_xml(batch, deadline=deadline,
                                             raise_unsent=True)
        except BudgetExhaustedBeforeSend:
            # Alan 12/16/26 - The pacer had no slot before the deadline; every
            # later batch would ask Redis only to be refused the same way, so
            # report them all as unasked now.
            for remaining_start in range(start, len(accessions), EFETCH_BATCH_SIZE):
                rest = accessions[remaining_start:remaining_start + EFETCH_BATCH_SIZE]
                if unasked is not None:
                    unasked.extend(rest)
                yield rest, None
            return
        if not xml_text:
            yield batch, None
            continue
        parsed = _parse_genbank_xml(xml_text)
        if parsed.get("parse_error"):
            # An unreadable answer is not evidence the records are missing.
            yield batch, None
            continue
        # Alan 12/15/26 - by_acc is keyed by bare accession, so two versions in
        # one batch (PX860295.1 and .2) collapsed to whichever came last, and
        # the observation lookup never saw the versions disagree. Yield every
        # versioned record, plus any record NCBI gave no version.
        by_ver = parsed.get("by_ver", {}) or {}
        versioned = {id(record) for record in by_ver.values()}
        records = dict(by_ver)
        for key, record in (parsed.get("by_acc", {}) or {}).items():
            if id(record) not in versioned:
                records[key] = record
        yield batch, records


def lookup_locations(accessions: List[str], deadline: Optional[float] = None
                     ) -> Tuple[Dict[str, str], List[str], List[str]]:
    """Look up collection locations for GenBank accessions.

    Returns ``(locations, missing, unavailable)``.

    ``locations`` is keyed by both the bare accession and the versioned
    accession (both uppercase) so a caller can match whichever form appeared in
    the user's FASTA header.

    ``missing`` lists accessions NCBI answered about and had no location for --
    a fact about the record.

    ``unavailable`` lists accessions we could not ask about, because their whole
    efetch batch failed. These used to be folded into ``missing``, which turned
    an NCBI outage into the claim that a hundred records have no collection
    site: wrong, and wrong in the direction that makes a user stop asking. A
    caller should say "could not be checked" and offer a retry.

    ``deadline`` (a ``time.monotonic()`` instant) bounds the whole lookup.
    Anything not fetched by then is reported as ``unavailable`` rather than
    ``missing`` -- it was never asked about -- and no further batch is sent.
    """
    requested = []
    seen = set()
    for accession in accessions:
        normalized = str(accession or "").strip().upper()
        if normalized and normalized not in seen:
            seen.add(normalized)
            requested.append(normalized)

    locations: Dict[str, str] = {}
    to_fetch = []
    # Accessions with an exact answer, located or not -- fetched now or cached
    # from an earlier call: the bare-accession fallback below must not give
    # one of them another version's location.
    answered_versions = set()
    # bare accession -> (version number, location) of the newest version seen,
    # cached or fetched. A bare accession means the current version at NCBI,
    # so that is the one whose answer it gets -- once, for both the result and
    # the cache. Letting each record write the bare key in turn gave "USA"
    # from .1 to this call and the "" .2 cached afterwards to the next
    # identical one; leaving cached versions out let a freshly fetched older
    # version displace a newer one answered earlier.
    bare_answers: Dict[str, Tuple[int, str]] = {}

    def _consider(bare, version, location):
        suffix = version.rpartition(".")[2] if "." in version else ""
        number = int(suffix) if suffix.isdigit() else 0
        if bare not in bare_answers or number >= bare_answers[bare][0]:
            bare_answers[bare] = (number, location)

    cached_versions = []
    for accession in requested:
        cached = _cache_get(accession)
        if cached is None:
            to_fetch.append(accession)
            continue
        answered_versions.add(accession)
        if cached:
            locations[accession] = cached
        if "." in accession:
            cached_versions.append((accession, cached))

    unavailable_set = set()
    fetched_bares = set()
    for batch, records in fetch_annotation_records(to_fetch, deadline=deadline):
        if records is None:
            # The request failed, or the budget ran out before it was sent;
            # nothing was learned about any id in this batch.
            unavailable_set.update(batch)
            continue

        for record in records.values():
            location = _location_from_record(record)
            bare = str(record.get("accession") or "").upper()
            version = str(record.get("version") or "").upper()
            if version:
                _cache_put([version], location)
                answered_versions.add(version)
                if location:
                    locations[version] = location
            if bare:
                fetched_bares.add(bare)
                _consider(bare, version, location)

    # Only a bare accession this call learned something new about is
    # re-resolved. One already cached came from NCBI's own answer for it (its
    # current version) or from an earlier resolution, and stays as it was.
    for accession, cached in cached_versions:
        bare = accession.split(".")[0]
        if bare in fetched_bares:
            _consider(bare, accession, cached)
    for bare, (_number, location) in bare_answers.items():
        cached_bare = _cache_get(bare)
        if bare not in to_fetch and cached_bare is not None:
            # Kept, but still offered to the fallback below: a requested
            # version NCBI gave no exact answer for resolves against it, as it
            # would have with a cold cache.
            if cached_bare:
                locations.setdefault(bare, cached_bare)
            continue
        _cache_put([bare], location)
        if location:
            locations[bare] = location
        else:
            locations.pop(bare, None)

    # A header may cite "MJ505555" while NCBI answers with "MJ505555.1" (or cite
    # a version NCBI has since superseded), so resolve each requested accession
    # against its bare form too before deciding it went unanswered.
    missing = []
    unavailable = []
    for accession in requested:
        base = accession.split(".")[0]
        if (accession not in locations and base in locations
                and accession not in answered_versions):
            locations[accession] = locations[base]
        # Alan 12/16/26 - A bare form cached by an earlier call only reaches
        # `locations` through bare_answers, which is empty when NCBI had nothing
        # for this version -- so a warm cache missed the fallback a cold one gave.
        # Not for a version whose own lookup failed: that one is unavailable,
        # and must be reported so, not answered from another version's cache.
        if (accession not in locations and accession not in answered_versions
                and accession not in unavailable_set
                and base != accession and base not in locations):
            cached_bare = _cache_get(base)
            if cached_bare:
                locations[accession] = cached_bare
        if accession in locations:
            continue
        # Every requested accession that produced no location lands in exactly
        # one bucket. The cache is deliberately not consulted here: a record
        # NCBI answered about but had no usable location for is cached as "",
        # and testing the cache for None made those records fall out of all
        # three result sets -- so the caller could not report them at all.
        if accession in unavailable_set:
            unavailable.append(accession)
        else:
            missing.append(accession)

    if unavailable:
        from app.services.log_context import log_degradation
        log_degradation(
            logger, "genbank_locations_unavailable",
            "GenBank could not be queried for some accessions, so their "
            "collection locations are unknown rather than absent",
            count=len(unavailable),
        )

    return locations, missing, unavailable
