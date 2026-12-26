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

MYCOMAP_BATCH_SIZE = 50
MYCOMAP_MIN_BUDGET_SECONDS = 2.0

# Cache lifetimes. Observations change (identifications, photos); a published
# GenBank record effectively does not. A not-found answer is retried daily.
TTL_SECONDS = {
    "inat": 7 * 86400,
    "mo": 7 * 86400,
    "gb": 90 * 86400,
    "mm": 7 * 86400,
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
REF_RE = re.compile(r"^(inat|mo|mm):(\d{1,12})\Z|^gb:([A-Z0-9_]{4,20})\Z")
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
    if not accession:
        # Alan 12/23/26 - A repeated MycoMap hit carries Dikarya's own occurrence
        # suffix ("JN135190_2", uniquify_mycomap_sequence_names()), which no
        # accession pattern admits, so 5,000+ GenBank copies had no card. Read
        # the record without it -- here only, never in record_accession(),
        # which destructive dedup relies on. The compact-MO rule still applies.
        stripped_header, stripped_metadata = _without_occurrence_suffix(header, metadata)
        if stripped_header != header:
            accession = accession_root(record_accession(stripped_header, stripped_metadata))
    if accession:
        gb_ref = f"gb:{_GB_ID_RE.sub('', accession)}"
        if REF_RE.match(gb_ref) and gb_ref not in refs:
            refs.append(gb_ref)
    if not refs:
        # Alan 12/24/26 - "unlabelled_7 MycoMap#368555" names only a MycoMap.org
        # sequence record. "MycoMap#df-..." is a dataset row (_local_card()).
        refs.extend(f"mm:{number}" for number in _MYCOMAP_RECORD_RE.findall(str(header or "")))
    canonical: List[str] = []
    for ref in refs:
        ref = canonical_ref(ref)
        if ref and ref not in canonical:
            canonical.append(ref)
    return canonical[:MAX_REFS_PER_TIP]


_MYCOMAP_RECORD_RE = re.compile(r"(?<![\w#])MycoMap#(\d{1,12})(?![\w-])")
_OCCURRENCE_SUFFIX_RE = re.compile(r"^(\S+?)_(\d{1,3})(?=\s|$)")
# Without metadata, strip a suffix only from a token that is otherwise exactly
# accession-shaped (2 letters + 6 digits, RefSeq NR_ etc.), so a label such as
# "ONT80-037-_E05_6973-1_2" is left alone.
_BARE_ACCESSION_SUFFIX_RE = re.compile(r"^(?:[A-Z]{1,2}\d{5,8}|[A-Z]{2}_\d{6,9})_\d{1,3}(?=\s|$)")


def _without_occurrence_suffix(header: str, metadata: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """``header``/``metadata`` with the occurrence suffix on the first token removed."""
    text = re.sub(r"^_R_", "", str(header or "").lstrip(">").strip())
    match = _OCCURRENCE_SUFFIX_RE.match(text)
    if not match:
        return header, metadata
    try:
        occurrence = int(metadata.get("occurrence") or 0)
    except (TypeError, ValueError):
        occurrence = 0
    if occurrence > 1:
        if int(match.group(2)) != occurrence:
            return header, metadata
    elif occurrence == 1 or not _BARE_ACCESSION_SUFFIX_RE.match(text):
        return header, metadata
    base = match.group(1)
    stripped = base + text[match.end():]
    copy = dict(metadata)
    internal = str(copy.get("internal_id") or "")
    if internal.endswith(f"_{match.group(2)}"):
        copy["internal_id"] = internal[: -len(match.group(2)) - 1]
    return stripped, copy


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


# --------------------------------------------------------------------------
# MycoMap local records that name no external record (dataset cards)
# --------------------------------------------------------------------------
# Alan 12/23/26 - A MycoMap local hit from one of its datasets (UNITE, BOLD, a
# curator's annotation file such as "Danny Miller WC Annotations", soil OTUs)
# or an unlinked MycoMap sequence named no iNat/MO/GenBank record, so its tip
# had no card at all. These cards are built from what the job already holds --
# no network -- and published beside ``names`` as ``local``. BOLD and UNITE's
# pipe-delimited headers and "ric=" are parsed outright; a curator's free-text
# label goes through parse_curated_label(), and only when the tip names no
# external record.

MAX_LOCAL_CARDS_PER_JOB = 1000

# NOBAS4720-17, ADA073-17, ITSIM920-15, MQTRI065-19
_BOLD_HEADER_RE = re.compile(r"^([A-Z]{2,8}\d{2,7}-\d{2})\|")
_UNITE_PIPE_RE = re.compile(r"^(UDB\d{5,10})\|([^|]*)\|(SH\d{5,10}\.\d{2}FU)\s*$")
_UNITE_SPACE_RE = re.compile(r"^(UDB\d{5,10})(?:\s+(.*))?$")
_RIC_RE = re.compile(r"\bric\s*[=:]\s*(\d{1,7})\b", re.I)
_MYCOMAP_DF_PREFIX_RE = re.compile(r"^MycoMap#(df-[\d-]+)\s*")
_BLAST_URL_RE = re.compile(r"^https://(?:www\.)?mycomap\.(?:com|org)/[^\s<>\"']{1,400}$")
# UNITE serves a record page only for the newer 7+ digit ids; an older
# "UDB036034" answers an empty page, so it is shown without a link.
_UNITE_LINKABLE_RE = re.compile(r"^UDB\d{7,}$")


def _dataset_display_name(name: str) -> str:
    text = _clip(name, 120)
    text = re.sub(r"\.fasta$", "", text, flags=re.I)
    return text.rstrip(" .")


def _dataset_kind(dataset: str, header: str) -> str:
    folded = dataset.casefold()
    if folded.startswith("bold") or (not dataset and _BOLD_HEADER_RE.match(header)):
        return "bold"
    if folded.startswith("unite") or (not dataset and header.startswith("UDB")):
        return "unite"
    return "dataset" if dataset else "mycomap"


def _percent(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, 2) if 0 <= number <= 100 else None


# What MycoMap says about a dataset (its Downloads description), by name.
DATASET_ABOUT = {
    "Danny Miller WC Annotations": (
        "West Coast sequences compiled by Danny Miller: most taken from GenBank "
        "or UNITE, many with added annotations, some found only here."),
}

# ---- reading a curator's free-text label ---------------------------------
# Alan 12/23/26 - Only patterns with one meaning become fields; any other
# parenthesised remark becomes a note, and the rest stays as the name, so
# provisional codes ("CA04", "PNW05") and unknowns ("Russula 30") are kept
# exactly as written.

US_STATES = {
    "AK": "Alaska", "AL": "Alabama", "AR": "Arkansas", "AZ": "Arizona", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "FL": "Florida", "GA": "Georgia", "IA": "Iowa",
    "ID": "Idaho", "IL": "Illinois", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "MA": "Massachusetts", "MD": "Maryland", "MI": "Michigan", "MN": "Minnesota",
    "MO": "Missouri", "MS": "Mississippi", "MT": "Montana", "NC": "North Carolina",
    "ND": "North Dakota", "NE": "Nebraska", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NV": "Nevada", "NY": "New York", "OH": "Ohio", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VA": "Virginia", "VT": "Vermont",
    "WA": "Washington", "WI": "Wisconsin", "WV": "West Virginia", "WY": "Wyoming",
}
# Left out on purpose: IN, ME, OK, HI, DE (words, or a country code in
# GenBank-style "Lower Saxony DE" labels).

_PAREN_RE = re.compile(r"\(([^()]{1,200})\)")
_AS_RE = re.compile(r"^as\s+(.+)$", re.I)
_VIA_RE = re.compile(r"^(.+?)\s+via\s+(.+)$", re.I)
_SPORE_RE = re.compile(
    r"(?<![\d.])(\d{1,3}(?:\.\d+)?)(?:\s*[-–]\s*(\d{1,3}(?:\.\d+)?))?\s*[x×]\s*"
    r"(\d{1,3}(?:\.\d+)?)(?:\s*[-–]\s*(\d{1,3}(?:\.\d+)?))?(?![\d.])", re.I)
# A leading collection number: letters and digits, no spaces ("TJB7874",
# "DLL9526", "02bwml22023"), but not a provisional code ("CA04") or a word.
_LEADING_VOUCHER_RE = re.compile(r"^(?=[A-Za-z0-9._-]*\d)(?=[A-Za-z0-9._-]*[A-Za-z])[A-Za-z0-9._-]{4,30}$")
_PROVISIONAL_CODE_RE = re.compile(r"^[A-Z]{2,4}\d{1,3}$")
_REFSEQ_RE = re.compile(r"^[A-Z]{2}_\d{5,9}(?:\.\d+)?$")  # NR_175636: not a collection
_OTU_RE = re.compile(r"^OTU\d{1,9}$")


def _range_text(low: str, high: Optional[str]) -> str:
    return f"{low}–{high}" if high else low


def parse_curated_label(text: str) -> Tuple[str, List[Dict[str, str]], List[Dict[str, str]]]:
    """``(name, rows, links)`` read from a curator's free-text label."""
    rows: List[Dict[str, str]] = []
    links: List[Dict[str, str]] = []
    notes: List[str] = []
    remaining = " ".join(str(text or "").split())

    tokens = remaining.split(" ", 1)
    first, rest = tokens[0], (tokens[1] if len(tokens) > 1 else "")
    if _UNITE_LINKABLE_RE.match(first) or re.match(r"^UDB\d{5,10}$", first):
        rows.append({"kind": "id", "text": f"UNITE sequence {first}"})
        if _UNITE_LINKABLE_RE.match(first):
            links.append({"text": "Open sequence on UNITE ↗",
                          "url": f"https://unite.ut.ee/bl_forw.php?nimi={first}"})
        remaining = rest
    elif _OTU_RE.match(first):
        rows.append({"kind": "id", "text": f"Environmental sequence cluster {first}"})
        remaining = rest
    elif rest and _LEADING_VOUCHER_RE.match(first) and not _PROVISIONAL_CODE_RE.match(first) \
            and not _REFSEQ_RE.match(first):
        voucher_row = {"kind": "voucher", "text": f"Collection {first}"}
        rows.append(voucher_row)
        remaining = rest
        # "(as 9256)" straight after the number: it was filed under another number.
        filed = re.match(r"^\(as\s+(\d[\w-]*)\)\s*", remaining, re.I)
        if filed:
            voucher_row["detail"] = f"filed as {filed.group(1)}"
            remaining = remaining[filed.end():]

    def take_paren(match: "re.Match") -> str:
        inner = match.group(1).strip()
        as_match = _AS_RE.match(inner)
        if as_match:
            value = as_match.group(1).strip()
            if re.match(r"^\d[\w-]*$", value):
                notes.append(f"as {value}")
            else:
                rows.append({"kind": "original", "text": f"Originally identified as {value}"})
            return " "
        via = _VIA_RE.match(inner)
        if via:
            rows.append({"kind": "person", "text": f"Collected by {via.group(1).strip()}",
                         "detail": f"passed on by {via.group(2).strip()}"})
            return " "
        spore = _SPORE_RE.search(inner)
        if spore:
            size = (f"{_range_text(spore.group(1), spore.group(2))} × "
                    f"{_range_text(spore.group(3), spore.group(4))} µm")
            extra = " ".join((inner[:spore.start()] + " " + inner[spore.end():]).split())
            rows.append({"kind": "spores", "text": f"Spores {size}", "detail": extra})
            return " "
        if inner.casefold() in ("outgroup", "out-group"):
            rows.append({"kind": "note", "text": "Used as an outgroup"})
            return " "
        notes.append(inner)
        return " "

    remaining = _PAREN_RE.sub(take_paren, remaining)
    # Bare spore measurements outside parentheses.
    spore = _SPORE_RE.search(remaining)
    if spore and not any(row["kind"] == "spores" for row in rows):
        size = (f"{_range_text(spore.group(1), spore.group(2))} × "
                f"{_range_text(spore.group(3), spore.group(4))} µm")
        rows.append({"kind": "spores", "text": f"Spores {size}"})
        remaining = remaining[:spore.start()] + " " + remaining[spore.end():]

    words = remaining.split()
    states = [word for word in words if word in US_STATES]
    if len(set(states)) == 1:
        rows.append({"kind": "place", "text": f"{US_STATES[states[0]]}, US"})
        words = [word for word in words if word != states[0]]
    name = " ".join(words).strip(" ,;")
    for note in notes:
        rows.append({"kind": "note", "text": note})
    return name, rows, links


def _decoded_df_record(label: str, metadata: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What the tip's MycoMap df- id stands for (mycomap_df_service), or None.

    A label merged from several records names several ids; the one its title
    confirms wins.
    """
    from app.services.mycomap_df_service import DF_ID_RE, decode, find_df_ids

    ids = find_df_ids(f"{metadata.get('mycomap_record_id') or ''} {label}")
    if not ids:
        return None
    # The title is what follows the last id, without the "MycoMap#" / "|"
    # around it or the BLAST figures a pasted hit list carries.
    title = DF_ID_RE.split(label)[-1]
    title = re.split(r"\|\s*Identity:", title)[0].strip(" |")
    titles = [str(metadata.get("raw_fasta_header") or ""), title]
    records = [record for record in (decode(df_id, titles) for df_id in ids[:5]) if record]
    return next((record for record in records if record["match"] in ("title", "partial")),
                records[0] if records else None)


def _local_card(header: str, metadata: Dict[str, Any], blast_url: str = "",
                parse_free_text: bool = False) -> Optional[Dict[str, Any]]:
    """The dataset card for one MycoMap local hit, or None when it is not one."""
    from app.services.mycomap_df_service import find_df_ids, header_words

    dataset = _dataset_display_name(metadata.get("mycomap_dataset") or "")
    # "types_local": a MycoMap sequence the Types BLAST added.
    is_local = str(metadata.get("hit_source") or "") in ("local", "types_local")
    clean_header, _ = _without_occurrence_suffix(header, metadata)
    label = re.sub(r"^_R_", "", str(clean_header or "").lstrip(">").strip())
    # Alan 12/24/26 - The record behind a "df-47-72-18129" id, so a tip that
    # shows only the id, or a shortened name, still says what it is.
    decoded = _decoded_df_record(label, metadata)
    if not dataset and not is_local and not decoded:
        return None
    full_label = label
    if decoded:
        dataset = dataset or _dataset_display_name(decoded["dataset"])
        if decoded["match"] in ("title", "partial", "row"):
            first = decoded["header"].split()[0] if decoded["header"].split() else ""
            # The header replaces the label when it is the fuller form of it: a
            # BOLD/UNITE record, a curator's label, or a tip with only the id.
            # One led by an accession may since have been renamed (see below).
            if find_df_ids(label) and (
                    decoded["match"] == "row" or _BOLD_HEADER_RE.match(first)
                    or first.startswith("UDB") or not re.search(r"\d", first)
                    or not metadata):  # pasted in, so never renamed by an import
                label = decoded["header"]
    kind = _dataset_kind(dataset, label)
    card: Dict[str, Any] = {
        "kind": kind,
        "dataset": dataset,
        "name": "",
        "italic": False,
        "rows": [],
        "links": [],
    }
    rows: List[Dict[str, str]] = card["rows"]

    def add_row(row_kind: str, text: Any, detail: Any = "") -> None:
        text = _clip(text, 240)
        if text:
            rows.append({"kind": row_kind, "text": text, "detail": _clip(detail, 120)})

    if kind == "bold" and _BOLD_HEADER_RE.match(label):
        parts = [part.strip() for part in label.split("|")]
        parts += [""] * (7 - len(parts))
        process_id, name, collectors, date, country, region, marker = parts[:7]
        card["name"] = _clip(name.replace("_", " "), 160)
        card["italic"] = True
        if collectors:
            add_row("person", f"Collected by {collectors}", date)
        elif date:
            add_row("date", date)
        add_row("place", ", ".join(part for part in (region, country) if part))
        add_row("marker", f"Marker: {marker}" if marker else "")
        add_row("id", f"BOLD process ID {process_id}")
        card["links"].append({"text": "Open on BOLD ↗",
                              "url": f"https://portal.boldsystems.org/record/{process_id}"})
    elif kind == "unite" and (_UNITE_PIPE_RE.match(label) or _UNITE_SPACE_RE.match(label)):
        pipe = _UNITE_PIPE_RE.match(label)
        if pipe:
            udb, name, sh = pipe.group(1), pipe.group(2), pipe.group(3)
        else:
            space = _UNITE_SPACE_RE.match(label)
            udb, name, sh = space.group(1), space.group(2) or "", ""
        card["name"] = _clip(name.replace("_", " "), 160)
        card["italic"] = bool(card["name"])
        add_row("id", f"UNITE sequence {udb}")
        if sh:
            add_row("cluster", f"Species hypothesis {sh}")
            card["links"].append({"text": f"Open {sh} on UNITE ↗",
                                  "url": f"https://unite.ut.ee/bl_forw_sh.php?sh_name={sh}"})
        if _UNITE_LINKABLE_RE.match(udb):
            card["links"].append({"text": "Open sequence on UNITE ↗",
                                  "url": f"https://unite.ut.ee/bl_forw.php?nimi={udb}"})
    else:
        # A curator's label or a MycoMap sequence title, minus a leading
        # "MycoMap#df-..." id, which is shown as the record id.
        text = _MYCOMAP_DF_PREFIX_RE.sub("", label)
        # The import relabels a curator header from MycoMap's table ("MycoMap#df-
        # ... Stereum hirsutum"), dropping its notes; since 2026-12-23 it keeps
        # the header as sent, which is what the curator wrote. Only a header
        # that leads with a word (the import's own test for a curator header):
        # one that leads with an accession may since have been renamed to
        # MycoMap's name, and its raw form would bring GenBank's back.
        raw_header = re.sub(r"^_R_", "", str(metadata.get("raw_fasta_header") or "").strip())
        raw_first = raw_header.split()[0] if raw_header.split() else ""
        if is_local and raw_first and not re.search(r"\d", raw_first):
            text = raw_header
        if parse_free_text and kind == "dataset":
            name, parsed_rows, links = parse_curated_label(text)
            card["name"] = _clip(name, 200)
            for parsed in parsed_rows:
                add_row(parsed["kind"], parsed["text"], parsed.get("detail", ""))
            card["links"].extend(links)
            card["parsed"] = bool(parsed_rows)
        else:
            card["name"] = _clip(text, 200)
        ric = _RIC_RE.search(label)
        if ric:
            add_row("reads", f"{int(ric.group(1)):,} reads in the consensus (RiC)")
        location = _clip(metadata.get("location"), 160)
        add_row("place", location)

    type_text = _clip(metadata.get("mycomap_type_material")
                      or metadata.get("mycomap_type_status"), 200)
    if type_text:
        add_row("type", f"Type specimen: {type_text}")
    about = DATASET_ABOUT.get(dataset)
    if about:
        card["about"] = about
    if decoded:
        if decoded["match"] == "uncertain":
            # Old BLASTs counted rows from 1, and there is no title to tell.
            card["name"] = ""
            card["italic"] = False
            rows.clear()
            card["links"].clear()
            card.pop("parsed", None)
            add_row("note", f"Probably: {decoded['header']}", "by row number only")
            if decoded["previous"]:
                add_row("note", f"Or: {decoded['previous']}", "if the BLAST ran Aug 2023 – Nov 2024")
        elif not header_words(decoded["header"]) <= header_words(full_label):
            add_row("note", f"Label in the dataset: {decoded['header']}",
                    "differs from this tip's label" if decoded["match"] == "mismatch" else "")
    record_id = _clip(metadata.get("mycomap_record_id") or (decoded or {}).get("df_id"), 100)
    if record_id:
        # Not a permanent id: it names one row of one uploaded version of the
        # dataset (df-<file>-<version>-<row>, per MycoMap 2026-12-23).
        uploaded = (decoded or {}).get("uploaded")
        add_row("id", f"MycoMap row {record_id}",
                f"dataset version of {uploaded}" if uploaded else "this dataset version")
    sequence_id = str(metadata.get("mycomap_sequence_id") or "").strip()
    if sequence_id.isdigit():
        card["links"].append({"text": "Open on MycoMap ↗",
                              "url": f"https://mycomap.org/sequences/{sequence_id}"})

    identity = _percent(metadata.get("identity"))
    if identity is not None:
        cover = _percent(metadata.get("query_cover"))
        detail = f"{cover:g}% query cover" if cover is not None else ""
        add_row("blast", f"{identity:g}% identity to the BLAST query", detail)
    if blast_url:
        card["links"].append({"text": "MycoMap BLAST results ↗", "url": blast_url})
    return card


def local_cards_for_job(job_dir: Path, sequence_metadata: Any = None,
                        names: Optional[Dict[str, List[str]]] = None,
                        blast_url: Any = "") -> Dict[str, Dict[str, Any]]:
    """``{header: card}`` for MycoMap local hits, keyed like ``names``.

    A tip that already names an iNat/MO/GenBank record gets a dataset card
    only when a dataset is named (its curated label is information the
    external record lacks); a plain MycoMap sequence copy does not.
    """
    from app.services.mycomap_df_service import find_df_ids
    from app.services.type_specimen_service import job_headers

    url = str(blast_url or "").strip()
    url = url if _BLAST_URL_RE.match(url) else ""
    metadata_by_name: Dict[str, Dict[str, Any]] = {}
    items = [item for item in sequence_metadata or [] if isinstance(item, dict)]
    for key in ("fasta_header", "name", "display_label"):
        for item in items:
            name = str(item.get(key) or "").strip()
            if name:
                metadata_by_name.setdefault(name, item)
    try:
        headers = list(job_headers(job_dir))
    except OSError:
        return {}
    # A MycoMap.org record ("mm:") is not an external one: such a tip keeps the
    # card built from the job, which has its BLAST figures.
    names = {header: external for header, refs in (names or {}).items()
             if (external := [ref for ref in refs if not str(ref).startswith("mm:")])}
    cards: Dict[str, Dict[str, Any]] = {}
    for header in headers:
        if len(cards) >= MAX_LOCAL_CARDS_PER_JOB:
            break
        metadata = metadata_by_name.get(header)
        if not metadata:
            # A pasted or uploaded sequence whose label still carries a df- id.
            if not find_df_ids(header):
                continue
            metadata = {}
        if names.get(header) and not metadata.get("mycomap_dataset"):
            continue
        # Free text is interpreted only when nothing better describes the tip.
        card = _local_card(header, metadata, url, parse_free_text=not names.get(header))
        if card:
            cards[header] = card
    return cards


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
                             "gb": "genbank", "mm": "mycomap"}.get(source, source))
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


def mycomap_card(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalise one MycoMap.org sequence record (``mycomap/sequences/batch``).

    Carries the record's DNA as ``sequence``, which check_mycomap_cards()
    compares with the tip's and removes before a card leaves the server.
    """
    from app.services.mycomap_org_service import ORG_SITE

    ident = str(item.get("id") or "")
    if not ident.isdigit():
        return None
    card = _empty_card(f"mm:{int(ident)}", "mycomap")
    card["url"] = f"{ORG_SITE}/sequences/{ident}"
    card["name"] = _clip(item.get("scientificName"), 160)
    title = re.sub(rf"\s+-\s+{ident}\s*$", "", str(item.get("title") or ""))
    card["title"] = _clip(title, 200)
    card["person"] = _clip(item.get("owner"), 120)
    card["person_role"] = "uploader"
    card["date"] = _clip(item.get("date"), 40)[:10]
    location = item.get("location") or ""
    if isinstance(location, str) and location.startswith("{"):
        try:
            location = json.loads(location)
        except ValueError:
            location = ""
    card["place"] = _clip(location.get("name") if isinstance(location, dict) else location, 200)
    card["projects"] = [_clip(project.get("name"), 80) for project in item.get("projects") or []
                        if isinstance(project, dict) and project.get("name")][:6]
    try:
        card["reads"] = max(0, int(item.get("ric") or 0))
    except (TypeError, ValueError):
        card["reads"] = 0
    card["type_material"] = _clip(item.get("typeStatus"), 200)
    card["links"] = []
    for field, text, url in (
            ("inatObservationId", "iNaturalist #{}", "https://www.inaturalist.org/observations/{}"),
            ("moObservationId", "Mushroom Observer #{}", "https://mushroomobserver.org/{}")):
        number = str(item.get(field) or "")
        if number.isdigit():
            card["links"].append({"text": text.format(number), "url": url.format(number)})
    card["sequence"] = str(item.get("sequence") or "")[:20000]
    return card


def check_mycomap_cards(job_dir: Path, names: Dict[str, List[str]],
                        records: Dict[str, Dict[str, Any]]) -> Dict[str, List[str]]:
    """Keep a MycoMap.org card only when its DNA is the tip's; edits ``records``.

    The number alone proves nothing: a label can be typed by anyone, and
    MycoMap.com's own record ids are a different series (see
    _labelled_record_url() in mycomap_sequence_link_service.py). Records whose
    ids were merged into one label stand or fall together.

    Two tips can name one record while only one of them has its DNA. The card
    stays for that one, and the answer, ``{header: [refs]}``, lists the tips it
    must not be shown for.
    """
    from app.services.artifact_storage import artifact_exists, open_artifact
    from app.services.fasta_utils import parse_fasta_records
    from app.services.mycomap_sequence_link_service import _normalize_dna, _sequence_orientations

    wanted = {header: refs for header, refs in names.items()
              if any(ref.startswith("mm:") and records.get(ref, {}).get("status") == "ok"
                     for ref in refs)}
    if not wanted:
        return {}
    tips: Dict[str, str] = {}
    path = Path(job_dir) / "input" / "input_raw.fasta"
    if artifact_exists(path):
        with open_artifact(path, "rt", encoding="utf-8", errors="replace") as handle:
            tips = {header.strip(): sequence for header, sequence in parse_fasta_records(handle.read())}
    matched = set()
    different: Dict[str, List[str]] = {}
    for header, refs in wanted.items():
        orientations = [dna for dna in _sequence_orientations(tips.get(header)) if len(dna) >= 100]
        for ref in refs:
            record_dna = _normalize_dna(records.get(ref, {}).get("sequence"))
            # Either may be a trimmed copy of the other.
            if len(record_dna) >= 100 and any(
                    dna in record_dna or record_dna in dna for dna in orientations):
                matched.update(refs)
                break
        else:
            different[header] = [ref for ref in refs if ref.startswith("mm:")]
    for ref in {ref for refs in wanted.values() for ref in refs if ref in records}:
        card = records[ref]
        if card.get("status") == "ok" and ref not in matched:
            records[ref] = {**_empty_card(ref, "mycomap"), "status": "different_dna"}
        else:
            records[ref] = {key: value for key, value in card.items() if key != "sequence"}
    return different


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


# Mushroom Observer's wording when an id in the request does not exist:
# "Observation #169622892 does not exist, or someone has deleted it."
_MO_MISSING_OBSERVATION_RE = re.compile(r"Observation #(\d+) does not exist")


def _mo_missing_id(exc: Exception, batch: List[int]) -> Optional[int]:
    """The id in ``batch`` that Mushroom Observer said does not exist, if any."""
    match = _MO_MISSING_OBSERVATION_RE.search(str(exc))
    if not match:
        return None
    try:
        missing = int(match.group(1))
    except ValueError:
        return None
    return missing if missing in batch else None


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
        batch = list(ids[start:start + MO_BATCH_SIZE])
        # Alan 12/20/26 - Mushroom Observer answers a fatal error for the WHOLE
        # request when one id in it does not exist, so one bad reference (a
        # label reading "Mushroom Observer #169622892", really an iNaturalist
        # number) kept every other observation in its batch from ever getting
        # a card, and the same failing batch was re-asked on every view (39
        # times across 12 jobs in five days; job dwu0's 551937 was never
        # fetched). The missing id is now set aside -- it stays in `attempted`,
        # so the caller caches it as not found for a day -- and the rest of the
        # batch is asked again. Ids left unasked when the budget runs out are
        # not reported as attempted: they stay pending for the next poll, not
        # cached as absent.
        payload = None
        source_failed = False
        while batch:
            try:
                # The socket timeout is the poll's remaining budget, not
                # _api_request's 30 s default, so a slow answer cannot hold the
                # Gunicorn slot past REQUEST_BUDGET_SECONDS.
                payload = _api_request("observations", params={
                    "id": ",".join(str(i) for i in batch), "detail": "high", "format": "json",
                }, timeout=max(1.0, _remaining(deadline)))
                break
            except Exception as exc:  # MushroomObserverError, or anything it let through
                missing = _mo_missing_id(exc, batch)
                if missing is None:
                    logger.warning("event=tip_records.mo_failed ids=%d error=%s", len(batch),
                                   _clip(str(exc) if isinstance(exc, MushroomObserverError)
                                         else type(exc).__name__, 200))
                    attempted.extend(batch)
                    failed.extend(batch)
                    source_failed = True
                    break
                logger.info("event=tip_records.mo_not_found id=%d batch=%d", missing, len(batch))
                attempted.append(missing)
                batch.remove(missing)
                if not batch:
                    break
                if _remaining(deadline) < MO_BATCH_DELAY + MO_MIN_BUDGET_SECONDS:
                    # No budget to ask for the rest now; they stay pending.
                    batch = []
                    source_failed = True
                    break
                time.sleep(MO_BATCH_DELAY)
        if source_failed:
            # As for iNaturalist: the rest stay pending rather than each being
            # asked of a source that just failed.
            break
        if payload is None:
            # Every id in this batch was reported missing; nothing to parse.
            continue
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            logger.warning("event=tip_records.mo_failed ids=%d error=no_results_array", len(batch))
            attempted.extend(batch)
            failed.extend(batch)
            break
        attempted.extend(batch)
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


def fetch_mycomap(ids: List[int], deadline: float):
    from app.services import mycomap_org_service

    cards: Dict[str, Dict[str, Any]] = {}
    attempted: List[int] = []
    failed: List[int] = []
    for start in range(0, len(ids), MYCOMAP_BATCH_SIZE):
        if _remaining(deadline) < MYCOMAP_MIN_BUDGET_SECONDS:
            break
        batch = ids[start:start + MYCOMAP_BATCH_SIZE]
        attempted.extend(batch)
        try:
            payload = mycomap_org_service._json(
                f"mycomap/sequences/batch?ids={','.join(map(str, batch))}", deadline=deadline)
            rows = payload.get("sequences")
            if not isinstance(rows, list):
                raise mycomap_org_service.OrgResultError("no sequences array")
        except mycomap_org_service.OrgResultError as exc:
            logger.warning("event=tip_records.mycomap_failed ids=%d error=%s", len(batch), exc)
            failed.extend(batch)
            break
        for item in rows:
            card = mycomap_card(item) if isinstance(item, dict) else None
            if card:
                cards[card["ref"]] = card
    return cards, attempted, failed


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
    fetched = {"inat": 0, "mo": 0, "gb": 0, "mm": 0}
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
                by_source: Dict[str, List[str]] = {"inat": [], "mo": [], "gb": [], "mm": []}
                for ref in stale:
                    if ref in backoff:
                        continue
                    source, ident = ref.split(":", 1)
                    by_source[source].append(ident)
                plan = (
                    ("inat", fetch_inat, [int(i) for i in by_source["inat"]]),
                    ("mm", fetch_mycomap, [int(i) for i in by_source["mm"]]),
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
            "event=tip_records.fetched job=%s refs=%d cached=%d inat=%d mo=%d genbank=%d mycomap=%d "
            "pending=%d unavailable=%d elapsed_ms=%d",
            job_id, len(wanted), cached, fetched["inat"], fetched["mo"], fetched["gb"], fetched["mm"],
            len(pending), len(unavailable), elapsed_ms,
        )
    return {
        "records": records,
        "pending": pending,
        "unavailable": unavailable,
        "stats": {"refs": len(wanted), "cached": cached, "elapsed_ms": elapsed_ms},
    }
